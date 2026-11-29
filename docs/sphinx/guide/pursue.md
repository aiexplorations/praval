# Objective Loops: `pursue()` (experimental)

```{warning}
`praval.pursue`, `Agent.pursue()`, `Agent.apursue()`, `praval.pursue()`, and
`praval.apursue()` are **experimental** in v0.8.5.
```

`pursue()` runs a bounded generate-check-feedback loop inside a single agent:

1. Send `task` to the model (including any tool rounds for that attempt).
2. Run one or more programmer-defined checks on the reply.
3. If a check fails, format the failure feedback and send it as the next turn.
4. Stop when all checks pass (`stopped_by="passed"`), `max_attempts` is reached,
   a `BudgetConfig` stops the pursuit (`stopped_by="budget"`), `timeout` expires,
   or a reply repeats (`stopped_by="no_progress"`).

By default (`history="isolated"`), each pursuit uses a private transcript starting
from the agent's system message only, preventing cross-spore history leaks when
multiple spores run concurrently on one `@agent`. Use `commit="final"` or
`commit="all"` to copy results back into `conversation_history`.

```{important}
**Evaluation label-leak warning:** When using `pursue()` inside an evaluation
harness or benchmark, checks must inspect only the task, structure, or
executable properties (tests, schemas, invariants) — **never** a held-out
reference answer. Reading a reference answer inside a check leaks the label
into the agent's feedback loop.
```

## Example

```python
from praval import Agent, apursue, pursue
from praval.pursue import function_check

def has_code_block(reply: str) -> str | None:
    return None if "```python" in reply else "Include a ```python code block."

coder = Agent("coder", system_message="Write concise Python.")
result = coder.pursue(
    "Write slugify(text: str) -> str.",
    check=function_check(has_code_block),
    max_attempts=3,
)
print(result.passed, result.stopped_by, len(result.attempts), result.usage.total_tokens)
```

Inside an `@agent` handler, call `pursue(...)` or `await apursue(...)` just like
`chat()` / `achat()`.

## Built-in Checks

- `regex_check(pattern, feedback=...)`: regex format contract.
- `json_schema_check(schema)`: JSON parsing and Draft 2020-12 schema validation.
- `function_check(fn)`: adapts `fn(reply) -> bool | str | None`.
- `agent_check(judge_agent, rubric)`: grades replies via another `Agent` (metered under the pursuit).
- `decide_check(decision_runtime, noul, threshold=...)`: experimental check using `praval.decide.Noul`.

## Budget Forcing

When running thinking models with a bounded token limit, pass
`budget_forcing=BudgetForcingConfig(answer_max_tokens=512)` to `pursue()` or
`apursue()`. If an attempt is truncated mid-thinking (`response.truncated` with
empty `content` and non-empty `response.reasoning`), Praval closes the thinking
phase and issues a bounded follow-up call to extract the final answer, metering
both calls under the pursuit.

## API

```{automodule} praval.pursue
:members:
```
