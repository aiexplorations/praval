"""TDD tests for v0.8.5 WP10: reasoning text, early stop, opt-out, budget forcing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest.mock import MagicMock, patch

from praval import Agent, BudgetForcingConfig
from praval.models import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    Usage,
)
from praval.providers.anthropic import AnthropicProvider
from praval.providers.gemini import GeminiProvider
from praval.providers.ollama_native import OllamaNativeProvider
from praval.providers.openai_compatible import OpenAICompatibleProvider


def _make_local_provider() -> OpenAICompatibleProvider:
    cfg = SimpleNamespace(
        provider="openai-compatible",
        model="Qwen3.5-2B-MLX-4bit",
        base_url="http://localhost:8000/v1",
        max_tokens=1024,
        temperature=0.0,
        timeout=30,
    )
    return OpenAICompatibleProvider(cfg)


def test_openai_compatible_extracts_reasoning_content_and_reasoning_field() -> None:
    provider = _make_local_provider()
    provider.client = MagicMock()

    # 1. reasoning_content (oMLX / vLLM / DeepSeek)
    provider.client.chat.completions.create.return_value = SimpleNamespace(
        id="c1",
        model="Qwen3.5-2B-MLX-4bit",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(
                    role="assistant",
                    content="42",
                    reasoning_content="step 1 -> step 2",
                    tool_calls=None,
                ),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
    )
    req = ModelRequest(
        provider="openai-compatible",
        model="Qwen3.5-2B-MLX-4bit",
        messages=[ModelMessage(role="user", content="answer?")],
    )
    r1 = provider.invoke(req)
    assert r1.content == "42"
    assert r1.reasoning == "step 1 -> step 2"
    assert r1.truncated is False
    assert r1.metadata.get("reasoning_kind") == "full"

    # 2. reasoning field (OpenRouter / Ollama /v1)
    provider.client.chat.completions.create.return_value = SimpleNamespace(
        id="c2",
        model="Qwen3.5-2B-MLX-4bit",
        choices=[
            SimpleNamespace(
                finish_reason="length",
                message=SimpleNamespace(
                    role="assistant",
                    content="partial",
                    reasoning="thinking trace",
                    tool_calls=None,
                ),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
    )
    r2 = provider.invoke(req)
    assert r2.reasoning == "thinking trace"
    assert r2.truncated is True

    # 3. Neither present -> None
    provider.client.chat.completions.create.return_value = SimpleNamespace(
        id="c3",
        model="Qwen3.5-2B-MLX-4bit",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(
                    role="assistant", content="plain", tool_calls=None
                ),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=5, completion_tokens=5, total_tokens=10),
    )
    r3 = provider.invoke(req)
    assert r3.reasoning is None
    assert r3.truncated is False


@patch("praval.providers.ollama_native._fetch_ollama_native")
def test_ollama_native_anthropic_and_gemini_extract_reasoning(mock_fetch: Any) -> None:
    # Ollama native: message.thinking
    mock_fetch.return_value = {
        "model": "qwen3.5:2b",
        "message": {
            "role": "assistant",
            "content": "done",
            "thinking": "ollama thought process",
        },
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 10,
        "eval_count": 15,
    }
    ollama = OllamaNativeProvider(SimpleNamespace(model="qwen3.5:2b", timeout=30))
    ro = ollama.invoke(
        ModelRequest(
            provider="ollama-native",
            model="qwen3.5:2b",
            messages=[ModelMessage(role="user", content="hi")],
            provider_options={"context_tokens": 4096},
        )
    )
    assert ro.reasoning == "ollama thought process"
    assert ro.truncated is False

    # Anthropic: thinking + redacted_thinking blocks
    anth = AnthropicProvider.__new__(AnthropicProvider)
    anth.config = SimpleNamespace(model="claude-sonnet-5-5", max_tokens=1000)
    anth_raw = SimpleNamespace(
        id="msg_1",
        model="claude-sonnet-5-5",
        stop_reason="max_tokens",
        content=[
            SimpleNamespace(type="thinking", thinking="first thought"),
            SimpleNamespace(type="redacted_thinking", data="ENCRYPTED"),
            SimpleNamespace(type="text", text="final answer"),
        ],
        usage=SimpleNamespace(input_tokens=10, output_tokens=20),
    )
    ra = anth._model_response_from_anthropic(anth_raw, "claude-sonnet-5-5")
    assert ra.content == "final answer"
    assert ra.reasoning == "first thought"
    assert ra.metadata.get("reasoning_redacted") is True
    assert ra.truncated is True

    # Gemini: thought=True parts
    gem = GeminiProvider.__new__(GeminiProvider)
    gem.config = SimpleNamespace(model="gemini-2.5-flash")
    gem_raw = {
        "candidates": [
            {
                "finishReason": "MAX_TOKENS",
                "content": {
                    "parts": [
                        {"text": "gemini thought", "thought": True},
                        {"text": "gemini answer"},
                    ]
                },
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 10,
            "candidatesTokenCount": 15,
            "thoughtsTokenCount": 5,
            "totalTokenCount": 30,
        },
    }
    rg = gem._model_response_from_gemini(gem_raw, "gemini-2.5-flash")
    assert rg.content == "gemini answer"
    assert rg.reasoning == "gemini thought"
    assert rg.truncated is True


def test_stream_interleaved_reasoning_delta_gate_and_history_parity() -> None:
    class _FakeStream:
        def __init__(self, chunks: List[Any]) -> None:
            self._chunks = list(chunks)
            self.closed = False

        def __iter__(self) -> Iterator[Any]:
            return iter(self._chunks)

        def close(self) -> None:
            self.closed = True

    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning_content="think 1 "),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning_content="think 2"),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="answer ", reasoning_content=None),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content="ok", reasoning_content=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=10, completion_tokens=12, total_tokens=22
            ),
        ),
    ]

    provider = _make_local_provider()
    provider.client = MagicMock()
    provider.client.chat.completions.create.side_effect = lambda **kw: _FakeStream(
        chunks
    )

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "stream_reason",
            provider="openai-compatible",
            model="Qwen3.5-2B-MLX-4bit",
            config={"base_url": "http://localhost:8000/v1", "retries": 0},
            persist_state=False,
        )

    # Default: reasoning_delta ON
    events = list(ag.stream("question"))
    r_deltas = [e.delta for e in events if e.type == "reasoning_delta"]
    c_deltas = [e.delta for e in events if e.type == "delta"]
    final = [e for e in events if e.type == "final"][-1]
    assert r_deltas == ["think 1 ", "think 2"]
    assert c_deltas == ["answer ", "ok"]
    assert final.response is not None
    assert final.response.content == "answer ok"
    assert final.response.reasoning == "think 1 think 2"
    # Reasoning never enters conversation_history
    assert ag.conversation_history == [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer ok"},
    ]

    # Gate OFF: no reasoning_delta events, but final.response.reasoning still set
    events_off = list(ag.stream("q2", stream_options={"reasoning": False}))
    assert [e for e in events_off if e.type == "reasoning_delta"] == []
    final_off = [e for e in events_off if e.type == "final"][-1]
    assert final_off.response is not None
    assert final_off.response.reasoning == "think 1 think 2"


def test_early_stream_stop_closes_sdk_stream_and_records_cancelled() -> None:
    created_streams: List[Any] = []

    class _ClosableStream:
        def __init__(self) -> None:
            self.closed = False
            self._idx = 0
            created_streams.append(self)

        def __iter__(self) -> "_ClosableStream":
            return self

        def __next__(self) -> Any:
            self._idx += 1
            if self._idx > 20:
                raise StopIteration
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None, reasoning_content=f"loop {self._idx} "
                        ),
                        finish_reason=None,
                    )
                ],
                usage=None,
            )

        def close(self) -> None:
            self.closed = True

    provider = _make_local_provider()
    provider.client = MagicMock()
    provider.client.chat.completions.create.side_effect = lambda **kw: _ClosableStream()

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "early_stop",
            provider="openai-compatible",
            model="Qwen3.5-2B-MLX-4bit",
            config={"base_url": "http://localhost:8000/v1", "retries": 0},
            persist_state=False,
        )

    stream = ag.stream("solve puzzle")
    seen_r = 0
    for ev in stream:
        if ev.type == "reasoning_delta":
            seen_r += 1
            if seen_r == 3:
                stream.close()
                break

    assert len(created_streams) == 1
    assert created_streams[0].closed is True
    assert ag.usage.totals.cancelled_calls == 1
    assert ag.usage.calls[-1].status == "cancelled"
    # Only the user turn remains in history
    assert ag.conversation_history == [{"role": "user", "content": "solve puzzle"}]


def test_empty_reply_retry_opt_out_and_budget_forcing_in_pursue() -> None:
    # 1. Opt-out: empty_reply_retry=False returns cut response as-is with 1 call
    provider = _make_local_provider()
    seen_calls: List[Dict[str, Any]] = []

    def _create(**kwargs: Any) -> Any:
        seen_calls.append(dict(kwargs))
        return SimpleNamespace(
            id="cut-1",
            model="Qwen3.5-2B-MLX-4bit",
            choices=[
                SimpleNamespace(
                    finish_reason="length",
                    message=SimpleNamespace(
                        role="assistant",
                        content="",
                        reasoning_content="almost solved: the answer is 42",
                        tool_calls=None,
                    ),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=50,
                completion_tokens=1024,
                total_tokens=1074,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=1024),
            ),
        )

    provider.client = MagicMock()
    provider.client.chat.completions.create.side_effect = _create
    req = ModelRequest(
        provider="openai-compatible",
        model="Qwen3.5-2B-MLX-4bit",
        messages=[ModelMessage(role="user", content="solve")],
        provider_options={"empty_reply_retry": False},
    )
    resp = provider.invoke(req)
    assert len(seen_calls) == 1
    assert resp.content == ""
    assert resp.truncated is True
    assert resp.reasoning == "almost solved: the answer is 42"

    # 2. Native budget forcing in pursue(): cut thinking -> forced answer call -> pass
    class _CutThenForceProvider:
        capabilities = ProviderCapabilities(chat=True)

        def __init__(self) -> None:
            self.requests: List[ModelRequest] = []

        def invoke(self, request: ModelRequest) -> ModelResponse:
            self.requests.append(request.model_copy(deep=True))
            if len(self.requests) == 1:
                return ModelResponse(
                    content="",
                    reasoning="I found the solution: 42, now verifying...",
                    provider="openai-compatible",
                    model="Qwen3.5-2B-MLX-4bit",
                    finish_reason="length",
                    truncated=True,
                    usage=Usage(
                        input_tokens=50,
                        output_tokens=1024,
                        reasoning_tokens=1024,
                        total_tokens=1074,
                    ),
                )
            return ModelResponse(
                content="ANSWER: 42",
                provider="openai-compatible",
                model="Qwen3.5-2B-MLX-4bit",
                finish_reason="stop",
                usage=Usage(input_tokens=120, output_tokens=10, total_tokens=130),
            )

    bf_provider = _CutThenForceProvider()
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=bf_provider
    ):
        ag = Agent(
            "pursue_bf",
            provider="openai-compatible",
            model="Qwen3.5-2B-MLX-4bit",
            config={"base_url": "http://localhost:8000/v1", "retries": 0},
            persist_state=False,
        )

    res = ag.pursue(
        "Compute the answer",
        check=lambda r, c: r == "ANSWER: 42",
        max_attempts=2,
        budget_forcing=BudgetForcingConfig(answer_max_tokens=256),
    )
    assert res.passed is True
    assert res.stopped_by == "passed"
    assert res.answer == "ANSWER: 42"
    assert len(res.attempts) == 1
    assert len(bf_provider.requests) == 2
    assert res.usage.total_tokens == 1074 + 130
    assert "I found the solution: 42" in str(
        bf_provider.requests[1].messages[-1].content
    )
    assert bf_provider.requests[1].max_output_tokens == 256
    assert (
        bf_provider.requests[1]
        .provider_options.get("extra_body", {})
        .get("chat_template_kwargs", {})
        .get("enable_thinking")
        is False
    )


def test_astream_early_stop_with_aclose_records_cancelled() -> None:
    closed = {"flag": False}

    class _FakeAsyncStream:
        def __aiter__(self) -> "_FakeAsyncStream":
            self._n = 0
            return self

        async def __anext__(self) -> Any:
            self._n += 1
            if self._n > 20:
                raise StopAsyncIteration
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=None, reasoning_content=f"r{self._n} "
                        ),
                        finish_reason=None,
                    )
                ],
                usage=None,
            )

        async def aclose(self) -> None:
            closed["flag"] = True

    provider = _make_local_provider()
    fake_async = MagicMock()

    async def _acreate(**kwargs: Any) -> Any:
        return _FakeAsyncStream()

    fake_async.chat.completions.create = _acreate
    provider.async_client = fake_async
    provider._initial_async_client = fake_async
    provider._use_native_async = lambda: True  # type: ignore[method-assign]

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "async_early_stop",
            provider="openai-compatible",
            model="Qwen3.5-2B-MLX-4bit",
            config={"base_url": "http://localhost:8000/v1", "retries": 0},
            persist_state=False,
        )

    async def _run() -> None:
        stream = ag.astream("solve async")
        count = 0
        async for ev in stream:
            if ev.type == "reasoning_delta":
                count += 1
                if count == 2:
                    await stream.aclose()
                    break

    asyncio.run(_run())
    assert closed["flag"] is True
    assert ag.usage.totals.cancelled_calls == 1
    assert ag.conversation_history == [{"role": "user", "content": "solve async"}]
