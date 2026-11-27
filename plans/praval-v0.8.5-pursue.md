# Praval v0.8.5: `pursue()`, an objective loop inside one agent

Status: detail spec for WP9 of [praval-v0.8.5-plan.md](praval-v0.8.5-plan.md), 2026-11-27. Experimental in v0.8.5.

## 1. Problem

An agent in Praval can make several model calls today, but only in two ways:

1. The tool loop in `ModelRuntime` (`src/praval/model_runtime.py`, the `for round_index in range(0, round_limit)` loops). The model asks for a tool, Praval runs it, and Praval calls the model again, up to `max_tool_rounds`. The loop stops when the model answers without a tool call. The model decides when to stop. The programmer cannot state what "done" means.
2. Hand-written code that calls `chat()` several times in one handler. Each call adds turns to `Agent.conversation_history`. The programmer writes every step, every retry and every stop rule.

Praval has no primitive for this common pattern: give the agent a task and a rule for "done"; call the model; check the reply; if the check fails, send the failure back and call again; stop when the check passes or a limit is reached.

Two measured defects make the hand-written version unsafe in a Reef application (measured 2026-11-27 with Praval 0.8.4 and `v085/local-model-profiles`, Qwen3.5-2B on oMLX):

- An `@agent` has one `Agent` for its lifetime (`src/praval/decorators.py`, `underlying_agent = Agent(**agent_kwargs)`). Its history continues from one spore to the next, up to `max_history` (default 100). A second spore that asked "Was a secret word given earlier?" got the word from the first spore.
- `Agent._append_user_turn` sends a snapshot of the whole shared history. Concurrent spores on one agent can therefore see each other's turns in flight. (From the code; not yet reproduced in a test.)

## 2. Goal

Add `pursue()`: one call that runs an objective loop inside one agent, with a programmer-defined check, a private transcript, a budget, and a full record of every attempt. It must work in any Praval context: a single `Agent`, an `@agent` handler in a Reef pipeline, a web server, an evaluation harness. It must work with any provider and with or without tools.

## 3. Non-goals for v0.8.5

- No automatic planning or task decomposition. The programmer supplies the task and the check.
- No sampling and voting (several independent replies, then a vote). That needs per-call temperature and seeds; it is a candidate for v0.8.6 as `sample()`.
- No change to `chat()`, `generate()` or the tool loop.
- No checkpoint and resume of a pursuit (WP4 covers model rounds; resuming mid-pursuit is a follow-up).
- No change to the history scope of `@agent` itself (see Open decision 2).

## 4. Public API

### 4.1 Entry points

```python
# On an Agent instance
result = agent.pursue(task, check=..., max_attempts=3)
result = await agent.apursue(task, check=..., max_attempts=3)

# Inside an @agent handler, like chat() and achat()
from praval import pursue, apursue
result = pursue(task, check=..., max_attempts=3)
```

`pursue()` and `apursue()` in `praval` use the thread-local agent context, as `chat()` does. Outside an `@agent` function they raise `RuntimeError`, with the same message pattern as `chat()`.

### 4.2 Signature

```python
def pursue(
    self,
    task: str,
    *,
    check: Check | Sequence[Check],
    max_attempts: int = 3,
    feedback: FeedbackPolicy | None = None,
    history: Literal["isolated", "shared"] = "isolated",
    commit: Literal["none", "final", "all"] = "none",
    budget: BudgetConfig | None = None,
    timeout: float | None = None,
    stop_on_repeat: bool = True,
    on_exhausted: Literal["return_last", "return_best", "raise"] = "return_last",
    **call_options: Any,
) -> PursueResult: ...
```

| Parameter | Meaning |
|---|---|
| `task` | The first user message, as text (the same type as `chat()` accepts). |
| `check` | One check or a sequence of checks (section 4.3). With a sequence, all checks run in order on each reply; the attempt passes only if every check passes. The first failing check's feedback is used. |
| `max_attempts` | The maximum number of model replies that are checked. An attempt is one `chat()`-equivalent call, including its own tool rounds. Must be 1 to 50. With `max_attempts=1`, `pursue()` is one call plus a check. |
| `feedback` | How a failed check becomes the next user message (section 4.4). Default: `DefaultFeedback()`. |
| `history` | `"isolated"` (default): the pursuit uses a private transcript that starts from the agent's system message only. It does not read `conversation_history`, and it is safe under concurrency. `"shared"`: the pursuit reads and appends to `conversation_history`, as `chat()` does. |
| `commit` | For `history="isolated"`, what to copy into `conversation_history` at the end. `"none"` (default), `"final"` (the task and the returned answer, as one user/assistant pair), `"all"` (the full private transcript). Ignored for `"shared"`. |
| `budget` | A `BudgetConfig` for the whole pursuit, across all attempts. Evaluated with `UsageMeter.track(budget=...)` before each attempt. With policy `stop`, the pursuit ends with `stopped_by="budget"` and returns a result. It does not raise. `warn` and `downgrade_reasoning` behave as in WP5. |
| `timeout` | A wall-clock limit in seconds for the whole pursuit. The current attempt is cancelled with the WP2 cancellation semantics. Per-attempt timeouts stay in `call_options["timeout"]`. |
| `stop_on_repeat` | If a reply is identical to an earlier reply in the same pursuit, stop with `stopped_by="no_progress"`. At temperature 0, the same input gives the same output, so a repeat means that the feedback did not change anything. |
| `on_exhausted` | What to return when no attempt passed: the last reply, the reply with the highest `CheckResult.score` (ties go to the earlier attempt), or raise `PursuitFailedError` with the result attached. |
| `call_options` | Forwarded to every attempt, with the same names and strict-kwargs rules as `chat()`: `reasoning`, `allowed_tool_names`, `additional_system_message`, `max_tool_rounds`, `provider_options`, `timeout`, `metadata`, `response_schema`. Unknown names raise `TypeError` (WP1). |

### 4.3 Checks

```python
@dataclass(frozen=True)
class CheckResult:
    passed: bool
    feedback: str = ""                  # sent to the model when passed is False
    score: float | None = None          # optional, for on_exhausted="return_best"
    data: Mapping[str, Any] = field(default_factory=dict)  # recorded, never sent

class Check(Protocol):
    def __call__(self, reply: str, context: AttemptContext) -> CheckResult | bool: ...

@dataclass(frozen=True)
class AttemptContext:
    task: str
    attempt: int                         # 1-based
    previous: tuple[PursueAttempt, ...]  # earlier attempts of this pursuit
    agent_name: str
    pursue_id: str
```

- A check may return `bool` as a shorthand: `True` is `CheckResult(passed=True)`, and `False` is `CheckResult(passed=False, feedback="The reply did not pass the check.")`.
- `apursue()` accepts sync checks and `async def` checks. `pursue()` accepts sync checks only and raises `TypeError` for a coroutine function.
- If a check raises, the pursuit stops and raises `PursueCheckError` with the partial `PursueResult` attached. An exception in a check is a programming error, not a model failure; it must not be sent to the model.
- A check that needs structure can parse the reply itself, or the caller can pass `response_schema` in `call_options`. Then the reply is the structured output text, and a schema-validation failure counts as a failed check with the validation message as feedback.

Built-in helpers in `praval.pursue`:

| Helper | Purpose |
|---|---|
| `regex_check(pattern, feedback=...)` | Pass if the reply matches. For format contracts such as an answer tag. |
| `json_schema_check(schema)` | Pass if the reply parses as JSON and validates. Feedback lists the validation errors. |
| `function_check(fn)` | Adapt `fn(reply) -> bool | str | None`: a string is failure feedback, `None` or `True` is a pass. |
| `agent_check(judge_agent, rubric)` | Ask another `Agent` to judge the reply against a rubric. The judge replies `PASS` or `FAIL: <reason>`. The judge's calls are metered under the same pursuit. |
| `decide_check(noul, threshold)` | Use a `praval.decide` `Noul` decision (WP6) on the reply. Experimental, because WP6 probabilities are not calibrated. |

Examples of checks across contexts: run unit tests on generated code; validate a SQL query against a schema with `EXPLAIN`; check that an extracted invoice total equals the sum of its lines; check that a plan cites only documents that a retrieval step returned; check that a puzzle answer satisfies the puzzle's rules.

### 4.4 Feedback

```python
class FeedbackPolicy(Protocol):
    def __call__(self, failed: PursueAttempt, context: AttemptContext) -> str: ...
```

`DefaultFeedback(template=...)` renders:

```text
Your previous reply did not pass the check.
Reason: {feedback}
Revise your reply. Keep what was correct and fix the reason above.
```

The next attempt sends this as a new user turn in the pursuit transcript, after the failed reply. The model therefore sees the task, its earlier replies and the reasons for failure. A custom policy can, for example, send only the latest failure to keep the context short, or restate the task.

### 4.5 Result

```python
@dataclass(frozen=True)
class PursueAttempt:
    index: int                           # 1-based
    request: str                         # the user turn of this attempt
    reply: str
    check: CheckResult
    calls: tuple[ModelCall, ...]         # every provider request, including tool rounds and retries
    usage: UsageTotals
    duration_ms: float

@dataclass(frozen=True)
class PursueResult:
    answer: str                          # the selected reply
    passed: bool
    stopped_by: Literal["passed", "max_attempts", "budget", "timeout", "no_progress", "cancelled"]
    attempts: tuple[PursueAttempt, ...]
    selected: int                        # index of the attempt whose reply is `answer`
    usage: UsageTotals                   # sum over all attempts, including check-agent calls
    pursue_id: str
```

`str(result)` returns `result.answer`, so a pursuit can replace `chat()` in code that expects text.

### 4.6 Errors

| Error | When |
|---|---|
| `ValueError` | `max_attempts` outside 1 to 50; empty task; `commit` set with `history="shared"`. |
| `TypeError` | Unknown keyword argument (strict kwargs); async check passed to sync `pursue()`. |
| `PursueCheckError` | A check raised. `.result` holds the partial result, `.__cause__` the original exception. |
| `PursuitFailedError` | `on_exhausted="raise"` and no attempt passed. `.result` holds the full result. |
| Provider errors | Propagate as today, after the provider's own retries. `.pursue_result` is attached with the attempts completed so far. |

`BudgetExceededError` is not raised by `pursue()` for its own `budget`. The pursuit returns with `stopped_by="budget"`. An agent-level or run-level budget (WP5) that fires inside an attempt still raises as today.

## 5. Behaviour

1. Create `pursue_id` and an observation span `praval.pursue` (attributes: agent name, `max_attempts`, history mode, number of checks).
2. Build the transcript: for `"isolated"`, the agent's system message plus `task`; for `"shared"`, append `task` to `conversation_history` with the same lock and trim rules as `chat()`.
3. For each attempt: check the pursuit budget and timeout; run one model call with `call_options` (the full tool loop of that call runs here); record the `ModelCall`s; run the checks on the reply.
4. If the checks pass, stop with `stopped_by="passed"`. If the reply repeats an earlier reply and `stop_on_repeat` is set, stop with `"no_progress"`. Otherwise build the feedback turn and continue.
5. After the last attempt, select the answer by `on_exhausted`, apply `commit`, close the span, and return.
6. Cancellation of `apursue()` follows WP2: the active stream closes, no later attempt starts, nothing late is committed, and the result is `stopped_by="cancelled"` if the caller awaits it with `asyncio.shield`; otherwise `CancelledError` propagates.

Concurrency: with `history="isolated"`, several pursuits on one agent may run at the same time from different Reef threads, and their transcripts never mix. With `history="shared"`, they follow the existing `chat()` rules.

Metering: every model call is recorded in `agent.usage` as today, with `metadata` keys `pursue_id` and `pursue_attempt`. `result.usage` is the exact sum for this pursuit, including calls that `agent_check` makes.

Observability (WP3): new `ModelEvent` types `pursue_attempt_start`, `pursue_check` (passed, score, feedback length) and `pursue_end` (stopped_by, attempts). Child spans `praval.pursue.attempt` and `praval.pursue.check`. Check feedback text is recorded only when the agent's observation settings allow message content.

## 6. Usage examples

Single agent with a deterministic check:

```python
from praval import Agent
from praval.pursue import function_check

def tests_pass(reply: str) -> str | None:
    report = run_unit_tests(extract_code(reply))
    return None if report.ok else report.summary   # string = failure feedback

coder = Agent("coder", system_message="Write Python. Reply with one code block.")
result = coder.pursue("Write slugify(text) for the tests in spec.md.",
                      check=function_check(tests_pass), max_attempts=4)
print(result.passed, result.stopped_by, len(result.attempts), result.usage.output_tokens)
```

Inside a Reef pipeline, with a judge agent and a budget:

```python
from praval import agent, broadcast, pursue
from praval.metering import BudgetConfig
from praval.pursue import agent_check

@agent("drafter", responds_to=["draft_request"])
def drafter(spore):
    result = pursue(
        spore.knowledge["brief"],
        check=agent_check(reviewer, rubric="Every claim cites a source from the brief."),
        max_attempts=3,
        budget=BudgetConfig(max_total_tokens=20_000),
    )
    broadcast({"type": "draft_ready", "request_id": spore.knowledge["request_id"],
               "draft": result.answer, "passed": result.passed})
```

Evaluation harness (for example praval_rsi): a check may use only the task itself, never a held-out reference answer. A check that sees the reference answer leaks the label into the agent's work. The guide must state this.

## 7. Files

- New `src/praval/pursue.py`: `CheckResult`, `AttemptContext`, `PursueAttempt`, `PursueResult`, `DefaultFeedback`, the helpers, `PursueCheckError`, `PursuitFailedError`, and the loop engine shared by sync and async paths.
- `src/praval/core/agent.py`: `Agent.pursue()` and `Agent.apursue()`; a private transcript path that reuses `_runtime_call_options` and the request path of `chat()` without touching `conversation_history`.
- `src/praval/decorators.py`: context functions `pursue()` and `apursue()`, with the same timeout and token handling as `chat()`/`achat()`.
- `src/praval/core/exceptions.py`: the two new errors (subclasses of `PravalError`).
- `src/praval/__init__.py`, `docs/api-surface.toml`: export `pursue`, `apursue` and the `praval.pursue` module, marked experimental.
- `docs/sphinx/guide/pursue.md`: concepts, the label-leak warning, examples, interaction with tools, budgets and streaming.
- `examples/0NN_pursue_verifier.py`: offline example with a stub provider; add it to `examples/manifest.toml`.
- `CHANGELOG.md`, `docs/releases/RELEASE_NOTES_0.8.5.md`.

## 8. Tests

Unit tests with a scripted provider (no network), in `tests/test_pursue.py`:

1. Pass on attempt 1: one call, `stopped_by="passed"`, no feedback turn.
2. Pass on attempt 2: the second request contains the first reply and the feedback text.
3. `max_attempts` reached: `stopped_by="max_attempts"`; `on_exhausted` returns last, best (by score, earlier on ties), or raises `PursuitFailedError` with the result.
4. `stop_on_repeat`: identical replies stop with `"no_progress"`.
5. Budget `stop`: the pursuit ends before the next attempt; `result.usage` equals the sum of the recorded calls.
6. `history="isolated"`: `conversation_history` is unchanged for `commit="none"`; holds exactly one pair for `"final"`; holds the full transcript for `"all"`.
7. Concurrency: 8 pursuits on one agent from 8 threads; each request transcript contains only its own task.
8. `history="shared"`: same history behaviour as repeated `chat()` calls.
9. Tool loop inside an attempt: tool rounds do not count as attempts; their `ModelCall`s appear in `PursueAttempt.calls`.
10. Check errors: a raising check gives `PursueCheckError` with the partial result; the exception text is never sent to the provider.
11. Async: `apursue()` with an async check; cancellation stops before the next attempt and commits nothing late.
12. Decorator context: `pursue()` inside `@agent` uses the handler's agent; outside raises `RuntimeError`.
13. Strict kwargs: unknown option raises `TypeError` naming it.
14. `response_schema`: a schema failure becomes a failed check with the validation message.
15. `agent_check`: judge calls are included in `result.usage`.
16. Events and spans: order `pursue_attempt_start`, model events, `pursue_check`, ..., `pursue_end`.

Live certification (WP8 matrix): one local model (for example Qwen3.5-2B on oMLX) and one hosted model, each with a deterministic check, recorded in `evidence/v085-pursue.json`.

## 9. Acceptance

- All tests in section 8 pass on Python 3.10 to 3.14; coverage floors hold; `check_types.py`, `check_api_surface.py` and Sphinx `-W` pass.
- The offline example runs against the built wheel.
- Evidence from a real workload: the praval_rsi stopgap (an application-level version of this loop, built first to test the design) reports score and total tokens for one call against `pursue`-style attempts on four Reasoning Gym families with question-only checks. The API above is adjusted if that evidence shows a problem.

## 10. Open decisions

1. **Name.** `pursue()` is proposed. Alternatives: `solve()`, `attempt()`, `loop()`.
2. **History scope for `@agent`.** The cross-spore history leak in section 1 also affects plain `chat()` in handlers. Proposed for a separate item: `@agent(..., history="per_spore" | "agent")`, default `"agent"` in v0.8.5 for compatibility, with a deprecation note. `pursue(history="isolated")` already avoids the leak for pursuits.
3. **Default `max_attempts`.** 3 is proposed. A lower default limits cost surprises.
4. **Feedback placement.** Proposed: feedback as a user turn. Alternative: as `additional_system_message` on the next attempt, which keeps the transcript shorter but hides the reason from the history.
