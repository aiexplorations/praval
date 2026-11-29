# Local LLMs

Praval supports local LLM servers through OpenAI-compatible HTTP APIs. It does
not launch inference engines. Start the server yourself, then point Praval at
the server.

## Presets

| Preset | Default Base URL |
| --- | --- |
| `ollama` | `http://localhost:11434/v1` |
| `vllm` | `http://localhost:8000/v1` |
| `lmstudio` | `http://localhost:1234/v1` |
| `llama-cpp` | `http://localhost:8080/v1` |

```python
from praval import Agent

agent = Agent("local", provider="ollama", model="llama3")
print(agent.chat("Say hello."))
```

For generic servers:

```python
agent = Agent(
    "local",
    provider="openai-compatible",
    model="my-model",
    config={"base_url": "http://127.0.0.1:8000/v1"},
)
```

## Default Capabilities

Local and `openai-compatible` profiles enable text, tools, and native streaming
by default. JSON schema mode, multimodal input, and reasoning remain opt-in
unless you select a richer profile or override capabilities:

```python
response = agent.generate(
    "Return JSON.",
    response_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
    provider_options={
        "capabilities": {
            "structured_outputs": True,
            "json_schema_mode": "json_schema",
        }
    },
)
```

For a local model that does not support tool calling, opt out explicitly with
`provider_options={"capabilities": {"tools": False}}`. Only override
capabilities you have verified on the specific server, model, and endpoint.

## Ollama discovery and context

Ollama discovery can replace manual tool overrides. Use
`config={"provider_options": {"discover_model": True}}` or explicitly call
`get_provider_registry().discover_models("ollama", config)`. Profiles read
`/api/show` capabilities and context limits; `/api/ps` supplies
`metadata["loaded_context_window"]`. Supported context and loaded context differ.
Set `required_context_tokens` in provider options to warn when loaded context is
insufficient. To change the default used by ordinary requests, create a model
variant with `PARAMETER num_ctx`, select that variant's name in Praval, and check
its loaded context after a request. A one-time native preload does not ensure
that later OpenAI-compatible requests use the same context. The OpenAI endpoint
cannot set context per request; see
[Ollama's context configuration](https://docs.ollama.com/api/openai-compatibility#setting-the-local-context-size).
`OLLAMA_CONTEXT_LENGTH` can instead set the server default for models without
an overriding context setting and requires a server restart. Discovery can
fail when the server is down or the model is missing. Output budgets above a
discovered limit fail before inference.

Native per-request context control is supported via the `ollama-native`
provider using `provider_options={"context_tokens": 32768}`, which maps to
`options.num_ctx` on Ollama's native `/api/chat` across initial calls, tool
continuations, streams, and HITL resume. Applications choose the allocation and
budget their prompts and generation against it. Model maximum, requested context
and observed loaded context remain separate. See the
[v0.8.5 release plan](https://github.com/aiexplorations/praval/blob/release/v0.8.5/plans/praval-v0.8.5-plan.md).

## Base URL Safety

The OpenAI-compatible provider validates base URLs before creating the SDK
client. It rejects non-HTTP schemes, embedded credentials, and metadata
service/link-local targets. Put secrets in environment variables instead of
`base_url` or `provider_options`.

## Reasoning on vLLM

The vLLM preset supports portable `reasoning="low"`, `"medium"`, and `"high"`
through Chat Completions `reasoning_effort`. The documented
`google/gemma-4-26B-A4B-it` profile also supports `"none"`; the wildcard rejects
`"none"` because some models cannot disable thinking. This requires a server
version and model that support the parameter; consult [vLLM's reasoning
support](https://docs.vllm.ai/en/latest/features/reasoning_outputs/) when
configuring the server. Praval keeps Chat Completions selected for local
reasoning requests. Ollama, LM Studio, llama.cpp, and generic compatible
profiles remain conservative: register a model profile with `reasoning_levels`
and matching capabilities after verifying that server's native controls.

## Tested Local-Model Profiles (v0.8.5)

Live certification (`examples/certification/local_model_profiles.py`, evidence in
`evidence/v085-local-model-profiles.md`) verified the following local server and
model combinations:

| Server | Model | Digest / ID | `/v1` | Native `context_tokens` | Dependent Tools | Structured Output | Live Stream + Tools |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Ollama `0.40.16` | `qwen3.5:2b` | `324d162be6ca` | Pass | Pass (`8192`) | Pass | Pass | Pass |
| Ollama `0.40.16` | `qwen3.5:4b` | `2a654d98e6fb` | Pass | Pass (`8192`) | Pass | Caveat\* | Pass |
| oMLX | `Qwen3.5-9B-MLX-4bit` | `Qwen3.5-9B-MLX-4bit` | Pass | n/a | Pass | n/a | Pass |

\*Thinking-capable local models (such as `qwen3.5:4b`) can spend `max_tokens` on
internal reasoning before emitting final content or JSON; allocate sufficient
`max_tokens` (e.g. `>= 1024`) and enable `validate_locally=True` on
`StructuredOutputConfig` to catch empty or truncated JSON early.

## Thinking-Token Exhaustion Recovery

Local thinking models on Ollama, oMLX, vLLM, and llama.cpp can exhaust
`max_tokens` inside their reasoning trace and return `finish_reason="length"`
with an empty `content` string. Praval handles this in two layers:

- **Automatic one-shot recovery (non-streaming):** On `openai-compatible` and
  `ollama-native` providers, when a response hits `finish_reason == "length"`
  with empty `content` and no tool calls, Praval retries once with a bumped
  `max_tokens` and thinking disabled (`chat_template_kwargs.enable_thinking=False`
  on OpenAI-compatible servers; `think=False` on `ollama-native`). Opt out per
  request with `provider_options={"empty_reply_retry": False}` if you prefer to
  inspect `response.truncated` and `response.reasoning` directly.
- **Explicit thinking control on `ollama-native`:** Pass
  `provider_options={"think": False}` to disable thinking on Ollama's native
  `/api/chat` endpoint for latency-sensitive or small-budget calls.
- **Budget forcing in `pursue()`:** Pass `budget_forcing=BudgetForcingConfig(...)`
  to `agent.pursue()` / `pursue()` to close a cut thinking phase and elicit a
  bounded final answer within the same attempt. See {doc}`pursue`.

Live `pursue()` certification (`examples/certification/live_pursue.py`,
evidence in `evidence/v085-pursue.json`) passed with zero empty
thinking-exhaustion failures across `Qwen3.5-2B-MLX-4bit`,
`Qwen3.5-9B-MLX-4bit`, `LFM2.5-1.2B-Instruct-MLX-8bit`,
`GLM-4.7-Flash-MLX-4bit` (oMLX), `qwen3.5:2b` (`ollama-native`), and
`command-a-03-2025` (`cohere`).
