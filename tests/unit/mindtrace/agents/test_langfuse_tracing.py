"""Unit tests for optional Langfuse tracing in mindtrace-agents."""

from __future__ import annotations

import builtins
import json
import subprocess
import sys
import types
from contextlib import contextmanager
from typing import Any

import pytest

from mindtrace.agents import MindtraceAgent
from mindtrace.agents._types import ToolCall, Usage
from mindtrace.agents.callbacks import AgentCallbacks
from mindtrace.agents.events import (
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    ResponseCompleteEvent,
    TextPartDelta,
    ThinkingPartDelta,
    ToolCallArgsDelta,
)
from mindtrace.agents.messages import TextPart, ToolCallPart
from mindtrace.agents.models import ModelResponse
from mindtrace.agents.tools import Tool

from .conftest import FakeModel


class _FakeSpan:
    """In-memory Langfuse observation recording updates, nesting, and exit."""

    def __init__(self, name: str, as_type: str, **kwargs: Any) -> None:
        self.name = name
        self.as_type = as_type
        self.kwargs = kwargs
        self.parent: _FakeSpan | None = None
        self.updates: list[dict[str, Any]] = []
        self.ended = False

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def end(self) -> None:
        self.ended = True

    @property
    def merged_update(self) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for item in self.updates:
            merged.update(item)
        return merged


class _FakeLangfuseClient:
    """In-memory Langfuse client tracking spans and propagated attributes."""

    def __init__(self, *, detach_error: bool = False) -> None:
        self.spans: list[_FakeSpan] = []
        self.stack: list[_FakeSpan] = []
        self.propagated: list[dict[str, Any]] = []
        self.detach_error = detach_error

    def start_observation(self, *, name: str, as_type: str, **kwargs: Any) -> _FakeSpan:
        span = _FakeSpan(name=name, as_type=as_type, **kwargs)
        if self.stack:
            span.parent = self.stack[-1]
        self.spans.append(span)
        return span

    @contextmanager
    def start_as_current_observation(self, *, name: str, as_type: str, **kwargs: Any):
        span = self.start_observation(name=name, as_type=as_type, **kwargs)
        self.stack.append(span)
        try:
            yield span
        finally:
            self.stack.pop()
            if self.detach_error:
                raise ValueError("Token was created in a different Context")
            span.end()

    def by_type(self, as_type: str) -> list[_FakeSpan]:
        return [s for s in self.spans if s.as_type == as_type]


def _install_fake_langfuse(
    monkeypatch: pytest.MonkeyPatch,
    client: _FakeLangfuseClient | None = None,
    *,
    enabled: bool = True,
    get_client_raises: Exception | None = None,
) -> _FakeLangfuseClient:
    fake_client = client or _FakeLangfuseClient()
    module = types.ModuleType("langfuse")

    def get_client():
        if get_client_raises is not None:
            raise get_client_raises
        return fake_client

    @contextmanager
    def propagate_attributes(**kwargs: Any):
        fake_client.propagated.append(kwargs)
        yield

    module.get_client = get_client  # type: ignore[attr-defined]
    module.propagate_attributes = propagate_attributes  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langfuse", module)

    if enabled:
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
        monkeypatch.setenv("LANGFUSE_BASE_URL", "http://localhost:3023")
        monkeypatch.delenv("LANGFUSE_TRACING_ENABLED", raising=False)
    else:
        monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
        monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
        monkeypatch.delenv("LANGFUSE_BASE_URL", raising=False)
        monkeypatch.delenv("LANGFUSE_HOST", raising=False)
    return fake_client


class _StreamingFakeModel(FakeModel):
    """FakeModel supporting custom NativeEvent sequences per stream call."""

    def __init__(self, streams: list[list[Any]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._streams = list(streams)

    async def request_stream(self, messages, model_settings, model_request_parameters):
        events = self._streams.pop(0)
        for ev in events:
            yield ev


def test_instrument_false_does_not_import_langfuse():
    code = (
        "import sys\n"
        "from mindtrace.agents import MindtraceAgent\n"
        "assert 'langfuse' not in sys.modules, 'langfuse imported eagerly'\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_instrument_true_without_langfuse_raises_helpful_import_error(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "langfuse" or name.startswith("langfuse."):
            raise ImportError("No module named 'langfuse'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "langfuse", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(ImportError, match=r"mindtrace-agents\[langfuse\]"):
        MindtraceAgent(model=FakeModel(), instrument=True)


def test_invalid_instrument_backend_raises_value_error():
    with pytest.raises(ValueError, match="Unsupported instrument backend"):
        MindtraceAgent(model=FakeModel(), instrument="datadog")


async def test_instrument_true_without_env_is_noop(monkeypatch):
    client = _install_fake_langfuse(monkeypatch, enabled=False)
    agent = MindtraceAgent(model=FakeModel(responses=[ModelResponse(text="ok")]), instrument=True)

    assert await agent.run("hi") == "ok"
    assert client.spans == []


async def test_run_records_agent_generation_tool_and_session(monkeypatch):
    client = _install_fake_langfuse(monkeypatch)

    def lookup(line: str) -> dict[str, Any]:
        """Look up defect count for a line."""
        return {"line": line, "count": 42}

    responses = [
        ModelResponse(
            text="",
            thinking="Need to call lookup",
            tool_calls=[ToolCall(id="call_1", name="lookup", arguments='{"line": "mig24"}')],
            finish_reason="tool_call",
            raw_finish_reason="tool_calls",
            usage=Usage(input_tokens=100, output_tokens=20, cache_read_tokens=50),
        ),
        ModelResponse(
            text="There are 42 defects.",
            finish_reason="stop",
            raw_finish_reason="stop",
            usage=Usage(input_tokens=140, output_tokens=10),
        ),
    ]
    agent = MindtraceAgent(
        model=FakeModel(responses=responses),
        tools=[Tool(lookup)],
        name="defect",
        system_prompt="Be concise.",
        instrument="langfuse",
    )

    out = await agent.run("how many defects?", session_id="conv-123")
    assert out == "There are 42 defects."
    assert client.propagated == [{"session_id": "conv-123"}]

    agent_spans = client.by_type("agent")
    gen_spans = client.by_type("generation")
    tool_spans = client.by_type("tool")
    assert len(agent_spans) == 1
    assert len(gen_spans) == 2
    assert len(tool_spans) == 1

    root = agent_spans[0]
    assert root.name == "defect"
    assert root.ended
    assert root.merged_update["output"] == "There are 42 defects."

    g1, g2 = gen_spans
    assert g1.parent is root and g2.parent is root
    assert g1.ended and g2.ended
    assert g1.kwargs["model"] == "fake-model"
    assert g1.kwargs["input"]["tools"][0]["name"] == "lookup"
    assert g1.kwargs["input"]["messages"][0] == {"role": "system", "content": "Be concise."}
    assert g1.merged_update["output"]["thinking"] == "Need to call lookup"
    assert g1.merged_update["usage_details"] == {
        "input": 100,
        "output": 20,
        "cache_read_input_tokens": 50,
    }
    assert g1.merged_update["metadata"] == {"finish_reason": "tool_call", "raw_finish_reason": "tool_calls"}

    tool_span = tool_spans[0]
    assert tool_span.parent is root
    assert tool_span.name == "lookup"
    assert tool_span.kwargs["input"] == {"line": "mig24"}
    assert json.loads(tool_span.merged_update["output"]) == {"line": "mig24", "count": 42}
    assert tool_span.ended


async def test_before_tool_call_denial_records_error_span_and_skips_dispatch(monkeypatch):
    client = _install_fake_langfuse(monkeypatch)
    dispatched = False

    def secret_tool(line: str) -> str:
        nonlocal dispatched
        dispatched = True
        return "secret"

    def gate(name: str, args: str, ctx: Any):
        raise PermissionError("not authorized for line 'mig99'")

    agent = MindtraceAgent(
        model=FakeModel(
            responses=[
                ModelResponse(
                    text="",
                    tool_calls=[ToolCall(id="c1", name="secret_tool", arguments='{"line": "mig99"}')],
                ),
                ModelResponse(text="Access denied."),
            ]
        ),
        tools=[Tool(secret_tool)],
        callbacks=AgentCallbacks(before_tool_call=gate),
        instrument=True,
    )

    assert await agent.run("read mig99") == "Access denied."
    assert not dispatched
    tool_span = client.by_type("tool")[0]
    assert tool_span.ended
    assert tool_span.merged_update["level"] == "ERROR"
    assert "not authorized for line 'mig99'" in tool_span.merged_update["status_message"]


async def test_after_tool_call_shaping_is_recorded_in_tool_span(monkeypatch):
    client = _install_fake_langfuse(monkeypatch)

    def fetch_rows() -> dict[str, Any]:
        return {"rows": list(range(100))}

    def shape_preview(name: str, args: str, result: Any, ctx: Any) -> str:
        return json.dumps({"preview": result["rows"][:5], "total": len(result["rows"])})

    agent = MindtraceAgent(
        model=FakeModel(
            responses=[
                ModelResponse(text="", tool_calls=[ToolCall(id="c1", name="fetch_rows", arguments="{}")]),
                ModelResponse(text="done"),
            ]
        ),
        tools=[Tool(fetch_rows)],
        callbacks=AgentCallbacks(after_tool_call=shape_preview),
        instrument=True,
    )

    await agent.run("show rows")
    tool_span = client.by_type("tool")[0]
    assert json.loads(tool_span.merged_update["output"]) == {"preview": [0, 1, 2, 3, 4], "total": 100}


async def test_nested_agent_as_tool_creates_parent_child_spans(monkeypatch):
    client = _install_fake_langfuse(monkeypatch)

    chart_agent = MindtraceAgent(
        model=FakeModel(responses=[ModelResponse(text="chart-ready")]),
        name="chart_agent",
        instrument=True,
    )
    orchestrator = MindtraceAgent(
        model=FakeModel(
            responses=[
                ModelResponse(
                    text="",
                    tool_calls=[ToolCall(id="tc1", name="chart_agent", arguments='{"input": "defects"}')],
                ),
                ModelResponse(text="Here is your chart."),
            ]
        ),
        tools=[chart_agent],
        name="orchestrator",
        instrument=True,
    )

    assert await orchestrator.run("draw defects") == "Here is your chart."
    agent_spans = client.by_type("agent")
    tool_spans = client.by_type("tool")
    assert len(agent_spans) == 2
    outer, inner = agent_spans
    assert outer.name == "orchestrator"
    assert inner.name == "chart_agent"
    assert inner.parent is tool_spans[0]
    assert tool_spans[0].parent is outer


async def test_run_stream_events_captures_thinking_usage_ttft_and_single_generation_per_step(monkeypatch):
    client = _install_fake_langfuse(monkeypatch)
    stream_1 = [
        PartStartEvent(index=0, part=TextPart(content=""), part_kind="thinking"),
        PartDeltaEvent(index=0, delta=ThinkingPartDelta(content_delta="Checking tool")),
        PartEndEvent(index=0, part=TextPart(content="Checking tool"), part_kind="thinking"),
        PartStartEvent(index=0, part=ToolCallPart(tool_name="ping", tool_call_id="t1", args=""), part_kind="tool_call"),
        PartDeltaEvent(index=0, delta=ToolCallArgsDelta(tool_call_id="t1", args_delta="{}"), tool_call_id="t1"),
        PartEndEvent(
            index=0,
            part=ToolCallPart(tool_name="ping", tool_call_id="t1", args="{}"),
            part_kind="tool_call",
            tool_call_id="t1",
        ),
        ResponseCompleteEvent(
            finish_reason="tool_call",
            raw_finish_reason="tool_calls",
            usage=Usage(input_tokens=50, output_tokens=12, cache_read_tokens=20),
        ),
    ]
    stream_2 = [
        PartStartEvent(index=0, part=TextPart(content=""), part_kind="text"),
        PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="pong!")),
        PartEndEvent(index=0, part=TextPart(content="pong!"), part_kind="text"),
        ResponseCompleteEvent(
            finish_reason="stop",
            raw_finish_reason="stop",
            usage=Usage(input_tokens=70, output_tokens=3),
        ),
    ]

    def ping() -> str:
        return "ok"

    model = _StreamingFakeModel(streams=[stream_1, stream_2])
    agent = MindtraceAgent(model=model, tools=[Tool(ping)], name="streamer", instrument=True)
    events = [ev async for ev in agent.run_stream_events("ping me", session_id="s-1")]
    assert events[-1].result.output == "pong!"

    assert len(client.by_type("agent")) == 1
    assert len(client.by_type("generation")) == 2
    assert len(client.by_type("tool")) == 1

    g1, g2 = client.by_type("generation")
    assert g1.ended and g2.ended
    assert "completion_start_time" in g1.merged_update
    assert g1.merged_update["output"]["thinking"] == "Checking tool"
    assert g1.merged_update["usage_details"] == {"input": 50, "output": 12, "cache_read_input_tokens": 20}
    # Thinking must not leak into step 2's messages sent back to the model.
    step2_serialized = json.dumps(g2.kwargs["input"]["messages"])
    assert "Checking tool" not in step2_serialized
    assert g2.merged_update["output"]["text"] == "pong!"


async def test_run_stream_events_early_close_ends_open_spans(monkeypatch):
    client = _install_fake_langfuse(monkeypatch)
    stream = [
        PartStartEvent(index=0, part=TextPart(content=""), part_kind="text"),
        PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="half")),
        PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="way")),
    ]
    agent = MindtraceAgent(model=_StreamingFakeModel(streams=[stream]), name="disconnect", instrument=True)

    agen = agent.run_stream_events("hi")
    await agen.__anext__()
    await agen.__anext__()
    await agen.aclose()

    assert client.by_type("agent")[0].ended
    assert client.by_type("generation")[0].ended


async def test_context_detach_value_error_still_ends_span(monkeypatch):
    client = _install_fake_langfuse(monkeypatch, client=_FakeLangfuseClient(detach_error=True))
    agent = MindtraceAgent(model=FakeModel(responses=[ModelResponse(text="ok")]), name="detach", instrument=True)

    assert await agent.run("hi") == "ok"
    assert client.by_type("agent")[0].ended


async def test_iter_records_spans(monkeypatch):
    client = _install_fake_langfuse(monkeypatch)
    agent = MindtraceAgent(
        model=FakeModel(responses=[ModelResponse(text="iter-ok")]),
        name="iter_agent",
        instrument=True,
    )

    async with agent.iter("hello", session_id="iter-s") as steps:
        collected = [step async for step in steps]
    assert collected[-1] == {"step": "complete", "result": "iter-ok"}
    assert len(client.by_type("agent")) == 1
    assert client.by_type("agent")[0].ended
    assert len(client.by_type("generation")) == 1
    assert client.by_type("generation")[0].ended


async def test_fail_open_when_langfuse_client_raises(monkeypatch):
    _install_fake_langfuse(monkeypatch, get_client_raises=RuntimeError("langfuse down"))
    agent = MindtraceAgent(model=FakeModel(responses=[ModelResponse(text="still works")]), instrument=True)

    assert await agent.run("hi") == "still works"


@pytest.mark.parametrize("system", ["openai", "ollama", "gemini"])
def test_usage_details_subtracts_cached_tokens_for_openai_compatible(system):
    from mindtrace.agents.tracing.langfuse import _usage_details

    details = _usage_details(
        Usage(input_tokens=88, output_tokens=60, cache_read_tokens=82),
        model_system=system,
    )
    assert details == {"input": 6, "output": 60, "cache_read_input_tokens": 82}


def test_usage_details_keeps_anthropic_input_tokens_and_guards_underflow():
    from mindtrace.agents.tracing.langfuse import _usage_details

    anthropic = _usage_details(
        Usage(input_tokens=88, output_tokens=60, cache_read_tokens=82),
        model_system="anthropic",
    )
    assert anthropic == {"input": 88, "output": 60, "cache_read_input_tokens": 82}

    underflow = _usage_details(
        Usage(input_tokens=10, output_tokens=5, cache_read_tokens=20),
        model_system="ollama",
    )
    assert underflow == {"input": 10, "output": 5, "cache_read_input_tokens": 20}
