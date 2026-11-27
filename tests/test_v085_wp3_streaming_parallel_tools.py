"""TDD tests for v0.8.5 WP3: live events, per-round streaming, parallel tools."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, List
from unittest.mock import patch

from praval import Agent, tool
from praval.core.tool_registry import get_tool_registry
from praval.models import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
)


class _TwoRoundToolProvider:
    """Fake provider returning round-0 text + tool_call, then round-1 final answer."""

    provider_name = "wp3-fake"
    capabilities = ProviderCapabilities(
        chat_completions=True,
        tools=True,
        streaming=True,
        native_streaming=False,
    )

    def __init__(self, trace: List[str]) -> None:
        self.trace = trace

    def invoke(self, request: ModelRequest, tools: Any = None) -> ModelResponse:
        self.trace.append("provider_round_0")
        return ModelResponse(
            content="Thinking about step 1...",
            provider=self.provider_name,
            model=request.model,
            tool_calls=[ToolCall(id="tc-1", name="lookup", arguments={"key": "reef"})],
            usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15),
        )

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[ToolResult],
    ) -> ModelResponse:
        self.trace.append("provider_round_1")
        return ModelResponse(
            content=f"Final answer: {results[0].content}",
            provider=self.provider_name,
            model=request.model,
            usage=Usage(input_tokens=12, output_tokens=6, total_tokens=18),
        )

    def stream(self, request: ModelRequest, tools: Any = None) -> Any:
        yield from ()


# ---------------------------------------------------------------------------
# 1. Live execution events & per-round text streaming (sync and async)
# ---------------------------------------------------------------------------


def test_sync_stream_with_tools_emits_live_events_and_per_round_deltas() -> None:
    trace: List[str] = []
    provider = _TwoRoundToolProvider(trace)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "wp3_sync_live",
            provider="openai",
            model="gpt-5.4-mini",
            system_message="sys",
            persist_state=False,
        )

    @ag.tool
    def lookup(key: str) -> str:
        """Look up a key."""
        trace.append(f"tool_exec:{key}")
        return f"val:{key}"

    seen_types: List[str] = []
    deltas: List[str] = []
    for event in ag.stream("find reef"):
        seen_types.append(event.type)
        if event.type == "delta" and event.delta:
            deltas.append(event.delta)
        elif event.type == "tool_call":
            trace.append(f"event_tool_call:{event.tool_call.name}")
        elif event.type == "tool_result":
            trace.append(f"event_tool_result:{event.tool_result.name}")

    # Live ordering: tool_call event arrives BEFORE tool executes,
    # and tool_result event arrives BEFORE round 1 provider call!
    assert "round_start" in seen_types
    assert deltas == ["Thinking about step 1...", "Final answer: val:reef"]
    assert trace == [
        "provider_round_0",
        "event_tool_call:lookup",
        "tool_exec:reef",
        "event_tool_result:lookup",
        "provider_round_1",
    ]
    # History keeps only the final answer (parity with generate)
    assert ag.conversation_history[-1] == {
        "role": "assistant",
        "content": "Final answer: val:reef",
    }


def test_async_stream_with_tools_emits_live_events_and_per_round_deltas() -> None:
    trace: List[str] = []
    provider = _TwoRoundToolProvider(trace)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "wp3_async_live",
            provider="openai",
            model="gpt-5.4-mini",
            system_message="sys",
            persist_state=False,
        )

    @ag.tool
    async def lookup(key: str) -> str:
        """Async lookup."""
        trace.append(f"tool_exec:{key}")
        return f"val:{key}"

    async def _run() -> None:
        seen_types: List[str] = []
        deltas: List[str] = []
        async for event in ag.astream("find reef"):
            seen_types.append(event.type)
            if event.type == "delta" and event.delta:
                deltas.append(event.delta)
            elif event.type == "tool_call":
                trace.append(f"event_tool_call:{event.tool_call.name}")
            elif event.type == "tool_result":
                trace.append(f"event_tool_result:{event.tool_result.name}")

        assert "round_start" in seen_types
        assert deltas == ["Thinking about step 1...", "Final answer: val:reef"]
        assert trace == [
            "provider_round_0",
            "event_tool_call:lookup",
            "tool_exec:reef",
            "event_tool_result:lookup",
            "provider_round_1",
        ]
        assert ag.conversation_history[-1] == {
            "role": "assistant",
            "content": "Final answer: val:reef",
        }

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Parallel tool calls within a round (async & sync) + error isolation
# ---------------------------------------------------------------------------


class _TwoParallelCallsProvider:
    provider_name = "wp3-parallel"
    capabilities = ProviderCapabilities(
        chat_completions=True, tools=True, streaming=True, native_streaming=True
    )

    def __init__(self, calls: List[ToolCall]) -> None:
        self._calls = calls
        self.received_results: List[ToolResult] = []

    def invoke(self, request: ModelRequest, tools: Any = None) -> ModelResponse:
        return ModelResponse(
            content="",
            provider=self.provider_name,
            model=request.model,
            tool_calls=list(self._calls),
            usage=Usage(input_tokens=5, output_tokens=5, total_tokens=10),
        )

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[ToolResult],
    ) -> ModelResponse:
        self.received_results = list(results)
        return ModelResponse(
            content=",".join(r.content for r in results),
            provider=self.provider_name,
            model=request.model,
            usage=Usage(input_tokens=5, output_tokens=5, total_tokens=10),
        )


def test_tool_spec_and_decorator_expose_parallel_safe_flag() -> None:
    spec = ToolSpec(name="fast", parallel_safe=True)
    assert spec.parallel_safe is True
    assert ToolSpec(name="default_tool").parallel_safe is False

    reg = get_tool_registry()
    try:

        @tool("wp3_parallel_fn", parallel_safe=True)
        def wp3_parallel_fn(x: int) -> int:
            """Doubles x."""
            return x * 2

        registered = reg.get_tool("wp3_parallel_fn")
        assert registered is not None
        assert registered.metadata.parallel_safe is True
    finally:
        reg.unregister_tool("wp3_parallel_fn")


def test_async_parallel_safe_tools_execute_concurrently_in_order() -> None:
    calls = [
        ToolCall(id="c1", name="fetch_a", arguments={"item": "first"}),
        ToolCall(id="c2", name="fetch_b", arguments={"item": "second"}),
    ]
    provider = _TwoParallelCallsProvider(calls)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "wp3_async_par",
            provider="openai",
            model="gpt-5.4-mini",
            persist_state=False,
        )

    both_entered = {"a": asyncio.Event(), "b": asyncio.Event()}

    @ag.tool(parallel_safe=True)
    async def fetch_a(item: str) -> str:
        """Fetch A concurrently."""
        both_entered["a"].set()
        await asyncio.wait_for(both_entered["b"].wait(), timeout=2.0)
        return f"A:{item}"

    @ag.tool(parallel_safe=True)
    async def fetch_b(item: str) -> str:
        """Fetch B concurrently."""
        both_entered["b"].set()
        await asyncio.wait_for(both_entered["a"].wait(), timeout=2.0)
        return f"B:{item}"

    resp = asyncio.run(ag.agenerate("run both"))
    assert resp.content == "A:first,B:second"
    assert [r.tool_call_id for r in provider.received_results] == ["c1", "c2"]


def test_sync_parallel_safe_tools_execute_concurrently_with_error_isolation() -> None:
    calls = [
        ToolCall(id="c1", name="work_ok", arguments={"x": 1}),
        ToolCall(id="c2", name="work_fail", arguments={"x": 2}),
    ]
    provider = _TwoParallelCallsProvider(calls)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "wp3_sync_par", provider="openai", model="gpt-5.4-mini", persist_state=False
        )

    barrier = threading.Barrier(2, timeout=2.0)

    @ag.tool(parallel_safe=True)
    def work_ok(x: int) -> str:
        """Concurrent worker that succeeds."""
        barrier.wait()
        return f"ok:{x}"

    @ag.tool(parallel_safe=True)
    def work_fail(x: int) -> str:
        """Concurrent worker that fails."""
        barrier.wait()
        raise RuntimeError(f"boom:{x}")

    resp = ag.generate("run both sync")
    assert len(provider.received_results) == 2
    assert provider.received_results[0].tool_call_id == "c1"
    assert provider.received_results[0].is_error is False
    assert provider.received_results[0].content == "ok:1"
    assert provider.received_results[1].tool_call_id == "c2"
    assert provider.received_results[1].is_error is True
    assert "boom:2" in provider.received_results[1].content
    assert "ok:1" in resp.content


def test_non_parallel_tools_remain_strictly_sequential() -> None:
    calls = [
        ToolCall(id="c1", name="seq_tool", arguments={"n": 1}),
        ToolCall(id="c2", name="seq_tool", arguments={"n": 2}),
    ]
    provider = _TwoParallelCallsProvider(calls)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "wp3_seq", provider="openai", model="gpt-5.4-mini", persist_state=False
        )

    active = {"count": 0, "max_active": 0}

    @ag.tool
    async def seq_tool(n: int) -> str:
        """Default non-parallel tool."""
        active["count"] += 1
        active["max_active"] = max(active["max_active"], active["count"])
        await asyncio.sleep(0.05)
        active["count"] -= 1
        return f"seq:{n}"

    resp = asyncio.run(ag.agenerate("run sequentially"))
    assert resp.content == "seq:1,seq:2"
    assert active["max_active"] == 1
