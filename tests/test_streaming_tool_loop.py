"""Comprehensive tests for native per-round streaming tool loops (v0.8.5)."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from openai.types.chat import ChatCompletionChunk
from openai.types.chat.chat_completion_chunk import (
    Choice,
    ChoiceDelta,
    ChoiceDeltaToolCall,
    ChoiceDeltaToolCallFunction,
)
from openai.types.completion_usage import CompletionUsage
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from praval import Agent
from praval._stream_helpers import (
    ThinkTagSplitter,
    ToolCallDeltaAssembler,
    sum_usage,
    summarize_tool_result,
)
from praval.core.agent import AgentConfig
from praval.core.exceptions import (
    InterventionRequired,
    ProviderInvalidResponseError,
    ProviderUnavailableError,
    ToolRoundLimitError,
)
from praval.model_runtime import ModelRuntime
from praval.models import (
    ModelEvent,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    StructuredOutputConfig,
    ToolCall,
    Usage,
)
from praval.providers.openai import OpenAIProvider
from praval.providers.openai_compatible import OpenAICompatibleProvider

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_openai_provider(
    *,
    model: str = "gpt-4o-mini",
    retries: int = 0,
    compatible: bool = False,
) -> OpenAIProvider:
    if compatible:
        cfg = SimpleNamespace(
            provider="openai-compatible",
            model=model,
            base_url="http://localhost:8000/v1",
            max_tokens=1024,
            temperature=0.0,
            timeout=30,
            retries=retries,
        )
        provider: OpenAIProvider = OpenAICompatibleProvider(cfg)
    else:
        cfg = AgentConfig(provider="openai", model=model, retries=retries)
        with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test-key"}):
            provider = OpenAIProvider(cfg)
    provider.client = MagicMock()
    provider.async_client = MagicMock()
    return provider


def _sdk_chunk(
    *,
    content: Optional[str] = None,
    tool_calls: Optional[List[ChoiceDeltaToolCall]] = None,
    finish_reason: Optional[str] = None,
    usage: Optional[CompletionUsage] = None,
) -> ChatCompletionChunk:
    choices = []
    if content is not None or tool_calls is not None or finish_reason is not None:
        choices.append(
            Choice(
                index=0,
                delta=ChoiceDelta(content=content, tool_calls=tool_calls),
                finish_reason=finish_reason,
            )
        )
    return ChatCompletionChunk(
        id="chatcmpl-test",
        object="chat.completion.chunk",
        created=1700000000,
        model="gpt-4o-mini",
        choices=choices,
        usage=usage,
    )


class _AsyncChunkStream:
    def __init__(self, items: List[Any], fail_after: Optional[int] = None) -> None:
        self._items = list(items)
        self._fail_after = fail_after
        self._index = 0
        self.closed = False

    def __aiter__(self) -> "_AsyncChunkStream":
        return self

    async def __anext__(self) -> Any:
        if self._fail_after is not None and self._index == self._fail_after:
            self._index += 1
            raise ProviderUnavailableError("transient mid-stream error")
        if self._index >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._index]
        self._index += 1
        return item

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Unit tests for _stream_helpers
# ---------------------------------------------------------------------------


def test_think_tag_splitter_handles_split_boundaries_and_plain_less_than() -> None:
    splitter = ThinkTagSplitter()
    chunks = ["<thi", "nk>step 1 ", "< 5 and ", "step 2</thi", "nk>Answer: 2 < 3"]
    out: List[tuple[str, str]] = []
    for chunk in chunks:
        out.extend(splitter.feed(chunk))
    out.extend(splitter.flush())

    reasoning = "".join(text for kind, text in out if kind == "reasoning")
    answer = "".join(text for kind, text in out if kind == "text")
    assert splitter.saw_think is True
    assert reasoning == "step 1 < 5 and step 2"
    assert answer == "Answer: 2 < 3"


def test_think_tag_splitter_unclosed_think_flushes_as_reasoning() -> None:
    splitter = ThinkTagSplitter()
    out = splitter.feed("<think>truncated thought") + splitter.flush()
    assert out == [("reasoning", "truncated thought")]


def test_tool_call_delta_assembler_merges_multiple_indices() -> None:
    assembler = ToolCallDeltaAssembler()
    assembler.feed(
        [
            {
                "index": 0,
                "id": "call_a",
                "type": "function",
                "function": {"name": "search", "arguments": '{"q": '},
            },
            {
                "index": 1,
                "id": "call_b",
                "type": "function",
                "function": {"name": "fetch", "arguments": '{"id":'},
            },
        ]
    )
    assembler.feed(
        [
            {"index": 0, "function": {"arguments": '"praval"}'}},
            {"index": 1, "function": {"arguments": " 42}"}},
        ]
    )
    calls = assembler.to_tool_calls()
    assert [c.id for c in calls] == ["call_a", "call_b"]
    assert [c.name for c in calls] == ["search", "fetch"]
    assert calls[0].arguments == {"q": "praval"}
    assert calls[1].arguments == {"id": 42}


def test_sum_usage_and_summarize_tool_result() -> None:
    assert sum_usage([None, None]) is None
    total = sum_usage(
        [
            Usage(
                input_tokens=10, output_tokens=5, total_tokens=15, reasoning_tokens=2
            ),
            None,
            Usage(
                input_tokens=20, output_tokens=8, total_tokens=28, reasoning_tokens=4
            ),
        ]
    )
    assert total is not None
    assert total.input_tokens == 30
    assert total.output_tokens == 13
    assert total.total_tokens == 43
    assert total.reasoning_tokens == 6

    long_text = "word " * 80
    summary = summarize_tool_result(long_text, max_chars=50)
    assert len(summary) <= 50
    assert summary.endswith("...")


# ---------------------------------------------------------------------------
# 2. Live per-round streaming with OpenAI SDK ChatCompletionStreamState (sync & async)
# ---------------------------------------------------------------------------


def test_openai_sync_stream_with_tools_live_and_sdk_assembly() -> None:
    provider = _make_openai_provider(model="gpt-4o-mini")
    trace: List[str] = []

    round0_chunks = [
        _sdk_chunk(content="Let me "),
        _sdk_chunk(content="search..."),
        _sdk_chunk(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=0,
                    id="call_search_1",
                    type="function",
                    function=ChoiceDeltaToolCallFunction(
                        name="search", arguments='{"query":'
                    ),
                )
            ]
        ),
        _sdk_chunk(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=0,
                    function=ChoiceDeltaToolCallFunction(arguments=' "coral"}'),
                )
            ],
            finish_reason="tool_calls",
        ),
        _sdk_chunk(
            usage=CompletionUsage(
                prompt_tokens=12, completion_tokens=6, total_tokens=18
            )
        ),
    ]
    round1_chunks = [
        _sdk_chunk(content="Coral "),
        _sdk_chunk(content="reefs thrive."),
        _sdk_chunk(finish_reason="stop"),
        _sdk_chunk(
            usage=CompletionUsage(
                prompt_tokens=25, completion_tokens=8, total_tokens=33
            )
        ),
    ]
    calls_made: List[Dict[str, Any]] = []

    def fake_create(**kwargs: Any) -> Iterator[ChatCompletionChunk]:
        calls_made.append(kwargs)
        assert kwargs.get("stream") is True
        if len(calls_made) == 1:
            return iter(round0_chunks)
        return iter(round1_chunks)

    provider.client.chat.completions.create.side_effect = fake_create

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "stream_sync_openai",
            provider="openai",
            model="gpt-4o-mini",
            persist_state=False,
        )

    @ag.tool
    def search(query: str) -> str:
        """Search knowledge."""
        trace.append(f"exec:{query}")
        return f"found:{query}"

    events: List[ModelEvent] = []
    for ev in ag.stream("tell me about coral"):
        events.append(ev)
        if ev.type == "delta":
            trace.append(f"delta:r{ev.metadata.get('round_index')}:{ev.delta}")
        elif ev.type == "round_end":
            r_idx = ev.metadata["round_index"]
            has_tools = ev.metadata["has_tool_calls"]
            trace.append(f"round_end:r{r_idx}:tools={has_tools}")
        elif ev.type == "tool_call":
            trace.append(f"tool_call:{ev.tool_call.name}")
        elif ev.type == "tool_result":
            trace.append(f"tool_result:{ev.metadata['name']}:ok={ev.metadata['ok']}")

    assert events[0].type == "start"
    assert events[0].metadata["native_streaming"] is True

    # Deltas stream live BEFORE round_end and BEFORE tool execution!
    assert trace == [
        "delta:r0:Let me ",
        "delta:r0:search...",
        "round_end:r0:tools=True",
        "tool_call:search",
        "exec:coral",
        "tool_result:search:ok=True",
        "delta:r1:Coral ",
        "delta:r1:reefs thrive.",
        "round_end:r1:tools=False",
    ]

    # Verify tool_result event metadata
    tr_event = next(e for e in events if e.type == "tool_result")
    assert tr_event.metadata["tool_call_id"] == "call_search_1"
    assert tr_event.metadata["name"] == "search"
    assert tr_event.metadata["ok"] is True
    assert tr_event.metadata["is_error"] is False
    assert isinstance(tr_event.metadata["duration_ms"], float)
    assert tr_event.metadata["duration_ms"] >= 0.0
    assert tr_event.metadata["summary"] == "found:coral"

    # Verify total usage summed across both rounds
    final = events[-1]
    assert final.type == "final"
    assert final.response is not None
    assert final.response.content == "Coral reefs thrive."
    assert final.usage is not None
    assert final.usage.input_tokens == 37
    assert final.usage.output_tokens == 14
    assert final.usage.total_tokens == 51
    assert final.response.usage == final.usage

    # Verify round 1 request included assistant tool_calls + tool result message
    round1_messages = calls_made[1]["messages"]
    assert round1_messages[-2]["role"] == "assistant"
    assert round1_messages[-2]["tool_calls"][0]["id"] == "call_search_1"
    assert round1_messages[-1] == {
        "role": "tool",
        "tool_call_id": "call_search_1",
        "content": "found:coral",
    }

    # Conversation history keeps only final answer, not interim round-0 text
    assert ag.conversation_history[-1] == {
        "role": "assistant",
        "content": "Coral reefs thrive.",
    }


def test_openai_async_stream_with_tools_streams_tokens_live() -> None:
    provider = _make_openai_provider(model="gpt-4o-mini")
    trace: List[str] = []

    round0_chunks = [
        _sdk_chunk(content="Checking "),
        _sdk_chunk(content="now..."),
        _sdk_chunk(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=0,
                    id="call_async_1",
                    type="function",
                    function=ChoiceDeltaToolCallFunction(
                        name="lookup", arguments='{"key": "reef"}'
                    ),
                )
            ],
            finish_reason="tool_calls",
        ),
        _sdk_chunk(
            usage=CompletionUsage(
                prompt_tokens=10, completion_tokens=5, total_tokens=15
            )
        ),
    ]
    round1_chunks = [
        _sdk_chunk(content="Done: "),
        _sdk_chunk(content="reef-ok"),
        _sdk_chunk(finish_reason="stop"),
        _sdk_chunk(
            usage=CompletionUsage(
                prompt_tokens=20, completion_tokens=7, total_tokens=27
            )
        ),
    ]
    call_count = 0

    async def fake_acreate(**kwargs: Any) -> _AsyncChunkStream:
        nonlocal call_count
        call_count += 1
        assert kwargs.get("stream") is True
        return _AsyncChunkStream(round0_chunks if call_count == 1 else round1_chunks)

    provider.async_client.chat.completions.create.side_effect = fake_acreate

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "stream_async_openai",
            provider="openai",
            model="gpt-4o-mini",
            persist_state=False,
        )

    @ag.tool
    async def lookup(key: str) -> str:
        """Async lookup."""
        trace.append(f"exec:{key}")
        return f"val:{key}"

    async def _run() -> List[ModelEvent]:
        out: List[ModelEvent] = []
        async for ev in ag.astream("lookup reef"):
            out.append(ev)
            if ev.type == "delta":
                trace.append(f"delta:r{ev.metadata.get('round_index')}:{ev.delta}")
            elif ev.type == "round_end":
                r_idx = ev.metadata["round_index"]
                has_tools = ev.metadata["has_tool_calls"]
                trace.append(f"round_end:r{r_idx}:tools={has_tools}")
        return out

    events = asyncio.run(_run())
    assert events[0].type == "start"
    assert events[0].metadata["native_streaming"] is True
    assert trace == [
        "delta:r0:Checking ",
        "delta:r0:now...",
        "round_end:r0:tools=True",
        "exec:reef",
        "delta:r1:Done: ",
        "delta:r1:reef-ok",
        "round_end:r1:tools=False",
    ]
    assert events[-1].type == "final"
    assert events[-1].response is not None
    assert events[-1].response.content == "Done: reef-ok"
    assert events[-1].usage is not None
    assert events[-1].usage.total_tokens == 42


# ---------------------------------------------------------------------------
# 3. Reasoning deltas: reasoning_content, reasoning, and inline <think>
# ---------------------------------------------------------------------------


def test_stream_with_tools_passes_reasoning_content_and_inline_think() -> None:
    provider = _make_openai_provider(model="Qwen3.5-9B", compatible=True)
    calls_made: List[Dict[str, Any]] = []

    # Round 0 uses reasoning_content; Round 1 uses inline <think> across chunks
    round0 = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning_content="Need to look up weather. ",
                        tool_calls=None,
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content="Let me check.",
                        reasoning_content=None,
                        tool_calls=[
                            {
                                "index": 0,
                                "id": "tc_w1",
                                "type": "function",
                                "function": {
                                    "name": "weather",
                                    "arguments": '{"city": "Pune"}',
                                },
                            }
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=None,
        ),
    ]
    round1 = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="<thi", tool_calls=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content="nk>Got sunny result</thi", tool_calls=None
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content="nk>It is sunny in Pune.", tool_calls=None
                    ),
                    finish_reason="stop",
                )
            ],
            usage=None,
        ),
    ]

    def fake_create(**kwargs: Any) -> Iterator[Any]:
        calls_made.append(kwargs)
        return iter(round0 if len(calls_made) == 1 else round1)

    provider.client.chat.completions.create.side_effect = fake_create

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "reason_tool_agent",
            provider="openai-compatible",
            model="Qwen3.5-9B",
            config={"base_url": "http://localhost:8000/v1"},
            persist_state=False,
        )

    @ag.tool
    def weather(city: str) -> str:
        """Get weather."""
        return f"sunny in {city}"

    events = list(ag.stream("weather in Pune?"))
    r0_reasoning = [
        e.delta
        for e in events
        if e.type == "reasoning_delta" and e.metadata.get("round_index") == 0
    ]
    r1_reasoning = [
        e.delta
        for e in events
        if e.type == "reasoning_delta" and e.metadata.get("round_index") == 1
    ]
    r1_deltas = "".join(
        e.delta
        for e in events
        if e.type == "delta" and e.metadata.get("round_index") == 1
    )

    assert "".join(r0_reasoning) == "Need to look up weather. "
    assert "".join(r1_reasoning) == "Got sunny result"
    assert r1_deltas == "It is sunny in Pune."
    assert "<think>" not in r1_deltas

    # OpenAICompatibleProvider preserved reasoning_content in round 1's transcript
    assert calls_made[1]["messages"][-2]["reasoning_content"] == (
        "Need to look up weather. "
    )

    final = events[-1]
    assert final.response is not None
    assert final.response.content == "It is sunny in Pune."
    assert final.response.reasoning == "Got sunny result"
    assert ag.conversation_history[-1] == {
        "role": "assistant",
        "content": "It is sunny in Pune.",
    }


def test_inline_think_suppressed_when_stream_options_reasoning_false() -> None:
    provider = _make_openai_provider(model="Qwen3.5-9B", compatible=True)
    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="<think>secret plan</think>42"),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )
    ]
    provider.client.chat.completions.create.return_value = iter(chunks)

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "think_opt_out",
            provider="openai-compatible",
            model="Qwen3.5-9B",
            config={"base_url": "http://localhost:8000/v1"},
            persist_state=False,
        )

    events = list(ag.stream("answer?", stream_options={"reasoning": False}))
    assert [e for e in events if e.type == "reasoning_delta"] == []
    assert "".join(e.delta for e in events if e.type == "delta") == "42"
    assert events[-1].response is not None
    assert events[-1].response.content == "42"
    assert events[-1].response.reasoning == "secret plan"


# ---------------------------------------------------------------------------
# 4. Runtime-level tool_call_delta assembly & message-append fallback
# ---------------------------------------------------------------------------


def test_runtime_assembles_tool_call_deltas_and_appends_messages() -> None:
    """A stream-only provider without stream_continue_with_tool_results works."""
    seen_requests: List[ModelRequest] = []

    class _StreamOnlyToolProvider:
        provider_name = "custom-stream"
        capabilities = ProviderCapabilities(
            tools=True, streaming=True, native_streaming=True
        )

        def stream(
            self, request: ModelRequest, tools: Any = None
        ) -> Iterator[ModelEvent]:
            seen_requests.append(request)
            if len(seen_requests) == 1:
                yield ModelEvent(type="delta", delta="Calling tool...")
                yield ModelEvent(
                    type="tool_call_delta",
                    metadata={
                        "delta": [
                            {
                                "index": 0,
                                "id": "c-99",
                                "type": "function",
                                "function": {"name": "double", "arguments": '{"n":'},
                            }
                        ]
                    },
                )
                yield ModelEvent(
                    type="tool_call_delta",
                    metadata={
                        "delta": [{"index": 0, "function": {"arguments": " 21}"}}]
                    },
                )
                # Provider omits tool_calls on final; runtime must assemble them!
                yield ModelEvent(
                    type="final",
                    response=ModelResponse(content="Calling tool..."),
                )
                return
            tool_msg = request.messages[-1]
            yield ModelEvent(
                type="delta", delta=f"<think>got {tool_msg.content}</think>"
            )
            yield ModelEvent(type="delta", delta=f"Result is {tool_msg.content}")
            full_raw = (
                f"<think>got {tool_msg.content}</think>Result is {tool_msg.content}"
            )
            yield ModelEvent(
                type="final",
                response=ModelResponse(content=full_raw),
            )

    def double(n: int) -> str:
        return str(n * 2)

    runtime = ModelRuntime(
        provider=_StreamOnlyToolProvider(),
        provider_name="custom-stream",
        config=AgentConfig(provider="custom-stream", model="m1"),
    )
    events = list(
        runtime.stream(
            messages=[{"role": "user", "content": "double 21"}],
            tools=[
                {
                    "function": double,
                    "description": "Double n",
                    "parameters": {"n": {"type": "int", "required": True}},
                }
            ],
        )
    )

    assert len(seen_requests) == 2
    assert seen_requests[1].messages[-2].role == "assistant"
    assert getattr(seen_requests[1].messages[-2], "tool_calls")[0]["id"] == "c-99"
    assert seen_requests[1].messages[-1].role == "tool"
    assert seen_requests[1].messages[-1].tool_call_id == "c-99"
    assert seen_requests[1].messages[-1].content == "42"

    assert any(
        e.type == "reasoning_delta"
        and e.delta == "got 42"
        and e.metadata["round_index"] == 1
        for e in events
    )
    final = events[-1]
    assert final.type == "final"
    assert final.response is not None
    assert final.response.content == "Result is 42"
    assert final.response.reasoning == "got 42"


# ---------------------------------------------------------------------------
# 5. Retry semantics: before first delta retries; after first delta fails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["stream", "astream"])
def test_retry_only_before_first_delta_and_never_reexecutes_tools(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("praval.model_runtime._sleep", lambda _: None)

    async def _no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("praval.model_runtime._async_sleep", _no_sleep)

    tool_runs: List[str] = []
    round1_attempts = 0

    class _RetryBeforeDeltaProvider:
        provider_name = "retry-test"
        capabilities = ProviderCapabilities(
            tools=True, streaming=True, native_streaming=True
        )

        def stream(
            self, request: ModelRequest, tools: Any = None
        ) -> Iterator[ModelEvent]:
            yield ModelEvent(
                type="tool_call_delta",
                metadata={
                    "delta": [
                        {
                            "index": 0,
                            "id": "t1",
                            "type": "function",
                            "function": {"name": "ping", "arguments": "{}"},
                        }
                    ]
                },
            )
            yield ModelEvent(type="final", response=ModelResponse(content=""))

        def stream_continue_with_tool_results(
            self, request: ModelRequest, response: ModelResponse, results: Any
        ) -> Iterator[ModelEvent]:
            nonlocal round1_attempts
            round1_attempts += 1
            if round1_attempts == 1:
                raise ProviderUnavailableError("transient before delta")
            yield ModelEvent(type="delta", delta="recovered")
            yield ModelEvent(type="final", response=ModelResponse(content="recovered"))

        async def astream(
            self, request: ModelRequest, tools: Any = None
        ) -> AsyncIterator[ModelEvent]:
            for ev in self.stream(request, tools):
                yield ev

        async def astream_continue_with_tool_results(
            self, request: ModelRequest, response: ModelResponse, results: Any
        ) -> AsyncIterator[ModelEvent]:
            for ev in self.stream_continue_with_tool_results(
                request, response, results
            ):
                yield ev

    def ping() -> str:
        tool_runs.append("ping")
        return "pong"

    runtime = ModelRuntime(
        provider=_RetryBeforeDeltaProvider(),
        provider_name="retry-test",
        config=AgentConfig(provider="retry-test", model="m1", retries=2),
    )
    tool_list = [{"function": ping, "description": "Ping"}]
    if mode == "stream":
        events = list(
            runtime.stream(
                messages=[{"role": "user", "content": "go"}], tools=tool_list
            )
        )
    else:

        async def _collect() -> List[ModelEvent]:
            return [
                e
                async for e in runtime.astream(
                    messages=[{"role": "user", "content": "go"}], tools=tool_list
                )
            ]

        events = asyncio.run(_collect())

    assert round1_attempts == 2
    assert tool_runs == ["ping"]  # Tool was NOT re-executed on round 1 retry!
    assert events[-1].type == "final"
    assert events[-1].response is not None
    assert events[-1].response.content == "recovered"


@pytest.mark.parametrize("mode", ["stream", "astream"])
@pytest.mark.parametrize("delta_kind", ["delta", "reasoning_delta"])
def test_no_retry_after_first_delta_or_reasoning_delta(
    mode: str, delta_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("praval.model_runtime._sleep", lambda _: None)

    async def _no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("praval.model_runtime._async_sleep", _no_sleep)

    attempts = 0

    class _MidstreamFailProvider:
        provider_name = "mid-fail"
        capabilities = ProviderCapabilities(
            tools=True, streaming=True, native_streaming=True
        )

        def stream(
            self, request: ModelRequest, tools: Any = None
        ) -> Iterator[ModelEvent]:
            nonlocal attempts
            attempts += 1
            yield ModelEvent(type=delta_kind, delta="already visible")
            raise ProviderUnavailableError("dropped mid-stream")

        async def astream(
            self, request: ModelRequest, tools: Any = None
        ) -> AsyncIterator[ModelEvent]:
            for ev in self.stream(request, tools):
                yield ev

    def noop() -> str:
        return "ok"

    runtime = ModelRuntime(
        provider=_MidstreamFailProvider(),
        provider_name="mid-fail",
        config=AgentConfig(provider="mid-fail", model="m1", retries=3),
    )
    tool_list = [{"function": noop, "description": "Noop"}]
    seen: List[ModelEvent] = []

    with pytest.raises(ProviderUnavailableError, match="dropped mid-stream"):
        if mode == "stream":
            for ev in runtime.stream(
                messages=[{"role": "user", "content": "hi"}], tools=tool_list
            ):
                seen.append(ev)
        else:

            async def _collect() -> None:
                async for ev in runtime.astream(
                    messages=[{"role": "user", "content": "hi"}], tools=tool_list
                ):
                    seen.append(ev)

            asyncio.run(_collect())

    # Must NOT retry once visible text or reasoning delta reached consumer
    assert attempts == 1
    assert [e.delta for e in seen if e.type == delta_kind] == ["already visible"]


# ---------------------------------------------------------------------------
# 6. ToolRoundLimitError, Structured Output validation, HITL, Spans, Parallel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["stream", "astream"])
def test_stream_raises_tool_round_limit_error(mode: str) -> None:
    class _EndlessStreamProvider:
        provider_name = "endless"
        capabilities = ProviderCapabilities(
            tools=True, streaming=True, native_streaming=True
        )

        def stream(
            self, request: ModelRequest, tools: Any = None
        ) -> Iterator[ModelEvent]:
            yield ModelEvent(
                type="final",
                response=ModelResponse(
                    tool_calls=[ToolCall(id="loop", name="ping", arguments={})]
                ),
            )

        async def astream(
            self, request: ModelRequest, tools: Any = None
        ) -> AsyncIterator[ModelEvent]:
            for ev in self.stream(request, tools):
                yield ev

    def ping() -> str:
        return "pong"

    runtime = ModelRuntime(
        provider=_EndlessStreamProvider(),
        provider_name="endless",
        config=AgentConfig(provider="endless", model="m1", max_tool_rounds=2),
    )
    tool_list = [{"function": ping, "description": "Ping"}]

    with pytest.raises(ToolRoundLimitError) as exc_info:
        if mode == "stream":
            list(
                runtime.stream(
                    messages=[{"role": "user", "content": "loop"}], tools=tool_list
                )
            )
        else:

            async def _collect() -> None:
                _ = [
                    e
                    async for e in runtime.astream(
                        messages=[{"role": "user", "content": "loop"}], tools=tool_list
                    )
                ]

            asyncio.run(_collect())

    assert exc_info.value.limit == 2
    assert exc_info.value.provider == "endless"


def test_stream_validates_structured_output_before_emitting_final() -> None:
    provider = _make_openai_provider(model="gpt-4o-mini")
    round0 = [
        _sdk_chunk(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=0,
                    id="c1",
                    type="function",
                    function=ChoiceDeltaToolCallFunction(name="get_id", arguments="{}"),
                )
            ],
            finish_reason="tool_calls",
        )
    ]
    round1 = [_sdk_chunk(content="not valid json", finish_reason="stop")]
    idx = 0

    def fake_create(**kwargs: Any) -> Iterator[ChatCompletionChunk]:
        nonlocal idx
        idx += 1
        return iter(round0 if idx == 1 else round1)

    provider.client.chat.completions.create.side_effect = fake_create

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent("schema_stream", provider="openai", model="gpt-4o-mini")

    @ag.tool
    def get_id() -> str:
        """Return an id."""
        return "42"

    schema = StructuredOutputConfig(
        schema={"type": "object", "properties": {"id": {"type": "string"}}},
        validate_locally=True,
    )
    seen: List[ModelEvent] = []
    with pytest.raises(ProviderInvalidResponseError):
        for ev in ag.stream("get json", response_schema=schema):
            seen.append(ev)

    assert not any(e.type == "final" for e in seen)
    assert ag.conversation_history[-1]["role"] == "user"


def test_stream_hitl_interrupt_and_resume_parity(tmp_path: Any) -> None:
    provider = _make_openai_provider(model="gpt-4o-mini")
    db_path = str(tmp_path / "hitl_stream.db")
    executed: List[str] = []

    round0 = [
        _sdk_chunk(content="Preparing action..."),
        _sdk_chunk(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=0,
                    id="call_del_1",
                    type="function",
                    function=ChoiceDeltaToolCallFunction(
                        name="delete_item", arguments='{"item": "old"}'
                    ),
                )
            ],
            finish_reason="tool_calls",
        ),
    ]
    resume_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(
                    role="assistant", content="Deleted old.", tool_calls=None
                ),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=15, completion_tokens=5, total_tokens=20),
    )

    def fake_create(**kwargs: Any) -> Any:
        if kwargs.get("stream"):
            return iter(round0)
        return resume_resp

    provider.client.chat.completions.create.side_effect = fake_create

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "hitl_stream_agent",
            provider="openai",
            model="gpt-4o-mini",
            hitl_enabled=True,
            hitl_db_path=db_path,
            persist_state=False,
        )

    def delete_item(item: str) -> str:
        """Delete an item."""
        executed.append(item)
        return f"deleted:{item}"

    ag.tools["delete_item"] = {
        "function": delete_item,
        "description": "Delete an item.",
        "parameters": {"item": {"type": "str", "required": True}},
        "requires_approval": True,
        "risk_level": "high",
    }

    with pytest.raises(InterventionRequired) as pause:
        list(ag.stream("delete old"))

    assert executed == []
    ag.approve_intervention(pause.value.intervention_id, reviewer="tester")
    resumed = ag.resume_run(pause.value.run_id)
    assert resumed == "Deleted old."
    assert executed == ["old"]


def test_stream_creates_span_per_round_with_round_index() -> None:
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    test_tracer = tracer_provider.get_tracer("praval.test")

    provider = _make_openai_provider(model="gpt-4o-mini")
    round0 = [
        _sdk_chunk(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=0,
                    id="c_span",
                    type="function",
                    function=ChoiceDeltaToolCallFunction(name="step", arguments="{}"),
                )
            ],
            finish_reason="tool_calls",
        )
    ]
    round1 = [_sdk_chunk(content="finished", finish_reason="stop")]
    idx = 0

    def fake_create(**kwargs: Any) -> Iterator[ChatCompletionChunk]:
        nonlocal idx
        idx += 1
        return iter(round0 if idx == 1 else round1)

    provider.client.chat.completions.create.side_effect = fake_create

    with (
        patch(
            "praval.core.agent.ProviderFactory.create_provider", return_value=provider
        ),
        patch("praval.runtime_observation._get_tracer", return_value=test_tracer),
    ):
        ag = Agent(
            "span_stream_agent",
            provider="openai",
            model="gpt-4o-mini",
            persist_state=False,
        )

        @ag.tool
        def step() -> str:
            """One step."""
            return "ok"

        events = list(ag.stream("run span test"))

    assert events[-1].response is not None
    assert events[-1].response.content == "finished"

    spans = exporter.get_finished_spans()
    provider_spans = [s for s in spans if s.name.startswith("provider.")]
    assert [s.name for s in provider_spans] == ["provider.stream", "provider.continue"]
    assert [s.attributes.get("praval.round_index") for s in provider_spans] == [0, 1]


def test_parallel_tools_and_error_tool_result_metadata_in_native_stream() -> None:
    provider = _make_openai_provider(model="gpt-4o-mini")
    round0 = [
        _sdk_chunk(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=0,
                    id="p1",
                    type="function",
                    function=ChoiceDeltaToolCallFunction(
                        name="fast_ok", arguments="{}"
                    ),
                ),
                ChoiceDeltaToolCall(
                    index=1,
                    id="p2",
                    type="function",
                    function=ChoiceDeltaToolCallFunction(
                        name="fast_err", arguments="{}"
                    ),
                ),
            ],
            finish_reason="tool_calls",
        )
    ]
    round1 = [_sdk_chunk(content="handled both", finish_reason="stop")]
    idx = 0

    def fake_create(**kwargs: Any) -> Iterator[ChatCompletionChunk]:
        nonlocal idx
        idx += 1
        return iter(round0 if idx == 1 else round1)

    provider.client.chat.completions.create.side_effect = fake_create

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "parallel_stream_agent",
            provider="openai",
            model="gpt-4o-mini",
            persist_state=False,
        )

    barrier = threading.Barrier(2, timeout=2.0)

    @ag.tool(parallel_safe=True)
    def fast_ok() -> str:
        """Concurrent ok tool."""
        barrier.wait()
        return "x" * 300

    @ag.tool(parallel_safe=True)
    def fast_err() -> str:
        """Concurrent failing tool."""
        barrier.wait()
        raise RuntimeError("boom")

    events = list(ag.stream("run parallel"))
    tool_results = [e for e in events if e.type == "tool_result"]
    assert len(tool_results) == 2

    ok_ev, err_ev = tool_results
    assert ok_ev.metadata["name"] == "fast_ok"
    assert ok_ev.metadata["tool_call_id"] == "p1"
    assert ok_ev.metadata["ok"] is True
    assert ok_ev.metadata["is_error"] is False
    assert ok_ev.metadata["duration_ms"] >= 0.0
    assert len(ok_ev.metadata["summary"]) <= 200
    assert ok_ev.metadata["summary"].endswith("...")

    assert err_ev.metadata["name"] == "fast_err"
    assert err_ev.metadata["tool_call_id"] == "p2"
    assert err_ev.metadata["ok"] is False
    assert err_ev.metadata["is_error"] is True
    assert "boom" in err_ev.metadata["summary"]


# ---------------------------------------------------------------------------
# 7. Provider-specific native streaming tool loops (Responses, Anthropic,
#    Gemini, Ollama native) + _stream_helpers edge cases
# ---------------------------------------------------------------------------


def test_stream_helpers_edge_cases() -> None:
    splitter = ThinkTagSplitter()
    assert splitter.feed("") == []
    assert splitter.feed("a < b") == [("text", "a < b")]
    assert splitter.feed("end<") == [("text", "end")]
    assert splitter.flush() == [("text", "<")]

    assembler = ToolCallDeltaAssembler()
    assembler.feed(None)
    assembler.feed(123)
    assembler.feed(
        {
            "index": 0,
            "id": "single-1",
            "name": "fn_a",
            "arguments": {"k": "v"},
        }
    )
    assembler.feed(
        [
            None,
            {
                "index": 1,
                "function": {"name": "fn_bad_json", "arguments": "{not-json"},
            },
            {
                "index": 2,
                "function": {"name": "fn_list_json", "arguments": "[1, 2]"},
            },
        ]
    )
    calls = assembler.to_tool_calls()
    assert [c.id for c in calls] == ["single-1", "call_1", "call_2"]
    assert calls[0].arguments == {"k": "v"}
    assert calls[1].arguments == {"raw": "{not-json"}
    assert calls[2].arguments == {"raw": [1, 2]}


def test_openai_responses_sync_and_async_streaming_with_tools_and_reasoning() -> None:
    provider = _make_openai_provider(model="gpt-5.4-mini")

    round0_events = [
        {"type": "response.reasoning_summary_text.delta", "delta": "thinking..."},
        {"type": "response.output_text.delta", "delta": "calling tool"},
        {"type": "response.function_call_arguments.delta", "delta": '{"x": 1}'},
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "call_id": "fc_1",
                "name": "inc",
                "arguments": '{"x": 1}',
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_r0",
                "output_text": "calling tool",
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "fc_1",
                        "name": "inc",
                        "arguments": '{"x": 1}',
                    }
                ],
                "usage": {"input_tokens": 5, "output_tokens": 4, "total_tokens": 9},
            },
        },
    ]
    round1_events = [
        {"type": "response.output_text.delta", "delta": "answer is 2"},
        {
            "type": "response.completed",
            "response": {
                "id": "resp_r1",
                "output_text": "answer is 2",
                "output": [],
                "usage": {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11},
            },
        },
    ]

    sync_calls = 0

    def fake_resp_create(**kwargs: Any) -> Iterator[Any]:
        nonlocal sync_calls
        sync_calls += 1
        return iter(round0_events if sync_calls == 1 else round1_events)

    async_calls = 0

    async def fake_aresp_create(**kwargs: Any) -> _AsyncChunkStream:
        nonlocal async_calls
        async_calls += 1
        return _AsyncChunkStream(round0_events if async_calls == 1 else round1_events)

    provider.client.responses.create.side_effect = fake_resp_create
    provider.async_client.responses.create.side_effect = fake_aresp_create

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "responses_stream_agent",
            provider="openai",
            model="gpt-5.4-mini",
            config={"provider_options": {"endpoint": "responses"}},
            persist_state=False,
        )

    @ag.tool
    def inc(x: int) -> str:
        """Increment x."""
        return str(x + 1)

    sync_events = list(ag.stream("inc 1"))
    assert any(
        e.type == "reasoning_delta" and e.delta == "thinking..." for e in sync_events
    )
    assert sync_events[-1].type == "final"
    assert sync_events[-1].response is not None
    assert sync_events[-1].response.content == "answer is 2"
    assert sync_events[-1].usage is not None
    assert sync_events[-1].usage.total_tokens == 20

    async def _run_async() -> List[ModelEvent]:
        return [e async for e in ag.astream("inc 1 async")]

    async_events = asyncio.run(_run_async())
    assert any(
        e.type == "reasoning_delta" and e.delta == "thinking..." for e in async_events
    )
    assert async_events[-1].response is not None
    assert async_events[-1].response.content == "answer is 2"
    assert async_events[-1].usage is not None
    assert async_events[-1].usage.total_tokens == 20


def test_anthropic_sync_and_async_streaming_tool_loop_context_and_create() -> None:
    from praval.providers.anthropic import AnthropicProvider

    class _FakeContextStream:
        def __init__(self, events: List[Dict[str, Any]], final_msg: Any) -> None:
            self._events = events
            self._final_msg = final_msg

        def __enter__(self) -> "_FakeContextStream":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def __iter__(self) -> Iterator[Dict[str, Any]]:
            return iter(self._events)

        def get_final_message(self) -> Any:
            return self._final_msg

        async def __aenter__(self) -> "_FakeContextStream":
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def __aiter__(self) -> AsyncIterator[Dict[str, Any]]:
            for ev in self._events:
                yield ev

        async def aget_final(self) -> Any:
            return self._final_msg

    r0_events = [
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "pondering"},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "Checking..."},
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": '{"city": "NYC"}'},
        },
    ]
    r0_final = SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking="pondering", signature="sig1"),
            SimpleNamespace(type="text", text="Checking..."),
            SimpleNamespace(
                type="tool_use", id="tu_1", name="city_info", input={"city": "NYC"}
            ),
        ],
        stop_reason="tool_use",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )
    r1_events = [
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "NYC is clear."},
        }
    ]
    r1_final = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="NYC is clear.")],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=15, output_tokens=6),
    )

    provider = AnthropicProvider.__new__(AnthropicProvider)
    provider.config = AgentConfig(provider="anthropic", model="claude-sonnet-5")
    calls = 0

    def fake_stream(**kwargs: Any) -> _FakeContextStream:
        nonlocal calls
        calls += 1
        return (
            _FakeContextStream(r0_events, r0_final)
            if calls == 1
            else _FakeContextStream(r1_events, r1_final)
        )

    provider.client = SimpleNamespace(
        messages=SimpleNamespace(stream=fake_stream, create=MagicMock())
    )
    provider._initial_client = provider.client
    provider.async_client = None
    provider._initial_async_client = None

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "anth_stream_agent",
            provider="anthropic",
            model="claude-sonnet-5",
            persist_state=False,
        )

    @ag.tool
    def city_info(city: str) -> str:
        """Return city weather."""
        return f"{city}:clear"

    events = list(ag.stream("NYC?"))
    assert any(e.type == "reasoning_delta" and e.delta == "pondering" for e in events)
    assert events[-1].response is not None
    assert events[-1].response.content == "NYC is clear."
    assert events[-1].usage is not None
    assert events[-1].usage.total_tokens == 36

    # Now exercise AsyncAnthropic messages.create(stream=True) path natively
    async_calls = 0
    r0_create = [
        {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 4, "output_tokens": 0}},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "async-think"},
        },
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "tu_a1",
                "name": "city_info",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"city": "LA"}'},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"input_tokens": 4, "output_tokens": 3},
        },
    ]
    r1_create = [
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "LA is clear."},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"input_tokens": 6, "output_tokens": 4},
        },
    ]

    async def fake_acreate(**kwargs: Any) -> _AsyncChunkStream:
        nonlocal async_calls
        async_calls += 1
        return _AsyncChunkStream(r0_create if async_calls == 1 else r1_create)

    provider.async_client = SimpleNamespace(
        messages=SimpleNamespace(stream=None, create=fake_acreate)
    )

    async def _run_async() -> List[ModelEvent]:
        return [e async for e in ag.astream("LA?")]

    aevents = asyncio.run(_run_async())
    assert any(
        e.type == "reasoning_delta" and e.delta == "async-think" for e in aevents
    )
    assert aevents[-1].response is not None
    assert aevents[-1].response.content == "LA is clear."


def test_gemini_and_ollama_native_streaming_tool_loops() -> None:
    from praval.providers.gemini import GeminiProvider
    from praval.providers.ollama_native import OllamaNativeProvider

    # --- Gemini async streaming tool loop ---
    gem = GeminiProvider(
        AgentConfig(provider="gemini", model="gemini-3.5-flash", base_url="http://test")
    )
    gem._async_session = object()  # activate native async branch
    gem_round = 0

    async def fake_apost_stream(
        method: str, payload: Dict[str, Any], *, timeout: Any = None
    ) -> AsyncIterator[Dict[str, Any]]:
        nonlocal gem_round
        gem_round += 1
        if gem_round == 1:
            yield {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "gem thinking", "thought": True},
                                {
                                    "functionCall": {
                                        "id": "gcall-1",
                                        "name": "echo",
                                        "args": {"v": "hi"},
                                    }
                                },
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 5,
                    "candidatesTokenCount": 3,
                    "totalTokenCount": 8,
                },
            }
        else:
            yield {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "gem done"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 7,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 9,
                },
            }

    gem._apost_stream = fake_apost_stream  # type: ignore[method-assign]

    with patch("praval.core.agent.ProviderFactory.create_provider", return_value=gem):
        ag_gem = Agent(
            "gem_stream",
            provider="gemini",
            model="gemini-3.5-flash",
            persist_state=False,
        )

    @ag_gem.tool
    def echo(v: str) -> str:
        """Echo v."""
        return v

    gem_events = asyncio.run(_collect_async(ag_gem.astream("say hi")))
    assert any(
        e.type == "reasoning_delta" and e.delta == "gem thinking" for e in gem_events
    )
    assert gem_events[-1].response is not None
    assert gem_events[-1].response.content == "gem done"
    assert gem_events[-1].usage is not None
    assert gem_events[-1].usage.total_tokens == 17

    # --- Ollama native sync + async streaming tool loop ---
    ollama = OllamaNativeProvider(
        SimpleNamespace(model="qwen3.5:2b", timeout=30, max_tokens=512)
    )
    ollama_sync_calls = 0

    def fake_ollama_stream(
        base_url: str, path: str, *, headers: Any, timeout: float, payload: Any
    ) -> Iterator[Dict[str, Any]]:
        nonlocal ollama_sync_calls
        ollama_sync_calls += 1
        if ollama_sync_calls == 1:
            yield {
                "message": {
                    "role": "assistant",
                    "thinking": "ollama thought",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "oc1",
                            "function": {"name": "echo", "arguments": {"v": "ok"}},
                        }
                    ],
                },
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 6,
                "eval_count": 4,
            }
        else:
            yield {
                "message": {"role": "assistant", "content": "ollama final"},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 8,
                "eval_count": 3,
            }

    ollama_async_calls = 0

    async def fake_aollama_stream(
        base_url: str, path: str, *, payload: Any, timeout: float
    ) -> AsyncIterator[Dict[str, Any]]:
        nonlocal ollama_async_calls
        ollama_async_calls += 1
        if ollama_async_calls == 1:
            yield {
                "message": {
                    "role": "assistant",
                    "content": "<think>inline ollama</think>",
                    "tool_calls": [
                        {
                            "id": "oc2",
                            "function": {"name": "echo", "arguments": {"v": "a"}},
                        }
                    ],
                },
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 5,
                "eval_count": 3,
            }
        else:
            yield {
                "message": {"role": "assistant", "content": "ollama async final"},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 7,
                "eval_count": 2,
            }

    with (
        patch("praval.core.agent.ProviderFactory.create_provider", return_value=ollama),
        patch(
            "praval.providers.ollama_native._fetch_ollama_native_stream",
            side_effect=fake_ollama_stream,
        ),
        patch(
            "praval.providers.ollama_native._afetch_ollama_native_stream",
            side_effect=fake_aollama_stream,
        ),
    ):
        ag_ol = Agent(
            "ollama_stream",
            provider="ollama-native",
            model="qwen3.5:2b",
            config={"provider_options": {"context_tokens": 4096}},
            persist_state=False,
        )

        @ag_ol.tool
        def echo(v: str) -> str:  # noqa: F811
            """Echo v."""
            return v

        ol_sync_events = list(ag_ol.stream("run ollama sync"))
        assert any(
            e.type == "reasoning_delta" and e.delta == "ollama thought"
            for e in ol_sync_events
        )
        assert ol_sync_events[-1].response is not None
        assert ol_sync_events[-1].response.content == "ollama final"

        ol_async_events = asyncio.run(_collect_async(ag_ol.astream("run ollama async")))
        assert any(
            e.type == "reasoning_delta" and e.delta == "inline ollama"
            for e in ol_async_events
        )
        assert ol_async_events[-1].response is not None
        assert ol_async_events[-1].response.content == "ollama async final"


async def _collect_async(gen: AsyncIterator[ModelEvent]) -> List[ModelEvent]:
    return [e async for e in gen]
