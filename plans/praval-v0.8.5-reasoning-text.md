# Praval v0.8.5 detail spec: reasoning text in responses and streams (WP10)

Status: proposed on 2026-11-28. Line item WP10 of [praval-v0.8.5-plan.md](praval-v0.8.5-plan.md). If the v0.8.5 scope is closed, this package moves to v0.8.6 unchanged.

## Problem

Thinking models (Qwen3.x with thinking on, LFM3, gpt-oss, DeepSeek-R1, Claude extended thinking, Gemini thinking) send their reasoning apart from the answer. Praval 0.8.4 hides that reasoning from the caller:

1. **Streams drop the reasoning.** `OpenAIProvider._stream_chat_completions` (`src/praval/providers/openai.py`) yields a `ModelEvent(type="delta")` only for `delta.content`. The `reasoning_content` and `reasoning` deltas of OpenAI-compatible servers (oMLX, vLLM, llama.cpp, LM Studio, OpenRouter) are dropped. While a thinking model thinks, the stream yields nothing.
2. **Responses keep the reasoning only in `raw`.** `ModelResponse` has no reasoning field. On the non-streaming Chat Completions path the text survives only in the SDK object at `response.raw.choices[0].message.reasoning_content`. That is provider-specific, undocumented, and absent from the `final` event of a stream.
3. **A cut thinking reply looks like an empty reply.** When the thinking reaches `max_tokens`, `content` is empty and `chat()` returns `""`. The caller cannot tell "the model said nothing" from "the model was cut while it thought".

The release branch has, uncommitted, an automatic recovery for case 3 (`_empty_text_retry_params` in `openai.py` and `openai_compatible.py`). It retries with `max_tokens = max(current * 2, 4096)` and can switch thinking off. That is a good default for `chat()` users. But it silently overrides a caller that sets a thinking cap on purpose and handles the cut itself.

## Evidence from praval_rsi

praval_rsi (Reasoning Gym, solver LFM3-1.7B on oMLX) needs to stop a thinking reply when it starts to loop and ask for the answer in a second call ("stop and answer", report `docs/rsi-reasoning-gym-report.md` sections 8.8 to 8.11).

- With Praval 0.8.4 the loop can be found only after the reply ends, from `response.raw`. The tokens after the loop start are generated and paid for. In the Qwen3.5-2B traces, the first loop started at a median of 15% of the trace.
- The second call recovered the answer in every 2B trace that held one (4 of 4). On LFM3 a live test recovered a mini_sudoku answer from a reply cut at 8,192 tokens, with 951 more tokens.
- To get the reasoning, praval_rsi reads `response.raw` (`praval_rsi.llm.reasoning_text`). This works only on the Chat Completions path of OpenAI-compatible providers.

## Scope

### 1. `ModelResponse.reasoning`

- Add `reasoning: Optional[str] = None` to `ModelResponse`: the reasoning text exactly as the provider sent it, or `None` if it sent none. For providers that send only a summary (OpenAI Responses `reasoning.summary`, Gemini thought summaries), it holds the summary, and `metadata["reasoning_kind"] = "summary"`; otherwise `"full"`.
- Fill it in every adapter that receives reasoning:
  - OpenAI-compatible and OpenRouter Chat Completions: `message.reasoning_content`, then `message.reasoning`;
  - Ollama native: `message.thinking`;
  - Anthropic: the `thinking` content blocks, joined (redacted blocks are omitted, and `metadata["reasoning_redacted"] = True`);
  - Gemini: parts with `thought=True`;
  - OpenAI Responses: reasoning summary items.
- `chat()` keeps returning only the answer text. Reasoning never enters `conversation_history` by default (see open decision 2).
- Add `ModelResponse.truncated: bool` (true when `finish_reason` is the provider's length reason), so that "cut while thinking" is `truncated and not content and reasoning`.

### 2. Reasoning deltas in `stream()` and `astream()`

- New event `ModelEvent(type="reasoning_delta", delta=<text>)`, emitted in order with `delta` events, from the same provider fields as in item 1.
- The `final` event's `response.reasoning` holds the joined reasoning deltas.
- `Agent._observe_stream_event` ignores `reasoning_delta` for history, so history parity with `generate()` stays exact.
- Gate: `stream_options={"reasoning": True}` enables the event. Default: see open decision 1.

### 3. Early stop of a stream

A caller that sees a loop in the reasoning stops the reply by closing the iterator (`events.close()` or leaving the `for` loop; `aclose()` for `astream`). Praval must then:

1. close the provider HTTP stream at once, so that the server stops generating (verify on oMLX and Ollama that generation stops);
2. record the `ModelCall` with `status="cancelled"`, the usage that the provider reported so far, and `usage_complete=False` if the provider sent no usage;
3. leave only the user turn in history (the current `stream()` rule for an abandoned stream), and count the call in `agent.usage`.

### 4. Opt-out of the empty-reply recovery

- `provider_options={"empty_reply_retry": False}` (name open) disables `_empty_text_retry_params` for that request. Default stays on.
- When the recovery runs, record it in `ModelCall` metadata (`recovered_from="empty_reply"`, the old and new `max_tokens`, whether thinking was switched off), so that a caller and the meter can see the second request and its cost.
- Never apply the recovery to `stream()`: a streaming caller handles the cut itself.

## Tests

1. Chat Completions non-stream: a fake SDK reply with `reasoning_content` gives `response.reasoning`; with `reasoning` (OpenRouter field name) too; with neither gives `None`.
2. Same for Ollama native `thinking`, Anthropic `thinking` blocks (including a redacted block), Gemini thought parts.
3. `truncated` is true for `finish_reason="length"` (and each provider's equivalent) and false otherwise.
4. Stream: interleaved reasoning and content chunks give `reasoning_delta` and `delta` events in source order; the `final` event has both texts joined.
5. With the gate off (if the default is off), no `reasoning_delta` events and `final.response.reasoning` is still set.
6. History parity: `generate()` and `stream()` on the same scripted reply leave identical `conversation_history`; no reasoning text in it.
7. Early stop: closing the iterator after N reasoning deltas closes the fake SDK stream (assert its `close()` ran), records a `cancelled` `ModelCall`, keeps only the user turn, and the next call on the agent works.
8. `astream` versions of 4, 6 and 7 with `aclose()`.
9. `empty_reply_retry=False`: an empty-content reply with reasoning is returned as is (`truncated=True`, `reasoning` set), with one `ModelCall`.
10. Recovery on: the second request is recorded with `recovered_from="empty_reply"` and both requests count in usage.
11. Recovery never runs on `stream()`.
12. Live (local-model profiles, WP8): oMLX with a thinking model (LFM3-1.7B or Qwen3.5 with `enable_thinking`): `reasoning_delta` events arrive before the answer; closing the stream stops server-side generation (server log or a second request that starts at once).

## Acceptance

- praval_rsi replaces `praval_rsi.llm.reasoning_text` (the `response.raw` read) with `response.reasoning`, and its stop-and-answer runs on `stream()`: it closes the stream at the first loop in the reasoning and sends the cut reasoning to the second call. Its tests pass on the built wheel.
- All tests above pass; `docs/sphinx/guide/streaming.md` documents `reasoning_delta`, the gate and early stop; `docs/api-surface.toml` lists the new fields.

## Open decisions

1. **Default of the `reasoning_delta` gate.** On by default is simpler for users; consumers that switch on `event.type` and fail on unknown types would break. Proposal: on by default, documented as a new event type in the changelog.
2. **Reasoning in history.** Some chat templates (for example Qwen3) expect earlier reasoning to be dropped; others (Anthropic with tool use) need thinking blocks kept. Proposal: never store reasoning in `conversation_history` in v0.8.5, except where a provider requires it for tool continuations, which adapters already handle internally.
3. **Name of the recovery opt-out** (`empty_reply_retry`, `thinking_recovery`, or a field on the reasoning config).
