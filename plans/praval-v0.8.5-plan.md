# Praval v0.8.5 plan: operational control, execution fixes, and pluggable memory

Status: consolidated release plan, 2026-11-26. Branch `release/v0.8.5`, branched from `main` at `3d9d122` (tag `v0.8.4`).

Sources consolidated here:
- Roadmap: [praval-roadmap.md](praval-roadmap.md) (`## v0.8.5: operational control` and `### Fixes`)
- Native Ollama context spec: [praval-v0.8.5-ollama-context.md](praval-v0.8.5-ollama-context.md)
- Memory backend contract & Vajra spec: [praval-v0.8.5-vajra-memory.md](praval-v0.8.5-vajra-memory.md)
- Conventions & release policy: `AGENTS.md`, `CLAUDE.md`, `RELEASE.md`

## Objective

v0.8.4 made tool runs correct, retry-safe, and metered. v0.8.5 builds operational control on top of that foundation:

1. Fix four regressions reproduced against the released v0.8.4 wheel and promote unknown-kwarg warnings to strict errors.
2. Make runs observable while they happen, stoppable, and resumable: native async providers with clean cancellation, live execution events, per-round token streaming, parallel tool execution, and durable run checkpoint hooks.
3. Add native Ollama per-request context control and tested local-model profiles.
4. Add decision models (`praval.decide`), calibration metrics (`praval.eval`), budgets, and non-chat metering.
5. Formalise the memory backend contract (`MemoryBackend` Protocol + registry + contract test suite + memory defect fixes) and add the gated `backend="vajra"` hybrid memory backend.
6. Add `pursue()`, an experimental objective loop inside one agent: repeated model calls with a programmer-defined check, feedback, budget and a private transcript.

## Baseline status on `release/v0.8.5`

Already landed on `release/v0.8.5`:
- `ef2e140`: OpenRouter credential-presence reporting in `praval doctor` (`src/praval/cli.py`, `tests/test_cli_diagnostics.py`) and initial native Ollama `/api/chat` context control (`src/praval/providers/ollama_native.py`, `src/praval/providers/registry.py`, `tests/test_ollama_native_context.py`).
- `447b1c3`: Recorded the four v0.8.4 wheel walkthrough defects in `plans/praval-roadmap.md`.
- WIP committed on `release/v0.8.5`: initial native async provider methods (`ainvoke`/`astream`) on `OpenAIProvider`, `AnthropicProvider`, `GeminiProvider`, and `OllamaNativeProvider` (runtime wiring, Cohere async, cancellation semantics, and async test coverage remain in WP2).

## Work packages

Each work package runs on a feature branch off `release/v0.8.5` (e.g. `v085/<topic>`) and merges back with `--no-ff` only after the full local integration gate passes. Every package must keep Python 3.10–3.14 typing clean, maintain coverage floors, update `docs/api-surface.toml` and Sphinx guides for any public export or behaviour change, and record changelog items for integration.

---

### WP0. Provider diagnostics and native Ollama context control (adapter done; certification pending)

**Status:** Core adapter and unit tests implemented in `ef2e140`; live certification and docs remain.
**Detail spec:** [praval-v0.8.5-ollama-context.md](praval-v0.8.5-ollama-context.md)

**Scope:**
1. **OpenRouter diagnostics (done):** Report OpenRouter credential presence in `praval doctor` without exposing key values.
2. **Native Ollama context control (`provider_options={"context_tokens": 32768}`):**
   - Accept a positive integer at agent configuration and per-call override boundaries; reject booleans, zero, negative values, and conflicting native settings before dispatch. Keep `context_tokens` distinct from `max_output_tokens` (`options.num_predict`), the model maximum, and `required_context_tokens`.
   - Route through native `/api/chat` (`OllamaNativeProvider`) when supplied, sending `options.num_ctx` on every request: initial call, each tool continuation, retries, sync/async streams, and HITL resume after restart (persisted in continuation state).
   - Keep existing `/v1` behaviour when omitted; never silently fall back to `/v1` or strip `num_ctx` during parameter recovery.
   - Preserve complete conversation/tool transcripts, `ToolSpec` JSON Schemas, images, structured output, thinking state, and full metering/reconciliation. Report allocation/transport failures as typed errors without silently reducing `num_ctx`.
   - Expose model maximum, requested context, and latest observed loaded context (`/api/ps` with timestamp and server/model identity) as separate facts.
3. **Remaining acceptance work:**
   - Certify live on a bounded local Ollama model (e.g. `qwen3.5:9b`): start at smaller loaded context, request 32,768 where supported, and verify `/api/ps` after each Praval request.
   - Run the `/v1`→native regression probe: perform an intervening `/v1` call with default options, then prove the next native Praval request restores the selected `num_ctx`.
   - Verify dependent integer/boolean tools, thinking (where supported), vision image input, structured output, streaming, and usage reconciliation; record evidence in `evidence/`.
   - Update `docs/sphinx/guide/local-llms.md` to document native `context_tokens` as supported in v0.8.5 (replacing the "planned for v0.8.5" note).
   - *External dependency (not in this repo):* Praval Code context-budget policy and session integration.

---

### WP1. v0.8.4 wheel regression fixes and strict keyword arguments

**Branch:** `v085/fixes-strict-kwargs`
**Files:** `src/praval/decorators.py`, `src/praval/core/reef.py`, `src/praval/metering.py`, `src/praval/core/agent.py`, `src/praval/tools.py`, `src/praval/providers/openai_compatible.py`, `src/praval/providers/registry.py`, `src/praval/__init__.py`, `docs/api-surface.toml`, `examples/015_hitl_tool_approval.py`, `README.md`, `docs/sphinx/guide/core-concepts.md`, `docs/sphinx/guide/local-llms.md`, `docs/sphinx/guide/model-runtime.md`, `docs/sphinx/guide/usage-metering.md`, plus tests.

**Scope:**
1. **`auto_broadcast=True` channel resolution.** Decorated agents returning a dict currently broadcast on the agent's own channel (`src/praval/decorators.py:495`) instead of the `start_agents()` startup channel, so other agents in `start_agents()` never receive it. Align with the channel resolved by `broadcast()` (or document if intentional—preferred: fix routing to match `docs/sphinx/guide/core-concepts.md`) and add a two-agent test under `start_agents()`.
2. **`UsageMeter.track()` across Reef worker threads.** Reef dispatches handlers via `executor.submit` (`src/praval/core/reef.py:1071`) without copying the `contextvars.Context` set by `track()` (`src/praval/metering.py:262`). Propagate `contextvars.copy_context()` into Reef handler execution so `UsageMeter.track()` around `start_agents()` / `wait_for_completion()` captures all handler `chat()` calls, and add a multi-agent metering test.
3. **Example 015 offline demo fix.** Update the `openai.OpenAI` stub in `examples/015_hitl_tool_approval.py` to accept `**kwargs` (since `OpenAIProvider` now passes `max_retries`), run it against the installed package, and verify why demo certification in `examples/manifest.toml` did not catch it.
4. **Published documentation link.** Fix `README.md:344` (`https://pravalagents.com/docs/latest/` returns 404; use `https://www.pravalagents.com/docs/latest/` or confirm bare-domain redirect).
5. **OpenAI-compatible tool capability declaration.** `OpenAICompatibleProvider.capabilities` (`src/praval/providers/openai_compatible.py:32`) and `local_capabilities` (`src/praval/providers/registry.py:298`) omit `tools=True`, causing `ModelRuntime` (`src/praval/model_runtime.py:1298`) to reject tool requests before they reach OpenAI-compatible servers (e.g. oMLX, vLLM, LM Studio, llama-cpp) unless callers manually pass `provider_options={"capabilities": {"tools": True}}`. Declare `tools=True` on `OpenAICompatibleProvider` / `local_capabilities` (while keeping `provider_options={"capabilities": {"tools": False}}` or explicit per-model profiles able to disable it when a specific model lacks tool support), and add unit tests covering tool dispatch through `openai-compatible` without an explicit capability override.
6. **Public global Reef pool configuration (from `praval_rsi`).** Add a public API in `src/praval/core/reef.py` (exported in `praval.__all__` and `docs/api-surface.toml`), e.g. `configure_reef(default_max_workers=..., use_shared_pool=...)` / `set_reef(reef)`, so applications needing a larger shared Reef thread pool do not have to touch private `_global_reef_lock` / `_global_reef` internals.
7. **`@tool` support for bound methods (from `praval_rsi`).** `@tool` currently attaches metadata attributes directly to the callable, which raises `AttributeError` on Python bound methods (forcing callers to wrap them in a plain function). Wrap bound methods transparently inside `@tool` while preserving `__name__`, `__doc__`, and typed signatures.
8. **Strict keyword arguments.** Promote unknown keyword arguments in `_runtime_call_options` (`src/praval/core/agent.py`, `src/praval/decorators.py`), which warned in v0.8.4, to raise `TypeError` naming the unknown argument(s) and entry point. Update `docs/sphinx/guide/model-runtime.md` and `docs/sphinx/guide/v084-migration.md` / release notes.
9. *External follow-up (outside repo):* Update the `praval-vajra-reference` Claude Code skill to remove pre-0.8.4 APIs (`configure()`, `praval.tools.tool`, old observability helpers), and remove the temporary `provider_options={"capabilities": {"tools": True}}`, `_global_reef` setter, and `_plain_function` workarounds in `praval_rsi`.

---

### WP2. Native async providers and cancellation

**Branch:** `v085/native-async-cancel`
**Files:** `src/praval/providers/openai.py`, `anthropic.py`, `gemini.py`, `cohere.py`, `ollama_native.py`, `openai_compatible.py`, `src/praval/model_runtime.py`, `src/praval/core/agent.py`, `src/praval/decorators.py`, `tests/test_native_async_cancellation.py`.

**Scope:**
1. **Complete native async provider methods.** Build on the WIP `ainvoke`/`astream` methods in `openai.py`, `anthropic.py`, `gemini.py`, and `ollama_native.py`:
   - Add native async `ainvoke`/`astream` (and async continuation support) to `CohereProvider` and `OpenAICompatibleProvider`.
   - Ensure `aiohttp` / async SDK client lifecycle management (proper session/client closing on provider/agent shutdown, no unclosed session warnings).
   - Verify full parity with sync paths: continuation transcripts, structured errors, retries, metering, reasoning controls, and `context_tokens`.
2. **Runtime async wiring.** Update `ModelRuntime` (`_acall_provider`, `_invoke_provider_async`, `_continue_with_tool_results_async`, `astream`) to call native `ainvoke`/`astream` directly instead of wrapping sync calls in worker threads when native async is available (retaining safe fallback for custom third-party sync-only providers).
3. **Cancellation semantics.**
   - Cancelling an `asyncio.Task` running `agenerate`, `achat`, or `astream` stops waiting promptly, closes the active HTTP/SDK stream, and prevents any subsequent tool calls or continuations from starting.
   - Record cancellation consistently in `ExecutionObservation`, spans, and `UsageMeter` (`complete=False`, terminal status `"cancelled"`). Document that providers may still bill an in-flight request after client cancellation.
   - Ensure cancelled calls never commit partial or late responses to conversation history.

---

### WP3. Live execution events, per-round token streaming, and parallel tool calls

**Branch:** `v085/live-streaming-parallel-tools`
**Files:** `src/praval/model_runtime.py`, `src/praval/models/__init__.py`, `src/praval/tools.py`, `src/praval/core/agent.py`, `src/praval/runtime_observation.py`, `docs/sphinx/guide/streaming.md`, `docs/sphinx/guide/tool-system-specification.md`, plus tests.

**Scope:**
1. **Live execution events.** Emit structured `ModelEvent`s in real time during tool-loop execution: model-round start, token deltas, tool call start, tool call result, retry attempt, per-request usage, and terminal status (`final` / `error` / `cancelled` / `budget_exceeded`). Replace the post-loop replay behaviour in `ModelRuntime.stream`/`astream` (`src/praval/model_runtime.py:528`).
2. **Per-round token streaming.** `stream` and `astream` with tools deliver each round's text deltas as they are generated (not only the final round's text after all tools complete), while preserving exact conversation history parity with `generate`/`agenerate`.
3. **Parallel tool calls within a round.**
   - Allow tools to declare concurrency safety (e.g. `parallel_safe=True` on `@tool` / `ToolSpec`, defaulting to `False` so side-effecting tools remain sequential by default).
   - When a model emits multiple tool calls in a single round and the invoked tools are concurrency-safe (and not blocked on HITL approval), execute them concurrently (async `asyncio.gather` on async paths; bounded thread pool on sync paths) while preserving deterministic result ordering matching the model's call order, isolated error capture per tool, and accurate per-tool spans/events.

---

### WP4. Durable run context and checkpoint hooks

**Branch:** `v085/durable-checkpoints`
**Files:** `src/praval/hitl/`, `src/praval/model_runtime.py`, `src/praval/models/__init__.py`, `src/praval/core/agent.py`, `docs/sphinx/guide/hitl.md` (or new `checkpoints.md`), plus tests.

**Scope:**
1. Extend the HITL continuation machinery (`_runtime_continuation_state`, `resume_tool_flow[_async]`) into a general checkpoint hook interface (`CheckpointHook` / `RunCheckpoint`) so applications can persist run progress after each model round and/or completed tool batch.
2. Resuming from a checkpoint restores the provider continuation transcript, completed tool results, `context_tokens`, and run metadata without repeating completed tool calls or side effects.
3. Keep checkpoint persistence pluggable (in-memory/SQLite default + user-supplied callback/store) so it complements application ledgers such as PravalClaw's without replacing them.
4. Maintain backwards compatibility with HITL suspended runs created by v0.8.4.

---

### WP5. Budgets and non-chat metering

**Branch:** `v085/budgets-and-metering`
**Files:** `src/praval/metering.py`, `src/praval/model_runtime.py`, `src/praval/core/agent.py`, `src/praval/providers/openai.py`, `src/praval/providers/gemini.py`, `src/praval/providers/cohere.py`, `src/praval/memory/embeddings.py` (or embedding runtime), `docs/sphinx/guide/usage-metering.md`, plus tests.

**Scope:**
1. **Budgets.** Built on `UsageMeter`:
   - Configure token limits (`max_input_tokens`, `max_output_tokens`, `max_total_tokens`) and/or USD cost limits (using caller-supplied pricing tables) at three scopes: per agent, per tracked scope (`UsageMeter.track(budget=...)`), and per run.
   - Configurable enforcement policies when a threshold is hit:
     - `warn`: emit warning + live execution event, continue.
     - `stop`: stop the tool loop cleanly before the next model round with a typed `BudgetExceededError` (or clean terminal status/response metadata) without dropping completed history.
     - `downgrade_reasoning`: step down the portable `reasoning` level (e.g. `high` → `medium` → `low` → `none`, where supported by the model profile) and record the downgrade in observation/events.
2. **Metering beyond chat.** Extend `ModelCall` / `UsageMeter` to meter:
   - Embeddings (input tokens / request count)
   - Audio transcription (duration / tokens where reported)
   - Text-to-speech (`speak`, character / token counts)
   - Image generation (image count / resolution / tokens where reported)
   - Keep `operation` / `modality` explicit on `ModelCall` so existing chat-only summaries remain unambiguous and reconciled.

---

### WP6. Decision models (`praval.decide`) and calibration (`praval.eval`)

**Branch:** `v085/decide-and-calibration`
**Files:** new `src/praval/decide/` (or `src/praval/decide.py`), `src/praval/eval/` (calibration metrics), `src/praval/__init__.py`, `docs/api-surface.toml`, new guide `docs/sphinx/guide/decisions.md`, `docs/sphinx/guide/evaluation.md`, plus tests.

**Scope:**
1. **`praval.decide` (experimental).**
   - Typed decision primitives: `Noul` (binary/boolean judgment), `Choice` (discrete options), and `Score` (numeric/ordinal rubric), returning structured decision results with probabilities and provenance.
   - Separate `DecisionRuntime` (decoupled from `ModelRuntime`) with first provider adapter for TypeSafe's Jev.
   - Metered via `UsageMeter` and traced via `praval.observability` like model calls.
   - Clearly documented and exported as **experimental** in v0.8.5 until evaluated on representative PravalClaw tasks; probabilities are not claimed to be calibrated prior to evaluation.
2. **Calibration in `praval.eval`.**
   - Add Brier score and Expected Calibration Error (ECE, with configurable binning) over decision outputs against labelled ground-truth datasets.
   - Integrate with existing `praval.eval` runner/reports so decision calibration can be gated in CI and benchmarks.

---

### WP7. Memory backend contract (Part A) and gated Vajra backend (Part B)

**Branch:** `v085/memory-contract` (Part A), `v085/vajra-memory` (Part B, gated)
**Detail spec:** [praval-v0.8.5-vajra-memory.md](praval-v0.8.5-vajra-memory.md)

#### Part A — ships in v0.8.5

**Files:** new `src/praval/memory/backend.py`, new `src/praval/memory/knowledge_loader.py`, `src/praval/memory/memory_manager.py`, `src/praval/memory/embedded_store.py`, `src/praval/memory/long_term_memory.py`, `src/praval/memory/episodic_memory.py`, `src/praval/storage/memory_integration.py`, `src/praval/__init__.py`, `docs/api-surface.toml`, `docs/memory-system.md`, new `tests/memory_contract/`.

1. **Formal Protocols (`src/praval/memory/backend.py`):**
   - `@runtime_checkable class MemoryBackend(Protocol)` with `name: str`, `persistent: bool`, `store`, `retrieve`, `search`, `delete` (never removes knowledge entries), `delete_where(*, agent_id, memory_types, before) -> int`, `clear_agent_memories`, `get_stats`, `health_check`, `shutdown`.
   - Optional capability Protocols: `SupportsKnowledgeIndexing` (`index_knowledge_files`) and `SupportsAccessTracking` (`record_access(memory_ids, at)`), checked via `isinstance` instead of `hasattr`.
2. **Backend registry:**
   - `register_memory_backend(name, factory)` and `available_memory_backends() -> list[str]`, using frozen `MemoryBackendConfig` (plus `backend_options: dict`).
   - Register `chromadb` and `qdrant` at import. `auto` order remains ChromaDB → Qdrant → memory-only (does not auto-select Vajra in v0.8.5). Unknown backend raises `ValueError` listing registered names.
3. **Shared knowledge loader:** Extract file reading/chunking from `EmbeddedVectorStore.index_knowledge_files` into `src/praval/memory/knowledge_loader.py`.
4. **Six memory defect fixes:**
   - Fix `retrieve_memory_as_data` (`src/praval/storage/memory_integration.py:131`), which awaits nonexistent `long_term_memory.get_memory`; call selected backend's `retrieve(memory_id)` through the Protocol.
   - Implement `EpisodicMemory.archive_old_episodes` (`src/praval/memory/episodic_memory.py:280`) using `delete_where`.
   - Persist `access_count` and `accessed_at` via `record_access` from `MemoryManager.search_memories`.
   - Update `get_active_backend` (`src/praval/memory/memory_manager.py:513`) to read `backend.persistent` instead of hardcoding `["chromadb", "qdrant"]`.
   - Update `MemoryManager.shutdown` (`src/praval/memory/memory_manager.py:648`) to call the persistent backend's `shutdown()`.
   - Verify temporal filter UTC-offset handling in ChromaDB; switch to numeric timestamps if the contract test exposes a fault.
5. **Contract test suite (`tests/memory_contract/`):**
   - Parametrised across ChromaDB (default test run, tmp dir) and Qdrant (service marker, testcontainers) using a deterministic embedding runtime.
   - Covers: upsert round-trip, overwrite on duplicate id (`update_knowledge`), `agent_id`/`memory_types`/`temporal_filter` (including mixed UTC offsets), `similarity_threshold`, `limit` + descending score order, `delete` protecting knowledge entries, `delete_where` + `clear_agent_memories`, `record_access` persistence across reopen, `shutdown()` persistence, and `get_active_backend()["type"] == "persistent"`.

#### Part B — gated on `vajra-search 0.3.0` PyPI availability

**Release gate for inclusion:** Ships in v0.8.5 **only if** `vajra-search 0.3.0` is published on PyPI with wheels for CPython 3.10–3.14 on Linux, macOS, and Windows when v0.8.5 is cut, **and** passes the LoCoMo/LongMemEval recall benchmark gate (no worse than ChromaDB on recall). Otherwise Part B moves to v0.8.6 and Part A ships alone.

**Files:** `pyproject.toml` (`praval[vajra] = ["vajra-search>=0.3,<0.4"]`), new `src/praval/memory/vajra_store.py`, offline example + `examples/manifest.toml`, `docs/memory-system.md`, `tests/memory_contract/` Vajra fixture + crash-recovery & concurrency tests.

- Lazy `vajra_search` import with actionable `ImportError` naming `praval[vajra]`.
- Single `VajraStore` per storage path in a process-wide map (`collection="knowledge"` vs `"memory"`), single-writer lock across processes.
- Uses `EmbeddingRuntime`; dimension mismatch raises an explicit error (never silently re-embeds).
- Hybrid RRF search (`candidates=max(50, 5 * limit)`): keep hits with `vector_similarity >= similarity_threshold` OR top-`limit` BM25 lexical hits; `MemorySearchResult.scores` holds `vector_similarity` (0.0 for lexical-only); component scores (`bm25_score`, `fused_score`, `final_score`) stored in `metadata["_retrieval"]`.
- Optional `ranking` config (`RankSpec`: `relevance`, `recency`, `importance`, `access`, `half_life_days`); non-Vajra backends raise an error if `ranking` is set.
- `durability="batch"` default (`backend_options` supports `"every_write"`); `shutdown()` flushes and closes.
- Offline 2-agent example + LoCoMo/LongMemEval recall and latency benchmark recorded in `evidence/`.

---

### WP8. Tested local-model profiles

**Branch:** `v085/local-model-profiles`
**Files:** `src/praval/providers/registry.py`, `examples/certification/`, `docs/sphinx/guide/local-llms.md`, `evidence/v085-local-model-profiles.md`.

**Scope:**
- Executed after WP0 (live Ollama certification), WP2 (async), and WP3 (live streaming/parallel tools).
- Define and certify a published matrix of local server + model profiles covering: tool calling (multi-round dependent tools), structured output, reasoning controls, `context_tokens` (Ollama native), and streaming.
- Record server versions, model digests, pass/fail capabilities, and caveats in `evidence/` and `docs/sphinx/guide/local-llms.md`.

---

### WP9. Objective loop inside one agent: `pursue()` (experimental)

**Branch:** `v085/pursue`
**Detail spec:** [praval-v0.8.5-pursue.md](praval-v0.8.5-pursue.md)
**Files:** new `src/praval/pursue.py`, `src/praval/core/agent.py`, `src/praval/decorators.py`, `src/praval/core/exceptions.py`, `src/praval/__init__.py`, `docs/api-surface.toml`, new `docs/sphinx/guide/pursue.md`, new offline example + `examples/manifest.toml`, `tests/test_pursue.py`.

**Scope:**
1. `Agent.pursue()` / `Agent.apursue()` and context functions `praval.pursue()` / `praval.apursue()` for `@agent` handlers. One call runs a loop: model reply, programmer-defined check, feedback on failure, next attempt; stop on pass, `max_attempts`, budget, timeout, or a repeated reply.
2. Checks are any callable returning `CheckResult` or `bool`, sync or async. Helpers: `regex_check`, `json_schema_check`, `function_check`, `agent_check` (another agent judges), `decide_check` (WP6 `Noul`).
3. Private transcript by default (`history="isolated"`), safe under concurrent spores; optional `commit` of the final pair or the full transcript into `conversation_history`. This avoids the measured cross-spore history leak of `@agent`.
4. Per-pursuit `BudgetConfig` across all attempts (WP5), cancellation per WP2, events and spans per WP3, every `ModelCall` recorded per attempt; `PursueResult` with all attempts, `stopped_by` and exact usage.
5. Provider-independent and tool-compatible: each attempt runs the normal tool loop; tool rounds do not count as attempts.
6. Evidence input: the praval_rsi application-level stopgap (Reasoning Gym, question-only checks) is the first real workload; adjust the API from its results before merge.

---

### WP10. Reasoning text in responses and streams, early stop, recovery opt-out, and budget forcing

**Branch:** `v085/reasoning-text`
**Detail spec:** [praval-v0.8.5-reasoning-text.md](praval-v0.8.5-reasoning-text.md)
**Files:** `src/praval/models/__init__.py`, `src/praval/providers/openai.py`, `src/praval/providers/openai_compatible.py`, `src/praval/providers/ollama_native.py`, `src/praval/providers/anthropic.py`, `src/praval/providers/gemini.py`, `src/praval/model_runtime.py`, `src/praval/core/agent.py`, `src/praval/pursue.py`, `docs/sphinx/guide/streaming.md`, `docs/sphinx/guide/pursue.md`, `docs/api-surface.toml`, plus tests.

**Scope:**
1. `ModelResponse.reasoning` (and `truncated`) filled by every adapter that receives reasoning; `chat()` and history unchanged.
2. `ModelEvent(type="reasoning_delta")` in `stream`/`astream`, so a caller can watch a thinking model as it thinks (on by default, opt-out via `stream_options={"reasoning": False}`).
3. Early stop: closing a stream closes the provider HTTP stream, records a `cancelled` `ModelCall` with partial usage, and keeps history parity.
4. Per-request opt-out of the empty-reply recovery (`provider_options={"empty_reply_retry": False}`), and a `recovered_from="empty_reply"` record when recovery runs.
5. Native budget forcing (`BudgetForcingConfig` in `pursue()` / `apursue()`): when a thinking model is cut (`truncated and not content and reasoning`), close the thinking phase and elicit the final answer within `answer_max_tokens`, metered under the same pursuit.

---

## Execution order and waves

```text
Wave 1 (foundations & fixes, parallelizable):
  WP0 (remaining live Ollama certification + docs)
  WP1 (v0.8.4 wheel fixes + strict kwargs)
  WP2 (native async providers + cancellation)
  WP7-Part A (memory backend contract + defect fixes + contract suite)

Wave 2 (runtime & operational control, after WP2 merges):
  WP3 (live execution events + per-round token streaming + parallel tool calls)
  WP4 (durable run context + checkpoint hooks)
  WP5 (budgets + non-chat metering)

Wave 3 (decisions, gated Vajra, and local-model certification):
  WP6 (praval.decide + praval.eval calibration)
  WP7-Part B (Vajra adapter + benchmarks — if vajra-search 0.3.0 is on PyPI)
  WP8 (tested local-model profiles — after WP0, WP2, WP3)
  WP9 (pursue() objective loop — after WP2, WP3, WP5; WP6 only for decide_check)
  WP10 (reasoning text, reasoning deltas, early stop; after WP3, before WP8 live profiles)
```

### Shared-file ownership notes
- `src/praval/model_runtime.py`: WP2 merges before WP3, WP4, and WP5 branch from `release/v0.8.5` so async/cancellation changes land once before live streaming, checkpoints, and budget hooks are layered on.
- `src/praval/core/agent.py` & `src/praval/decorators.py`: WP1 lands strict kwargs and `auto_broadcast` first; WP2/WP3/WP4/WP5 build on top.
- `CHANGELOG.md` and `docs/releases/RELEASE_NOTES_0.8.5.md`: maintained on `release/v0.8.5` at integration time.

## Open decisions

Confirm before or as the relevant wave starts:

1. **Release scope sizing:** All 10 packages (WP0–WP9) are currently targeted for v0.8.5 per the roadmap. Confirm whether to ship all in v0.8.5 or split Wave 3 (`praval.decide` / non-chat metering) to v0.8.6 if needed to ship operational control + memory contract sooner.
2. **Vajra score contract (WP7-B):** Keep `vector_similarity` in `MemorySearchResult.scores` (0.0 for lexical-only hits) while retaining top-`limit` BM25 hits, vs returning a normalised fused score. Proposed: keep `vector_similarity` so `similarity_threshold` semantics stay uniform across backends.
3. **`auto` memory backend selection (WP7-B):** Proposed: `auto` does **not** select Vajra in v0.8.5 (opt-in via `backend="vajra"` only), revisited after benchmarks.
4. **`ranking` on non-Vajra backends (WP7-A/B):** Proposed: raise `ValueError` on ChromaDB/Qdrant rather than silently ignoring `ranking` with a warning.
5. **`auto_broadcast=True` fix (WP1):** Proposed: route returned dicts to the same channel `broadcast()` resolves so `start_agents()` multi-agent workflows work as documented in `core-concepts.md`.

## Integration gate (local, after each merge and before release)

```bash
source venv/bin/activate
pytest tests/ --ignore=tests/test_arxiv_downloader.py --ignore=tests/test_message_filtering.py \
  --ignore=tests/test_venturelens_demo.py --timeout=60 --timeout-method=thread -q
pytest tests/ --ignore=tests/test_arxiv_downloader.py --ignore=tests/test_message_filtering.py \
  --ignore=tests/test_venturelens_demo.py --timeout=60 --timeout-method=thread \
  --cov=src/praval --cov-report=json:coverage.json --cov-fail-under=90          # final
python scripts/check_coverage_floors.py coverage.json                          # final
black --check src/ tests/ scripts/ examples/certification/ examples/notebooks/*.py
isort --check-only src/ tests/ scripts/ examples/certification/ examples/notebooks/*.py --profile black
flake8 src/ tests/ scripts/ examples/certification/ examples/notebooks/*.py --max-line-length=88 --extend-ignore=E203,W503
python scripts/check_types.py
python scripts/check_api_surface.py
python scripts/check_release_metadata.py                                       # release prep
PRAVAL_DOCS_OFFLINE=1 sphinx-build -b html -W --keep-going docs/sphinx docs/_build/html
```

## Release gate and publication (`RELEASE.md`)

1. **Cross-package behavioural gate** (`tests/test_v085_release_gate.py`):
   - Native async cancellation closes stream and prevents subsequent tool execution.
   - Live streaming with tools emits per-round tokens and real-time tool/retry events.
   - Parallel-safe tools execute concurrently in a round; non-parallel tools stay sequential.
   - Checkpoint pause/resume survives restart without repeating completed tools.
   - Budgets enforce `warn`, `stop`, and `downgrade_reasoning` accurately with `UsageMeter.track()` working across Reef threads.
   - Memory contract suite passes on ChromaDB (Python 3.10–3.14) and Qdrant (service job); if Part B ships, Vajra passes contract suite, Reef concurrency, crash recovery, and LoCoMo/LongMemEval recall parity.
   - Strict kwargs reject unknown arguments with `TypeError`.
   - `pursue()` stops on pass, `max_attempts`, budget and repeat; isolated transcripts stay separate under concurrent spores; `result.usage` equals the sum of recorded calls.
2. **Live certification:**
   - Run `examples/certification/live_provider_matrix.py` across OpenAI, Anthropic, Gemini, Cohere, OpenRouter (where keys exist), plus Ollama native context control + `/v1` regression probe and local-model profile checks. Record results in `evidence/`.
   - Run `examples/015_hitl_tool_approval.py` and offline example certification against the built wheel.
3. **Metadata and docs:**
   - Bump version to `0.8.5` in `pyproject.toml`.
   - Finalize `CHANGELOG.md` `[0.8.5]` (Added / Changed / Fixed / Breaking Changes) and `docs/releases/RELEASE_NOTES_0.8.5.md`.
   - Verify `scripts/check_release_metadata.py`, `scripts/check_api_surface.py`, and Sphinx `-W`.
4. **Release publication (per `RELEASE.md`):**
   - PR `release/v0.8.5` → `main` with green CI.
   - Download the exact wheel built by `main` CI, verify it, upload that named wheel with Twine, verify installation from PyPI (including `praval[vajra]` if Part B ships), then tag the exact commit `v0.8.5`. Never rebuild or upload a different local artifact.

## Compatibility and migration notes

- **Breaking change:** Unknown keyword arguments to `Agent` / `@agent` / `chat` / `generate` / `stream` entry points now raise `TypeError` instead of logging a warning (announced in v0.8.4).
- **Changed:** `auto_broadcast=True` returned dicts route to the active broadcast channel in `start_agents()`; `stream`/`astream` with tools emit per-round events live instead of replaying after the loop; `UsageMeter.track()` propagates into Reef worker threads; `MemoryManager.shutdown()` shuts down persistent stores; `ranking` on non-Vajra backends raises an error.
- **Added (experimental):** `pursue()` / `apursue()` and the `praval.pursue` module; no change to `chat()`, `generate()` or the tool loop.
- **Backwards compatible:** Existing HITL suspended runs from v0.8.4 still resume; `backend="auto"` continues to select ChromaDB → Qdrant → memory-only; Ollama without `context_tokens` continues to use `/v1`.
