"""TDD tests for v0.8.5 WP1 fixes and strict keyword arguments."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

import praval
from praval import Agent, agent, chat, get_reef, start_agents, tool
from praval.core.exceptions import ProviderError
from praval.core.reef import Reef, reset_reef
from praval.core.tool_registry import get_tool_registry
from praval.metering import UsageMeter
from praval.models import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    Usage,
)
from praval.providers.openai_compatible import OpenAICompatibleProvider
from praval.providers.registry import get_provider_registry


class _FakeProvider:
    provider_name = "fake"
    capabilities = ProviderCapabilities(
        chat_completions=True,
        tools=True,
        streaming=True,
        native_streaming=True,
    )

    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.requests: List[ModelRequest] = []

    def invoke(self, request: ModelRequest, tools: Any = None) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            content=self.reply,
            provider="fake",
            model=request.model,
            usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15),
        )


def _make_fake_agent(name: str = "tester") -> Agent:
    fake = _FakeProvider("ok")
    with patch("praval.core.agent.ProviderFactory.create_provider", return_value=fake):
        return Agent(
            name,
            provider="openai",
            model="gpt-5.4-mini",
            system_message="sys",
            persist_state=False,
        )


# ---------------------------------------------------------------------------
# 1. auto_broadcast=True delivers returned dict to other agents in start_agents
# ---------------------------------------------------------------------------


def test_auto_broadcast_delivers_returned_dict_in_start_agents() -> None:
    reset_reef()
    received: List[Dict[str, Any]] = []

    @agent("wp1_producer", responds_to=["seed"], auto_broadcast=True)
    def producer(spore):
        return {"type": "produced", "value": spore.knowledge["n"] * 2}

    @agent("wp1_consumer", responds_to=["produced"], auto_broadcast=False)
    def consumer(spore):
        received.append(dict(spore.knowledge))
        return None

    try:
        start_agents(
            producer,
            consumer,
            initial_data={"type": "seed", "n": 21},
            channel="wp1_startup",
        )
        assert get_reef().wait_for_completion(timeout=5.0) is True
        assert len(received) == 1
        assert received[0]["type"] == "produced"
        assert received[0]["value"] == 42
        assert received[0]["_from"] == "wp1_producer"
    finally:
        reset_reef()


# ---------------------------------------------------------------------------
# 2. UsageMeter.track() propagates across Reef worker threads
# ---------------------------------------------------------------------------


def test_usage_meter_track_captures_reef_sync_handler_calls() -> None:
    reset_reef()
    fake = _FakeProvider("tracked answer")

    @agent("wp1_metered_sync", responds_to=["ping"], auto_broadcast=False)
    def metered_sync(spore):
        return {"answer": chat("hello from reef")}

    metered_sync._praval_agent.provider = fake
    metered_sync._praval_agent.runtime.provider = fake

    try:
        meter = UsageMeter()
        with meter.track():
            start_agents(
                metered_sync,
                initial_data={"type": "ping"},
                channel="wp1_meter_sync",
            )
            assert get_reef().wait_for_completion(timeout=5.0) is True

        assert meter.totals.calls == 1
        assert meter.totals.input_tokens == 10
        assert meter.totals.output_tokens == 5
        assert meter.totals.total_tokens == 15
    finally:
        reset_reef()


def test_usage_meter_track_captures_reef_async_handler_calls() -> None:
    reset_reef()
    fake = _FakeProvider("tracked async answer")

    @agent("wp1_metered_async", responds_to=["ping_async"], auto_broadcast=False)
    async def metered_async(spore):
        return {"answer": await praval.achat("hello async from reef")}

    metered_async._praval_agent.provider = fake
    metered_async._praval_agent.runtime.provider = fake

    try:
        meter = UsageMeter()
        with meter.track():
            start_agents(
                metered_async,
                initial_data={"type": "ping_async"},
                channel="wp1_meter_async",
            )
            assert get_reef().wait_for_completion(timeout=5.0) is True

        assert meter.totals.calls == 1
        assert meter.totals.total_tokens == 15
    finally:
        reset_reef()


# ---------------------------------------------------------------------------
# 3. Example 015 runs cleanly offline
# ---------------------------------------------------------------------------


def test_example_015_runs_offline_cleanly() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    script = repo_root / "examples" / "015_hitl_tool_approval.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"


# ---------------------------------------------------------------------------
# 4. README.md uses resolving www.pravalagents.com docs link
# ---------------------------------------------------------------------------


def test_readme_docs_link_uses_www_subdomain() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    assert "https://pravalagents.com/docs/latest/" not in readme
    assert "https://www.pravalagents.com/docs/latest/" in readme


# ---------------------------------------------------------------------------
# 5. OpenAI-compatible declares tool support by default (with opt-out)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider_name",
    ["openai-compatible", "ollama", "vllm", "lmstudio", "llama-cpp", "local"],
)
def test_openai_compatible_declares_tools_capability(provider_name: str) -> None:
    registry = get_provider_registry()
    caps = registry.resolve_capabilities(provider_name, "custom-local-model")
    assert caps.tools is True
    assert OpenAICompatibleProvider.capabilities.tools is True


def test_openai_compatible_dispatches_tools_without_capability_override() -> None:
    provider = OpenAICompatibleProvider(
        SimpleNamespace(
            provider="openai-compatible",
            model="omlx-35b",
            base_url="http://localhost:8000/v1",
            timeout=30,
        )
    )
    fake_message = SimpleNamespace(content="done", tool_calls=None)
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=fake_message)],
        usage=SimpleNamespace(prompt_tokens=4, completion_tokens=2, total_tokens=6),
    )
    captured: Dict[str, Any] = {}

    def _create(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response

    provider.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create))
    )

    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "omlx_agent",
            provider="openai-compatible",
            model="omlx-35b",
            config={"base_url": "http://localhost:8000/v1"},
            persist_state=False,
        )

    @ag.tool
    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    result = ag.chat("Add 2 and 3")
    assert result == "done"
    assert "tools" in captured
    assert len(captured["tools"]) == 1


def test_openai_compatible_can_opt_out_of_tools_via_provider_options() -> None:
    provider = OpenAICompatibleProvider(
        SimpleNamespace(
            provider="openai-compatible",
            model="tiny-no-tools",
            base_url="http://localhost:8000/v1",
            timeout=30,
        )
    )
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider
    ):
        ag = Agent(
            "omlx_no_tools",
            provider="openai-compatible",
            model="tiny-no-tools",
            config={
                "base_url": "http://localhost:8000/v1",
                "provider_options": {"capabilities": {"tools": False}},
            },
            persist_state=False,
        )

    @ag.tool
    def ping() -> str:
        """Ping."""
        return "pong"

    with pytest.raises(ProviderError, match="does not support tools"):
        ag.chat("call ping")


# ---------------------------------------------------------------------------
# 6. Public global Reef configuration: configure_reef / set_reef
# ---------------------------------------------------------------------------


def test_configure_reef_and_set_reef_public_api() -> None:
    reset_reef()
    try:
        assert hasattr(praval, "configure_reef")
        assert hasattr(praval, "set_reef")

        reef1 = praval.configure_reef(default_max_workers=12, use_shared_pool=True)
        assert get_reef() is reef1
        assert reef1.default_max_workers == 12
        assert reef1.use_shared_pool is True

        custom = Reef(default_max_workers=6, use_shared_pool=True)
        returned = praval.set_reef(custom)
        assert returned is custom
        assert get_reef() is custom
        assert reef1._shutdown is True
    finally:
        reset_reef()


# ---------------------------------------------------------------------------
# 7. @tool supports Python bound methods directly
# ---------------------------------------------------------------------------


def test_tool_decorator_supports_bound_methods() -> None:
    registry = get_tool_registry()
    tool_name = "wp1_bound_adder"

    class _Calc:
        def __init__(self, offset: int) -> None:
            self.offset = offset

        def add_with_offset(self, x: int, y: int) -> int:
            """Add x, y, and the instance offset."""
            return x + y + self.offset

    calc = _Calc(offset=10)
    try:
        decorated = tool(tool_name, owned_by="wp1_calc_agent")(calc.add_with_offset)
        assert decorated(2, 3) == 15
        assert decorated._praval_tool_name == tool_name
        assert decorated.execute_as_tool(x=4, y=6) == 20
        assert decorated.__doc__ == "Add x, y, and the instance offset."
        registered = registry.get_tool(tool_name)
        assert registered is not None
        assert registered.metadata.parameters["x"]["type"] == "int"
        assert registered.metadata.parameters["y"]["type"] == "int"
        assert "self" not in registered.metadata.parameters
    finally:
        registry.unregister_tool(tool_name)


# ---------------------------------------------------------------------------
# 8. Strict keyword arguments raise TypeError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entry_point", ["chat", "generate", "stream"])
def test_sync_entry_points_reject_unknown_kwargs_with_type_error(
    entry_point: str,
) -> None:
    ag = _make_fake_agent()
    method = getattr(ag, entry_point)
    with pytest.raises(TypeError, match=f"Agent\\.{entry_point}\\(\\).*bogus_opt"):
        result = method("hi", bogus_opt=123)
        if entry_point == "stream":
            list(result)


@pytest.mark.parametrize("entry_point", ["agenerate", "astream"])
def test_async_entry_points_reject_unknown_kwargs_with_type_error(
    entry_point: str,
) -> None:
    ag = _make_fake_agent()

    async def _run() -> None:
        method = getattr(ag, entry_point)
        if entry_point == "agenerate":
            await method("hi", bogus_opt=123)
        else:
            async for _ in method("hi", bogus_opt=123):
                pass

    with pytest.raises(TypeError, match=f"Agent\\.{entry_point}\\(\\).*bogus_opt"):
        asyncio.run(_run())
