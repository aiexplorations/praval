"""TDD tests for v0.8.5 WP2: native async providers and clean cancellation."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List
from unittest.mock import patch

import pytest

from praval import Agent
from praval.core.agent import AgentConfig
from praval.core.exceptions import ProviderRateLimitError
from praval.metering import UsageMeter
from praval.models import (
    ModelEvent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ToolCall,
    ToolResult,
    Usage,
)
from praval.providers.anthropic import AnthropicProvider
from praval.providers.cohere import CohereProvider
from praval.providers.gemini import GeminiProvider
from praval.providers.ollama_native import OllamaNativeProvider
from praval.providers.openai import OpenAIProvider
from praval.providers.openai_compatible import OpenAICompatibleProvider

# ---------------------------------------------------------------------------
# 1. Native async provider execution on the event loop thread
# ---------------------------------------------------------------------------


def test_openai_provider_ainvoke_and_astream_run_natively_on_event_loop() -> None:
    loop_threads: List[int] = []

    async def _fake_create(**kwargs: Any) -> Any:
        loop_threads.append(threading.get_ident())
        if kwargs.get("stream"):

            async def _gen() -> AsyncIterator[Any]:
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="hel", tool_calls=None)
                        )
                    ],
                    usage=None,
                )
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="lo", tool_calls=None)
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=3, completion_tokens=2, total_tokens=5
                    ),
                )

            return _gen()
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="native openai", tool_calls=None)
                )
            ],
            usage=SimpleNamespace(prompt_tokens=4, completion_tokens=2, total_tokens=6),
        )

    fake_async = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create)),
        close=lambda: asyncio.sleep(0),
    )

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=SimpleNamespace()),
        patch("openai.AsyncOpenAI", return_value=fake_async),
    ):
        provider = OpenAIProvider(AgentConfig(provider="openai", model="gpt-4o-mini"))
        with patch(
            "praval.core.agent.ProviderFactory.create_provider", return_value=provider
        ):
            ag = Agent(
                "async_oai",
                provider="openai",
                model="gpt-4o-mini",
                config={"provider_options": {"endpoint": "chat.completions"}},
                persist_state=False,
            )

            async def _run() -> None:
                caller_thread = threading.get_ident()
                resp = await ag.agenerate("hi")
                assert resp.content == "native openai"
                assert loop_threads[-1] == caller_thread

                events = [e async for e in ag.astream("hi stream")]
                deltas = "".join(e.delta or "" for e in events if e.type == "delta")
                assert deltas == "hello"
                assert loop_threads[-1] == caller_thread
                await ag.aclose()

            asyncio.run(_run())


def test_openai_compatible_provider_uses_native_async_client() -> None:
    loop_threads: List[int] = []

    async def _fake_create(**kwargs: Any) -> Any:
        loop_threads.append(threading.get_ident())
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="native local", tool_calls=None)
                )
            ],
            usage=SimpleNamespace(prompt_tokens=2, completion_tokens=2, total_tokens=4),
        )

    fake_async = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create)),
        close=lambda: asyncio.sleep(0),
    )

    with (
        patch("openai.OpenAI", return_value=SimpleNamespace()),
        patch("openai.AsyncOpenAI", return_value=fake_async),
    ):
        provider = OpenAICompatibleProvider(
            AgentConfig(
                provider="openai-compatible",
                model="local-35b",
                base_url="http://localhost:8000/v1",
            )
        )
        assert hasattr(provider, "async_client")

        async def _run() -> None:
            caller_thread = threading.get_ident()
            req = ModelRequest(
                provider="openai-compatible",
                model="local-35b",
                messages=[ModelMessage(role="user", content="ping")],
            )
            resp = await provider.ainvoke(req)
            assert resp.content == "native local"
            assert loop_threads == [caller_thread]
            await provider.aclose()

        asyncio.run(_run())


def test_anthropic_provider_ainvoke_and_astream_run_natively_on_event_loop() -> None:
    loop_threads: List[int] = []

    async def _fake_create(**kwargs: Any) -> Any:
        loop_threads.append(threading.get_ident())
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="native claude")],
            usage=SimpleNamespace(input_tokens=5, output_tokens=3),
        )

    class _FakeStreamCtx:
        async def __aenter__(self) -> Any:
            loop_threads.append(threading.get_ident())
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        @property
        def text_stream(self) -> AsyncIterator[str]:
            async def _gen() -> AsyncIterator[str]:
                yield "clau"
                yield "de"

            return _gen()

        async def get_final_message(self) -> Any:
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="claude")],
                usage=SimpleNamespace(input_tokens=4, output_tokens=2),
            )

    fake_async = SimpleNamespace(
        messages=SimpleNamespace(
            create=_fake_create,
            stream=lambda **kwargs: _FakeStreamCtx(),
        ),
        close=lambda: asyncio.sleep(0),
    )

    with (
        patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-ant-test"}),
        patch("anthropic.Anthropic", return_value=SimpleNamespace()),
        patch("anthropic.AsyncAnthropic", return_value=fake_async),
    ):
        provider = AnthropicProvider(
            AgentConfig(provider="anthropic", model="claude-sonnet-5")
        )

        async def _run() -> None:
            caller_thread = threading.get_ident()
            req = ModelRequest(
                provider="anthropic",
                model="claude-sonnet-5",
                messages=[ModelMessage(role="user", content="hi")],
            )
            resp = await provider.ainvoke(req)
            assert resp.content == "native claude"
            assert loop_threads[-1] == caller_thread

            events = [e async for e in provider.astream(req)]
            assert any(
                e.type == "final" and e.response.content == "claude" for e in events
            )
            assert loop_threads[-1] == caller_thread
            await provider.aclose()

        asyncio.run(_run())


def test_gemini_provider_ainvoke_and_aclose_run_natively_on_event_loop() -> None:
    loop_threads: List[int] = []
    closed = {"session": False}

    class _FakeResp:
        status = 200

        async def __aenter__(self) -> "_FakeResp":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def text(self) -> str:
            return (
                '{"candidates":[{"content":{"role":"model",'
                '"parts":[{"text":"native gemini"}]}}],'
                '"usageMetadata":{"promptTokenCount":3,'
                '"candidatesTokenCount":2,"totalTokenCount":5}}'
            )

    class _FakeSession:
        closed = False

        def post(self, url: str, **kwargs: Any) -> _FakeResp:
            loop_threads.append(threading.get_ident())
            return _FakeResp()

        async def close(self) -> None:
            self.closed = True
            closed["session"] = True

    with patch.dict("os.environ", {"GEMINI_API_KEY": "gem-test"}):
        provider = GeminiProvider(
            AgentConfig(provider="gemini", model="gemini-3.5-flash")
        )
        provider._async_session = _FakeSession()

        async def _run() -> None:
            caller_thread = threading.get_ident()
            req = ModelRequest(
                provider="gemini",
                model="gemini-3.5-flash",
                messages=[ModelMessage(role="user", content="hi")],
            )
            resp = await provider.ainvoke(req)
            assert resp.content == "native gemini"
            assert loop_threads == [caller_thread]
            await provider.aclose()
            assert closed["session"] is True

        asyncio.run(_run())


def test_cohere_provider_ainvoke_runs_natively_on_event_loop() -> None:
    loop_threads: List[int] = []

    async def _fake_chat(**kwargs: Any) -> Any:
        loop_threads.append(threading.get_ident())
        return SimpleNamespace(
            text="native cohere",
            tool_calls=None,
            meta=SimpleNamespace(
                billed_units=SimpleNamespace(input_tokens=4, output_tokens=2)
            ),
        )

    fake_async = SimpleNamespace(chat=_fake_chat)

    with (
        patch.dict("os.environ", {"COHERE_API_KEY": "coh-test"}),
        patch("cohere.Client", return_value=SimpleNamespace()),
        patch("cohere.AsyncClient", return_value=fake_async),
    ):
        provider = CohereProvider(
            AgentConfig(provider="cohere", model="command-a-03-2025")
        )

        async def _run() -> None:
            caller_thread = threading.get_ident()
            req = ModelRequest(
                provider="cohere",
                model="command-a-03-2025",
                messages=[ModelMessage(role="user", content="hi")],
            )
            resp = await provider.ainvoke(req)
            assert resp.content == "native cohere"
            assert loop_threads == [caller_thread]

        asyncio.run(_run())


def test_ollama_native_provider_ainvoke_sends_num_ctx_natively() -> None:
    loop_threads: List[int] = []
    captured_payloads: List[Dict[str, Any]] = []

    async def _fake_afetch(
        base_url: str,
        endpoint: str,
        payload: Dict[str, Any],
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        loop_threads.append(threading.get_ident())
        captured_payloads.append(payload)
        return {
            "model": "qwen3.5:9b",
            "message": {"role": "assistant", "content": "native ollama"},
            "done": True,
            "prompt_eval_count": 10,
            "eval_count": 4,
        }

    with (
        patch("openai.OpenAI", return_value=SimpleNamespace()),
        patch("openai.AsyncOpenAI", return_value=SimpleNamespace()),
        patch("praval.providers.ollama_native._afetch_ollama_native", _fake_afetch),
    ):
        provider = OllamaNativeProvider(
            SimpleNamespace(
                provider="ollama-native",
                model="qwen3.5:9b",
                base_url="http://localhost:11434",
                timeout=60,
            )
        )

        async def _run() -> None:
            caller_thread = threading.get_ident()
            req = ModelRequest(
                provider="ollama-native",
                model="qwen3.5:9b",
                messages=[ModelMessage(role="user", content="hi")],
                provider_options={"context_tokens": 32768},
            )
            resp = await provider.ainvoke(req)
            assert resp.content == "native ollama"
            assert loop_threads == [caller_thread]
            assert captured_payloads[0]["options"]["num_ctx"] == 32768

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Clean cancellation semantics: agenerate, astream, tools, retry backoff
# ---------------------------------------------------------------------------


def test_agenerate_cancellation_records_cancelled_status_and_preserves_history() -> (
    None
):
    started = asyncio.Event()

    class _SlowAsyncProvider:
        provider_name = "slow-async"
        capabilities = ProviderCapabilities(
            chat_completions=True, tools=True, streaming=True, native_streaming=True
        )

        async def ainvoke(
            self, request: ModelRequest, tools: Any = None
        ) -> ModelResponse:
            started.set()
            await asyncio.sleep(30.0)
            return ModelResponse(content="never")

    provider = _SlowAsyncProvider()
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "cancel_agenerate",
            provider="openai",
            model="gpt-5.4-mini",
            system_message="sys",
            persist_state=False,
        )

    async def _run() -> None:
        meter = UsageMeter()
        with meter.track():
            task = asyncio.create_task(ag.agenerate("cancel me"))
            await asyncio.wait_for(started.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert meter.totals.calls == 1
        assert meter.totals.cancelled_calls == 1
        assert meter.totals.complete is False
        assert meter.calls[0].status == "cancelled"
        assert ag.usage.totals.cancelled_calls == 1
        assert ag.usage.calls[0].status == "cancelled"
        # User turn recorded; no assistant answer committed.
        assert ag.conversation_history == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "cancel me"},
        ]

    asyncio.run(_run())


def test_astream_cancellation_closes_provider_stream_and_records_cancelled() -> None:
    stream_closed = {"value": False}
    first_delta_seen = asyncio.Event()

    class _SlowStreamProvider:
        provider_name = "slow-stream"
        capabilities = ProviderCapabilities(
            chat_completions=True, tools=True, streaming=True, native_streaming=True
        )

        async def astream(
            self, request: ModelRequest, tools: Any = None
        ) -> AsyncIterator[ModelEvent]:
            try:
                yield ModelEvent(type="delta", delta="part1")
                await asyncio.sleep(30.0)
                yield ModelEvent(type="final", response=ModelResponse(content="part1"))
            finally:
                stream_closed["value"] = True

    provider = _SlowStreamProvider()
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "cancel_astream",
            provider="openai",
            model="gpt-5.4-mini",
            system_message="sys",
            persist_state=False,
        )

    async def _run() -> None:
        meter = UsageMeter()

        async def _consume() -> None:
            async for event in ag.astream("stream cancel"):
                if event.type == "delta":
                    first_delta_seen.set()

        with meter.track():
            task = asyncio.create_task(_consume())
            await asyncio.wait_for(first_delta_seen.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert stream_closed["value"] is True
        assert meter.totals.cancelled_calls == 1
        assert meter.totals.complete is False
        assert meter.calls[0].status == "cancelled"
        assert ag.conversation_history == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "stream cancel"},
        ]

    asyncio.run(_run())


def test_cancellation_during_tool_prevents_further_tools_and_continuation() -> None:
    tool1_started = asyncio.Event()
    tool2_called = {"count": 0}
    continuation_called = {"count": 0}

    class _TwoToolAsyncProvider:
        provider_name = "two-tool-async"
        capabilities = ProviderCapabilities(
            chat_completions=True, tools=True, streaming=True, native_streaming=True
        )

        async def ainvoke(
            self, request: ModelRequest, tools: Any = None
        ) -> ModelResponse:
            return ModelResponse(
                content="",
                tool_calls=[
                    ToolCall(id="c1", name="slow_tool", arguments={}),
                    ToolCall(id="c2", name="second_tool", arguments={}),
                ],
                usage=Usage(input_tokens=5, output_tokens=3, total_tokens=8),
            )

        async def acontinue_with_tool_results(
            self,
            request: ModelRequest,
            response: ModelResponse,
            results: List[ToolResult],
        ) -> ModelResponse:
            continuation_called["count"] += 1
            return ModelResponse(content="continued")

    provider = _TwoToolAsyncProvider()
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "cancel_tools",
            provider="openai",
            model="gpt-5.4-mini",
            persist_state=False,
        )

    @ag.tool
    async def slow_tool() -> str:
        """Slow async tool."""
        tool1_started.set()
        await asyncio.sleep(30.0)
        return "done1"

    @ag.tool
    async def second_tool() -> str:
        """Second tool that must never start after cancel."""
        tool2_called["count"] += 1
        return "done2"

    async def _run() -> None:
        task = asyncio.create_task(ag.agenerate("run both tools"))
        await asyncio.wait_for(tool1_started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert tool2_called["count"] == 0
        assert continuation_called["count"] == 0

    asyncio.run(_run())


def test_cancellation_during_retry_backoff_stops_without_retrying() -> None:
    attempts = {"count": 0}
    sleeping = asyncio.Event()

    class _RateLimitedAsyncProvider:
        provider_name = "rl-async"
        capabilities = ProviderCapabilities(
            chat_completions=True, tools=True, streaming=True, native_streaming=True
        )

        async def ainvoke(
            self, request: ModelRequest, tools: Any = None
        ) -> ModelResponse:
            attempts["count"] += 1
            raise ProviderRateLimitError(
                "429 rate limited", retryable=True, retry_after_seconds=30.0
            )

    async def _fake_sleep(seconds: float) -> None:
        sleeping.set()
        await asyncio.sleep(30.0)

    provider = _RateLimitedAsyncProvider()
    with (
        patch(
            "praval.core.agent.ProviderFactory.create_provider", return_value=provider
        ),
        patch("praval.model_runtime._async_sleep", _fake_sleep),
    ):
        ag = Agent(
            "cancel_backoff",
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 3},
            persist_state=False,
        )

        async def _run() -> None:
            task = asyncio.create_task(ag.agenerate("retry cancel"))
            await asyncio.wait_for(sleeping.wait(), timeout=2.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert attempts["count"] == 1

        asyncio.run(_run())


def test_gemini_async_http_429_maps_to_rate_limit_error_with_retry_after() -> None:
    class _RateLimitResp:
        status = 429
        reason = "Too Many Requests"
        headers = {"Retry-After": "12"}

        async def __aenter__(self) -> "_RateLimitResp":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def text(self) -> str:
            return '{"error":{"code":429,"message":"Rate limit exceeded"}}'

    class _FakeSession:
        closed = False

        def post(self, url: str, **kwargs: Any) -> _RateLimitResp:
            return _RateLimitResp()

        async def close(self) -> None:
            self.closed = True

    with patch.dict("os.environ", {"GEMINI_API_KEY": "gem-test"}):
        provider = GeminiProvider(
            AgentConfig(provider="gemini", model="gemini-3.5-flash")
        )
        provider._async_session = _FakeSession()

        async def _run() -> None:
            req = ModelRequest(
                provider="gemini",
                model="gemini-3.5-flash",
                messages=[ModelMessage(role="user", content="hi")],
            )
            with pytest.raises(ProviderRateLimitError) as exc_info:
                await provider.ainvoke(req)
            assert exc_info.value.retryable is True
            assert exc_info.value.retry_after_seconds == 12.0

        asyncio.run(_run())


def test_openai_async_parameter_negotiation_recovers_max_tokens() -> None:
    seen_calls: List[Dict[str, Any]] = []

    async def _fake_create(**kwargs: Any) -> Any:
        seen_calls.append(dict(kwargs))
        if "max_tokens" in kwargs:
            err: Any = ValueError(
                "Unsupported parameter: 'max_tokens' is not supported with this "
                "model. Use 'max_completion_tokens' instead."
            )
            err.status_code = 400
            raise err
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="recovered", tool_calls=None)
                )
            ],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2, total_tokens=5),
        )

    fake_async = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create)),
        close=lambda: asyncio.sleep(0),
    )

    with (
        patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}),
        patch("openai.OpenAI", return_value=SimpleNamespace()),
        patch("openai.AsyncOpenAI", return_value=fake_async),
    ):
        provider = OpenAIProvider(AgentConfig(provider="openai", model="custom-model"))

        async def _run() -> None:
            req = ModelRequest(
                provider="openai",
                model="custom-model",
                messages=[ModelMessage(role="user", content="hi")],
                provider_options={"endpoint": "chat.completions"},
            )
            resp = await provider.ainvoke(req)
            assert resp.content == "recovered"
            assert len(seen_calls) == 2
            assert "max_tokens" in seen_calls[0]
            assert "max_completion_tokens" in seen_calls[1]

        asyncio.run(_run())
