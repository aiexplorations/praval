# Decision models (experimental)

```{warning}
`praval.decide` is **experimental** in v0.8.5. Returned probabilities are
provider-reported estimates and are **not** claimed to be calibrated prior to
evaluation on representative tasks using `praval.eval` (`brier_score`,
`expected_calibration_error`, and `BrierScoreMetric`).
```

`praval.decide` provides a separate `DecisionRuntime` decoupled from
`ModelRuntime` for typed judgment calls:

- `Noul`: binary/boolean judgment with a probability estimate and `threshold`.
- `Choice`: discrete selection over two or more named options with per-option probabilities.
- `Score`: numeric/ordinal rubric score within `[min_value, max_value]`.
- `DecisionResult`: immutable result carrying `primitive`, `value`, `probability`,
  `probabilities`, `provider`, `model`, `rationale`, `provenance`, `usage`, and
  `calibrated` (defaults to `False`).
- `DecisionProvider`: structural protocol for decision model adapters.
- `JevDecisionAdapter`: first adapter targeting TypeSafe's Jev HTTP API.

Calls through `DecisionRuntime` are metered via `UsageMeter`
(`operation="decide"`, `modality="decision"`) and traced via OpenTelemetry
(`decision.invoke`).

## Running Decisions

```python
from praval.decide import Choice, DecisionRuntime, JevDecisionAdapter, Noul, Score
from praval.metering import UsageMeter

adapter = JevDecisionAdapter(api_key="...", model="jev-v1")
runtime = DecisionRuntime(adapter, agent_name="triage")

meter = UsageMeter()
with meter.track():
    urgent = runtime.decide(Noul(prompt="Does this incident require paging?", threshold=0.7))
    route = runtime.decide(Choice(prompt="Route ticket", options=("billing", "infra")))
    clarity = runtime.decide(Score(prompt="Rate clarity", min_value=1.0, max_value=5.0))

print(urgent.value, urgent.probability, urgent.calibrated)
print(meter.totals_by_modality()["decision"])
```

## Measuring and Gating Calibration with `praval.eval`

Pair `DecisionRuntime` with `praval.eval` calibration utilities before relying
on probabilities in production:

```python
from praval.eval import brier_score, expected_calibration_error

predictions = [0.85, 0.20, 0.90, 0.15]
outcomes = [True, False, True, False]

report = expected_calibration_error(predictions, outcomes, num_bins=10)
print(f"Brier={report.brier_score:.4f}, ECE={report.ece:.4f}")
```

In automated CI evaluation suites, register `BrierScoreMetric()` in
`EvalRunner` and gate its mean score with `Gate(metric="brier_score",
aggregation=GateAggregation.MEAN, operator=GateOperator.LESS_THAN_OR_EQUAL,
threshold=0.05)`.

## API

```{automodule} praval.decide
:members:
```
