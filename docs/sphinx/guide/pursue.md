# Objective Loops: `pursue()` (experimental)

```{warning}
`praval.pursue`, `Agent.pursue()`, `Agent.apursue()`, `praval.pursue()`,
`praval.apursue()`, and `BudgetForcingConfig` are **experimental** in v0.8.5.
```

`pursue()` runs a bounded generate-check-feedback loop inside a single agent:

1. Send `task` to the model (including any tool rounds for that attempt; tool
   rounds do not count as extra attempts).
2. Run one or more programmer-defined checks on the reply.
3. If a check fails, format the failure reason via `feedback` (default:
   `DefaultFeedback`) and send it as the next user turn.
4. Stop when all checks pass (`stopped_by="passed"`), `max_attempts` is
   reached (`stopped_by="max_attempts"`), a pursuit `budget` triggers
   (`stopped_by="budget"`, returning without raising), `timeout` expires
   (`stopped_by="timeout"`), or a non-empty reply repeats
   (`stopped_by="no_progress"`).

## Parameters

| Parameter | Default | Meaning |
| --- | --- | --- |
| `task` | required | Initial user prompt text. |
| `check` | required | One `Check` callable or a sequence of checks (all must pass; first failure's feedback is used). |
| `max_attempts` | `3` | Maximum checked replies (`1` to `50`). |
| `feedback` | `DefaultFeedback()` | Formats a failed `PursueAttempt` and `AttemptContext` into the next user turn. |
| `history` | `"isolated"` | `"isolated"` uses a private transcript starting from the system message only (safe under concurrent spores); `"shared"` reads/appends `conversation_history`. |
| `commit` | `"none"` | For `history="isolated"`, copy `"none"`, `"final"` (task + selected answer), or `"all"` (full private transcript) into `conversation_history`. |
| `budget` | `None` | Pursuit-wide `BudgetConfig` across all attempts and judge calls. Under `policy="stop"`, returns `stopped_by="budget"` cleanly. |
| `budget_forcing` | `None` | Optional `BudgetForcingConfig` to close cut thinking traces and elicit a bounded final answer. |
| `timeout` | `None` | Wall-clock deadline in seconds for the whole pursuit. |
| `stop_on_repeat` | `True` | Stop with `stopped_by="no_progress"` if a non-empty reply repeats an earlier reply. |
| `on_exhausted` | `"return_last"` | `"return_last"`, `"return_best"` (highest `CheckResult.score`, ties go to earlier attempt), or `"raise"` (`PursuitFailedError`). |
| `**call_options` | — | Forwarded to every attempt with strict-kwargs validation (`reasoning`, `response_schema`, `allowed_tool_names`, `provider_options`, `max_tool_rounds`, etc.). |

## Transcript Isolation and Concurrency

With `history="isolated"` (the default), concurrent spores invoking `pursue()`
on the same `@agent` never see each other's turns in flight and never pollute
`agent.conversation_history` unless `commit="final"` or `commit="all"` is
explicitly requested.

```{important}
**Evaluation label-leak warning:** When using `pursue()` inside an evaluation
harness or benchmark, checks must inspect only the task, structure, or
executable properties (unit tests, JSON schemas, arithmetic invariants) —
**never** a held-out reference answer. Reading a reference answer inside a
check leaks the label into the agent's feedback loop.
```

## Examples

### Single agent with a deterministic check and budget

```python
import json
from praval import Agent, BudgetConfig
from praval.pursue import function_check

def valid_invoice(reply: str) -> str | None:
    try:
        data = json.loads(reply)
    except json.JSONDecodeError as exc:
        return f"Reply must be valid JSON only ({exc.msg})."
    items = data.get("items", [])
    if len(items) != 3:
        return "Provide exactly 3 items."
    total = sum(item["price"] for item in items)
    if total != 100 or data.get("total") != 100:
        return f"Item prices sum to {total}, but must sum to 100 and match 'total'."
    return None

agent = Agent(
    "invoicer",
    provider="openai-compatible",
    model="Qwen3.5-2B-MLX-4bit",
    config={"base_url": "http://localhost:8000/v1", "api_key_env": "OMLX_KEY"},
)

result = agent.pursue(
    "Create an invoice JSON with 3 items whose integer prices sum to 100.",
    check=function_check(valid_invoice),
    max_attempts=4,
    budget=BudgetConfig(max_total_tokens=8_000, policy="stop"),
)
print(result.passed, result.stopped_by, len(result.attempts), result.usage.total_tokens)
print(str(result))  # str(result) returns result.answer
```

### Inside an `@agent` Reef handler with a judge agent

```python
from praval import Agent, BudgetConfig, agent, broadcast, pursue
from praval.pursue import agent_check

reviewer = Agent("reviewer", provider="openai-compatible", model="LFM2.5-1.2B-Instruct-MLX-8bit", config=OMLX_CONFIG)

@agent("drafter", provider="openai-compatible", model="Qwen3.5-9B-MLX-4bit", config=OMLX_CONFIG, responds_to=["draft_request"])
def drafter(spore):
    res = pursue(
        spore.knowledge["brief"],
        check=agent_check(reviewer, rubric="Every claim must cite a source from the brief."),
        max_attempts=3,
        budget=BudgetConfig(max_total_tokens=20_000),
    )
    broadcast({"type": "draft_ready", "draft": res.answer, "passed": res.passed})
```

### Budget forcing for thinking models

When running a thinking model with a tight `max_tokens` limit, pass
`budget_forcing=BudgetForcingConfig(answer_max_tokens=256)`. If an attempt is
cut mid-thinking (`response.truncated` with empty `content` and non-empty
`response.reasoning`), Praval closes the thinking phase and sends a bounded
follow-up call to elicit the final answer, metering both calls under the
pursuit:

```python
from praval import Agent, BudgetForcingConfig

res = agent.pursue(
    "What is 17 * 23? Put the final number in your reply.",
    check=lambda reply, ctx: "391" in reply,
    max_attempts=2,
    budget_forcing=BudgetForcingConfig(answer_max_tokens=128),
)
```

## Built-in Checks

- `regex_check(pattern, feedback=...)`: regex format contract.
- `json_schema_check(schema)`: JSON parsing and Draft 2020-12 schema validation.
- `function_check(fn)`: adapts `fn(reply) -> bool | str | None` (`None`/`True` passes; string is feedback).
- `agent_check(judge_agent, rubric)`: grades replies via another `Agent` (judge calls are included in `result.usage`).
- `decide_check(decision_runtime, noul, threshold=...)`: experimental check using `praval.decide.Noul`.

## Errors

- `ValueError`: invalid `max_attempts`, empty `task`, or non-`"none"` `commit` with `history="shared"`.
- `TypeError`: unknown keyword option or passing an `async def` check to sync `pursue()`.
- `PursueCheckError`: a check raised an exception (`.result` holds the partial `PursueResult`, `.__cause__` the original exception; exception text is never sent to the model).
- `PursuitFailedError`: raised when `on_exhausted="raise"` and no attempt passed (`.result` holds the full `PursueResult`).

## API

```{automodule} praval.pursue
:members:
```
