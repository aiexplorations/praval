"""Cross-package behavioural release gate for Praval v0.8.5 (WP0-WP9)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import time
from pathlib import Path
from typing import Any, List
from unittest.mock import patch

import pytest

from praval import (
    Agent,
    BudgetConfig,
    BudgetExceededError,
    ProviderUnavailableError,
    SQLiteCheckpointStore,
    agent,
    available_memory_backends,
    set_reef,
    start_agents,
)
from praval.core.reef import Reef
from praval.decide import DecisionResult, DecisionRuntime, Noul
from praval.eval import brier_score, expected_calibration_error
from praval.metering import UsageMeter
from praval.models import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ReasoningConfig,
    ToolCall,
    ToolResult,
    Usage,
)
from praval.pursue import function_check


class _GateProvider:
    capabilities = ProviderCapabilities(
        chat=True,
        streaming=True,
        native_streaming=False,
        tools=True,
        reasoning=True,
    )

    def __init__(
        self,
        *,
        replies: List[str] | None = None,
        fail_continuation: bool = False,
        parallel_tools: bool = False,
    ) -> None:
        self.replies = list(replies or ["done"])
        self.fail_continuation = fail_continuation
        self.parallel_tools = parallel_tools
        self.calls = 0
        self.seen_reasonings: List[Any] = []

    def invoke(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        self.seen_reasonings.append(request.reasoning)
        if self.parallel_tools and self.calls == 1:
            return ModelResponse(
                content="",
                provider="openai",
                model="gpt-5.4-mini",
                usage=Usage(input_tokens=30, output_tokens=20, total_tokens=50),
                tool_calls=[
                    ToolCall(id="t1", name="fast_a", arguments={"v": "a"}),
                    ToolCall(id="t2", name="fast_b", arguments={"v": "b"}),
                ],
                finish_reason="tool_calls",
            )
        if self.fail_continuation and self.calls == 1:
            return ModelResponse(
                content="",
                provider="openai",
                model="gpt-5.4-mini",
                usage=Usage(input_tokens=30, output_tokens=20, total_tokens=50),
                tool_calls=[ToolCall(id="c1", name="charge", arguments={"n": 1})],
                finish_reason="tool_calls",
            )
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        return ModelResponse(
            content=reply,
            provider="openai",
            model="gpt-5.4-mini",
            usage=Usage(input_tokens=30, output_tokens=20, total_tokens=50),
            finish_reason="stop",
        )

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        previous_response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> ModelResponse:
        if self.fail_continuation:
            raise ProviderUnavailableError("transient outage", provider="openai")
        return self.invoke(request)

    async def astream(self, request: ModelRequest, tools: Any = None) -> Any:
        from praval.models import ModelEvent

        resp = self.invoke(request)
        if resp.content:
            yield ModelEvent(type="delta", delta=resp.content)
        yield ModelEvent(type="final", response=resp, usage=resp.usage)


def _agent(name: str, provider: Any) -> Agent:
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        return Agent(
            name,
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 0},
            persist_state=False,
        )


def test_v085_gate_strict_kwargs_and_memory_backends() -> None:
    ag = _agent("gate_strict", _GateProvider())
    with pytest.raises(TypeError, match="unknown_flag"):
        ag.generate("hello", unknown_flag=True)
    backends = available_memory_backends()
    assert "chromadb" in backends
    assert "qdrant" in backends


def test_v085_gate_live_streaming_and_parallel_tools() -> None:
    provider = _GateProvider(replies=["", "all done"], parallel_tools=True)
    ag = _agent("gate_parallel", provider)
    active = 0
    max_active = 0

    @ag.tool(parallel_safe=True)
    async def fast_a(v: str) -> str:
        """Parallel tool A."""
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return f"a:{v}"

    @ag.tool(parallel_safe=True)
    async def fast_b(v: str) -> str:
        """Parallel tool B."""
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return f"b:{v}"

    async def _run() -> List[str]:
        return [ev.type async for ev in ag.astream("run both")]

    event_types = asyncio.run(_run())
    assert max_active == 2
    assert "round_start" in event_types
    assert "tool_call" in event_types
    assert "tool_result" in event_types
    assert event_types[-1] == "final"


def test_v085_gate_checkpoint_resume_no_duplicate_side_effect(tmp_path: Path) -> None:
    db = tmp_path / "gate_cp.db"
    store1 = SQLiteCheckpointStore(str(db))
    charges: List[int] = []

    ag1 = _agent("gate_cp", _GateProvider(fail_continuation=True))

    @ag1.tool
    def charge(n: int) -> str:
        """Charge once."""
        charges.append(n)
        return f"charged:{n}"

    with pytest.raises(ProviderUnavailableError):
        ag1.generate("charge", checkpoint_hook=store1, run_id="gate-run-1")
    assert charges == [1]
    store1.close()

    store2 = SQLiteCheckpointStore(str(db))
    ag2 = _agent(
        "gate_cp", _GateProvider(replies=["resumed ok"], fail_continuation=False)
    )

    @ag2.tool
    def charge(n: int) -> str:  # noqa: F811
        """Charge once."""
        charges.append(n)
        return f"charged:{n}"

    try:
        resumed = ag2.resume_from_checkpoint("gate-run-1", checkpoint_hook=store2)
        assert resumed.content == "resumed ok"
        assert charges == [1]
    finally:
        store2.close()


def test_v085_gate_budgets_and_reef_meter_propagation() -> None:
    meter = UsageMeter()
    fresh_reef = Reef()
    old_reef = set_reef(fresh_reef)
    try:
        with patch(
            "praval.core.agent.ProviderFactory.create_provider",
            return_value=_GateProvider(replies=["reef ok"]),
        ):

            @agent(
                "gate_reef_worker",
                provider="openai",
                model="gpt-5.4-mini",
                responds_to=["ping"],
            )
            def worker(spore: Any) -> None:
                worker._praval_agent.generate("from reef")

            with meter.track():
                start_agents(worker, initial_data={"type": "ping"})
                fresh_reef.wait_for_completion(timeout=10)
    finally:
        fresh_reef.shutdown()
        set_reef(old_reef)

    assert meter.totals.calls == 1
    assert meter.totals.total_tokens == 50

    # Budget stop + downgrade_reasoning
    ag = _agent("gate_budget", _GateProvider(replies=["ok"]))
    ag.generate("one", budget=BudgetConfig(max_total_tokens=100, policy="stop"))
    with pytest.raises(BudgetExceededError):
        with meter.track(budget=BudgetConfig(max_total_tokens=50, policy="stop")):
            ag.generate("blocked")

    p_down = _GateProvider(replies=["", "done"], parallel_tools=True)
    ag_down = _agent("gate_down", p_down)

    @ag_down.tool
    def fast_a(v: str) -> str:
        """A."""
        return v

    @ag_down.tool
    def fast_b(v: str) -> str:
        """B."""
        return v

    res = ag_down.generate(
        "think",
        reasoning=ReasoningConfig(effort="high"),
        budget=BudgetConfig(max_total_tokens=40, policy="downgrade_reasoning"),
    )
    assert res.content == "done"
    assert res.metadata["budget_events"][0]["to_reasoning"] == "medium"


def test_v085_gate_decide_calibration_and_pursue_concurrency() -> None:
    # Calibration
    report = expected_calibration_error([0.8, 0.2], [1, 0], num_bins=10)
    assert brier_score([0.8, 0.2], [1, 0]) == pytest.approx(0.04)
    assert report.ece == pytest.approx(0.2)

    # Experimental DecisionRuntime
    class _FakeDecide:
        name = "jev"

        def decide(
            self, spec: Any, *, model: Any = None, timeout: Any = None
        ) -> DecisionResult:
            return DecisionResult(
                primitive="noul",
                value=True,
                probability=0.9,
                provider="jev",
                model="jev-v1",
            )

        async def adecide(
            self, spec: Any, *, model: Any = None, timeout: Any = None
        ) -> DecisionResult:
            return self.decide(spec)

    dec = DecisionRuntime(_FakeDecide()).decide(Noul(prompt="Ship v0.8.5?"))
    assert dec.value is True and dec.calibrated is False

    # Pursue: isolated concurrency + pass + repeat + budget
    class _Echo:
        capabilities = ProviderCapabilities(chat=True)

        def invoke(self, request: ModelRequest) -> ModelResponse:
            text = "|".join(
                str(m.content) for m in request.messages if m.role == "user"
            )
            time.sleep(0.005)
            return ModelResponse(
                content=text,
                provider="openai",
                model="gpt-5.4-mini",
                usage=Usage(input_tokens=10, output_tokens=10, total_tokens=20),
                finish_reason="stop",
            )

    ag = _agent("gate_pursue", _Echo())
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda i: ag.pursue(
                    f"JOB_{i}",
                    check=function_check(
                        lambda r, idx=i: None if r == f"JOB_{idx}" else "mismatch"
                    ),
                    max_attempts=2,
                ),
                range(4),
            )
        )
    assert all(r.passed and r.stopped_by == "passed" for r in results)
    assert ag.conversation_history == []
