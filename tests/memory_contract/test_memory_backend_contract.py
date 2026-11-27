"""Memory backend contract suite and WP7-A defect tests."""

from __future__ import annotations

import asyncio
import hashlib
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

import praval
from praval.memory.backend import (
    MemoryBackend,
    MemoryBackendConfig,
    SupportsAccessTracking,
    SupportsKnowledgeIndexing,
    available_memory_backends,
    register_memory_backend,
)
from praval.memory.embedded_store import EmbeddedVectorStore
from praval.memory.episodic_memory import EpisodicMemory
from praval.memory.memory_manager import MemoryManager
from praval.memory.memory_types import (
    MemoryEntry,
    MemoryQuery,
    MemorySearchResult,
    MemoryType,
)
from praval.memory.short_term_memory import ShortTermMemory
from praval.storage.memory_integration import MemoryStorageAdapter


class _DeterministicEmbeddingRuntime:
    """Deterministic unit-vector embedder with no model download."""

    provider_name = "deterministic-test"
    model_name = "hash-16"
    dimensions = 16

    def embed_text(self, text: str) -> List[float]:
        # Map keywords into deterministic basis directions so similar texts have
        # high cosine similarity and unrelated texts have low cosine similarity.
        vec = [0.0] * self.dimensions
        for token in text.lower().split():
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = digest[0] % self.dimensions
            sign = 1.0 if digest[1] % 2 == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


def _make_chromadb_backend(tmp_path: Path) -> EmbeddedVectorStore:
    return EmbeddedVectorStore(
        storage_path=str(tmp_path / "chroma_contract"),
        collection_name="contract_test",
        embedding_runtime=_DeterministicEmbeddingRuntime(),
        enable_collection_separation=True,
    )


@pytest.fixture
def chromadb_backend(tmp_path: Path):
    store = _make_chromadb_backend(tmp_path)
    yield store
    store.shutdown()


# ---------------------------------------------------------------------------
# Protocol & Registry tests
# ---------------------------------------------------------------------------


def test_memory_backend_protocol_and_registry_exports() -> None:
    assert hasattr(praval, "MemoryBackend")
    assert hasattr(praval, "MemoryBackendConfig")
    assert hasattr(praval, "SupportsKnowledgeIndexing")
    assert hasattr(praval, "SupportsAccessTracking")
    assert hasattr(praval, "register_memory_backend")
    assert hasattr(praval, "available_memory_backends")

    backends = available_memory_backends()
    assert "chromadb" in backends
    assert "qdrant" in backends


def test_unknown_memory_backend_raises_value_error_listing_registered() -> None:
    with pytest.raises(ValueError, match="chromadb"):
        MemoryManager(agent_id="a1", backend="nonexistent_backend_xyz")


def test_custom_registered_backend_reports_persistent_and_shuts_down() -> None:
    shutdown_called = {"count": 0}
    recorded_access: List[Sequence[str]] = []

    class _CustomPersistentBackend:
        name = "wp7_custom_test"
        persistent = True

        def __init__(self, config: MemoryBackendConfig) -> None:
            self.config = config
            self._items: Dict[str, MemoryEntry] = {}

        def store(self, memory: MemoryEntry) -> str:
            self._items[memory.id] = memory
            return memory.id

        def retrieve(self, memory_id: str) -> Optional[MemoryEntry]:
            return self._items.get(memory_id)

        def search(self, query: MemoryQuery) -> MemorySearchResult:
            entries = [
                e
                for e in self._items.values()
                if (query.agent_id is None or e.agent_id == query.agent_id)
            ][: query.limit]
            return MemorySearchResult(
                entries=entries,
                scores=[1.0 for _ in entries],
                query=query,
                total_found=len(entries),
            )

        def delete(self, memory_id: str) -> bool:
            return self._items.pop(memory_id, None) is not None

        def delete_where(
            self,
            *,
            agent_id: Optional[str] = None,
            memory_types: Optional[List[MemoryType]] = None,
            before: Optional[datetime] = None,
        ) -> int:
            to_del = []
            for mid, entry in self._items.items():
                if agent_id is not None and entry.agent_id != agent_id:
                    continue
                if memory_types is not None and entry.memory_type not in memory_types:
                    continue
                if before is not None and entry.created_at >= before:
                    continue
                to_del.append(mid)
            for mid in to_del:
                del self._items[mid]
            return len(to_del)

        def clear_agent_memories(self, agent_id: str) -> None:
            self.delete_where(agent_id=agent_id)

        def get_stats(self) -> Dict[str, Any]:
            return {"total": len(self._items)}

        def health_check(self) -> bool:
            return True

        def record_access(self, memory_ids: Sequence[str], at: datetime) -> None:
            recorded_access.append(list(memory_ids))

        def shutdown(self) -> None:
            shutdown_called["count"] += 1

    register_memory_backend("wp7_custom_test", _CustomPersistentBackend)
    assert "wp7_custom_test" in available_memory_backends()

    mm = MemoryManager(agent_id="custom_agent", backend="wp7_custom_test")
    assert isinstance(mm.persistent_store, MemoryBackend)
    assert isinstance(mm.persistent_store, SupportsAccessTracking)
    # Defect 4: get_active_backend uses backend.persistent, not hardcoded list
    info = mm.get_active_backend()
    assert info["name"] == "wp7_custom_test"
    assert info["type"] == "persistent"

    mid = mm.store_memory(
        agent_id="custom_agent",
        content="remember custom fact",
        memory_type=MemoryType.EPISODIC,
        store_long_term=True,
    )
    # Defect 3: search_memories calls record_access on persistent entries
    mm.search_memories(
        MemoryQuery(
            query_text="remember custom fact",
            agent_id="custom_agent",
            similarity_threshold=0.0,
        )
    )
    assert any(mid in batch for batch in recorded_access)

    # Defect 5: MemoryManager.shutdown calls persistent backend's shutdown()
    mm.shutdown()
    assert shutdown_called["count"] >= 1


# ---------------------------------------------------------------------------
# Contract Suite against real ChromaDB
# ---------------------------------------------------------------------------


def test_contract_store_retrieve_and_upsert(
    chromadb_backend: EmbeddedVectorStore,
) -> None:
    assert isinstance(chromadb_backend, MemoryBackend)
    assert isinstance(chromadb_backend, SupportsKnowledgeIndexing)
    assert isinstance(chromadb_backend, SupportsAccessTracking)

    entry = MemoryEntry(
        id="contract-1",
        agent_id="agent-a",
        memory_type=MemoryType.EPISODIC,
        content="alpha beta gamma",
        metadata={"tag": "v1"},
        importance=0.75,
    )
    assert chromadb_backend.store(entry) == "contract-1"
    loaded = chromadb_backend.retrieve("contract-1")
    assert loaded is not None
    assert loaded.id == "contract-1"
    assert loaded.agent_id == "agent-a"
    assert loaded.content == "alpha beta gamma"
    assert loaded.metadata["tag"] == "v1"

    # Upsert replaces existing id (update_knowledge path)
    updated = MemoryEntry(
        id="contract-1",
        agent_id="agent-a",
        memory_type=MemoryType.EPISODIC,
        content="alpha beta updated",
        metadata={"tag": "v2"},
        importance=0.9,
    )
    chromadb_backend.store(updated)
    reloaded = chromadb_backend.retrieve("contract-1")
    assert reloaded is not None
    assert reloaded.content == "alpha beta updated"
    assert reloaded.metadata["tag"] == "v2"


def test_contract_filters_threshold_limit_and_mixed_utc_offsets(
    chromadb_backend: EmbeddedVectorStore,
) -> None:
    t_utc = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    # Same instant in UTC+05:30 is 17:30+05:30; 1 hour later is 18:30+05:30
    ist = timezone(timedelta(hours=5, minutes=30))
    t_later_ist = datetime(2026, 6, 1, 18, 30, 0, tzinfo=ist)  # 13:00 UTC

    chromadb_backend.store(
        MemoryEntry(
            id="m-old",
            agent_id="agent-a",
            memory_type=MemoryType.EPISODIC,
            content="coral reef ecosystem",
            metadata={},
            created_at=t_utc - timedelta(hours=2),
        )
    )
    chromadb_backend.store(
        MemoryEntry(
            id="m-mid",
            agent_id="agent-a",
            memory_type=MemoryType.EPISODIC,
            content="coral reef ecosystem",
            metadata={},
            created_at=t_later_ist,
        )
    )
    chromadb_backend.store(
        MemoryEntry(
            id="m-other-agent",
            agent_id="agent-b",
            memory_type=MemoryType.EPISODIC,
            content="coral reef ecosystem",
            metadata={},
            created_at=t_later_ist,
        )
    )

    # Filter after 12:30 UTC (in UTC, which string-compares < 18:30+05:30 only
    # if numeric UTC epoch is used properly across offsets!)
    res = chromadb_backend.search(
        MemoryQuery(
            query_text="coral reef ecosystem",
            agent_id="agent-a",
            memory_types=[MemoryType.EPISODIC],
            temporal_filter={
                "after": datetime(2026, 6, 1, 12, 30, 0, tzinfo=timezone.utc),
                "before": datetime(2026, 6, 1, 13, 30, 0, tzinfo=timezone.utc),
            },
            similarity_threshold=0.5,
            limit=5,
        )
    )
    assert [e.id for e in res.entries] == ["m-mid"]
    assert res.scores == sorted(res.scores, reverse=True)


def test_contract_delete_protects_knowledge_and_delete_where_and_access_persistence(
    tmp_path: Path,
) -> None:
    store = _make_chromadb_backend(tmp_path)
    now = datetime.now(timezone.utc)
    old_time = now - timedelta(days=10)

    store.store(
        MemoryEntry(
            id="conv-old",
            agent_id="agent-a",
            memory_type=MemoryType.EPISODIC,
            content="old episode",
            metadata={},
            created_at=old_time,
        )
    )
    store.store(
        MemoryEntry(
            id="conv-new",
            agent_id="agent-a",
            memory_type=MemoryType.EPISODIC,
            content="fresh episode",
            metadata={},
            created_at=now,
        )
    )
    store.store(
        MemoryEntry(
            id="kb-1",
            agent_id="agent-a",
            memory_type=MemoryType.SEMANTIC,
            content="permanent knowledge",
            metadata={},
            created_at=old_time,
        )
    )

    # delete refuses to remove knowledge entry
    assert store.delete("kb-1") is False
    assert store.retrieve("kb-1") is not None

    # delete_where removes only matching old episodic memory
    removed = store.delete_where(
        agent_id="agent-a",
        memory_types=[MemoryType.EPISODIC],
        before=now - timedelta(days=5),
    )
    assert removed == 1
    assert store.retrieve("conv-old") is None
    assert store.retrieve("conv-new") is not None

    # record_access persists across shutdown and reopen
    access_time = now + timedelta(seconds=30)
    store.record_access(["conv-new"], access_time)
    store.shutdown()

    reopened = _make_chromadb_backend(tmp_path)
    try:
        reloaded = reopened.retrieve("conv-new")
        assert reloaded is not None
        assert reloaded.access_count >= 1
        assert abs(reloaded.accessed_at.timestamp() - access_time.timestamp()) < 2.0
    finally:
        reopened.shutdown()


# ---------------------------------------------------------------------------
# Defect 1 & Defect 2 tests
# ---------------------------------------------------------------------------


def test_defect1_retrieve_memory_as_data_finds_persistent_memory(
    tmp_path: Path,
) -> None:
    mm = MemoryManager(
        agent_id="storage_agent",
        backend="chromadb",
        storage_path=str(tmp_path / "chroma_storage"),
        collection_name="storage_test",
        embedding_runtime=_DeterministicEmbeddingRuntime(),
    )
    try:
        mid = mm.store_memory(
            agent_id="storage_agent",
            content="persisted via chromadb",
            memory_type=MemoryType.EPISODIC,
            store_long_term=True,
        )
        # Evict from short-term memory so lookup MUST hit persistent backend
        mm.short_term_memory.clear_agent_memories("storage_agent")
        integration = MemoryStorageAdapter(agent_id="storage_agent", memory_manager=mm)
        res = asyncio.run(integration.retrieve_memory_as_data(mid))
        assert res.success is True, res.error
        assert res.data["id"] == mid
        assert res.data["content"] == "persisted via chromadb"
    finally:
        mm.shutdown()


def test_defect2_archive_old_episodes_deletes_older_than_cutoff(
    chromadb_backend: EmbeddedVectorStore,
) -> None:
    episodic = EpisodicMemory(
        long_term_memory=chromadb_backend,
        short_term_memory=ShortTermMemory(),
    )
    now = datetime.now(timezone.utc)
    chromadb_backend.store(
        MemoryEntry(
            id="ep-old",
            agent_id="ep_agent",
            memory_type=MemoryType.EPISODIC,
            content="ancient conversation",
            metadata={},
            created_at=now - timedelta(days=45),
        )
    )
    chromadb_backend.store(
        MemoryEntry(
            id="ep-recent",
            agent_id="ep_agent",
            memory_type=MemoryType.EPISODIC,
            content="recent conversation",
            metadata={},
            created_at=now,
        )
    )
    archived = episodic.archive_old_episodes(cutoff_days=30)
    assert archived == 1
    assert chromadb_backend.retrieve("ep-old") is None
    assert chromadb_backend.retrieve("ep-recent") is not None
