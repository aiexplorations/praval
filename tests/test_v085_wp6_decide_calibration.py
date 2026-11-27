"""TDD tests for v0.8.5 WP6: praval.decide (experimental) and calibration metrics."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from praval.decide import (
    Choice,
    DecisionResult,
    DecisionRuntime,
    JevDecisionAdapter,
    Noul,
    Score,
)
from praval.eval import (
    BrierScoreMetric,
    CalibrationReport,
    EvalRunner,
    Gate,
    GateAggregation,
    GateOperator,
    SQLiteEvaluationStore,
    TargetResult,
    brier_score,
    evaluate_gate,
    expected_calibration_error,
    load_jsonl_suite,
)
from praval.metering import UsageMeter
from praval.models import (
    ExecutionObservation,
    ObservationKind,
    ObservationStatus,
)


def _fake_jev_transport(
    url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout: float
) -> Dict[str, Any]:
    kind = payload["primitive"]
    if kind == "noul":
        return {
            "value": True,
            "probability": 0.85,
            "rationale": "Strong evidence",
            "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16},
            "model": payload.get("model") or "jev-v1",
        }
    if kind == "choice":
        return {
            "value": payload["options"][1],
            "probability": 0.72,
            "probabilities": {
                payload["options"][0]: 0.28,
                payload["options"][1]: 0.72,
            },
            "usage": {"input_tokens": 20, "output_tokens": 6, "total_tokens": 26},
            "model": payload.get("model") or "jev-v1",
        }
    return {
        "value": 4.2,
        "probability": 0.84,
        "usage": {"input_tokens": 15, "output_tokens": 5, "total_tokens": 20},
        "model": payload.get("model") or "jev-v1",
    }


def test_decide_primitives_jev_adapter_and_metering() -> None:
    calls_seen: List[Dict[str, Any]] = []

    def transport(
        url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout: float
    ) -> Dict[str, Any]:
        calls_seen.append({"url": url, "headers": headers, "payload": payload})
        return _fake_jev_transport(url, headers, payload, timeout)

    adapter = JevDecisionAdapter(
        base_url="https://jev.example.test",
        api_key="test-jev-key",
        model="jev-v1",
        transport=transport,
    )
    runtime = DecisionRuntime(adapter, agent_name="triage")
    meter = UsageMeter()

    with meter.track():
        r_noul = runtime.decide(Noul(prompt="Is this urgent?"))
        r_choice = runtime.decide(
            Choice(prompt="Route ticket", options=("billing", "infra"))
        )
        r_score = runtime.decide(
            Score(prompt="Rate clarity", min_value=1.0, max_value=5.0)
        )

    assert isinstance(r_noul, DecisionResult)
    assert r_noul.primitive == "noul"
    assert r_noul.value is True
    assert r_noul.probability == pytest.approx(0.85)
    assert r_noul.calibrated is False

    assert r_choice.primitive == "choice"
    assert r_choice.value == "infra"
    assert r_choice.probabilities == {"billing": 0.28, "infra": 0.72}

    assert r_score.primitive == "score"
    assert r_score.value == pytest.approx(4.2)

    assert len(calls_seen) == 3
    assert meter.totals.calls == 3
    assert meter.totals.total_tokens == 16 + 26 + 20
    assert meter.totals_by_modality()["decision"].calls == 3
    assert runtime.usage.totals.calls == 3


def test_decide_async_and_validation() -> None:
    with pytest.raises(ValueError):
        Choice(prompt="Pick", options=("only_one",))
    with pytest.raises(ValueError):
        Score(prompt="Bad range", min_value=5.0, max_value=1.0)
    with pytest.raises(ValueError):
        Noul(prompt="Bad threshold", threshold=1.5)

    adapter = JevDecisionAdapter(
        base_url="https://jev.example.test",
        api_key="test-jev-key",
        transport=_fake_jev_transport,
    )
    runtime = DecisionRuntime(adapter)
    result = asyncio.run(runtime.adecide(Noul(prompt="Async check?")))
    assert result.value is True
    assert result.probability == pytest.approx(0.85)


def test_brier_score_and_ece_calibration_metrics() -> None:
    # Perfect calibration & accuracy => Brier = 0.0, ECE = 0.0
    assert brier_score([1.0, 0.0, 1.0, 0.0], [True, False, 1, 0]) == pytest.approx(0.0)
    perfect = expected_calibration_error([1.0, 0.0], [1, 0], num_bins=5)
    assert isinstance(perfect, CalibrationReport)
    assert perfect.brier_score == pytest.approx(0.0)
    assert perfect.ece == pytest.approx(0.0)
    assert perfect.count == 2

    # Known values: preds=[0.8, 0.2], outcomes=[1, 0]
    # Brier = ((0.8-1)^2 + (0.2-0)^2) / 2 = (0.04 + 0.04) / 2 = 0.04
    # ECE = 0.5*|1.0 - 0.8| + 0.5*|0.0 - 0.2| = 0.2
    report = expected_calibration_error([0.8, 0.2], [1, 0], num_bins=10)
    assert report.brier_score == pytest.approx(0.04)
    assert report.ece == pytest.approx(0.2)

    with pytest.raises(ValueError):
        brier_score([], [])
    with pytest.raises(ValueError):
        brier_score([1.2], [1])
    with pytest.raises(ValueError):
        brier_score([0.5], [2])


def test_brier_score_metric_integrates_with_eval_runner_and_gates(
    tmp_path: Any,
) -> None:
    import json
    from datetime import datetime, timedelta, timezone

    dataset = tmp_path / "decision_cal.jsonl"
    dataset.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "c1",
                        "name": "urgent",
                        "input": "Is urgent?",
                        "expected_output": True,
                    }
                ),
                json.dumps(
                    {
                        "id": "c2",
                        "name": "spam",
                        "input": "Is spam?",
                        "expected_output": False,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = load_jsonl_suite(
        dataset,
        suite_id="decision_cal",
        name="Decision Calibration",
        target="triage_decision",
        metrics=("brier_score",),
    )
    now = datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc)

    class _DecisionTarget:
        async def evaluate(self, case: Any) -> TargetResult:
            prob = 0.9 if case.case.case_id == "c1" else 0.1
            return TargetResult(
                observation=ExecutionObservation(
                    observation_id=f"obs-{case.case.case_id}",
                    run_id=f"run-{case.case.case_id}",
                    kind=ObservationKind.AGENT,
                    agent_name="triage_decision",
                    started_at=now,
                    ended_at=now + timedelta(milliseconds=5),
                    duration_ms=5,
                    status=ObservationStatus.OK,
                ),
                output=DecisionResult(
                    primitive="noul",
                    value=prob >= 0.5,
                    probability=prob,
                    provider="jev",
                    model="jev-v1",
                ),
            )

    async def _run() -> Any:
        store = SQLiteEvaluationStore(tmp_path / "eval.db")
        await store.migrate()
        try:
            runner = EvalRunner(
                store=store,
                target=_DecisionTarget(),
                judges={},
                metrics={"brier_score": BrierScoreMetric()},
            )
            run_result = await runner.run(loaded, evaluation_run_id="cal-run-1")
            metric_results = await store.list_metric_results(
                evaluation_run_id=run_result.evaluation_run_id
            )
            return evaluate_gate(
                run_result.evaluation_run_id,
                Gate(
                    gate_id="max_brier",
                    metric="brier_score",
                    aggregation=GateAggregation.MEAN,
                    operator=GateOperator.LESS_THAN_OR_EQUAL,
                    threshold=0.05,
                ),
                metric_results,
            )
        finally:
            await store.close()

    gate_result = asyncio.run(_run())
    # (0.9 - 1)^2 = 0.01, (0.1 - 0)^2 = 0.01 -> mean = 0.01
    assert gate_result.status.value == "passed"
    assert gate_result.observed_value == pytest.approx(0.01)
