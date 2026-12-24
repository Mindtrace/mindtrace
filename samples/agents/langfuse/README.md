# Mindtrace Agents Langfuse Sample

This sample demonstrates provider-agnostic tracing built into `MindtraceAgent` (`instrument=True`), backed by a local self-hosted Langfuse v4 stack in Docker Compose.

No `langfuse.openai` monkey-patching is used: instrumentation runs directly inside `MindtraceAgent` (`run()`, `run_stream_events()`, and `iter()`), so Ollama, OpenAI, Gemini-compatible endpoints, Anthropic, streaming, and nested agent-as-tool runs all emit the same span structure.

## Prerequisites
- Docker and Docker Compose
- Python 3.12+ with `mindtrace-agents[ollama,langfuse]` (or `mindtrace-agents[openai,langfuse]`) installed
- A running Ollama server (default: `http://localhost:11434/v1` with `llama3.2`), or an `OPENAI_API_KEY`

## 1) Start Langfuse
From this directory:

```bash
cd samples/agents/langfuse
cp env.example .env  # edit port/keys/provider if needed
docker compose --env-file .env up -d
```

- Langfuse UI & API: http://localhost:3000 (or `http://localhost:${LANGFUSE_PORT}`)
- Login: `admin@mindtrace.local` / `mindtrace-local-pass`
- Pre-bootstrapped project keys: `pk-lf-mindtrace-local` / `sk-lf-mindtrace-local`

Wait until `langfuse-web` finishes starting (first boot runs database migrations and takes ~30–60s).

> If you already run Grafana on port `3000`, set `LANGFUSE_PORT=3023` and `LANGFUSE_BASE_URL=http://localhost:3023` in `.env`.

## 2) Run the demo agent
Load `.env` into your shell and run `launch.py`:

```bash
set -a && source .env && set +a
python launch.py
```

`launch.py` runs a streaming turn under `session_id="mindtrace-langfuse-demo-1"` that calls `get_fact`, then flushes the trace to Langfuse.

## 3) View traces in Langfuse
1. Open http://localhost:3000 and sign in with the credentials from `.env`.
2. Go to **Traces** (or **Sessions → `mindtrace-langfuse-demo-1`**).
3. Inspect a trace to see the span hierarchy:

```text
agent (langfuse_demo_agent)
├── generation (llm_call_step_1)  # messages, tool schemas, model_settings, TTFT, tokens, tool_calls
├── tool (get_fact)               # parsed args (post before_tool_call), output (post after_tool_call)
└── generation (llm_call_step_2)  # final text, thinking (if present), TTFT, tokens, finish_reason
```

### What each span records
| Span type | Recorded fields |
|---|---|
| `agent` | Run input, `history_messages` count, final output, `iterations`, error status (`level="ERROR"`, `status_message`) |
| `generation` | `messages`, `tools` schema, `model_settings`, `step`, `text`, `thinking`, `tool_calls`, `completion_start_time` (TTFT), `usage_details` (`input`, `output`, `cache_read_input_tokens`, `cache_creation_input_tokens`), `finish_reason`, `raw_finish_reason` |
| `tool` | Parsed args (after `before_tool_call`), output (after `after_tool_call`), or error/denial (`level="ERROR"`, `status_message`) |

## 4) Stop everything
```bash
docker compose down
# Add -v to also delete Postgres, ClickHouse, and MinIO volumes:
# docker compose down -v
```

## Notes
- Tracing is off unless `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and `LANGFUSE_BASE_URL` are all set (or `LANGFUSE_TRACING_ENABLED=false` disables it). If Langfuse is unreachable or errors out, the agent keeps running normally.
- Short scripts like `launch.py` need `get_client().flush()` before exiting so traces get sent. Long-running services don't need it.
- Passing `session_id=...` groups traces into a Langfuse session automatically. If your app also wants `user_id`, `environment`, `tags`, or custom `metadata`, wrap the agent call in `with langfuse.propagate_attributes(...):` in your app code.
- OpenAI, Ollama, and Gemini cached tokens are subtracted from `input` before sending to Langfuse so they aren't counted twice.
- Anthropic doesn't capture reasoning/thinking text yet — all other metrics (text, tool calls, tokens, TTFT, finish reason) work. We can add thinking support later by updating `anthropic_chat.py`.
- This `docker-compose.yml` uses hardcoded local passwords for testing only. Don't use it or commit `.env` in production.
