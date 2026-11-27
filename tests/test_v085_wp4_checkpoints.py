"""TDD tests for v0.8.5 WP4: durable run context and checkpoint hooks."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, List
from unittest.mock import patch

import pytest

import praval
from praval import (
    Agent,
    CheckpointHook,
    InMemoryCheckpointStore,
    RunCheckpoint,
    SQLiteCheckpointStore,
)
from praval.core.exceptions import ProviderUnavailableError
from praval.models import (
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ToolCall,
    ToolResult,
    Usage,
)


class _FlakyContinuationProvider:
    """Succeeds on round 0 (tool call), fails once on continuation, then succeeds."""

    provider_name = "wp4-fake"
    capabilities = ProviderCapabilities(
        chat_completions=True, tools=True, streaming=True, native_streaming=False
    )

    def __init__(self, *, fail_first_continuation: bool = True) -> None:
        self.fail_first_continuation = fail_first_continuation
        self.invoke_count = 0
        self.continue_count = 0
        self.seen_context_tokens: List[Any] = []
        self.seen_transcripts: List[Any] = []

    def invoke(self, request: ModelRequest, tools: Any = None) -> ModelResponse:
        self.invoke_count += 1
        self.seen_context_tokens.append(request.provider_options.get("context_tokens"))
        return ModelResponse(
            content="",
            provider=self.provider_name,
            model=request.model,
            tool_calls=[
                ToolCall(id="tc-charge-1", name="charge_card", arguments={"amount": 50})
            ],
            usage=Usage(input_tokens=8, output_tokens=4, total_tokens=12),
            metadata={"openai_chat_messages": [{"role": "user", "content": "pay 50"}]},
        )

    def continue_with_tool_results(
        self,
        request: ModelRequest,
        response: ModelResponse,
        results: List[ToolResult],
    ) -> ModelResponse:
        self.continue_count += 1
        self.seen_context_tokens.append(request.provider_options.get("context_tokens"))
        self.seen_transcripts.append(response.metadata.get("openai_chat_messages"))
        if self.fail_first_continuation and self.continue_count == 1:
            raise ProviderUnavailableError(
                "503 temporary outage", retryable=False, status_code=503
            )
        return ModelResponse(
            content=f"Receipt: {results[0].content}",
            provider=self.provider_name,
            model=request.model,
            usage=Usage(input_tokens=10, output_tokens=5, total_tokens=15),
        )


def test_checkpoint_exports_and_sqlite_persistence_across_reopen(
    tmp_path: Path,
) -> None:
    assert hasattr(praval, "RunCheckpoint")
    assert hasattr(praval, "CheckpointHook")
    assert hasattr(praval, "InMemoryCheckpointStore")
    assert hasattr(praval, "SQLiteCheckpointStore")

    db_path = tmp_path / "checkpoints.db"
    store = SQLiteCheckpointStore(str(db_path))
    assert isinstance(store, CheckpointHook)
    assert isinstance(InMemoryCheckpointStore(), CheckpointHook)

    cp = RunCheckpoint(
        run_id="run-sqlite-1",
        agent_name="billing",
        provider="openai",
        model="gpt-5.4-mini",
        round_index=0,
        stage="after_tools",
        state={"schema": "model_runtime_tool_v1", "round": 0},
    )
    store.save(cp)
    store.close()

    reopened = SQLiteCheckpointStore(str(db_path))
    try:
        loaded = reopened.load("run-sqlite-1")
        assert loaded is not None
        assert loaded.run_id == "run-sqlite-1"
        assert loaded.stage == "after_tools"
        assert loaded.state["schema"] == "model_runtime_tool_v1"
        reopened.delete("run-sqlite-1")
        assert reopened.load("run-sqlite-1") is None
    finally:
        reopened.close()


def test_sync_resume_from_sqlite_checkpoint_does_not_repeat_side_effect(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "resume_sync.db"
    store1 = SQLiteCheckpointStore(str(db_path))
    charges: List[int] = []

    provider1 = _FlakyContinuationProvider(fail_first_continuation=True)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider1
    ):
        ag1 = Agent(
            "billing_sync",
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 0},
            persist_state=False,
        )

    @ag1.tool
    def charge_card(amount: int) -> str:
        """Charge a card once."""
        charges.append(amount)
        return f"charged:{amount}"

    with pytest.raises(ProviderUnavailableError):
        ag1.generate(
            "charge 50",
            provider_options={"context_tokens": 32768},
            checkpoint_hook=store1,
            run_id="billing-run-1",
        )
    assert charges == [50]
    store1.close()

    # Simulate process restart: fresh SQLiteCheckpointStore + fresh Agent
    store2 = SQLiteCheckpointStore(str(db_path))
    provider2 = _FlakyContinuationProvider(fail_first_continuation=False)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider2
    ):
        ag2 = Agent(
            "billing_sync",
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 0},
            persist_state=False,
        )

    @ag2.tool
    def charge_card(amount: int) -> str:  # noqa: F811
        """Charge a card once."""
        charges.append(amount)
        return f"charged:{amount}"

    try:
        resumed = ag2.resume_from_checkpoint("billing-run-1", checkpoint_hook=store2)
        assert resumed.content == "Receipt: charged:50"
        # Side effect MUST NOT be repeated!
        assert charges == [50]
        assert provider2.invoke_count == 0
        assert provider2.continue_count == 1
        assert provider2.seen_context_tokens == [32768]
        assert provider2.seen_transcripts == [[{"role": "user", "content": "pay 50"}]]
        assert ag2.conversation_history[-1] == {
            "role": "assistant",
            "content": "Receipt: charged:50",
        }

        # Resuming an already completed checkpoint does not call provider or tool
        resumed_again = ag2.resume_from_checkpoint(
            "billing-run-1", checkpoint_hook=store2
        )
        assert resumed_again.content == "Receipt: charged:50"
        assert provider2.continue_count == 1
        assert charges == [50]
    finally:
        store2.close()


def test_async_resume_from_checkpoint_and_callable_hook() -> None:
    recorded_stages: List[str] = []
    store = InMemoryCheckpointStore()
    charges: List[int] = []

    def _hook(cp: RunCheckpoint) -> None:
        recorded_stages.append(cp.stage)
        store.save(cp)

    provider1 = _FlakyContinuationProvider(fail_first_continuation=True)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider1
    ):
        ag1 = Agent(
            "billing_async",
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 0},
            persist_state=False,
        )

    @ag1.tool
    async def charge_card(amount: int) -> str:
        """Async charge."""
        charges.append(amount)
        return f"charged:{amount}"

    with pytest.raises(ProviderUnavailableError):
        asyncio.run(
            ag1.agenerate(
                "charge 50",
                checkpoint_hook=_hook,
                run_id="billing-async-1",
            )
        )
    assert charges == [50]
    assert recorded_stages == ["after_tools"]

    provider2 = _FlakyContinuationProvider(fail_first_continuation=False)
    with patch(
        "praval.core.agent.ProviderFactory.create_provider", return_value=provider2
    ):
        ag2 = Agent(
            "billing_async",
            provider="openai",
            model="gpt-5.4-mini",
            config={"retries": 0},
            persist_state=False,
        )

    @ag2.tool
    async def charge_card(amount: int) -> str:  # noqa: F811
        """Async charge."""
        charges.append(amount)
        return f"charged:{amount}"

    resumed = asyncio.run(
        ag2.aresume_from_checkpoint(
            store.load("billing-async-1"),
            checkpoint_hook=_hook,
        )
    )
    assert resumed.content == "Receipt: charged:50"
    assert charges == [50]
    assert recorded_stages == ["after_tools", "completed"]
