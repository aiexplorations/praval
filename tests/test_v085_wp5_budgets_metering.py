"""TDD tests for v0.8.5 WP5: budgets and non-chat metering."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, List, Optional
from unittest.mock import patch

import pytest

from praval import Agent, BudgetConfig, BudgetExceededError
from praval.embeddings import EmbeddingRuntime
from praval.metering import ModelCall, Price, PriceTable, UsageMeter
from praval.models import (
    AudioResponse,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ReasoningConfig,
    ToolCall,
    ToolResult,
    Usage,
)


class _MultiRoundMeteredProvider:
    """Deterministic multi-round provider that records requests and returns usage."""

    capabilities = ProviderCapabilities(
        chat=True,
        streaming=True,
        tools=True,
        reasoning=True,
    )

    def __init__(
        self,
        *,
        rounds: int = 2,
        input_tokens_per_call: int = 60,
        output_tokens_per_call: int = 40,
    ) -> None:
        self.rounds = rounds
        self.input_tokens_per_call = input_tokens_per_call
        self.output_tokens_per_call = output_tokens_per_call
        self.seen_requests: List[ModelRequest] = []
        self.call_count = 0

    def _make_usage(self) -> Usage:
        return Usage(
            input_tokens=self.input_tokens_per_call,
            output_tokens=self.output_tokens_per_call,
            total_tokens=self.input_tokens_per_call + self.output_tokens_per_call,
        )

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.call_count += 1
        self.seen_requests.append(request.model_copy(deep=True))
        if self.call_count <= self.rounds:
            return ModelResponse(
                content="",
                provider="openai",
                model=request.model or "gpt-5.4-mini",
                usage=self._make_usage(),
                tool_calls=[
                    ToolCall(
                        id=f"call_{self.call_count}",
                        name="step_tool",
                        arguments={"step": self.call_count},
                    )
                ],
                finish_reason="tool_calls",
            )
        return ModelResponse(
            content=f"done after {self.call_count} calls",
            provider="openai",
            model=request.model or "gpt-5.4-mini",
            usage=self._make_usage(),
            finish_reason="stop",
        )

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        previous_response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> ModelResponse:
        return self.invoke(request)

    def transcribe(self, request: Any) -> AudioResponse:
        return AudioResponse(
            text="hello coral reef",
            provider="openai",
            model=request.model or "gpt-4o-mini-transcribe",
            metadata={"duration_seconds": 4.2},
        )

    def speak(self, request: Any) -> AudioResponse:
        return AudioResponse(
            data=b"FAKE_MP3_BYTES",
            mime_type="audio/mpeg",
            provider="openai",
            model=request.model or "gpt-4o-mini-tts",
        )


def _make_agent(
    name: str,
    provider: Any,
    *,
    budget: Optional[BudgetConfig] = None,
) -> Agent:
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        agent = Agent(
            name,
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 0},
            persist_state=False,
            budget=budget,
        )

    @agent.tool
    def step_tool(step: int) -> str:
        """Execute a step."""
        return f"step:{step}"

    return agent


def test_budget_config_validation() -> None:
    with pytest.raises(ValueError):
        BudgetConfig(max_total_tokens=0)
    with pytest.raises(ValueError):
        BudgetConfig(max_cost_usd=-1.0)
    with pytest.raises(ValueError):
        BudgetConfig(policy="invalid")  # type: ignore[arg-type]


def test_per_run_budget_stop_halts_before_next_round() -> None:
    provider = _MultiRoundMeteredProvider(
        rounds=3, input_tokens_per_call=60, output_tokens_per_call=40
    )
    agent = _make_agent("budget_stop_run", provider)

    # First call uses 100 tokens; limit is 100 so continuation round must stop cleanly.
    with pytest.raises(BudgetExceededError) as exc_info:
        agent.generate(
            "run steps",
            budget=BudgetConfig(max_total_tokens=100, policy="stop"),
        )

    err = exc_info.value
    assert err.metric == "total_tokens"
    assert err.limit == 100
    assert err.actual == 100
    assert err.scope == "run"
    assert provider.call_count == 1
    assert agent.usage.totals.total_tokens == 100


def test_per_agent_budget_stop_blocks_subsequent_calls() -> None:
    provider = _MultiRoundMeteredProvider(
        rounds=0, input_tokens_per_call=50, output_tokens_per_call=30
    )
    agent = _make_agent(
        "budget_stop_agent",
        provider,
        budget=BudgetConfig(max_input_tokens=80, policy="stop"),
    )

    first = agent.generate("first")
    assert "done" in first.content
    assert provider.call_count == 1

    # Second call succeeds (total input_tokens reaches 100 >= 80)
    second = agent.generate("second")
    assert "done" in second.content
    assert provider.call_count == 2

    # Third call is blocked before hitting provider
    with pytest.raises(BudgetExceededError) as exc_info:
        agent.generate("third")
    assert exc_info.value.scope == "agent"
    assert exc_info.value.metric == "input_tokens"
    assert provider.call_count == 2


def test_tracked_budget_cost_usd_with_price_table() -> None:
    provider = _MultiRoundMeteredProvider(
        rounds=2, input_tokens_per_call=500_000, output_tokens_per_call=500_000
    )
    agent = _make_agent("budget_cost", provider)
    # $2/M input + $4/M output => $3.00 per call
    prices = PriceTable({("openai", "gpt-5.4-mini"): Price(2.0, 4.0)})
    meter = UsageMeter()

    with pytest.raises(BudgetExceededError) as exc_info:
        with meter.track(
            budget=BudgetConfig(max_cost_usd=2.50, prices=prices, policy="stop")
        ):
            agent.generate("expensive run")

    assert exc_info.value.scope == "track"
    assert exc_info.value.metric == "cost_usd"
    assert exc_info.value.actual == pytest.approx(3.0)
    assert provider.call_count == 1


def test_budget_warn_policy_logs_and_records_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _MultiRoundMeteredProvider(
        rounds=1, input_tokens_per_call=60, output_tokens_per_call=40
    )
    agent = _make_agent("budget_warn", provider)

    with caplog.at_level(logging.WARNING):
        response = agent.generate(
            "warn me",
            budget=BudgetConfig(max_total_tokens=90, policy="warn"),
        )

    assert "done" in response.content
    assert provider.call_count == 2
    events = response.metadata.get("budget_events", [])
    assert any(event["action"] == "warn" for event in events)
    assert any("budget" in record.message.lower() for record in caplog.records)


def test_budget_downgrade_reasoning_steps_down_across_rounds() -> None:
    provider = _MultiRoundMeteredProvider(
        rounds=3, input_tokens_per_call=60, output_tokens_per_call=40
    )
    agent = _make_agent("budget_downgrade", provider)

    response = asyncio.run(
        agent.agenerate(
            "think hard",
            reasoning=ReasoningConfig(effort="high"),
            budget=BudgetConfig(max_total_tokens=90, policy="downgrade_reasoning"),
        )
    )

    assert "done" in response.content
    efforts = [
        (
            req.reasoning.effort
            if isinstance(req.reasoning, ReasoningConfig)
            else req.reasoning
        )
        for req in provider.seen_requests
    ]
    assert efforts == ["high", "medium", "low", "none"]
    events = response.metadata.get("budget_events", [])
    assert [
        e["to_reasoning"] for e in events if e["action"] == "downgrade_reasoning"
    ] == [
        "medium",
        "low",
        "none",
    ]


def test_non_chat_metering_embeddings_transcribe_speak_and_modality_totals() -> None:
    provider = _MultiRoundMeteredProvider(rounds=0)
    agent = _make_agent("multimodal_agent", provider)
    meter = UsageMeter()

    with meter.track():
        agent.generate("chat turn")
        transcript = agent.transcribe(b"RIFF_AUDIO", filename="clip.wav")
        audio = agent.speak("Hello world")
        embed_runtime = EmbeddingRuntime(provider="local")
        embed_runtime._sentence_model_loaded = True
        embed_runtime._sentence_model = None
        emb_resp = embed_runtime.embed(["coral", "reef"])

    assert transcript == "hello coral reef"
    assert audio == b"FAKE_MP3_BYTES"
    assert len(emb_resp.embeddings) == 2

    modalities = meter.totals_by_modality()
    assert modalities["chat"].calls == 1
    assert modalities["transcription"].calls == 1
    assert modalities["speech"].calls == 1
    assert modalities["embedding"].calls == 1
    assert embed_runtime.usage.totals.calls == 1

    calls_by_op = {call.operation: call for call in meter.calls}
    assert calls_by_op["invoke"].modality == "chat"
    assert calls_by_op["transcribe"].modality == "transcription"
    assert calls_by_op["transcribe"].units is not None
    assert calls_by_op["transcribe"].units["duration_seconds"] == pytest.approx(4.2)
    assert calls_by_op["speak"].modality == "speech"
    assert calls_by_op["speak"].units is not None
    assert calls_by_op["speak"].units["characters"] == len("Hello world")
    assert calls_by_op["embed"].modality == "embedding"
    assert calls_by_op["embed"].units is not None
    assert calls_by_op["embed"].units["input_count"] == 2

    # Image modality call is also explicitly supported on ModelCall
    from datetime import datetime, timezone

    meter.record(
        ModelCall(
            provider="openai",
            model="gpt-image-1",
            operation="image",
            modality="image",
            round_index=None,
            attempt=1,
            status="ok",
            usage=None,
            duration_ms=120.0,
            started_at=datetime.now(timezone.utc),
            agent_name="multimodal_agent",
            call_id="img-1",
            run_id=None,
            parent_run_id=None,
            correlation_id=None,
            response_id=None,
            units={"image_count": 1, "resolution": "1024x1024"},
        )
    )
    assert meter.totals_by_modality()["image"].calls == 1
