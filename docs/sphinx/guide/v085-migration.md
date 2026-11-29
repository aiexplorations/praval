# Migrating to v0.8.5

Praval v0.8.5 builds operational control, native async concurrency, durable
checkpoints, budgets, non-chat metering, formal memory backend contracts,
native Ollama context control, reasoning text/streaming, budget forcing, and
two experimental primitives (`praval.decide` and `praval.pursue`) on top of
the v0.8.4 model runtime.

## Breaking changes

- **Strict keyword arguments:** Unknown keyword arguments passed to `Agent`,
  `@agent`, `chat()`, `achat()`, `generate()`, `agenerate()`, `stream()`,
  `astream()`, `pursue()`, and `apursue()` now raise `TypeError` instead of
  logging a warning (deprecated in v0.8.4). Move client-level defaults such as
  `timeout`, `retries`, `base_url`, and `api_key_env` into the agent's `config`
  dictionary; pass only documented per-call options (`reasoning`,
  `response_schema`, `provider_options`, `stream_options`, `metadata`,
  `max_tool_rounds`, `checkpoint_hook`, `run_id`, `budget`,
  `allowed_tool_names`, `additional_system_message`) to call methods.

## New capabilities

### Native async providers and cancellation

OpenAI, OpenAI-compatible, Anthropic, Gemini (`aiohttp`), Cohere, and Ollama
native now implement native `ainvoke`, `astream`,
`acontinue_with_tool_results`, and `aclose`. Call `await agent.aclose()` when
shutting down async agents. Cancelled requests record
`ModelCall.status == "cancelled"` and increment `UsageTotals.cancelled_calls`
with `complete=False`.

### Live streaming with tools and parallel tool calls

`stream()` and `astream()` emit live events as each tool round executes
(`round_start`, per-round `delta`, `tool_call`, `tool_result`, `usage`,
`model_call`, and `final`) rather than replaying after the loop finishes.
Mark side-effect-free tools with `@tool(parallel_safe=True)` or
`@agent.tool(parallel_safe=True)` to run concurrent tool calls within a round
while preserving call order and error isolation. See {doc}`streaming`.

### Reasoning text, `reasoning_delta`, and early stream stop

- `ModelResponse.reasoning` exposes provider reasoning text across
  OpenAI-compatible / OpenRouter (`reasoning_content` / `reasoning`), Ollama
  native (`thinking`), Anthropic (`thinking` blocks, omitting redacted
  ciphertext with `metadata["reasoning_redacted"] = True`), and Gemini
  (`thought=True` parts, excluded from `content`).
- `ModelResponse.truncated` is `True` whenever `finish_reason` indicates a
  length limit (`length`, `max_tokens`, `MAX_TOKENS`).
- `stream()` and `astream()` emit `ModelEvent(type="reasoning_delta", delta=...)`
  in source order alongside `delta` events without adding reasoning text to
  `conversation_history`. Pass `stream_options={"reasoning": False}` to
  suppress `reasoning_delta` while keeping `final.response.reasoning`.
- Closing a stream early (`stream.close()` or `await astream.aclose()`) closes
  the underlying HTTP stream, records `ModelCall(status="cancelled")`, and
  leaves only the user turn in history.
- Local thinking-model empty-reply recovery runs automatically on
  non-streaming calls when thinking exhausts `max_tokens`; opt out per request
  with `provider_options={"empty_reply_retry": False}`.

### Durable run checkpoints

Persist mid-run tool execution progress via `RunCheckpoint`, `CheckpointHook`,
`InMemoryCheckpointStore`, or `SQLiteCheckpointStore`, and recover across
process restarts with `agent.resume_from_checkpoint()` /
`await agent.aresume_from_checkpoint()` without repeating completed tool side
effects. See {doc}`model-runtime`.

### Budgets and non-chat metering

Enforce token (`max_input_tokens`, `max_output_tokens`, `max_total_tokens`)
and USD cost (`max_cost_usd` with `PriceTable` or provider-reported cost)
limits via `BudgetConfig` at run, agent, and `UsageMeter.track(budget=...)`
scopes, with `warn`, `stop` (`BudgetExceededError`), and `downgrade_reasoning`
policies. `ModelCall` now carries explicit `operation`, `modality`, and `units`
for embeddings, transcription, speech, image, and decision calls; inspect
per-modality breakdowns via `meter.totals_by_modality()`. See
{doc}`usage-metering`.

### Experimental `praval.pursue` and `BudgetForcingConfig`

Run bounded generate-check-feedback loops inside one agent with
`agent.pursue()` / `await agent.apursue()` or inside `@agent` handlers with
`pursue()` / `await apursue()`. Isolated transcripts (`history="isolated"`)
prevent cross-spore history leaks under concurrency, and
`BudgetForcingConfig` closes cut thinking phases to elicit a bounded final
answer. See {doc}`pursue`.

### Experimental `praval.decide` and `praval.eval` calibration

`praval.decide` adds `Noul`, `Choice`, `Score`, `DecisionResult`,
`JevDecisionAdapter`, and `DecisionRuntime` (metered and traced like model
calls). `praval.eval` adds `brier_score`, `expected_calibration_error`,
`CalibrationBin`, `CalibrationReport`, and `BrierScoreMetric` to measure and
gate probabilistic calibration. See {doc}`decisions` and
{doc}`../evaluation/api-reference`.

### Memory backend contract and local-model profiles

- Formal `MemoryBackend`, `SupportsKnowledgeIndexing`, and
  `SupportsAccessTracking` Protocols plus `register_memory_backend()` and
  `available_memory_backends()`. `MemoryManager.shutdown()` now shuts down
  persistent vector stores. See {doc}`memory-system`.
- Native Ollama per-request `context_tokens` (`options.num_ctx`) via
  `provider="ollama-native"`, OpenRouter diagnostics in `praval doctor`, and
  live-certified Ollama & oMLX local-model profiles. See {doc}`local-llms`.

## Observable behavior changes

- `auto_broadcast=True` returned dicts now route to the active startup channel
  in `start_agents()`.
- `UsageMeter.track()` propagates `contextvars.copy_context()` into sync and
  async Reef worker threads.
- `OpenAICompatibleProvider` enables `tools=True` by default (opt out via
  `provider_options={"capabilities": {"tools": False}}`).
- `@tool` transparently wraps bound methods without losing `self`.
- `configure_reef()` and `set_reef()` are exported at the top level of `praval`.
