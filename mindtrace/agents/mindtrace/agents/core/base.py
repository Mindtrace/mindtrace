from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from .._run_context import AgentDepsT as _AgentDepsT
from .._serialization import stringify_tool_result
from .._tool_manager import ToolManager
from ..callbacks import AgentCallbacks, _invoke
from ..events import (
    AgentRunResult,
    AgentRunResultEvent,
    NativeEvent,
    PartDeltaEvent,
    PartEndEvent,
    ResponseCompleteEvent,
    TextPartDelta,
    ThinkingPartDelta,
    ToolCallArgsDelta,
    ToolResultEvent,
)
from ..history import AbstractHistoryStrategy
from ..messages import ModelMessage, TextPart, ToolCallPart, ToolReturnPart
from ..messages._parts import SystemPromptPart
from ..models import Model, ModelRequestParameters, ModelResponse
from ..prompts import UserContent, UserPromptPart
from ..tools import RunContext, Tool
from ..toolsets._toolset import AbstractToolset
from ..toolsets.compound import CompoundToolset
from ..toolsets.function import FunctionToolset
from ..tracing import resolve_tracer
from .abstract import AbstractMindtraceAgent, OutputDataT

AgentDepsT = _AgentDepsT


def _agent_to_tool(agent: AbstractMindtraceAgent) -> Tool:
    """Convert an AbstractMindtraceAgent into a Tool callable by another agent."""
    agent_name = agent.name or f"agent_{id(agent)}"
    agent_desc = agent.description or f"Run the {agent_name} agent"

    async def _run(ctx: RunContext, input: str) -> str:  # noqa: A002
        return await agent.run(input, deps=ctx.deps)

    _run.__name__ = agent_name
    _run.__doc__ = agent_desc
    return Tool(_run)


class MindtraceAgent(AbstractMindtraceAgent[AgentDepsT, OutputDataT]):
    def __init__(
        self,
        model: Model,
        *,
        tools: Sequence[Tool | AbstractMindtraceAgent] | None = None,
        toolset: AbstractToolset | None = None,
        system_prompt: str | None = None,
        name: str | None = None,
        description: str | None = None,
        deps_type: type = type(None),
        output_type: type = str,
        callbacks: AgentCallbacks | None = None,
        history: AbstractHistoryStrategy | None = None,
        instrument: bool | str = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.model = model
        self.system_prompt = system_prompt
        self._name = name
        self._description = description
        self._deps_type = deps_type
        self._output_type = output_type
        self.callbacks = callbacks
        self.history = history
        self.instrument = instrument
        self._tracer = resolve_tracer(instrument)
        self._entered_count = 0
        self._lock = asyncio.Lock()

        # Separate plain Tools from sub-agents; convert agents to Tools
        resolved_tools: list[Tool] = []
        for item in tools or []:
            if isinstance(item, AbstractMindtraceAgent):
                resolved_tools.append(_agent_to_tool(item))
            else:
                resolved_tools.append(item)
        self.tools = resolved_tools

        func_toolset: FunctionToolset = FunctionToolset()
        for tool in self.tools:
            func_toolset.add_tool(tool)

        if toolset is None:
            effective_toolset: AbstractToolset = func_toolset
        elif self.tools:
            effective_toolset = CompoundToolset(func_toolset, toolset)
        else:
            effective_toolset = toolset

        self._tool_manager: ToolManager = ToolManager(toolset=effective_toolset)

    @property
    def name(self) -> str | None:
        return self._name

    @name.setter
    def name(self, value: str | None) -> None:
        self._name = value

    @property
    def description(self) -> str | None:
        return self._description

    @property
    def deps_type(self) -> type:
        return self._deps_type

    @property
    def output_type(self) -> type[OutputDataT]:
        return self._output_type  # type: ignore

    def _build_messages(
        self,
        input_data: str | Sequence[UserContent],
        message_history: list[ModelMessage] | None,
    ) -> list[ModelMessage]:
        messages: list[ModelMessage] = []
        if self.system_prompt:
            messages.append(ModelMessage(role="system", parts=[SystemPromptPart(content=self.system_prompt)]))
        if message_history:
            messages.extend(message_history)
        messages.append(ModelMessage(role="user", parts=[UserPromptPart(content=input_data)]))
        return messages

    async def run(
        self,
        input_data: str | Sequence[UserContent] | None = None,
        *,
        deps: AgentDepsT = None,
        session_id: str | None = None,
        message_history: list[ModelMessage] | None = None,
        **kwargs: Any,
    ) -> OutputDataT:
        if input_data is None:
            input_data = ""

        loaded_history: list[ModelMessage] | None = None
        if self.history is not None and session_id is not None:
            loaded_history = await self.history.load(session_id)

        effective_history = message_history if message_history is not None else loaded_history
        messages = self._build_messages(input_data, effective_history)
        history_start = len(messages) - 1
        save_from = 1 if self.system_prompt else 0

        max_iterations = 10
        iteration = 0
        model_name = getattr(self.model, "model_name", None)
        run_span = self._tracer.start_run(
            agent_name=self.name,
            model_name=model_name,
            input_data=input_data,
            history_len=len(effective_history or ()),
            session_id=session_id,
        )
        run_output: str | None = None
        run_error: BaseException | None = None

        try:
            while iteration < max_iterations:
                iteration += 1
                ctx = RunContext(deps=deps)
                await self._tool_manager.for_run_step(ctx)
                tool_definitions = [tool.tool_def for tool in (self._tool_manager.tools or {}).values()]
                request_params = ModelRequestParameters(function_tools=tool_definitions)

                model_settings = kwargs.get("model_settings")
                messages_to_send = list(messages)

                if self.callbacks and self.callbacks.before_llm_call:
                    result = await _invoke(self.callbacks.before_llm_call, messages_to_send, model_settings)
                    if result is not None:
                        messages_to_send, model_settings = result

                gen_span = self._tracer.start_generation(
                    messages=messages_to_send,
                    model_settings=model_settings,
                    tool_definitions=tool_definitions,
                    model_name=model_name,
                    model_system=getattr(self.model, "system", None),
                    step=iteration,
                )
                try:
                    response: ModelResponse = await self.model.request(
                        messages=messages_to_send,
                        model_settings=model_settings,
                        model_request_parameters=request_params,
                    )
                except Exception as exc:
                    gen_span.end(error=exc)
                    raise

                if self.callbacks and self.callbacks.after_llm_call:
                    result = await _invoke(self.callbacks.after_llm_call, response)
                    if result is not None:
                        response = result

                gen_span.end(
                    text=response.text,
                    thinking=response.thinking,
                    tool_calls=response.tool_calls,
                    finish_reason=response.finish_reason,
                    raw_finish_reason=response.raw_finish_reason,
                    usage=response.usage,
                )

                assistant_parts: list[TextPart | ToolCallPart] = []
                if response.text:
                    assistant_parts.append(TextPart(content=response.text))
                for tool_call in response.tool_calls or []:
                    assistant_parts.append(
                        ToolCallPart(
                            tool_call_id=tool_call.id,
                            tool_name=tool_call.name,
                            args=tool_call.arguments,
                        )
                    )
                if not assistant_parts:
                    assistant_parts.append(TextPart(content=""))
                messages.append(ModelMessage(role="assistant", parts=assistant_parts))

                if response.tool_calls:
                    for tool_call in response.tool_calls:
                        tool_name = tool_call.name
                        tool_args = tool_call.arguments
                        tool_span = None
                        try:
                            if self.callbacks and self.callbacks.before_tool_call:
                                result = await _invoke(self.callbacks.before_tool_call, tool_name, tool_args, ctx)
                                if result is not None:
                                    tool_name, tool_args = result

                            tool_span = self._tracer.start_tool(tool_name=tool_name, tool_args=tool_args)
                            tool_result = await self._tool_manager.handle_call(
                                tool_name=tool_name,
                                tool_args_json=tool_args,
                            )
                            content = stringify_tool_result(tool_result)

                            if self.callbacks and self.callbacks.after_tool_call:
                                result = await _invoke(
                                    self.callbacks.after_tool_call, tool_name, tool_args, tool_result, ctx
                                )
                                if result is not None:
                                    content = stringify_tool_result(result)
                            tool_span.end(output=content)
                        except Exception as exc:
                            content = f"Error: {exc}"
                            if tool_span is None:
                                tool_span = self._tracer.start_tool(tool_name=tool_name, tool_args=tool_args)
                            tool_span.end(error=exc)
                        finally:
                            if tool_span is not None:
                                tool_span.end()

                        messages.append(
                            ModelMessage(
                                role="tool",
                                parts=[
                                    ToolReturnPart(
                                        tool_call_id=tool_call.id,
                                        content=content,
                                    )
                                ],
                            )
                        )
                    continue
                else:
                    if message_history is not None:
                        message_history.extend(messages[history_start:])
                    if self.history is not None and session_id is not None:
                        await self.history.save(session_id, messages[save_from:])
                    run_output = response.text
                    return response.text  # type: ignore

            if message_history is not None:
                message_history.extend(messages[history_start:])
            if self.history is not None and session_id is not None:
                await self.history.save(session_id, messages[save_from:])
            run_output = response.text
            return response.text  # type: ignore
        except Exception as exc:
            run_error = exc
            raise
        finally:
            run_span.end(output=run_output, error=run_error, metadata={"iterations": iteration})

    async def run_stream_events(
        self,
        input_data: str | Sequence[UserContent] | None = None,
        *,
        deps: AgentDepsT = None,
        session_id: str | None = None,
        message_history: list[ModelMessage] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[NativeEvent]:
        if input_data is None:
            input_data = ""

        loaded_history: list[ModelMessage] | None = None
        if self.history is not None and session_id is not None:
            loaded_history = await self.history.load(session_id)

        effective_history = message_history if message_history is not None else loaded_history
        messages = self._build_messages(input_data, effective_history)
        history_start = len(messages) - 1
        save_from = 1 if self.system_prompt else 0
        max_iterations = 10
        iteration = 0
        model_name = getattr(self.model, "model_name", None)
        run_span = self._tracer.start_run(
            agent_name=self.name,
            model_name=model_name,
            input_data=input_data,
            history_len=len(effective_history or ()),
            session_id=session_id,
        )
        run_output: str | None = None
        run_error: BaseException | None = None
        gen_span = None

        try:
            while iteration < max_iterations:
                iteration += 1
                ctx = RunContext(deps=deps)
                await self._tool_manager.for_run_step(ctx)
                tool_definitions = [tool.tool_def for tool in (self._tool_manager.tools or {}).values()]
                request_params = ModelRequestParameters(function_tools=tool_definitions)

                model_settings = kwargs.get("model_settings")
                messages_to_send = list(messages)

                if self.callbacks and self.callbacks.before_llm_call:
                    result = await _invoke(self.callbacks.before_llm_call, messages_to_send, model_settings)
                    if result is not None:
                        messages_to_send, model_settings = result

                gen_span = self._tracer.start_generation(
                    messages=messages_to_send,
                    model_settings=model_settings,
                    tool_definitions=tool_definitions,
                    model_name=model_name,
                    model_system=getattr(self.model, "system", None),
                    step=iteration,
                )
                parts_by_index: dict[int, TextPart | ToolCallPart] = {}
                thinking_parts: list[str] = []
                finish_reason = None
                raw_finish_reason = None
                usage = None
                try:
                    async for event in self.model.request_stream(
                        messages=messages_to_send,
                        model_settings=model_settings,
                        model_request_parameters=request_params,
                    ):
                        if isinstance(event, PartDeltaEvent) and isinstance(
                            event.delta, (TextPartDelta, ThinkingPartDelta, ToolCallArgsDelta)
                        ):
                            gen_span.mark_first_token()
                        elif isinstance(event, ResponseCompleteEvent):
                            finish_reason = event.finish_reason
                            raw_finish_reason = event.raw_finish_reason
                            usage = event.usage
                        yield event
                        if isinstance(event, PartEndEvent) and event.part is not None:
                            # A thinking part carries its reasoning as a TextPart, but
                            # it is not assistant output: collecting it would make a
                            # reasoning-only turn's reasoning the run output and leak
                            # it into the assistant message recorded in history.
                            if event.part_kind == "thinking":
                                thinking_parts.append(getattr(event.part, "content", "") or "")
                                continue
                            if isinstance(event.part, (TextPart, ToolCallPart)):
                                parts_by_index[event.index] = event.part
                except Exception as exc:
                    gen_span.end(error=exc)
                    gen_span = None
                    raise

                assistant_parts: list[TextPart | ToolCallPart] = [
                    parts_by_index[i] for i in sorted(parts_by_index) if parts_by_index[i] is not None
                ]
                if not assistant_parts:
                    assistant_parts.append(TextPart(content=""))
                messages.append(ModelMessage(role="assistant", parts=assistant_parts))

                tool_calls = [p for p in assistant_parts if isinstance(p, ToolCallPart)]
                text = "".join(p.content for p in assistant_parts if isinstance(p, TextPart))
                gen_span.end(
                    text=text,
                    thinking="".join(thinking_parts) or None,
                    tool_calls=tool_calls,
                    finish_reason=finish_reason,
                    raw_finish_reason=raw_finish_reason,
                    usage=usage,
                )
                gen_span = None

                if not tool_calls:
                    if self.callbacks and self.callbacks.after_llm_call:
                        pass  # streaming already yielded; after_llm_call only applies to non-streaming
                    if message_history is not None:
                        message_history.extend(messages[history_start:])
                    if self.history is not None and session_id is not None:
                        await self.history.save(session_id, messages[save_from:])
                    run_output = text or ""
                    yield AgentRunResultEvent(result=AgentRunResult(output=run_output))
                    return

                for tool_call in tool_calls:
                    tool_name = tool_call.tool_name
                    tool_args = tool_call.args
                    tool_span = None
                    try:
                        if self.callbacks and self.callbacks.before_tool_call:
                            result = await _invoke(self.callbacks.before_tool_call, tool_name, tool_args, ctx)
                            if result is not None:
                                tool_name, tool_args = result

                        tool_span = self._tracer.start_tool(tool_name=tool_name, tool_args=tool_args)
                        tool_result = await self._tool_manager.handle_call(
                            tool_name=tool_name,
                            tool_args_json=tool_args,
                        )
                        content = stringify_tool_result(tool_result)

                        if self.callbacks and self.callbacks.after_tool_call:
                            result = await _invoke(
                                self.callbacks.after_tool_call, tool_name, tool_args, tool_result, ctx
                            )
                            if result is not None:
                                content = stringify_tool_result(result)
                        tool_span.end(output=content)
                    except Exception as exc:
                        content = f"Error: {exc}"
                        if tool_span is None:
                            tool_span = self._tracer.start_tool(tool_name=tool_name, tool_args=tool_args)
                        tool_span.end(error=exc)
                    finally:
                        if tool_span is not None:
                            tool_span.end()

                    yield ToolResultEvent(
                        tool_call_id=tool_call.tool_call_id,
                        content=content,
                        tool_call_name=tool_call.tool_name,
                    )
                    messages.append(
                        ModelMessage(
                            role="tool",
                            parts=[ToolReturnPart(tool_call_id=tool_call.tool_call_id, content=content)],
                        )
                    )

            if message_history is not None:
                message_history.extend(messages[history_start:])
            if self.history is not None and session_id is not None:
                await self.history.save(session_id, messages[save_from:])
            last_parts = messages[-1].parts if messages else []
            run_output = "".join(p.content for p in last_parts if isinstance(p, TextPart)) or ""
            yield AgentRunResultEvent(result=AgentRunResult(output=run_output))
        except Exception as exc:
            run_error = exc
            raise
        finally:
            if gen_span is not None:
                gen_span.end()
            run_span.end(output=run_output, error=run_error, metadata={"iterations": iteration})

    @asynccontextmanager
    async def iter(
        self,
        input_data: str | Sequence[UserContent] | None = None,
        *,
        deps: AgentDepsT = None,
        session_id: str | None = None,
        message_history: list[ModelMessage] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        async def _run_steps() -> AsyncIterator[dict[str, Any]]:
            _input = input_data if input_data is not None else ""

            loaded_history: list[ModelMessage] | None = None
            if self.history is not None and session_id is not None:
                loaded_history = await self.history.load(session_id)

            effective_history = message_history if message_history is not None else loaded_history
            messages = self._build_messages(_input, effective_history)
            history_start = len(messages) - 1
            save_from = 1 if self.system_prompt else 0
            max_iterations = 10
            last_text = ""
            iterations_run = 0
            model_name = getattr(self.model, "model_name", None)
            run_span = self._tracer.start_run(
                agent_name=self.name,
                model_name=model_name,
                input_data=_input,
                history_len=len(effective_history or ()),
                session_id=session_id,
            )
            run_error: BaseException | None = None

            try:
                for iteration in range(max_iterations):
                    iterations_run = iteration + 1
                    ctx = RunContext(deps=deps, step=iteration)
                    await self._tool_manager.for_run_step(ctx)
                    tool_definitions = [tool.tool_def for tool in (self._tool_manager.tools or {}).values()]
                    request_params = ModelRequestParameters(function_tools=tool_definitions)

                    model_settings = kwargs.get("model_settings")
                    messages_to_send = list(messages)

                    if self.callbacks and self.callbacks.before_llm_call:
                        result = await _invoke(self.callbacks.before_llm_call, messages_to_send, model_settings)
                        if result is not None:
                            messages_to_send, model_settings = result

                    gen_span = self._tracer.start_generation(
                        messages=messages_to_send,
                        model_settings=model_settings,
                        tool_definitions=tool_definitions,
                        model_name=model_name,
                        model_system=getattr(self.model, "system", None),
                        step=iterations_run,
                    )
                    try:
                        response: ModelResponse = await self.model.request(
                            messages=messages_to_send,
                            model_settings=model_settings,
                            model_request_parameters=request_params,
                        )
                    except Exception as exc:
                        gen_span.end(error=exc)
                        raise
                    last_text = response.text or ""

                    if self.callbacks and self.callbacks.after_llm_call:
                        cb_result = await _invoke(self.callbacks.after_llm_call, response)
                        if cb_result is not None:
                            response = cb_result
                            last_text = response.text or ""

                    gen_span.end(
                        text=response.text,
                        thinking=response.thinking,
                        tool_calls=response.tool_calls,
                        finish_reason=response.finish_reason,
                        raw_finish_reason=response.raw_finish_reason,
                        usage=response.usage,
                    )

                    yield {
                        "step": "model_response",
                        "iteration": iteration,
                        "text": last_text,
                        "tool_calls": response.tool_calls or [],
                    }

                    assistant_parts: list[TextPart | ToolCallPart] = []
                    if response.text:
                        assistant_parts.append(TextPart(content=response.text))
                    for tc in response.tool_calls or []:
                        assistant_parts.append(
                            ToolCallPart(
                                tool_call_id=tc.id,
                                tool_name=tc.name,
                                args=tc.arguments,
                            )
                        )
                    if not assistant_parts:
                        assistant_parts.append(TextPart(content=""))
                    messages.append(ModelMessage(role="assistant", parts=assistant_parts))

                    if response.tool_calls:
                        for tc in response.tool_calls:
                            tool_name = tc.name
                            tool_args = tc.arguments
                            tool_span = None
                            try:
                                if self.callbacks and self.callbacks.before_tool_call:
                                    result = await _invoke(self.callbacks.before_tool_call, tool_name, tool_args, ctx)
                                    if result is not None:
                                        tool_name, tool_args = result

                                tool_span = self._tracer.start_tool(tool_name=tool_name, tool_args=tool_args)
                                tool_result = await self._tool_manager.handle_call(
                                    tool_name=tool_name,
                                    tool_args_json=tool_args,
                                )
                                content = stringify_tool_result(tool_result)

                                if self.callbacks and self.callbacks.after_tool_call:
                                    result = await _invoke(
                                        self.callbacks.after_tool_call, tool_name, tool_args, tool_result, ctx
                                    )
                                    if result is not None:
                                        content = stringify_tool_result(result)
                                tool_span.end(output=content)
                            except Exception as exc:
                                content = f"Error: {exc}"
                                if tool_span is None:
                                    tool_span = self._tracer.start_tool(tool_name=tool_name, tool_args=tool_args)
                                tool_span.end(error=exc)
                            finally:
                                if tool_span is not None:
                                    tool_span.end()

                            yield {
                                "step": "tool_result",
                                "tool_name": tc.name,
                                "tool_call_id": tc.id,
                                "result": content,
                            }
                            messages.append(
                                ModelMessage(
                                    role="tool",
                                    parts=[ToolReturnPart(tool_call_id=tc.id, content=content)],
                                )
                            )
                        continue

                    if message_history is not None:
                        message_history.extend(messages[history_start:])
                    if self.history is not None and session_id is not None:
                        await self.history.save(session_id, messages[save_from:])
                    yield {"step": "complete", "result": last_text}
                    return

                if message_history is not None:
                    message_history.extend(messages[history_start:])
                if self.history is not None and session_id is not None:
                    await self.history.save(session_id, messages[save_from:])
                yield {"step": "complete", "result": last_text}
            except Exception as exc:
                run_error = exc
                raise
            finally:
                run_span.end(output=last_text, error=run_error, metadata={"iterations": iterations_run})

        yield _run_steps()

    async def __aenter__(self) -> MindtraceAgent[AgentDepsT, OutputDataT]:
        async with self._lock:
            self._entered_count += 1
        return self

    async def __aexit__(self, *args: Any) -> bool | None:
        async with self._lock:
            self._entered_count -= 1
        return None


__all__ = [
    "AgentDepsT",
    "MindtraceAgent",
]
