# Praval 0.8.5

**Release Date:** 2026-11-27

Praval v0.8.5 builds operational control, native async concurrency, durable
checkpoints, budgets, non-chat metering, formal memory backend contracts,
tested local-model profiles, and two experimental primitives (`praval.decide`
and `praval.pursue`) on top of the v0.8.4 model runtime.

## Highlights

- **Native async providers & cancellation (WP2):** True async `ainvoke`,
  `astream`, `acontinue_with_tool_results`, and `aclose` across OpenAI,
  OpenAI-compatible, Anthropic, Gemini (`aiohttp`), Cohere, and Ollama native,
  with `ModelCall.status == "cancelled"` accounting and `Agent.aclose()`.
- **Live streaming with tools & parallel tool calls (WP3):** `stream()` and
  `astream()` stream each tool-loop round natively token by token with
  `round_start`, per-round `reasoning_delta` (including `reasoning_content`,
  `reasoning`, and inline `<think>...</think>` blocks), `delta`, `round_end`
  (`has_tool_calls`), `tool_call`, enriched `tool_result` (`ok`, `duration_ms`,
  `summary`), cumulative `usage`, per-round spans, `model_call`, and `final`
  events, with before-first-delta round retries and HITL / `ToolRoundLimitError`
  parity. Tools decorated with `parallel_safe=True` execute concurrently within
  a round while preserving order and error isolation.
- **Durable run checkpoints (WP4):** `RunCheckpoint`, `CheckpointHook`,
  `InMemoryCheckpointStore`, `SQLiteCheckpointStore`, and
  `Agent.resume_from_checkpoint()` / `aresume_from_checkpoint()` let
  applications resume interrupted tool runs without repeating completed side
  effects.
- **Budgets & non-chat metering (WP5):** `BudgetConfig` enforces token and USD
  cost limits across run, agent, and `UsageMeter.track(budget=...)` scopes with
  `warn`, `stop` (`BudgetExceededError`), and `downgrade_reasoning` policies.
  `ModelCall` and `UsageMeter.totals_by_modality()` now meter embeddings,
  transcription, speech, image, and decision calls alongside chat.
- **Experimental decision models & calibration (WP6):** `praval.decide`
  (`Noul`, `Choice`, `Score`, `DecisionResult`, `JevDecisionAdapter`,
  `DecisionRuntime`) and `praval.eval` calibration metrics (`brier_score`,
  `expected_calibration_error`, `BrierScoreMetric`).
- **Experimental objective loop `pursue()` & budget forcing (WP9 + WP10):**
  `Agent.pursue()` / `apursue()` and `praval.pursue()` / `apursue()` run a
  bounded generate-check-feedback loop with an isolated transcript by default,
  per-pursuit budgets, repeat detection, built-in checks (`regex_check`,
  `json_schema_check`, `function_check`, `agent_check`, `decide_check`), and
  native `BudgetForcingConfig` to close cut thinking phases and elicit final
  answers.
- **Reasoning text, streaming `reasoning_delta`, & early stop (WP10):**
  `ModelResponse.reasoning` and `ModelResponse.truncated` across
  OpenAI-compatible, Ollama native, Anthropic, and Gemini; interleaved
  `ModelEvent(type="reasoning_delta")` in `stream()` / `astream()` (kept out of
  history); early stream close (`close()` / `aclose()`) closing the HTTP stream
  with `status="cancelled"` metering; and `provider_options={"empty_reply_retry": False}`
  opt-out for callers managing thinking budgets directly.
- **Memory backend contract & defect fixes (WP7-Part A):** Formal
  `MemoryBackend` Protocol + registry (`register_memory_backend`,
  `available_memory_backends`), shared knowledge loader, cross-backend contract
  test suite, and six memory defect fixes. Note: `backend="vajra"` (WP7-Part B)
  is deferred to v0.8.6 pending `vajra-search 0.3.0` wheels on PyPI (currently
  `0.2.1`).
- **Native Ollama context control & tested local profiles (WP0 + WP8):**
  Per-request `context_tokens` (`options.num_ctx`) on `ollama-native`,
  OpenRouter `praval doctor` diagnostics, and live certification against Ollama
  `0.40.16` (`qwen3.5:2b`, `qwen3.5:4b`) and oMLX (`Qwen3.5-9B-MLX-4bit`) in
  `evidence/v085-local-model-profiles.md`.

## Breaking Changes

- Unknown keyword arguments passed to `Agent` / `@agent` / `chat` / `generate`
  / `stream` / `pursue` entry points now raise `TypeError` instead of logging a
  warning (deprecated in v0.8.4).
