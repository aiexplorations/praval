"""Experimental objective loop primitive ``pursue()`` / ``apursue()`` (v0.8.5).

.. warning::
   ``praval.pursue`` is **experimental** in v0.8.5. It runs a bounded
   generate-check-feedback loop inside a single agent with an isolated
   transcript by default, budget enforcement, and exact usage accounting.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    Union,
    runtime_checkable,
)

from .core.exceptions import (
    ProviderError,
    ProviderInvalidResponseError,
    PursueCheckError,
    PursuitFailedError,
)
from .metering import BudgetConfig, ModelCall, UsageMeter, UsageTotals
from .models import BudgetForcingConfig, ReasoningConfig
from .runtime_observation import operation_span

logger = logging.getLogger(__name__)

StoppedBy = Literal[
    "passed",
    "max_attempts",
    "budget",
    "timeout",
    "no_progress",
    "cancelled",
]
HistoryMode = Literal["isolated", "shared"]
CommitMode = Literal["none", "final", "all"]
ExhaustedPolicy = Literal["return_last", "return_best", "raise"]


@dataclass(frozen=True)
class CheckResult:
    """Outcome of running a check against one model reply."""

    passed: bool
    feedback: str = ""
    score: Optional[float] = None
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PursueAttempt:
    """Record of one attempt (one model invocation plus its tool rounds)."""

    index: int
    request: str
    reply: str
    check: CheckResult
    calls: Tuple[ModelCall, ...]
    usage: UsageTotals
    duration_ms: float


@dataclass(frozen=True)
class AttemptContext:
    """Read-only context passed to checks and feedback policies."""

    task: str
    attempt: int
    previous: Tuple[PursueAttempt, ...]
    agent_name: str
    pursue_id: str


@dataclass(frozen=True)
class PursueResult:
    """Aggregate result of a ``pursue()`` or ``apursue()`` run."""

    answer: str
    passed: bool
    stopped_by: StoppedBy
    attempts: Tuple[PursueAttempt, ...]
    selected: int
    usage: UsageTotals
    pursue_id: str

    def __str__(self) -> str:
        return self.answer


@runtime_checkable
class Check(Protocol):
    """Callable checking a reply; may return ``CheckResult`` or ``bool``."""

    def __call__(
        self, reply: str, context: AttemptContext
    ) -> Union[CheckResult, bool]: ...


@runtime_checkable
class FeedbackPolicy(Protocol):
    """Callable turning a failed attempt into the next user turn."""

    def __call__(self, failed: PursueAttempt, context: AttemptContext) -> str: ...


class DefaultFeedback:
    """Default feedback formatter sending the failure reason as the next turn."""

    DEFAULT_TEMPLATE = (
        "Your previous reply did not pass the check.\n"
        "Reason: {feedback}\n"
        "Revise your reply. Keep what was correct and fix the reason above."
    )

    def __init__(self, template: Optional[str] = None) -> None:
        self.template = template or self.DEFAULT_TEMPLATE

    def __call__(self, failed: PursueAttempt, context: AttemptContext) -> str:
        reason = failed.check.feedback or "The reply did not pass the check."
        return self.template.format(
            feedback=reason,
            attempt=context.attempt,
            task=context.task,
        )


def _normalize_check_result(raw: Any) -> CheckResult:
    if isinstance(raw, CheckResult):
        return raw
    if isinstance(raw, bool):
        if raw:
            return CheckResult(passed=True)
        return CheckResult(passed=False, feedback="The reply did not pass the check.")
    raise TypeError(f"Check must return CheckResult or bool, got {type(raw).__name__}")


def regex_check(
    pattern: str,
    *,
    feedback: Optional[str] = None,
    flags: int = 0,
) -> Callable[[str, AttemptContext], CheckResult]:
    """Pass if ``reply`` matches regular expression ``pattern``."""
    compiled = re.compile(pattern, flags)
    msg = feedback or f"Reply must match pattern: {pattern}"

    def _check(reply: str, context: AttemptContext) -> CheckResult:
        if compiled.search(reply):
            return CheckResult(passed=True, score=1.0)
        return CheckResult(passed=False, feedback=msg, score=0.0)

    return _check


def json_schema_check(
    schema: Mapping[str, Any],
) -> Callable[[str, AttemptContext], CheckResult]:
    """Pass if ``reply`` parses as JSON and validates against ``schema``."""
    import jsonschema

    validator = jsonschema.Draft202012Validator(dict(schema))

    def _check(reply: str, context: AttemptContext) -> CheckResult:
        try:
            parsed = json.loads(reply)
        except json.JSONDecodeError as exc:
            return CheckResult(
                passed=False,
                feedback=f"Reply is not valid JSON: {exc.msg}",
                score=0.0,
            )
        errors = sorted(validator.iter_errors(parsed), key=lambda e: list(e.path))
        if not errors:
            return CheckResult(passed=True, score=1.0, data={"parsed": parsed})
        summary = "; ".join(err.message for err in errors[:5])
        return CheckResult(
            passed=False,
            feedback=f"JSON failed schema validation: {summary}",
            score=0.0,
            data={"error_count": len(errors)},
        )

    return _check


def function_check(
    fn: Callable[[str], Union[bool, str, None]],
) -> Callable[[str, AttemptContext], CheckResult]:
    """Adapt ``fn(reply) -> bool | str | None`` into a ``Check``."""

    def _check(reply: str, context: AttemptContext) -> CheckResult:
        outcome = fn(reply)
        if outcome is None or outcome is True:
            return CheckResult(passed=True, score=1.0)
        if outcome is False:
            return CheckResult(
                passed=False,
                feedback="The reply did not pass the check.",
                score=0.0,
            )
        if isinstance(outcome, str):
            return CheckResult(passed=False, feedback=outcome, score=0.0)
        raise TypeError(
            "function_check callable must return bool, str, or None, "
            f"got {type(outcome).__name__}"
        )

    return _check


def agent_check(
    judge_agent: Any,
    rubric: str,
) -> Callable[[str, AttemptContext], CheckResult]:
    """Ask ``judge_agent`` to grade a reply against ``rubric`` (PASS / FAIL: ...)."""

    def _check(reply: str, context: AttemptContext) -> CheckResult:
        prompt = (
            "Evaluate the following reply against the rubric.\n"
            f"Rubric: {rubric}\n"
            f"Task: {context.task}\n"
            f"Reply: {reply}\n"
            "Respond with exactly 'PASS' if it satisfies the rubric, or "
            "'FAIL: <concise reason>' if it does not."
        )
        verdict = str(judge_agent.generate(prompt).content or "").strip()
        upper = verdict.upper()
        if upper == "PASS" or upper.startswith("PASS\n") or upper.startswith("PASS "):
            return CheckResult(passed=True, score=1.0, data={"verdict": verdict})
        reason = verdict
        if upper.startswith("FAIL:"):
            reason = verdict[5:].strip()
        elif upper.startswith("FAIL"):
            reason = verdict[4:].strip()
        return CheckResult(
            passed=False,
            feedback=reason or "Judge agent rejected the reply.",
            score=0.0,
            data={"verdict": verdict},
        )

    return _check


def decide_check(
    decision_runtime: Any,
    noul: Any,
    threshold: Optional[float] = None,
) -> Callable[[str, AttemptContext], CheckResult]:
    """Experimental check using a ``praval.decide`` ``Noul`` primitive."""
    from .decide import Noul

    def _check(reply: str, context: AttemptContext) -> CheckResult:
        effective_threshold = (
            threshold if threshold is not None else getattr(noul, "threshold", 0.5)
        )
        spec = Noul(
            prompt=f"{noul.prompt}\n\nReply:\n{reply}",
            context=noul.context,
            threshold=effective_threshold,
            metadata=dict(noul.metadata),
        )
        decision = decision_runtime.decide(spec)
        prob = decision.probability
        passed = (
            bool(prob >= effective_threshold)
            if prob is not None
            else bool(decision.value)
        )
        feedback = (
            ""
            if passed
            else (
                decision.rationale
                or f"Decision probability {prob} was below threshold "
                f"{effective_threshold}"
            )
        )
        return CheckResult(
            passed=passed,
            feedback=feedback,
            score=prob,
            data={"decision_value": decision.value, "calibrated": decision.calibrated},
        )

    return _check


def _validate_pursue_args(
    task: str,
    check: Any,
    max_attempts: int,
    history: HistoryMode,
    commit: CommitMode,
    on_exhausted: ExhaustedPolicy,
    *,
    allow_async_checks: bool,
) -> List[Callable[..., Any]]:
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a non-empty string")
    if not isinstance(max_attempts, int) or not (1 <= max_attempts <= 50):
        raise ValueError("max_attempts must be an integer between 1 and 50")
    if history not in ("isolated", "shared"):
        raise ValueError(f"Unsupported history mode: {history!r}")
    if commit not in ("none", "final", "all"):
        raise ValueError(f"Unsupported commit mode: {commit!r}")
    if history == "shared" and commit != "none":
        raise ValueError("commit cannot be set when history='shared'")
    if on_exhausted not in ("return_last", "return_best", "raise"):
        raise ValueError(f"Unsupported on_exhausted policy: {on_exhausted!r}")

    checks: List[Callable[..., Any]] = (
        list(check) if isinstance(check, (list, tuple)) else [check]
    )
    if not checks:
        raise ValueError("At least one check must be provided")
    for item in checks:
        if not callable(item):
            raise TypeError(f"Check must be callable, got {type(item).__name__}")
        if not allow_async_checks and inspect.iscoroutinefunction(item):
            raise TypeError(
                "Async checks require apursue(); sync pursue() accepts sync checks only"
            )
    return checks


def _select_attempt(
    attempts: List[PursueAttempt],
    *,
    passed: bool,
    on_exhausted: ExhaustedPolicy,
) -> Tuple[int, str]:
    if not attempts:
        return 0, ""
    if passed or on_exhausted == "return_last" or on_exhausted == "raise":
        chosen = attempts[-1]
        return chosen.index, chosen.reply
    # return_best: highest non-None score; ties go to earlier attempt
    best = attempts[0]
    best_score = best.check.score if best.check.score is not None else float("-inf")
    for att in attempts[1:]:
        score = att.check.score if att.check.score is not None else float("-inf")
        if score > best_score:
            best = att
            best_score = score
    return best.index, best.reply


def _downgrade_reasoning_option(call_options: Dict[str, Any]) -> None:
    ladder = ("xhigh", "high", "medium", "low", "none")
    current = call_options.get("reasoning")
    if isinstance(current, ReasoningConfig) and current.effort in ladder:
        idx = ladder.index(current.effort)
        call_options["reasoning"] = current.model_copy(
            update={"effort": ladder[min(idx + 1, len(ladder) - 1)]}
        )
    elif isinstance(current, str):
        lowered = current.strip().lower()
        if lowered in ladder:
            idx = ladder.index(lowered)
            call_options["reasoning"] = ladder[min(idx + 1, len(ladder) - 1)]


def _commit_isolated_history(
    agent: Any,
    *,
    commit: CommitMode,
    task: str,
    answer: str,
    transcript: List[Dict[str, Any]],
) -> None:
    if commit == "none":
        return
    with agent._history_lock:
        if commit == "final":
            agent.conversation_history.append({"role": "user", "content": task})
            agent.conversation_history.append({"role": "assistant", "content": answer})
        elif commit == "all":
            for msg in transcript:
                if msg.get("role") != "system":
                    agent.conversation_history.append(dict(msg))
        agent._trim_history()
        if agent.persist_state:
            agent._save_state()


def _initial_isolated_transcript(agent: Any) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    if getattr(agent.config, "system_message", None):
        messages.append({"role": "system", "content": agent.config.system_message})
    return messages


def _build_budget_force_request_args(
    agent: Any,
    *,
    transcript: List[Dict[str, Any]],
    cut_reasoning: str,
    budget_forcing: BudgetForcingConfig,
    base_options: Dict[str, Any],
    entry_point: str,
) -> Tuple[List[Dict[str, Any]], Any]:
    """Build messages and runtime options for a forced-answer follow-up call."""
    forced_messages = [
        *transcript,
        {
            "role": "user",
            "content": (
                f"Previous partial reasoning:\n{cut_reasoning}\n\n"
                f"{budget_forcing.force_text}"
            ),
        },
    ]
    force_opts = dict(base_options)
    p_opts = dict(force_opts.get("provider_options") or {})
    if getattr(agent, "provider_name", "") == "ollama-native":
        p_opts["think"] = False
    else:
        extra_body = dict(p_opts.get("extra_body") or {})
        ctk = dict(extra_body.get("chat_template_kwargs") or {})
        ctk["enable_thinking"] = False
        extra_body["chat_template_kwargs"] = ctk
        p_opts["extra_body"] = extra_body
    p_opts["empty_reply_retry"] = False
    force_opts["provider_options"] = p_opts
    force_opts.pop("reasoning", None)
    options = agent._runtime_call_options(force_opts, entry_point=entry_point)
    return forced_messages, options


def _run_budget_force_sync(
    agent: Any,
    *,
    transcript: List[Dict[str, Any]],
    cut_reasoning: str,
    budget_forcing: BudgetForcingConfig,
    base_options: Dict[str, Any],
) -> Any:
    forced_messages, options = _build_budget_force_request_args(
        agent,
        transcript=transcript,
        cut_reasoning=cut_reasoning,
        budget_forcing=budget_forcing,
        base_options=base_options,
        entry_point="pursue",
    )
    req_kwargs = {
        k: v
        for k, v in options.runtime_kwargs.items()
        if k not in {"checkpoint_hook", "run_id", "budget"}
    }
    req = agent.runtime._build_request(
        messages=options.request_messages(forced_messages),
        tools=options.tools,
        hitl_context=agent._build_hitl_context(str(uuid.uuid4())),
        **req_kwargs,
    )
    req.max_output_tokens = budget_forcing.answer_max_tokens
    return agent.runtime._invoke_with_retries(req, tools=options.tools)


async def _run_budget_force_async(
    agent: Any,
    *,
    transcript: List[Dict[str, Any]],
    cut_reasoning: str,
    budget_forcing: BudgetForcingConfig,
    base_options: Dict[str, Any],
) -> Any:
    forced_messages, options = _build_budget_force_request_args(
        agent,
        transcript=transcript,
        cut_reasoning=cut_reasoning,
        budget_forcing=budget_forcing,
        base_options=base_options,
        entry_point="apursue",
    )
    req_kwargs = {
        k: v
        for k, v in options.runtime_kwargs.items()
        if k not in {"checkpoint_hook", "run_id", "budget"}
    }
    req = agent.runtime._build_request(
        messages=options.request_messages(forced_messages),
        tools=options.tools,
        hitl_context=agent._build_hitl_context(str(uuid.uuid4())),
        **req_kwargs,
    )
    req.max_output_tokens = budget_forcing.answer_max_tokens
    return await agent.runtime._ainvoke_with_retries(req, tools=options.tools)


def _make_partial_result(
    *,
    attempts: List[PursueAttempt],
    stopped_by: StoppedBy,
    passed: bool,
    on_exhausted: ExhaustedPolicy,
    pursuit_meter: UsageMeter,
    pursue_id: str,
) -> PursueResult:
    selected_idx, answer = _select_attempt(
        attempts, passed=passed, on_exhausted=on_exhausted
    )
    return PursueResult(
        answer=answer,
        passed=passed,
        stopped_by=stopped_by,
        attempts=tuple(attempts),
        selected=selected_idx,
        usage=pursuit_meter.totals,
        pursue_id=pursue_id,
    )


def run_pursue(
    agent: Any,
    task: str,
    *,
    check: Union[Check, Sequence[Check]],
    max_attempts: int = 3,
    feedback: Optional[FeedbackPolicy] = None,
    history: HistoryMode = "isolated",
    commit: CommitMode = "none",
    budget: Optional[BudgetConfig] = None,
    budget_forcing: Optional[BudgetForcingConfig] = None,
    timeout: Optional[float] = None,
    stop_on_repeat: bool = True,
    on_exhausted: ExhaustedPolicy = "return_last",
    **call_options: Any,
) -> PursueResult:
    """Run a synchronous objective loop inside ``agent``."""
    checks = _validate_pursue_args(
        task,
        check,
        max_attempts,
        history,
        commit,
        on_exhausted,
        allow_async_checks=False,
    )
    # Validate call_options upfront with strict kwargs
    mutable_options = dict(call_options)
    agent._runtime_call_options(dict(mutable_options), entry_point="pursue")

    feedback_policy: FeedbackPolicy = feedback or DefaultFeedback()
    pursue_id = str(uuid.uuid4())
    pursuit_meter = UsageMeter()
    attempts: List[PursueAttempt] = []
    seen_replies: set[str] = set()
    stopped_by: StoppedBy = "max_attempts"
    passed = False
    deadline = (time.perf_counter() + float(timeout)) if timeout is not None else None

    transcript = _initial_isolated_transcript(agent) if history == "isolated" else []
    next_user_message = task

    with (
        operation_span(
            "praval.pursue",
            attributes={
                "praval.pursue.id": pursue_id,
                "praval.agent.name": agent.name,
                "praval.pursue.max_attempts": max_attempts,
                "praval.pursue.history": history,
                "praval.pursue.check_count": len(checks),
            },
        ),
        pursuit_meter.track(),
    ):
        for attempt_idx in range(1, max_attempts + 1):
            if deadline is not None and time.perf_counter() >= deadline:
                stopped_by = "timeout"
                break
            if budget is not None:
                violation = budget.evaluate(pursuit_meter, scope="pursuit")
                if violation is not None:
                    if violation.policy == "stop":
                        stopped_by = "budget"
                        break
                    if violation.policy == "warn":
                        logger.warning(
                            "Pursuit budget reached (%s=%s >= %s)",
                            violation.metric,
                            violation.actual,
                            violation.limit,
                        )
                    elif violation.policy == "downgrade_reasoning":
                        _downgrade_reasoning_option(mutable_options)

            attempt_meter = UsageMeter()
            attempt_started = time.perf_counter()
            call_meta = dict(mutable_options.get("metadata") or {})
            call_meta["pursue_id"] = pursue_id
            call_meta["pursue_attempt"] = attempt_idx
            attempt_call_options = {**mutable_options, "metadata": call_meta}
            if budget_forcing is not None and budget_forcing.enabled:
                p_opts = dict(attempt_call_options.get("provider_options") or {})
                p_opts.setdefault("empty_reply_retry", False)
                attempt_call_options["provider_options"] = p_opts

            schema_failure_msg: Optional[str] = None
            truncated_empty = False
            reply_text = ""

            with (
                operation_span(
                    "praval.pursue.attempt",
                    attributes={
                        "praval.pursue.id": pursue_id,
                        "praval.pursue.attempt": attempt_idx,
                    },
                ),
                attempt_meter.track(),
            ):
                try:
                    if history == "isolated":
                        transcript.append(
                            {"role": "user", "content": next_user_message}
                        )
                        options = agent._runtime_call_options(
                            attempt_call_options, entry_point="pursue"
                        )
                        response = agent.runtime.invoke(
                            messages=options.request_messages(list(transcript)),
                            tools=options.tools,
                            hitl_context=agent._build_hitl_context(str(uuid.uuid4())),
                            **options.runtime_kwargs,
                        )
                        reply_text = str(response.content or "")
                        if (
                            budget_forcing is not None
                            and budget_forcing.enabled
                            and response.truncated
                            and not reply_text.strip()
                            and response.reasoning
                            and response.reasoning.strip()
                        ):
                            forced_response = _run_budget_force_sync(
                                agent,
                                transcript=list(transcript),
                                cut_reasoning=response.reasoning,
                                budget_forcing=budget_forcing,
                                base_options=attempt_call_options,
                            )
                            reply_text = str(forced_response.content or "")
                            response = forced_response
                        truncated_empty = (
                            response.finish_reason == "length"
                            and not reply_text.strip()
                        )
                        transcript.append({"role": "assistant", "content": reply_text})
                    else:
                        response = agent.generate(
                            next_user_message, **attempt_call_options
                        )
                        reply_text = str(response.content or "")
                        truncated_empty = (
                            response.finish_reason == "length"
                            and not reply_text.strip()
                        )
                except ProviderInvalidResponseError as exc:
                    schema_failure_msg = str(exc)
                    reply_text = ""
                    if history == "isolated":
                        transcript.append({"role": "assistant", "content": reply_text})
                except ProviderError as exc:
                    partial = _make_partial_result(
                        attempts=attempts,
                        stopped_by="max_attempts",
                        passed=False,
                        on_exhausted="return_last",
                        pursuit_meter=pursuit_meter,
                        pursue_id=pursue_id,
                    )
                    setattr(exc, "pursue_result", partial)
                    raise

            ctx = AttemptContext(
                task=task,
                attempt=attempt_idx,
                previous=tuple(attempts),
                agent_name=agent.name,
                pursue_id=pursue_id,
            )

            if schema_failure_msg is not None:
                check_result = CheckResult(
                    passed=False, feedback=schema_failure_msg, score=0.0
                )
            elif truncated_empty:
                _downgrade_reasoning_option(mutable_options)
                check_result = CheckResult(
                    passed=False,
                    feedback=(
                        "Your previous reply was truncated (hit max_tokens during "
                        "reasoning/thinking) before producing a final answer. "
                        "Be concise and output the final answer directly."
                    ),
                    score=0.0,
                    data={"truncated": True, "finish_reason": "length"},
                )
            else:
                with operation_span(
                    "praval.pursue.check",
                    attributes={
                        "praval.pursue.id": pursue_id,
                        "praval.pursue.attempt": attempt_idx,
                    },
                ):
                    check_result = CheckResult(passed=True)
                    for chk in checks:
                        try:
                            raw_outcome = chk(reply_text, ctx)
                            normalized = _normalize_check_result(raw_outcome)
                        except Exception as exc:
                            partial_attempt = PursueAttempt(
                                index=attempt_idx,
                                request=next_user_message,
                                reply=reply_text,
                                check=CheckResult(passed=False, feedback=""),
                                calls=attempt_meter.calls,
                                usage=attempt_meter.totals,
                                duration_ms=(time.perf_counter() - attempt_started)
                                * 1000.0,
                            )
                            partial = _make_partial_result(
                                attempts=[*attempts, partial_attempt],
                                stopped_by="max_attempts",
                                passed=False,
                                on_exhausted="return_last",
                                pursuit_meter=pursuit_meter,
                                pursue_id=pursue_id,
                            )
                            raise PursueCheckError(
                                f"Check raised {type(exc).__name__} on attempt "
                                f"{attempt_idx}",
                                result=partial,
                            ) from exc
                        if not normalized.passed:
                            check_result = normalized
                            break
                        check_result = normalized

            attempt_record = PursueAttempt(
                index=attempt_idx,
                request=next_user_message,
                reply=reply_text,
                check=check_result,
                calls=attempt_meter.calls,
                usage=attempt_meter.totals,
                duration_ms=(time.perf_counter() - attempt_started) * 1000.0,
            )
            attempts.append(attempt_record)

            if check_result.passed:
                passed = True
                stopped_by = "passed"
                break
            if stop_on_repeat and not truncated_empty and reply_text in seen_replies:
                stopped_by = "no_progress"
                break
            if not truncated_empty:
                seen_replies.add(reply_text)
            next_user_message = feedback_policy(attempt_record, ctx)

    result = _make_partial_result(
        attempts=attempts,
        stopped_by=stopped_by,
        passed=passed,
        on_exhausted=on_exhausted,
        pursuit_meter=pursuit_meter,
        pursue_id=pursue_id,
    )
    if history == "isolated":
        _commit_isolated_history(
            agent,
            commit=commit,
            task=task,
            answer=result.answer,
            transcript=transcript,
        )
    if not passed and on_exhausted == "raise":
        raise PursuitFailedError(result=result)
    return result


async def arun_pursue(
    agent: Any,
    task: str,
    *,
    check: Union[Check, Sequence[Check]],
    max_attempts: int = 3,
    feedback: Optional[FeedbackPolicy] = None,
    history: HistoryMode = "isolated",
    commit: CommitMode = "none",
    budget: Optional[BudgetConfig] = None,
    budget_forcing: Optional[BudgetForcingConfig] = None,
    timeout: Optional[float] = None,
    stop_on_repeat: bool = True,
    on_exhausted: ExhaustedPolicy = "return_last",
    **call_options: Any,
) -> PursueResult:
    """Run an asynchronous objective loop inside ``agent``."""
    checks = _validate_pursue_args(
        task,
        check,
        max_attempts,
        history,
        commit,
        on_exhausted,
        allow_async_checks=True,
    )
    mutable_options = dict(call_options)
    agent._runtime_call_options(dict(mutable_options), entry_point="apursue")

    feedback_policy: FeedbackPolicy = feedback or DefaultFeedback()
    pursue_id = str(uuid.uuid4())
    pursuit_meter = UsageMeter()
    attempts: List[PursueAttempt] = []
    seen_replies: set[str] = set()
    stopped_by: StoppedBy = "max_attempts"
    passed = False
    deadline = (time.perf_counter() + float(timeout)) if timeout is not None else None

    transcript = _initial_isolated_transcript(agent) if history == "isolated" else []
    next_user_message = task

    with (
        operation_span(
            "praval.pursue",
            attributes={
                "praval.pursue.id": pursue_id,
                "praval.agent.name": agent.name,
                "praval.pursue.max_attempts": max_attempts,
                "praval.pursue.history": history,
                "praval.pursue.check_count": len(checks),
            },
        ),
        pursuit_meter.track(),
    ):
        for attempt_idx in range(1, max_attempts + 1):
            if deadline is not None and time.perf_counter() >= deadline:
                stopped_by = "timeout"
                break
            if budget is not None:
                violation = budget.evaluate(pursuit_meter, scope="pursuit")
                if violation is not None:
                    if violation.policy == "stop":
                        stopped_by = "budget"
                        break
                    if violation.policy == "warn":
                        logger.warning(
                            "Pursuit budget reached (%s=%s >= %s)",
                            violation.metric,
                            violation.actual,
                            violation.limit,
                        )
                    elif violation.policy == "downgrade_reasoning":
                        _downgrade_reasoning_option(mutable_options)

            attempt_meter = UsageMeter()
            attempt_started = time.perf_counter()
            call_meta = dict(mutable_options.get("metadata") or {})
            call_meta["pursue_id"] = pursue_id
            call_meta["pursue_attempt"] = attempt_idx
            attempt_call_options = {**mutable_options, "metadata": call_meta}
            if budget_forcing is not None and budget_forcing.enabled:
                p_opts = dict(attempt_call_options.get("provider_options") or {})
                p_opts.setdefault("empty_reply_retry", False)
                attempt_call_options["provider_options"] = p_opts

            schema_failure_msg: Optional[str] = None
            truncated_empty = False
            reply_text = ""

            with (
                operation_span(
                    "praval.pursue.attempt",
                    attributes={
                        "praval.pursue.id": pursue_id,
                        "praval.pursue.attempt": attempt_idx,
                    },
                ),
                attempt_meter.track(),
            ):
                try:
                    if history == "isolated":
                        transcript.append(
                            {"role": "user", "content": next_user_message}
                        )
                        options = agent._runtime_call_options(
                            attempt_call_options, entry_point="apursue"
                        )
                        coro = agent.runtime.ainvoke(
                            messages=options.request_messages(list(transcript)),
                            tools=options.tools,
                            hitl_context=agent._build_hitl_context(str(uuid.uuid4())),
                            **options.runtime_kwargs,
                        )
                        if deadline is not None:
                            remaining = max(0.001, deadline - time.perf_counter())
                            response = await asyncio.wait_for(coro, timeout=remaining)
                        else:
                            response = await coro
                        reply_text = str(response.content or "")
                        if (
                            budget_forcing is not None
                            and budget_forcing.enabled
                            and response.truncated
                            and not reply_text.strip()
                            and response.reasoning
                            and response.reasoning.strip()
                        ):
                            forced_response = await _run_budget_force_async(
                                agent,
                                transcript=list(transcript),
                                cut_reasoning=response.reasoning,
                                budget_forcing=budget_forcing,
                                base_options=attempt_call_options,
                            )
                            reply_text = str(forced_response.content or "")
                            response = forced_response
                        truncated_empty = (
                            response.finish_reason == "length"
                            and not reply_text.strip()
                        )
                        transcript.append({"role": "assistant", "content": reply_text})
                    else:
                        coro = agent.agenerate(
                            next_user_message, **attempt_call_options
                        )
                        if deadline is not None:
                            remaining = max(0.001, deadline - time.perf_counter())
                            response = await asyncio.wait_for(coro, timeout=remaining)
                        else:
                            response = await coro
                        reply_text = str(response.content or "")
                        truncated_empty = (
                            response.finish_reason == "length"
                            and not reply_text.strip()
                        )
                except asyncio.TimeoutError:
                    stopped_by = "timeout"
                    break
                except ProviderInvalidResponseError as exc:
                    schema_failure_msg = str(exc)
                    reply_text = ""
                    if history == "isolated":
                        transcript.append({"role": "assistant", "content": reply_text})
                except ProviderError as exc:
                    partial = _make_partial_result(
                        attempts=attempts,
                        stopped_by="max_attempts",
                        passed=False,
                        on_exhausted="return_last",
                        pursuit_meter=pursuit_meter,
                        pursue_id=pursue_id,
                    )
                    setattr(exc, "pursue_result", partial)
                    raise

            ctx = AttemptContext(
                task=task,
                attempt=attempt_idx,
                previous=tuple(attempts),
                agent_name=agent.name,
                pursue_id=pursue_id,
            )

            if schema_failure_msg is not None:
                check_result = CheckResult(
                    passed=False, feedback=schema_failure_msg, score=0.0
                )
            elif truncated_empty:
                _downgrade_reasoning_option(mutable_options)
                check_result = CheckResult(
                    passed=False,
                    feedback=(
                        "Your previous reply was truncated (hit max_tokens during "
                        "reasoning/thinking) before producing a final answer. "
                        "Be concise and output the final answer directly."
                    ),
                    score=0.0,
                    data={"truncated": True, "finish_reason": "length"},
                )
            else:
                with operation_span(
                    "praval.pursue.check",
                    attributes={
                        "praval.pursue.id": pursue_id,
                        "praval.pursue.attempt": attempt_idx,
                    },
                ):
                    check_result = CheckResult(passed=True)
                    for chk in checks:
                        try:
                            raw_outcome = chk(reply_text, ctx)
                            if inspect.isawaitable(raw_outcome):
                                raw_outcome = await raw_outcome
                            normalized = _normalize_check_result(raw_outcome)
                        except Exception as exc:
                            partial_attempt = PursueAttempt(
                                index=attempt_idx,
                                request=next_user_message,
                                reply=reply_text,
                                check=CheckResult(passed=False, feedback=""),
                                calls=attempt_meter.calls,
                                usage=attempt_meter.totals,
                                duration_ms=(time.perf_counter() - attempt_started)
                                * 1000.0,
                            )
                            partial = _make_partial_result(
                                attempts=[*attempts, partial_attempt],
                                stopped_by="max_attempts",
                                passed=False,
                                on_exhausted="return_last",
                                pursuit_meter=pursuit_meter,
                                pursue_id=pursue_id,
                            )
                            raise PursueCheckError(
                                f"Check raised {type(exc).__name__} on attempt "
                                f"{attempt_idx}",
                                result=partial,
                            ) from exc
                        if not normalized.passed:
                            check_result = normalized
                            break
                        check_result = normalized

            attempt_record = PursueAttempt(
                index=attempt_idx,
                request=next_user_message,
                reply=reply_text,
                check=check_result,
                calls=attempt_meter.calls,
                usage=attempt_meter.totals,
                duration_ms=(time.perf_counter() - attempt_started) * 1000.0,
            )
            attempts.append(attempt_record)

            if check_result.passed:
                passed = True
                stopped_by = "passed"
                break
            if stop_on_repeat and not truncated_empty and reply_text in seen_replies:
                stopped_by = "no_progress"
                break
            if not truncated_empty:
                seen_replies.add(reply_text)
            next_user_message = feedback_policy(attempt_record, ctx)

    result = _make_partial_result(
        attempts=attempts,
        stopped_by=stopped_by,
        passed=passed,
        on_exhausted=on_exhausted,
        pursuit_meter=pursuit_meter,
        pursue_id=pursue_id,
    )
    if history == "isolated":
        _commit_isolated_history(
            agent,
            commit=commit,
            task=task,
            answer=result.answer,
            transcript=transcript,
        )
    if not passed and on_exhausted == "raise":
        raise PursuitFailedError(result=result)
    return result


__all__ = [
    "CheckResult",
    "AttemptContext",
    "PursueAttempt",
    "PursueResult",
    "Check",
    "FeedbackPolicy",
    "DefaultFeedback",
    "PursueCheckError",
    "PursuitFailedError",
    "regex_check",
    "json_schema_check",
    "function_check",
    "agent_check",
    "decide_check",
]
