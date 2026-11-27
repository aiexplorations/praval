"""TDD tests for v0.8.5 WP9: pursue() / apursue() objective loop."""

from __future__ import annotations

import asyncio
import concurrent.futures
from typing import Any, List
from unittest.mock import patch

import pytest

from praval import (
    Agent,
    BudgetConfig,
    StructuredOutputConfig,
    agent,
    apursue,
    pursue,
)
from praval.decide import DecisionResult, DecisionRuntime, Noul
from praval.models import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ToolCall,
    ToolResult,
    Usage,
)
from praval.pursue import (
    AttemptContext,
    CheckResult,
    PursueCheckError,
    PursueResult,
    PursuitFailedError,
    agent_check,
    decide_check,
    function_check,
    json_schema_check,
    regex_check,
)


class _ScriptedProvider:
    """Deterministic scripted provider for pursue() unit tests."""

    capabilities = ProviderCapabilities(
        chat=True,
        streaming=True,
        tools=True,
        structured_outputs=True,
        json_schema_mode="json_schema",
        reasoning=True,
    )

    def __init__(
        self,
        replies: List[str] | None = None,
        *,
        tokens_per_call: int = 50,
        tool_on_first: bool = False,
        delay_seconds: float = 0.0,
    ) -> None:
        self.replies = list(replies or ["ok"])
        self.tokens_per_call = tokens_per_call
        self.tool_on_first = tool_on_first
        self.delay_seconds = delay_seconds
        self.seen_requests: List[ModelRequest] = []
        self._index = 0
        self._did_tool = False

    def _usage(self) -> Usage:
        half = self.tokens_per_call // 2
        return Usage(
            input_tokens=half,
            output_tokens=self.tokens_per_call - half,
            total_tokens=self.tokens_per_call,
        )

    def invoke(self, request: ModelRequest) -> ModelResponse:
        if self.delay_seconds:
            import time

            time.sleep(self.delay_seconds)
        self.seen_requests.append(request.model_copy(deep=True))
        if self.tool_on_first and not self._did_tool:
            self._did_tool = True
            return ModelResponse(
                content="",
                provider="openai",
                model=request.model or "gpt-5.4-mini",
                usage=self._usage(),
                tool_calls=[
                    ToolCall(id="tc_1", name="helper_tool", arguments={"x": 7})
                ],
                finish_reason="tool_calls",
            )
        reply = self.replies[min(self._index, len(self.replies) - 1)]
        self._index += 1
        return ModelResponse(
            content=reply,
            provider="openai",
            model=request.model or "gpt-5.4-mini",
            usage=self._usage(),
            finish_reason="stop",
        )

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        previous_response: ModelResponse,
        tool_results: List[ToolResult],
    ) -> ModelResponse:
        return self.invoke(request)

    async def ainvoke(self, request: ModelRequest) -> ModelResponse:
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        return self.invoke(request)


def _make_agent(name: str, provider: Any, **kwargs: Any) -> Agent:
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        return Agent(
            name,
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 0},
            persist_state=False,
            **kwargs,
        )


def test_pass_on_attempt_1_no_feedback_turn() -> None:
    provider = _ScriptedProvider(["ANSWER: 42"])
    ag = _make_agent("p1", provider)

    res = ag.pursue(
        "Compute answer", check=regex_check(r"ANSWER:\s*42"), max_attempts=3
    )
    assert isinstance(res, PursueResult)
    assert res.passed is True
    assert res.stopped_by == "passed"
    assert res.answer == "ANSWER: 42"
    assert str(res) == "ANSWER: 42"
    assert res.selected == 1
    assert len(res.attempts) == 1
    assert len(provider.seen_requests) == 1
    assert res.usage.total_tokens == 50


def test_pass_on_attempt_2_includes_first_reply_and_feedback() -> None:
    provider = _ScriptedProvider(["draft without tag", "ANSWER: 99"])
    ag = _make_agent("p2", provider)

    res = ag.pursue(
        "Return tagged answer",
        check=function_check(
            lambda r: None if r.startswith("ANSWER:") else "Must start with ANSWER:"
        ),
        max_attempts=3,
    )
    assert res.passed is True
    assert res.stopped_by == "passed"
    assert res.selected == 2
    assert len(res.attempts) == 2

    second_req_messages = [m.content for m in provider.seen_requests[1].messages]
    assert "draft without tag" in second_req_messages
    assert any("Must start with ANSWER:" in str(m) for m in second_req_messages)


def test_max_attempts_on_exhausted_modes() -> None:
    # return_last
    p_last = _ScriptedProvider(["a1", "a2", "a3"])
    ag_last = _make_agent("p_last", p_last)
    scores = {"a1": 0.4, "a2": 0.8, "a3": 0.8}

    def scored_check(reply: str, ctx: AttemptContext) -> CheckResult:
        return CheckResult(passed=False, feedback="still wrong", score=scores[reply])

    res_last = ag_last.pursue(
        "task", check=scored_check, max_attempts=3, on_exhausted="return_last"
    )
    assert res_last.passed is False
    assert res_last.stopped_by == "max_attempts"
    assert res_last.answer == "a3"
    assert res_last.selected == 3

    # return_best (ties go to earlier attempt -> a2)
    p_best = _ScriptedProvider(["a1", "a2", "a3"])
    ag_best = _make_agent("p_best", p_best)
    res_best = ag_best.pursue(
        "task", check=scored_check, max_attempts=3, on_exhausted="return_best"
    )
    assert res_best.answer == "a2"
    assert res_best.selected == 2

    # raise
    p_raise = _ScriptedProvider(["a1", "a2"])
    ag_raise = _make_agent("p_raise", p_raise)
    with pytest.raises(PursuitFailedError) as exc_info:
        ag_raise.pursue(
            "task", check=scored_check, max_attempts=2, on_exhausted="raise"
        )
    assert exc_info.value.result.stopped_by == "max_attempts"
    assert len(exc_info.value.result.attempts) == 2


def test_stop_on_repeat_returns_no_progress() -> None:
    provider = _ScriptedProvider(["same", "same", "different"])
    ag = _make_agent("p_rep", provider)

    res = ag.pursue(
        "task", check=lambda r, c: False, max_attempts=5, stop_on_repeat=True
    )
    assert res.passed is False
    assert res.stopped_by == "no_progress"
    assert len(res.attempts) == 2


def test_pursuit_budget_stop_returns_result_without_raising() -> None:
    provider = _ScriptedProvider(["bad1", "bad2", "bad3"], tokens_per_call=60)
    ag = _make_agent("p_bud", provider)

    res = ag.pursue(
        "task",
        check=lambda r, c: False,
        max_attempts=5,
        budget=BudgetConfig(max_total_tokens=100, policy="stop"),
    )
    assert res.passed is False
    assert res.stopped_by == "budget"
    # Attempt 1 (60) + Attempt 2 (60 => 120 >= 100) => stops before Attempt 3
    assert len(res.attempts) == 2
    assert res.usage.total_tokens == 120


def test_isolated_history_and_commit_modes() -> None:
    # commit="none"
    p_none = _ScriptedProvider(["bad", "good"])
    ag_none = _make_agent("p_iso_none", p_none)
    ag_none.conversation_history.append({"role": "user", "content": "secret_word=reef"})
    ag_none.pursue(
        "my task",
        check=lambda r, c: r == "good",
        max_attempts=3,
        history="isolated",
        commit="none",
    )
    assert len(ag_none.conversation_history) == 1
    assert all(
        "secret_word" not in str(m.content) for m in p_none.seen_requests[0].messages
    )

    # commit="final"
    p_final = _ScriptedProvider(["bad", "good"])
    ag_final = _make_agent("p_iso_final", p_final)
    ag_final.pursue(
        "my task",
        check=lambda r, c: r == "good",
        max_attempts=3,
        history="isolated",
        commit="final",
    )
    assert ag_final.conversation_history == [
        {"role": "user", "content": "my task"},
        {"role": "assistant", "content": "good"},
    ]

    # commit="all"
    p_all = _ScriptedProvider(["bad", "good"])
    ag_all = _make_agent("p_iso_all", p_all)
    ag_all.pursue(
        "my task",
        check=lambda r, c: r == "good",
        max_attempts=3,
        history="isolated",
        commit="all",
    )
    assert len(ag_all.conversation_history) == 4
    assert ag_all.conversation_history[0]["content"] == "my task"
    assert ag_all.conversation_history[1]["content"] == "bad"
    assert ag_all.conversation_history[3]["content"] == "good"


def test_concurrent_isolated_pursuits_do_not_mix_transcripts() -> None:
    class _EchoProvider:
        capabilities = ProviderCapabilities(chat=True, streaming=True, tools=True)

        def invoke(self, request: ModelRequest) -> ModelResponse:
            user_msgs = [str(m.content) for m in request.messages if m.role == "user"]
            # Echo back all user turns seen so test can assert isolation
            return ModelResponse(
                content="|".join(user_msgs),
                provider="openai",
                model="gpt-5.4-mini",
                usage=Usage(input_tokens=10, output_tokens=10, total_tokens=20),
                finish_reason="stop",
            )

    ag = _make_agent("p_conc", _EchoProvider())

    def _run_one(i: int) -> PursueResult:
        tag = f"TASK_{i}"
        return ag.pursue(
            tag,
            check=lambda r, c: tag in r,
            max_attempts=2,
            history="isolated",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_run_one, range(8)))

    for i, res in enumerate(results):
        assert res.passed is True
        assert res.answer == f"TASK_{i}"
    assert ag.conversation_history == []


def test_shared_history_and_commit_validation() -> None:
    provider = _ScriptedProvider(["bad", "good"])
    ag = _make_agent("p_shared", provider)

    with pytest.raises(ValueError):
        ag.pursue("task", check=lambda r, c: True, history="shared", commit="final")

    res = ag.pursue(
        "shared task",
        check=lambda r, c: r == "good",
        max_attempts=3,
        history="shared",
    )
    assert res.passed is True
    assert len(ag.conversation_history) == 4


def test_tool_loop_inside_attempt_does_not_count_as_extra_attempt() -> None:
    provider = _ScriptedProvider(["final with tool=7"], tool_on_first=True)
    ag = _make_agent("p_tools", provider)

    @ag.tool
    def helper_tool(x: int) -> str:
        """Return x."""
        return f"val:{x}"

    res = ag.pursue("use tool", check=lambda r, c: "7" in r, max_attempts=2)
    assert res.passed is True
    assert len(res.attempts) == 1
    # 2 provider calls (initial tool call + continuation) inside attempt 1
    assert len(res.attempts[0].calls) == 2


def test_check_exception_raises_pursue_check_error_never_sent_to_model() -> None:
    provider = _ScriptedProvider(["first reply", "second reply"])
    ag = _make_agent("p_err", provider)

    def broken_check(reply: str, ctx: AttemptContext) -> bool:
        raise RuntimeError("secret_internal_db_error")

    with pytest.raises(PursueCheckError) as exc_info:
        ag.pursue("task", check=broken_check, max_attempts=3)

    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert len(exc_info.value.result.attempts) == 1
    assert len(provider.seen_requests) == 1


def test_async_pursue_with_async_check_and_sync_rejection() -> None:
    provider = _ScriptedProvider(["no", "yes"])
    ag = _make_agent("p_async", provider)

    async def async_check(reply: str, ctx: AttemptContext) -> CheckResult:
        await asyncio.sleep(0)
        return CheckResult(passed=(reply == "yes"), feedback="say yes")

    with pytest.raises(TypeError):
        ag.pursue("task", check=async_check, max_attempts=2)

    res = asyncio.run(ag.apursue("task", check=async_check, max_attempts=3))
    assert res.passed is True
    assert len(res.attempts) == 2


def test_decorator_context_pursue_and_strict_kwargs() -> None:
    with pytest.raises(RuntimeError):
        pursue("outside", check=lambda r, c: True)
    with pytest.raises(RuntimeError):
        asyncio.run(apursue("outside", check=lambda r, c: True))

    provider = _ScriptedProvider(["ok"])
    ag = _make_agent("p_strict", provider)
    with pytest.raises(TypeError, match="bogus_arg"):
        ag.pursue("task", check=lambda r, c: True, bogus_arg=123)

    with pytest.raises(ValueError):
        ag.pursue("task", check=lambda r, c: True, max_attempts=0)
    with pytest.raises(ValueError):
        ag.pursue("", check=lambda r, c: True)

    from praval import set_reef, start_agents
    from praval.core.reef import Reef

    captured: List[PursueResult] = []
    fresh_reef = Reef()
    old_reef = set_reef(fresh_reef)
    try:
        with patch(
            "praval.core.agent.ProviderFactory.create_provider",
            return_value=_ScriptedProvider(["ok"]),
        ):

            @agent(
                "pursue_dec_agent",
                provider="openai",
                model="gpt-5.4-mini",
                responds_to=["go"],
            )
            def handler(spore: Any) -> None:
                captured.append(
                    pursue("from handler", check=lambda r, c: r == "ok", max_attempts=2)
                )

            start_agents(handler, initial_data={"type": "go"})
            fresh_reef.wait_for_completion(timeout=10)
    finally:
        fresh_reef.shutdown()
        set_reef(old_reef)

    assert len(captured) == 1
    assert isinstance(captured[0], PursueResult)
    assert captured[0].passed is True


def test_response_schema_failure_becomes_failed_check_with_feedback() -> None:
    provider = _ScriptedProvider(["not json at all", '{"ok": true}'])
    ag = _make_agent("p_schema", provider)
    schema = StructuredOutputConfig(
        name="ok_obj",
        json_schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
        },
        validate_locally=True,
    )

    res = ag.pursue(
        "return json",
        check=json_schema_check(schema.json_schema),
        max_attempts=3,
        response_schema=schema,
    )
    assert res.passed is True
    assert len(res.attempts) == 2
    assert res.attempts[0].check.passed is False
    assert res.attempts[0].check.feedback != ""


def test_agent_check_and_decide_check_metered_under_pursuit() -> None:
    worker_provider = _ScriptedProvider(["draft 1", "draft 2"], tokens_per_call=40)
    judge_provider = _ScriptedProvider(
        ["FAIL: missing citation", "PASS"], tokens_per_call=30
    )
    worker = _make_agent("worker", worker_provider)
    judge = _make_agent("judge", judge_provider)

    res = worker.pursue(
        "write summary",
        check=agent_check(judge, rubric="Must include a citation."),
        max_attempts=3,
    )
    assert res.passed is True
    assert len(res.attempts) == 2
    # 2 worker calls (40*2=80) + 2 judge calls (30*2=60) = 140
    assert res.usage.total_tokens == 140

    # decide_check with a fake DecisionProvider
    class _FakeDecideProvider:
        name = "fake_jev"

        def decide(
            self, spec: Any, *, model: Any = None, timeout: Any = None
        ) -> DecisionResult:
            ok = "PASS_TOKEN" in spec.prompt
            return DecisionResult(
                primitive="noul",
                value=ok,
                probability=0.9 if ok else 0.1,
                provider="fake_jev",
                model="jev-v1",
                usage=Usage(input_tokens=5, output_tokens=5, total_tokens=10),
            )

        async def adecide(
            self, spec: Any, *, model: Any = None, timeout: Any = None
        ) -> DecisionResult:
            return self.decide(spec, model=model, timeout=timeout)

    dec_runtime = DecisionRuntime(_FakeDecideProvider())
    worker2 = _make_agent(
        "worker2", _ScriptedProvider(["bad", "PASS_TOKEN"], tokens_per_call=20)
    )
    res2 = worker2.pursue(
        "write token",
        check=decide_check(
            dec_runtime,
            Noul(prompt="Does this reply satisfy the rule?"),
            threshold=0.7,
        ),
        max_attempts=3,
    )
    assert res2.passed is True
    assert len(res2.attempts) == 2
    assert res2.usage.total_tokens == 60
