"""Provider-agnostic Langfuse v4/v5 tracing for ``MindtraceAgent``.

Records the exact model packet and agent loop directly inside
``MindtraceAgent`` (no ``langfuse.openai`` monkey-patching), so Ollama,
OpenAI, Vertex Gemini, Anthropic, streaming, and nested agent-as-tool runs all
produce consistent OpenTelemetry-nested traces:

* ``agent`` span around each ``run()`` / ``run_stream_events()`` / ``iter()``
* ``generation`` span per LLM call (messages, settings, tool schemas, output,
  thinking channel, finish reason, usage, TTFT)
* ``tool`` span per tool call (post-rewrite args, model-facing preview result
  after user ``after_tool_call``, or error/denied status when a callback or
  tool raises)

Opt-in & fail-open: disabled unless ``LANGFUSE_PUBLIC_KEY``,
``LANGFUSE_SECRET_KEY``, and ``LANGFUSE_BASE_URL`` (or ``LANGFUSE_HOST``) are
set and ``LANGFUSE_TRACING_ENABLED`` is not falsy. Any Langfuse SDK or network
failure is logged and swallowed so agent runs are never interrupted.

Long-running services rely on the Langfuse SDK background exporter; short CLI
scripts should call ``langfuse.get_client().flush()`` before exiting.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from mindtrace.core import get_logger

from . import _NOOP_SPAN

logger = get_logger("mindtrace.agents.tracing.langfuse")

_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})
_MAX_FIELD_CHARS = 12_000


def is_enabled() -> bool:
    """Return True when Langfuse credentials and host are set and not disabled."""
    flag = os.getenv("LANGFUSE_TRACING_ENABLED", "").strip().lower()
    if flag in _DISABLED_VALUES:
        return False
    has_keys = bool(os.getenv("LANGFUSE_PUBLIC_KEY", "").strip() and os.getenv("LANGFUSE_SECRET_KEY", "").strip())
    has_host = bool((os.getenv("LANGFUSE_BASE_URL") or os.getenv("LANGFUSE_HOST") or "").strip())
    return has_keys and has_host


def _truncate(value: Any, limit: int = _MAX_FIELD_CHARS) -> Any:
    """Bound large payloads so bulky tool outputs do not bloat traces."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    try:
        encoded = json.dumps(value, default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        text = str(value)
        return text if len(text) <= limit else text[:limit] + "…"
    if len(encoded) <= limit:
        return value
    if isinstance(value, dict):
        summary: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(v, list):
                summary[k] = v[:5]
                if len(v) > 5:
                    summary[f"{k}_count"] = len(v)
            elif isinstance(v, str) and len(v) > 500:
                summary[k] = v[:500] + "…"
            else:
                summary[k] = v
        return summary
    return encoded[:limit] + "…"


def _parse_args(raw: Any) -> Any:
    if isinstance(raw, str):
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw if raw is not None else {}


def _serialize_part(part: Any) -> dict[str, Any]:
    part_type = type(part).__name__
    if part_type in ("SystemPromptPart", "UserPromptPart", "TextPart"):
        return {"type": part_type, "content": _truncate(getattr(part, "content", ""))}
    if part_type == "ToolCallPart":
        return {
            "type": "tool_call",
            "id": getattr(part, "tool_call_id", None),
            "name": getattr(part, "tool_name", None),
            "args": _truncate(_parse_args(getattr(part, "args", "{}"))),
        }
    if part_type == "ToolReturnPart":
        return {
            "type": "tool_return",
            "tool_call_id": getattr(part, "tool_call_id", None),
            "content": _truncate(getattr(part, "content", "")),
        }
    if part_type == "HandoffPart":
        return {
            "type": "handoff",
            "from_agent": getattr(part, "from_agent", None),
            "to_agent": getattr(part, "to_agent", None),
            "summary": _truncate(getattr(part, "summary", "")),
        }
    return {"type": part_type, "value": _truncate(str(part))}


def _serialize_messages(messages: Sequence[Any]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for msg in messages:
        parts = getattr(msg, "parts", ()) or ()
        if len(parts) == 1 and type(parts[0]).__name__ in ("SystemPromptPart", "UserPromptPart", "TextPart"):
            serialized.append({"role": getattr(msg, "role", None), "content": _truncate(parts[0].content)})
        else:
            serialized.append({"role": getattr(msg, "role", None), "parts": [_serialize_part(p) for p in parts]})
    return serialized


def _serialize_tools(tool_definitions: Sequence[Any] | None) -> list[dict[str, Any]]:
    if not tool_definitions:
        return []
    tools: list[dict[str, Any]] = []
    for td in tool_definitions:
        entry: dict[str, Any] = {
            "name": getattr(td, "name", None),
            "parameters": getattr(td, "parameters_json_schema", None),
        }
        description = getattr(td, "description", None)
        if description:
            entry["description"] = _truncate(description, limit=2_000)
        tools.append(entry)
    return tools


_CACHE_INCLUSIVE_SYSTEMS = frozenset({"openai", "ollama", "gemini"})


def _usage_details(usage: Any, *, model_system: str | None = None) -> dict[str, int] | None:
    if usage is None:
        return None
    details: dict[str, int] = {}
    for src, dst in (
        ("input_tokens", "input"),
        ("output_tokens", "output"),
        ("cache_read_tokens", "cache_read_input_tokens"),
        ("cache_write_tokens", "cache_creation_input_tokens"),
    ):
        val = getattr(usage, src, None)
        if val is not None:
            details[dst] = int(val)
    if (
        model_system in _CACHE_INCLUSIVE_SYSTEMS
        and "input" in details
        and "cache_read_input_tokens" in details
        and details["input"] >= details["cache_read_input_tokens"]
    ):
        # OpenAI-compatible APIs include cached tokens in prompt_tokens, whereas
        # Langfuse sums `input` + `cache_read_input_tokens`.
        details["input"] -= details["cache_read_input_tokens"]
    return details or None


def _safe_exit(cm: Any, span: Any = None) -> None:
    """Exit a context manager safely across async-generator disconnects."""
    if cm is None:
        return
    try:
        cm.__exit__(None, None, None)
    except ValueError:
        # OTel ContextVar token can fail to detach when an async generator is
        # closed from a different async context (e.g. SSE client disconnect).
        if span is not None:
            try:
                span.end()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        logger.warning("langfuse_context_exit_failed", exc_info=True)


class _LangfuseRunSpan:
    """Handle for an active root or nested ``agent`` observation."""

    def __init__(self, span_cm: Any, span: Any, prop_cm: Any = None) -> None:
        self._span_cm = span_cm
        self._span = span
        self._prop_cm = prop_cm
        self._ended = False

    def mark_first_token(self) -> None:
        pass

    def end(
        self,
        *,
        output: Any = None,
        error: BaseException | str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            kwargs: dict[str, Any] = {}
            if output is not None:
                kwargs["output"] = _truncate(output)
            if metadata:
                kwargs["metadata"] = metadata
            if error is not None:
                err_text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
                kwargs["level"] = "ERROR"
                kwargs["status_message"] = err_text[:200]
                if "output" not in kwargs:
                    kwargs["output"] = {"error": _truncate(err_text)}
            if kwargs:
                self._span.update(**kwargs)
        except Exception:  # noqa: BLE001
            logger.warning("langfuse_run_update_failed", exc_info=True)
        finally:
            _safe_exit(self._span_cm, self._span)
            _safe_exit(self._prop_cm)


class _LangfuseGenerationSpan:
    """Handle for a single LLM call (``generation`` observation)."""

    def __init__(self, span: Any, *, model_system: str | None = None) -> None:
        self._span = span
        self._model_system = model_system
        self._completion_start_time: datetime | None = None
        self._ended = False

    def mark_first_token(self) -> None:
        if self._completion_start_time is None:
            self._completion_start_time = datetime.now(timezone.utc)

    def end(
        self,
        *,
        text: str | None = None,
        thinking: str | None = None,
        tool_calls: Sequence[Any] | None = None,
        finish_reason: str | None = None,
        raw_finish_reason: str | None = None,
        usage: Any = None,
        error: BaseException | str | None = None,
    ) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            output: dict[str, Any] = {}
            if text is not None:
                output["text"] = _truncate(text)
            if thinking:
                output["thinking"] = _truncate(thinking)
            if tool_calls:
                output["tool_calls"] = [
                    {
                        "id": getattr(tc, "id", None) or getattr(tc, "tool_call_id", None),
                        "name": getattr(tc, "name", None) or getattr(tc, "tool_name", None),
                        "args": _truncate(_parse_args(getattr(tc, "arguments", None) or getattr(tc, "args", "{}"))),
                    }
                    for tc in tool_calls
                ]
            kwargs: dict[str, Any] = {}
            if output:
                kwargs["output"] = output
            if self._completion_start_time is not None:
                kwargs["completion_start_time"] = self._completion_start_time
            usage_details = _usage_details(usage, model_system=self._model_system)
            if usage_details:
                kwargs["usage_details"] = usage_details
            meta: dict[str, Any] = {}
            if finish_reason is not None:
                meta["finish_reason"] = finish_reason
            if raw_finish_reason is not None:
                meta["raw_finish_reason"] = raw_finish_reason
            if meta:
                kwargs["metadata"] = meta
            if error is not None:
                err_text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
                kwargs["level"] = "ERROR"
                kwargs["status_message"] = err_text[:200]
                if "output" not in kwargs:
                    kwargs["output"] = {"error": _truncate(err_text)}
            if kwargs:
                self._span.update(**kwargs)
            self._span.end()
        except Exception:  # noqa: BLE001
            logger.warning("langfuse_generation_end_failed", exc_info=True)


class _LangfuseToolSpan:
    """Handle for a single tool invocation (``tool`` observation)."""

    def __init__(self, span_cm: Any, span: Any) -> None:
        self._span_cm = span_cm
        self._span = span
        self._ended = False

    def mark_first_token(self) -> None:
        pass

    def end(
        self,
        *,
        output: Any = None,
        error: BaseException | str | None = None,
    ) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            kwargs: dict[str, Any] = {}
            if error is not None:
                err_text = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
                kwargs["level"] = "ERROR"
                kwargs["status_message"] = err_text[:200]
                kwargs["output"] = {"error": _truncate(err_text)}
            elif output is not None:
                kwargs["output"] = _truncate(output)
            if kwargs:
                self._span.update(**kwargs)
        except Exception:  # noqa: BLE001
            logger.warning("langfuse_tool_update_failed", exc_info=True)
        finally:
            _safe_exit(self._span_cm, self._span)


class LangfuseTracer:
    """Fail-open Langfuse tracer attached to a ``MindtraceAgent`` instance."""

    def start_run(
        self,
        *,
        agent_name: str | None = None,
        model_name: str | None = None,
        input_data: Any = None,
        history_len: int = 0,
        session_id: str | None = None,
    ) -> Any:
        if not is_enabled():
            return _NOOP_SPAN
        prop_cm: Any = None
        span_cm: Any = None
        span: Any = None
        try:
            from langfuse import get_client, propagate_attributes

            client = get_client()
            if session_id is not None:
                prop_cm = propagate_attributes(session_id=session_id)
                prop_cm.__enter__()
            metadata: dict[str, Any] = {}
            if agent_name:
                metadata["agent"] = agent_name
            if model_name:
                metadata["model"] = model_name
            span_cm = client.start_as_current_observation(
                name=agent_name or "agent",
                as_type="agent",
                input={"input": _truncate(input_data), "history_messages": history_len},
                metadata=metadata or None,
            )
            span = span_cm.__enter__()
            return _LangfuseRunSpan(span_cm, span, prop_cm)
        except Exception:  # noqa: BLE001
            logger.warning("langfuse_run_start_failed", exc_info=True)
            _safe_exit(span_cm, span)
            _safe_exit(prop_cm)
            return _NOOP_SPAN

    def start_generation(
        self,
        *,
        messages: Sequence[Any],
        model_settings: dict[str, Any] | None = None,
        tool_definitions: Sequence[Any] | None = None,
        model_name: str | None = None,
        model_system: str | None = None,
        step: int = 1,
    ) -> Any:
        if not is_enabled():
            return _NOOP_SPAN
        try:
            from langfuse import get_client

            client = get_client()
            gen_input: dict[str, Any] = {"messages": _serialize_messages(messages)}
            tools = _serialize_tools(tool_definitions)
            if tools:
                gen_input["tools"] = tools
            span = client.start_observation(
                name=f"llm_call_step_{step}",
                as_type="generation",
                model=model_name,
                input=gen_input,
                model_parameters=model_settings or None,
                metadata={"step": step},
            )
            return _LangfuseGenerationSpan(span, model_system=model_system)
        except Exception:  # noqa: BLE001
            logger.warning("langfuse_generation_start_failed", exc_info=True)
            return _NOOP_SPAN

    def start_tool(
        self,
        *,
        tool_name: str,
        tool_args: Any,
    ) -> Any:
        if not is_enabled():
            return _NOOP_SPAN
        span_cm: Any = None
        span: Any = None
        try:
            from langfuse import get_client

            client = get_client()
            span_cm = client.start_as_current_observation(
                name=tool_name or "tool",
                as_type="tool",
                input=_truncate(_parse_args(tool_args)),
            )
            span = span_cm.__enter__()
            return _LangfuseToolSpan(span_cm, span)
        except Exception:  # noqa: BLE001
            logger.warning("langfuse_tool_start_failed", exc_info=True)
            _safe_exit(span_cm, span)
            return _NOOP_SPAN


__all__ = ["LangfuseTracer", "is_enabled"]
