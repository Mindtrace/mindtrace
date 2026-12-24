"""Simple Langfuse tracing demo for ``MindtraceAgent(..., instrument=True)``.

Runs a streaming agent turn with a tool call (``get_fact``) under a
``session_id``, then flushes spans so you can inspect the trace in Langfuse UI.
"""

from __future__ import annotations

import asyncio
import os

from mindtrace.agents import (
    MindtraceAgent,
    OllamaProvider,
    OpenAIChatModel,
    OpenAIProvider,
    Tool,
)


def get_fact(topic: str) -> str:
    """Return a fun fact about a topic."""
    facts = {
        "python": "Python was named after Monty Python, not the snake.",
        "space": "A day on Venus is longer than a year on Venus.",
    }
    return facts.get(topic.lower(), f"No fact found for {topic!r}.")


def build_model() -> OpenAIChatModel:
    """Build an OpenAIChatModel backed by Ollama (default) or OpenAI."""
    if os.getenv("DEMO_PROVIDER", "ollama").strip().lower() == "openai":
        return OpenAIChatModel(os.getenv("OPENAI_MODEL", "gpt-4o-mini"), provider=OpenAIProvider())
    return OpenAIChatModel(
        os.getenv("OLLAMA_MODEL", "llama3.2"),
        provider=OllamaProvider(base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")),
    )


async def main() -> None:
    """Run one streaming turn with a tool call and flush spans to Langfuse."""
    session_id = "mindtrace-langfuse-demo-1"
    agent = MindtraceAgent(
        model=build_model(),
        tools=[Tool(get_fact)],
        system_prompt="You are a concise demo assistant. Always use get_fact when asked for a fun fact.",
        name="langfuse_demo_agent",
        instrument=True,
    )

    async for _ in agent.run_stream_events("Tell me a fun fact about Python.", session_id=session_id):
        pass

    # Short CLI scripts must flush so the background exporter sends spans before exit.
    from langfuse import get_client

    get_client().flush()
    print(f"Sent trace to {os.getenv('LANGFUSE_BASE_URL', 'Langfuse')} (session: {session_id}).")


if __name__ == "__main__":
    asyncio.run(main())
