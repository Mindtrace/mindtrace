"""Optional, lazily imported agent tracing backends.

No external observability SDK is imported unless a caller opts in via
``MindtraceAgent(..., instrument=True)`` (or ``instrument="langfuse"``).
"""

from __future__ import annotations

from typing import Any


class _NoopSpan:
    """Zero-overhead handle returned when tracing is disabled."""

    def mark_first_token(self) -> None:
        pass

    def end(self, **kwargs: Any) -> None:
        pass


class _NoopTracer:
    """Tracer used when ``instrument=False`` (the default)."""

    def start_run(self, **kwargs: Any) -> _NoopSpan:
        return _NOOP_SPAN

    def start_generation(self, **kwargs: Any) -> _NoopSpan:
        return _NOOP_SPAN

    def start_tool(self, **kwargs: Any) -> _NoopSpan:
        return _NOOP_SPAN


_NOOP_SPAN = _NoopSpan()
_NOOP_TRACER = _NoopTracer()


def resolve_tracer(instrument: bool | str | None) -> Any:
    """Return a tracer backend for ``MindtraceAgent(..., instrument=...)``.

    Args:
        instrument: ``False``/``None`` disables tracing with zero optional
            imports. ``True`` or ``"langfuse"`` enables the Langfuse backend
            from the optional ``mindtrace-agents[langfuse]`` extra.

    Raises:
        ImportError: If Langfuse tracing is requested without the
            ``langfuse`` package installed.
        ValueError: If an unsupported backend name is passed.
    """
    if not instrument:
        return _NOOP_TRACER
    if instrument is True or instrument == "langfuse":
        try:
            import langfuse  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "Langfuse tracing requires the optional dependency. "
                "Install it with: pip install 'mindtrace-agents[langfuse]'"
            ) from exc
        from .langfuse import LangfuseTracer

        return LangfuseTracer()
    raise ValueError(f"Unsupported instrument backend: {instrument!r}. Expected False, True, or 'langfuse'.")


__all__ = ["_NOOP_SPAN", "_NOOP_TRACER", "_NoopSpan", "_NoopTracer", "resolve_tracer"]
