"""TDD tests for thinking-token exhaustion recovery across providers and pursue()."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

from praval import Agent
from praval.models import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    Usage,
)
from praval.providers.ollama_native import OllamaNativeProvider
from praval.providers.openai_compatible import OpenAICompatibleProvider


def _fake_truncated_chat_response(
    *, content: str = "", reasoning_content: str = "long chain of thought..."
) -> Any:
    return SimpleNamespace(
        id="chatcmpl-trunc",
        model="Qwen3.5-9B-MLX-4bit",
        choices=[
            SimpleNamespace(
                finish_reason="length",
                message=SimpleNamespace(
                    role="assistant",
                    content=content,
                    reasoning_content=reasoning_content,
                    tool_calls=None,
                ),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=70,
            completion_tokens=1024,
            total_tokens=1094,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=1024),
        ),
    )


def _fake_ok_chat_response(content: str = '{"ok": true}') -> Any:
    return SimpleNamespace(
        id="chatcmpl-ok",
        model="Qwen3.5-9B-MLX-4bit",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(
                    role="assistant",
                    content=content,
                    tool_calls=None,
                ),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=70,
            completion_tokens=40,
            total_tokens=110,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
        ),
    )


def test_openai_compatible_sync_recovers_from_thinking_token_exhaustion() -> None:
    cfg = SimpleNamespace(
        provider="openai-compatible",
        model="Qwen3.5-9B-MLX-4bit",
        base_url="http://localhost:8000/v1",
        max_tokens=1024,
        temperature=0.0,
        timeout=30,
    )
    provider = OpenAICompatibleProvider(cfg)
    seen_calls: List[Dict[str, Any]] = []

    def _create(**kwargs: Any) -> Any:
        seen_calls.append(dict(kwargs))
        if len(seen_calls) == 1:
            return _fake_truncated_chat_response()
        return _fake_ok_chat_response('{"items": [], "total": 100}')

    provider.client = MagicMock()
    provider.client.chat.completions.create.side_effect = _create

    req = ModelRequest(
        provider="openai-compatible",
        model="Qwen3.5-9B-MLX-4bit",
        messages=[ModelMessage(role="user", content="return json")],
    )
    resp = provider.invoke(req)

    assert len(seen_calls) == 2
    assert resp.content == '{"items": [], "total": 100}'
    assert resp.finish_reason == "stop"
    retry_call = seen_calls[1]
    assert retry_call["max_tokens"] >= 4096
    assert (
        retry_call.get("extra_body", {})
        .get("chat_template_kwargs", {})
        .get("enable_thinking")
        is False
    )


def test_openai_compatible_async_recovers_from_thinking_token_exhaustion() -> None:
    cfg = SimpleNamespace(
        provider="openai-compatible",
        model="Qwen3.5-9B-MLX-4bit",
        base_url="http://localhost:8000/v1",
        max_tokens=1024,
        temperature=0.0,
        timeout=30,
    )
    provider = OpenAICompatibleProvider(cfg)
    seen_calls: List[Dict[str, Any]] = []

    async def _acreate(**kwargs: Any) -> Any:
        seen_calls.append(dict(kwargs))
        if len(seen_calls) == 1:
            return _fake_truncated_chat_response()
        return _fake_ok_chat_response('{"ok": true}')

    fake_async = MagicMock()
    fake_async.chat.completions.create = AsyncMock(side_effect=_acreate)
    provider.async_client = fake_async
    provider._initial_async_client = fake_async
    provider._use_native_async = lambda: True  # type: ignore[method-assign]

    req = ModelRequest(
        provider="openai-compatible",
        model="Qwen3.5-9B-MLX-4bit",
        messages=[ModelMessage(role="user", content="return json")],
    )
    resp = asyncio.run(provider.ainvoke(req))

    assert len(seen_calls) == 2
    assert resp.content == '{"ok": true}'
    assert (
        seen_calls[1]
        .get("extra_body", {})
        .get("chat_template_kwargs", {})
        .get("enable_thinking")
        is False
    )


@patch("praval.providers.ollama_native._fetch_ollama_native")
def test_ollama_native_recovers_from_thinking_exhaustion(mock_fetch: Any) -> None:
    seen_payloads: List[Dict[str, Any]] = []

    def _side_effect(
        base_url: str,
        endpoint: str,
        *,
        headers: Dict[str, str],
        timeout: float,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        seen_payloads.append(dict(payload))
        if len(seen_payloads) == 1:
            return {
                "model": "qwen3.5:2b",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "thinking": "thinking endlessly...",
                },
                "done": True,
                "done_reason": "length",
                "prompt_eval_count": 50,
                "eval_count": 1024,
            }
        return {
            "model": "qwen3.5:2b",
            "message": {"role": "assistant", "content": '{"ok": true}'},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 50,
            "eval_count": 20,
        }

    mock_fetch.side_effect = _side_effect
    cfg = SimpleNamespace(
        base_url="http://localhost:11434",
        model="qwen3.5:2b",
        timeout=60,
        max_tokens=1024,
    )
    provider = OllamaNativeProvider(cfg)
    req = ModelRequest(
        provider="ollama-native",
        model="qwen3.5:2b",
        messages=[ModelMessage(role="user", content="return json")],
        provider_options={"context_tokens": 8192},
    )
    resp = provider.invoke(req)

    assert len(seen_payloads) == 2
    assert seen_payloads[1].get("think") is False
    assert resp.content == '{"ok": true}'


def test_ollama_native_fallback_uses_local_v1_not_openai_cloud() -> None:
    cfg = SimpleNamespace(model="qwen3.5:2b", timeout=30)
    provider = OllamaNativeProvider(cfg)
    assert provider.base_url == "http://localhost:11434/v1"
    assert provider._base_url == "http://localhost:11434"


def test_pursue_does_not_false_no_progress_on_empty_truncated_replies() -> None:
    class _TruncatingProvider:
        capabilities = ProviderCapabilities(chat=True)

        def __init__(self) -> None:
            self.calls = 0

        def invoke(self, request: ModelRequest) -> ModelResponse:
            self.calls += 1
            if self.calls <= 2:
                return ModelResponse(
                    content="",
                    provider="openai-compatible",
                    model="Qwen3.5-2B-MLX-4bit",
                    usage=Usage(
                        input_tokens=50,
                        output_tokens=1024,
                        reasoning_tokens=1024,
                        total_tokens=1074,
                    ),
                    finish_reason="length",
                )
            return ModelResponse(
                content="ANSWER: 42",
                provider="openai-compatible",
                model="Qwen3.5-2B-MLX-4bit",
                usage=Usage(input_tokens=60, output_tokens=20, total_tokens=80),
                finish_reason="stop",
            )

    provider = _TruncatingProvider()
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "pursue_trunc",
            provider="openai-compatible",
            model="Qwen3.5-2B-MLX-4bit",
            config={"base_url": "http://localhost:8000/v1", "retries": 0},
            persist_state=False,
        )

    res = ag.pursue(
        "Compute 42",
        check=lambda r, c: r == "ANSWER: 42",
        max_attempts=4,
        stop_on_repeat=True,
    )
    assert res.passed is True
    assert res.stopped_by == "passed"
    assert len(res.attempts) == 3
    assert res.attempts[0].check.data.get("truncated") is True
    assert "truncated" in res.attempts[0].check.feedback.lower()
