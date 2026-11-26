# Praval roadmap

Status: updated for review on 2026-10-09. Initial candidate checks used `release/v0.8.4` at `c48e3fa`; live Cohere checks then exposed timeout and v1 tool declaration defects. The corrections passed live v1/v2 checks and all 16 subsequent CI checks at `294971e`. Documentation corrections are under final candidate validation; see `evidence/v084-documentation-review.md`. The original v0.8.4 defect inventory below describes `main` at `2cfdd5e` (v0.8.3); its numbered code references are historical. Publication remains on hold. Native Ollama context control is planned for v0.8.5.

Each release gets a plan in `plans/` before work starts:

- v0.8.4: `plans/praval-v0.8.4-plan.md`
- v0.8.4 usage metering spec: `plans/praval-v0.8.4-usage-metering.md`
- v0.8.5 release plan (consolidated): [v0.8.5 plan](praval-v0.8.5-plan.md)
  - v0.8.5 Ollama context detail spec: [native context plan](praval-v0.8.5-ollama-context.md)
  - v0.8.5 memory backend contract and Vajra backend detail spec: [Vajra memory plan](praval-v0.8.5-vajra-memory.md)

Inputs: the v0.8.4 metering spec; Praval Code's harness notes on Gemini, retries, errors, streaming and local models; and a review of Praval, PravalClaw and Praval Code at `2cfdd5e` that ran deterministic probes against the runtime. Every defect listed for v0.8.4 below was confirmed by reading the cited code.

## v0.8.4: reliable execution and accurate usage

A run that uses tools must work on every supported adapter, never repeat a side effect, keep its conversation intact, and report what it used. v0.8.4 fixes the execution path before adding anything new on top of it.

### Fixes

1. **Provider continuation.** Release blocker.
   - OpenAI Chat Completions and Anthropic lose earlier tool rounds. `_orchestrate_tool_calls` passes each continuation the original request and only the latest round's results (`src/praval/model_runtime.py:1172`), and the adapters rebuild their messages from that (`src/praval/providers/openai.py:628`, `src/praval/providers/anthropic.py:200`). By round 3 the model no longer sees round 1. OpenAI Responses is not affected; it chains with `previous_response_id`.
   - Gemini drops thought signatures. The adapter rebuilds each `functionCall` part from name and arguments (`src/praval/providers/gemini.py:467`) instead of returning the model's parts as received, which Gemini 3 function calling requires. Gemini tool runs with `gemini-3.5-flash` fail with HTTP 400 after the first tool result; this is the most likely cause.
2. **Retry and provider errors.**
   - Retry wraps the whole tool loop (`src/praval/model_runtime.py:1077`). A provider error in a later round re-runs every earlier tool call, including tools with side effects.
   - `ProviderError` carries only a message. A used-up quota and a temporary rate limit look the same, `Retry-After` is lost, and the Gemini adapter discards the response body. Applications classify errors from strings or exception chains.
3. **Tool boundary.**
   - Synchronous tool execution returns `str(result)` (`src/praval/model_runtime.py:375`), and errors are detected by an `"Error:"` prefix (`src/praval/model_runtime.py:1606`). A `ToolResult(is_error=True)` from a sync tool is recorded as a success.
   - Model-supplied arguments are not validated against the tool schema before the handler runs.
4. **Conversation state.**
   - `_trim_history` can remove the system message (`src/praval/core/agent.py:220`).
   - `stream` and `astream` never add the assistant's answer to history (`src/praval/core/agent.py:584`).
   - Sync `generate` ignores `allowed_tool_names` and `additional_system_message`; only `agenerate` honours them (`src/praval/core/agent.py:536`).
5. **`chat()` timeout.** `chat()` inside `@agent` (`src/praval/decorators.py:594`) waits for the worker even after its timeout fires, because leaving the `ThreadPoolExecutor` block joins the thread. Its fixed 10 second default is also too short for reasoning models.
6. **`local_preset`** is sent to local servers as an API argument (fix already in the working tree).

### Features

1. **Usage metering.** Every provider request Praval makes is metered with normalised usage; tool runs report true totals; callers compute cost from their own prices. Covers chat-model calls only. Spec: `plans/praval-v0.8.4-usage-metering.md`, with the changes listed in the v0.8.4 plan.
2. **Reasoning controls.** A portable reasoning level accepted by `Agent`, `@agent`, `chat()` and every generate and stream method, mapped per model family to the native setting (for example Gemini 3 `thinkingLevel` versus Gemini 2.5 `thinkingBudget`). An unsupported level fails with a precise error and is never silently weakened. Explicit endpoint selection stops being overridden by reasoning settings, so local Chat Completions servers can receive reasoning effort. Required for v0.8.4, confirmed 2026-10-08.

### Release gate

Behavioural tests against the built wheel: three dependent tool rounds on every supported adapter; a provider failure after a side effect does not repeat it; signatures survive HITL pause, resume and restart; invalid arguments never reach a handler; `chat`, `generate`, `stream` and their async forms leave the same history; metered totals reconcile with every recorded request. Then live two-tool runs on OpenAI, Anthropic, Gemini and Cohere, and representative PravalClaw workflows.

Current evidence: the release-branch CI wheel passed OpenAI GPT-5.4 Mini on both endpoints, GPT-6 Luna automatic Responses routing and low reasoning, Gemini Flash-Lite, and Ollama 2B/9B dependent tools with reconciled usage. Praval Code passed live file-tool tasks on GPT-6 Luna and Gemini, and both downstream deterministic suites passed. Ten PravalClaw socket checks passed separately after the sandbox skipped them; twenty replay checks still lack fixtures. The first Ollama 2B attempt reached the round limit before a rerun passed. Newly supplied keys allowed another Flash-Lite pass, but Gemini 3.5 Flash hit quota after its first tool call and Anthropic inference was blocked by account credit. Cohere's invalid timeout argument and ignored v1 schema field were reproduced and corrected; live dependent tools and usage passed on both endpoints against the corrected local wheel. Real-SDK offline contracts passed with SDK 5.17.0 and 7.2.0. OpenRouter passed dependent tools on GPT-4.1 Mini and Claude Haiku 4.5, plus low reasoning on Gemini Flash-Lite, with usage and reported USD charges reconciled. The owner deferred Anthropic's optional paid live check; deployed connector delivery was not tested. Results and artifact provenance are in [candidate validation](../evidence/v084-final-candidate-validation.md). Candidate CI at `b4ec8b7` passed its other completed checks but failed the existing throttling test due to an exhausted global clock mock; packaging and wheel checks were skipped. The test clock is now isolated with throttle assertions retained. Obtaining green candidate CI, merging and certifying the exact `main` CI wheel remain pending under `RELEASE.md`.

## v0.8.5: operational control

v0.8.4 makes a run correct. v0.8.5 makes it observable while it happens, stoppable, and resumable, and then adds decisions and budgets on top.

- **Provider diagnostics.** Add OpenRouter credential-presence reporting to the framework's `praval doctor` output without displaying key values. The v0.8.4 documentation review found that its provider table omits OpenRouter even though the adapter works.

- **Ollama context control on every request.** Praval will accept the context size selected by the application, proposed as `provider_options={"context_tokens": 32768}`, and send `options.num_ctx` through native `/api/chat`. The adapter must retain it on tool continuations, retries, streams and HITL resume. It must preserve tools, images, thinking and usage contracts. `required_context_tokens` remains a diagnostic setting. The option is planned and is not supported by v0.8.4. Details and acceptance checks are in the [native context plan](praval-v0.8.5-ollama-context.md).
- **Native async providers and cancellation.** Async provider methods instead of worker threads, so a caller can stop waiting promptly, close streams and prevent further tools from starting. Cancellation is recorded consistently. A provider may still bill a request after it is cancelled.
- **Live execution events.** Model-round starts, tool starts and results, retries, usage and terminal status emitted as they happen. Today tool streams replay their events after the loop finishes (`src/praval/model_runtime.py:528`), so they cannot serve as progress.
- **Per-round token streaming.** `stream`/`astream` with tools deliver each round's text as it is generated, not only the last round's text at the end.
- **Parallel tool calls within a round,** where tools declare they are safe to run concurrently.
- **Tested local-model profiles.** Published, tested combinations of server, model, tools, structured output, reasoning and streaming.
- **Durable run context and checkpoint hooks.** Extend the HITL continuation machinery so applications can persist progress and resume without repeating completed steps. Complements application ledgers such as PravalClaw's; it does not replace them.
- **Strict keyword arguments.** Unsupported keyword arguments, warned about in v0.8.4, become errors.
- **Decision models: `praval.decide`.** Typed questions (`Noul`, `Choice`, `Score`) answered with probabilities by a decision model, first through TypeSafe's Jev, in a `DecisionRuntime` separate from `ModelRuntime`. Metered and traced like model calls. Released as experimental until its outputs are evaluated on representative PravalClaw tasks; probabilities are not treated as calibrated before then.
- **Calibration in `praval.eval`.** Brier score and expected calibration error for decision outputs against labelled data.
- **Budgets.** Token and cost limits per agent, per tracked scope and per run, built on the meter: warn, stop the tool loop cleanly, or lower the reasoning level.
- **Metering beyond chat.** Embeddings, transcription, speech and image generation.
- **Memory backend contract and Vajra memory.** A `MemoryBackend` Protocol, a backend registry and a contract test suite run against ChromaDB and Qdrant, with fixes for defects found while reading the memory code (`retrieve_memory_as_data` calls a `get_memory` method that does not exist; `archive_old_episodes` is a placeholder; access counts are never saved; `MemoryManager.shutdown` skips the persistent store). Then `backend="vajra"` through a `praval[vajra]` extra: hybrid BM25 and vector recall with memory-aware ranking on vajra-search. The Vajra backend is gated on vajra-search 0.3.0 being on PyPI with wheels for Python 3.10 to 3.14; if it is not, that part moves to the next release. Details in the [Vajra memory plan](praval-v0.8.5-vajra-memory.md).

### Fixes

Found on 2026-11-12 while checking walkthrough examples against the released 0.8.4 wheel from PyPI in a clean Python 3.13 environment.

1. **Returned dictionaries do not reach other agents.** With `auto_broadcast=True`, a decorated agent's returned dictionary is broadcast on the agent's own channel (`src/praval/decorators.py:495`), not on the `start_agents()` startup channel. In a `start_agents()` run, no other agent receives it. `docs/sphinx/guide/core-concepts.md` and the published 0.8.4 core-concepts page state that the dictionary is broadcast as a new Spore. Use the channel that `broadcast()` resolves, or correct the documentation; add a test with two agents under `start_agents()`.
2. **`UsageMeter.track()` misses Reef handler calls.** A meter opened around `start_agents()` and `wait_for_completion()` recorded no calls from handlers that called `chat()`; each agent's own `usage` meter recorded them. Handlers run through `executor.submit` (`src/praval/core/reef.py:1071`) without copying the `contextvars` context that `track()` sets (`src/praval/metering.py:262`). The usage metering guide says `track()` covers Praval worker threads. Propagate the context or document the limit.
3. **Example 015 fails against the wheel.** `examples/015_hitl_tool_approval.py` replaces `openai.OpenAI` with a stub whose constructor rejects `max_retries`, which the OpenAI adapter now always passes (`src/praval/providers/openai.py:118`). The example is listed as an offline demo in `examples/manifest.toml`. Accept `**kwargs` in the stub and confirm why demo certification did not catch it.
4. **The published documentation link returns 404.** `README.md:344` links to `https://pravalagents.com/docs/latest/`; only `https://www.pravalagents.com/docs/latest/` resolves. Fix the link or redirect the bare domain.
5. **OpenAI-compatible providers refuse tool calls by default.** `OpenAICompatibleProvider.capabilities` (`src/praval/providers/openai_compatible.py:32`) and `local_capabilities` (`src/praval/providers/registry.py:298`) do not set `tools=True`, so `ModelRuntime` (`src/praval/model_runtime.py:1298`) blocks tool requests before they reach OpenAI-compatible servers such as oMLX unless the caller sets `provider_options={"capabilities": {"tools": True}}`. Enable `tools=True` on `OpenAICompatibleProvider` / `local_capabilities` (keeping explicit opt-out via `provider_options` or per-model profiles).
6. **Global Reef thread-pool sizing and `@tool` bound methods (from `praval_rsi`).** Add a public API to configure/set the global Reef thread pool size (avoiding private `_global_reef_lock` / `_global_reef` access) and allow `@tool` to wrap bound methods transparently without requiring a manual plain-function wrapper.

The `praval-vajra-reference` Claude Code skill outside this repository also uses APIs that 0.8.4 does not export (`configure()`, `praval.tools.tool`, the old observability helpers); update it with these fixes.

### Ollama work order and interim setup

Prioritize native context control before certifying local coding profiles. Claude's supplied probe loaded `qwen3.5:9b` at 32,768 tokens, then observed an OpenAI-compatible request reload it at 4,096 tokens. Native `/api/chat` with `options.num_ctx=32768` used 32,768 again. This is reported evidence from that setup; Praval has not reproduced the larger-context probe. The observed memory increase from 5.5 GB to 6.7 GB is not a general sizing rule.

A preload alone does not ensure later ordinary requests use the same context. Until native control is implemented, applications can select a model variant built with `PARAMETER num_ctx 32768` and verify its context after an ordinary Praval call. A server-wide `OLLAMA_CONTEXT_LENGTH` can change the default for models without an overriding setting and needs a server restart. Praval Code may offer to create a variant with the user's approval. Praval does not create models or restart the server as part of a request. These approaches follow [Ollama's compatibility documentation](https://docs.ollama.com/api/openai-compatibility#setting-the-local-context-size) and [server configuration guidance](https://docs.ollama.com/faq#how-can-i-specify-the-context-window-size).

## v0.9 and beyond

- **Persistence guarantees.** An optional `require_persistence` contract: memory initialisation that cannot reach its backend fails instead of silently falling back to memory, and writes report whether they are durable. Configurable conversation storage with atomic writes, replacing name-based JSON files (`src/praval/core/storage.py`).
- **Application ownership and isolation.** `PravalApp` as a supported boundary for multiple sessions and configurations in one process, with isolated registries, Reef and model settings. PravalClaw currently patches process-wide state to achieve this.
- **Decision-driven routing.** Decision-gated message handling per agent (on top of `responds_to`, still peer-to-peer), decision-based HITL approval that can add approval but never remove a mandatory one, and model or reasoning-level selection per call.
- **Multi-tenant Reef.** Rate limits and channel access control (items S2 and S5 in `plans/rearchitecture_plan_v2.md`), with metering and budgets per tenant.
- **Realtime and binary content.** WebRTC/WebSocket voice sessions and raw binary Spore attachments (deferred from v0.8.1).
