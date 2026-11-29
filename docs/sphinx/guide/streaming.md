# Streaming

Streaming uses normalized `ModelEvent` objects. The runtime emits a `start`
event, then delegates native streaming to adapters when available.

```python
from praval import Agent

agent = Agent("assistant", provider="openai", model="gpt-5.4-mini")

for event in agent.stream("Write one sentence.", stream_options={"include_usage": True}):
    if event.type == "delta":
        print(event.delta, end="")
    elif event.type == "usage":
        print(f"\nusage={event.usage.total_tokens}")
    elif event.type == "final":
        print("\ncomplete")
```

Async streaming:

```python
async for event in agent.astream("Write one sentence."):
    ...
```

## Streaming and conversation history

A streamed exchange enters the agent's history the same way as `chat()` or
`generate()`. The user turn is added when `stream()` is called, or when
iteration of `astream()` begins. When the
`final` event is produced, the answer from `final.response.content` is added,
the history is trimmed, and with `persist_state=True` the state is saved, all
before the event reaches your loop. Breaking out of the loop after `final`
therefore keeps the answer.

A stream that raises, or that is closed or abandoned before `final`, leaves
only the user turn in history.

`stream()` and `astream()` accept the per-call options listed in
{doc}`model-runtime`, including `allowed_tool_names` and
`additional_system_message`.

## Native and fallback streaming

OpenAI, Anthropic, Gemini, OpenRouter, and OpenAI-compatible providers use native streaming
paths. If a profile advertises `native_streaming=True` but the adapter does not
implement streaming, the runtime raises a provider error before execution.

Fallback streaming is allowed only for providers that explicitly describe
streaming as non-native or emulated.

When a request offers client tools, `stream()` and `astream()` emit live
execution events as each round progresses: `round_start`, per-round `delta`
text, `tool_call` before each handler executes, `tool_result` immediately after
each handler completes, per-round `usage`, and `final` once the tool loop ends.
Only `final.response.content` enters conversation history, matching `generate()`
and `agenerate()`. Tools declared with `parallel_safe=True` (via `@tool` or
`@agent.tool(parallel_safe=True)`) execute concurrently within a round while
preserving call order. To stream a text-only turn from an agent that has tools
registered, pass `allowed_tool_names=[]`.

If `response_schema` enables `validate_locally`, the runtime validates the answer
before emitting `final` or committing it to history. Text deltas remain
provisional until that final event; see {doc}`structured-outputs`.

## Reasoning Deltas and Early Stop

Thinking-capable providers emit `ModelEvent(type="reasoning_delta", delta=...)`
in source order alongside content `delta` events, and join the full reasoning
text into `final.response.reasoning` (while keeping reasoning out of
`conversation_history`). Pass `stream_options={"reasoning": False}` to suppress
`reasoning_delta` events while still populating `final.response.reasoning`.

Closing a stream early (`stream.close()` or `await astream.aclose()`) closes
the underlying provider HTTP stream, records the `ModelCall` with
`status="cancelled"` and any usage reported so far, and leaves only the user
turn in `conversation_history`.

```python
stream = agent.stream("Solve this puzzle step by step.")
reasoning_chunks = 0
for event in stream:
    if event.type == "reasoning_delta":
        reasoning_chunks += 1
        if reasoning_chunks >= 50:
            stream.close()  # closes HTTP stream and records status="cancelled"
            break
    elif event.type == "delta":
        print(event.delta, end="", flush=True)
```
