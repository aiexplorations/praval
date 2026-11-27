"""Calibration metrics (Brier score and Expected Calibration Error) for praval.eval."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, List, Optional, Sequence, Tuple, Union

from .metrics import _DeterministicMetric
from .models import MetricResult, ResultStatus

if TYPE_CHECKING:
    from .runner import JudgeContext


@dataclass(frozen=True)
class CalibrationBin:
    """Statistics for one confidence bin in an Expected Calibration Error report."""

    bin_index: int
    lower: float
    upper: float
    count: int
    avg_confidence: float
    avg_accuracy: float
    gap: float


@dataclass(frozen=True)
class CalibrationReport:
    """Aggregate calibration report over a labelled probability dataset."""

    count: int
    brier_score: float
    ece: float
    num_bins: int
    bins: Tuple[CalibrationBin, ...]


def _validate_pairs(
    predictions: Sequence[float],
    outcomes: Sequence[Union[bool, int, float]],
) -> List[Tuple[float, float]]:
    if len(predictions) != len(outcomes):
        raise ValueError(
            f"predictions ({len(predictions)}) and outcomes ({len(outcomes)}) "
            "must have the same length"
        )
    if not predictions:
        raise ValueError("predictions and outcomes must not be empty")
    pairs: List[Tuple[float, float]] = []
    for idx, (pred, outcome) in enumerate(zip(predictions, outcomes)):
        p = float(pred)
        if not math.isfinite(p) or not (0.0 <= p <= 1.0):
            raise ValueError(
                f"Prediction at index {idx} must be finite and in [0.0, 1.0], "
                f"got {pred!r}"
            )
        if isinstance(outcome, bool):
            y = 1.0 if outcome else 0.0
        elif isinstance(outcome, (int, float)) and outcome in (0, 1, 0.0, 1.0):
            y = float(outcome)
        else:
            raise ValueError(
                f"Outcome at index {idx} must be boolean or 0/1, got {outcome!r}"
            )
        pairs.append((p, y))
    return pairs


def brier_score(
    predictions: Sequence[float],
    outcomes: Sequence[Union[bool, int, float]],
) -> float:
    """Compute the mean Brier score over predicted probabilities and binary outcomes."""
    pairs = _validate_pairs(predictions, outcomes)
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


def expected_calibration_error(
    predictions: Sequence[float],
    outcomes: Sequence[Union[bool, int, float]],
    *,
    num_bins: int = 10,
) -> CalibrationReport:
    """Compute Expected Calibration Error (ECE) and Brier score over bins."""
    if num_bins < 1:
        raise ValueError("num_bins must be at least 1")
    pairs = _validate_pairs(predictions, outcomes)
    n = len(pairs)
    brier = sum((p - y) ** 2 for p, y in pairs) / n

    buckets: List[List[Tuple[float, float]]] = [[] for _ in range(num_bins)]
    for p, y in pairs:
        idx = min(int(p * num_bins), num_bins - 1)
        buckets[idx].append((p, y))

    bins: List[CalibrationBin] = []
    ece = 0.0
    for idx, bucket in enumerate(buckets):
        lower = idx / num_bins
        upper = (idx + 1) / num_bins
        count = len(bucket)
        if count == 0:
            bins.append(
                CalibrationBin(
                    bin_index=idx,
                    lower=lower,
                    upper=upper,
                    count=0,
                    avg_confidence=0.0,
                    avg_accuracy=0.0,
                    gap=0.0,
                )
            )
            continue
        avg_conf = sum(p for p, _ in bucket) / count
        avg_acc = sum(y for _, y in bucket) / count
        gap = abs(avg_acc - avg_conf)
        ece += (count / n) * gap
        bins.append(
            CalibrationBin(
                bin_index=idx,
                lower=lower,
                upper=upper,
                count=count,
                avg_confidence=avg_conf,
                avg_accuracy=avg_acc,
                gap=gap,
            )
        )

    return CalibrationReport(
        count=n,
        brier_score=brier,
        ece=ece,
        num_bins=num_bins,
        bins=tuple(bins),
    )


def _extract_probability(output: Any) -> Optional[float]:
    if isinstance(output, (int, float)) and not isinstance(output, bool):
        return float(output)
    prob = getattr(output, "probability", None)
    if prob is not None:
        return float(prob)
    if isinstance(output, dict) and output.get("probability") is not None:
        return float(output["probability"])
    return None


def _extract_outcome(expected: Any) -> Optional[float]:
    if isinstance(expected, bool):
        return 1.0 if expected else 0.0
    if isinstance(expected, (int, float)) and expected in (0, 1, 0.0, 1.0):
        return float(expected)
    if isinstance(expected, dict):
        for key in ("outcome", "label", "expected"):
            if key in expected:
                return _extract_outcome(expected[key])
    return None


class BrierScoreMetric(_DeterministicMetric):
    """Per-case Brier score metric for gating decision calibration in EvalRunner."""

    name = "brier_score"

    async def evaluate(self, context: "JudgeContext") -> MetricResult:
        if context.case.expected_output is None:
            return self._result(context, status=ResultStatus.SKIPPED)
        prob = _extract_probability(context.target_result.output)
        outcome = _extract_outcome(context.case.expected_output)
        if prob is None or outcome is None:
            return self._result(
                context,
                status=ResultStatus.ERROR,
                error_type="ValueError",
            )
        if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
            return self._result(
                context,
                status=ResultStatus.ERROR,
                error_type="ValueError",
            )
        return self._result(
            context,
            status=ResultStatus.PASSED,
            score=(prob - outcome) ** 2,
        )


__all__ = [
    "CalibrationBin",
    "CalibrationReport",
    "BrierScoreMetric",
    "brier_score",
    "expected_calibration_error",
]
