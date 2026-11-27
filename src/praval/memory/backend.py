"""Formal memory backend Protocols and registry for Praval."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Protocol,
    Sequence,
    Union,
    runtime_checkable,
)

from .memory_types import MemoryEntry, MemoryQuery, MemorySearchResult, MemoryType


@dataclass(frozen=True)
class MemoryBackendConfig:
    """Configuration passed to memory backend factories."""

    storage_path: Optional[str] = None
    collection_name: str = "praval_memories"
    qdrant_url: str = "http://localhost:6333"
    embedding_provider: Optional[str] = None
    embedding_model: Optional[str] = None
    embedding_dimensions: Optional[int] = None
    embedding_provider_options: Dict[str, Any] = field(default_factory=dict)
    embedding_runtime: Optional[Any] = None
    backend_options: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class MemoryBackend(Protocol):
    """Protocol implemented by every persistent Praval memory backend."""

    name: str
    persistent: bool

    def store(self, memory: MemoryEntry) -> str:
        """Upsert a memory entry and return its ID."""
        ...

    def retrieve(self, memory_id: str) -> Optional[MemoryEntry]:
        """Retrieve a memory entry by exact ID."""
        ...

    def search(self, query: MemoryQuery) -> MemorySearchResult:
        """Search memories matching ``query``."""
        ...

    def delete(self, memory_id: str) -> bool:
        """Delete a conversational memory by ID (never removes knowledge entries)."""
        ...

    def delete_where(
        self,
        *,
        agent_id: Optional[str] = None,
        memory_types: Optional[List[MemoryType]] = None,
        before: Optional[datetime] = None,
    ) -> int:
        """Delete matching conversational memories and return the number deleted."""
        ...

    def clear_agent_memories(self, agent_id: str) -> None:
        """Remove all conversational memories belonging to ``agent_id``."""
        ...

    def get_stats(self) -> Dict[str, Any]:
        """Return backend diagnostics and counts."""
        ...

    def health_check(self) -> bool:
        """Return True when the backend is operational."""
        ...

    def shutdown(self) -> None:
        """Flush buffered writes and release backend resources."""
        ...


@runtime_checkable
class SupportsKnowledgeIndexing(Protocol):
    """Optional capability Protocol for indexing local knowledge-base files."""

    def index_knowledge_files(
        self, knowledge_path: Union[str, Path], agent_id: str
    ) -> int:
        """Index files under ``knowledge_path`` and return the count indexed."""
        ...


@runtime_checkable
class SupportsAccessTracking(Protocol):
    """Optional capability Protocol for persisting memory access counts/timestamps."""

    def record_access(self, memory_ids: Sequence[str], at: datetime) -> None:
        """Persist access updates for ``memory_ids`` at timestamp ``at``."""
        ...


MemoryBackendFactory = Callable[[MemoryBackendConfig], MemoryBackend]

_REGISTRY_LOCK = threading.RLock()
_BACKENDS: Dict[str, MemoryBackendFactory] = {}


def register_memory_backend(name: str, factory: MemoryBackendFactory) -> None:
    """Register a memory backend factory under ``name``."""
    normalized = str(name or "").strip().lower()
    if not normalized:
        raise ValueError("Memory backend name must be a non-empty string")
    if not callable(factory):
        raise TypeError("Memory backend factory must be callable")
    with _REGISTRY_LOCK:
        _BACKENDS[normalized] = factory


def available_memory_backends() -> List[str]:
    """Return the sorted list of registered memory backend names."""
    with _REGISTRY_LOCK:
        return sorted(_BACKENDS.keys())


def create_memory_backend(name: str, config: MemoryBackendConfig) -> MemoryBackend:
    """Instantiate a registered memory backend by ``name``."""
    normalized = str(name or "").strip().lower()
    with _REGISTRY_LOCK:
        factory = _BACKENDS.get(normalized)
        registered = sorted(_BACKENDS.keys())
    if factory is None:
        raise ValueError(
            f"Unknown memory backend '{name}'. "
            f"Registered backends: {', '.join(registered)}"
        )
    return factory(config)


def _create_chromadb_backend(config: MemoryBackendConfig) -> MemoryBackend:
    from .embedded_store import EmbeddedVectorStore

    return EmbeddedVectorStore(
        storage_path=config.storage_path,
        collection_name=config.collection_name,
        embedding_model=config.embedding_model or "all-MiniLM-L6-v2",
        embedding_provider=config.embedding_provider,
        embedding_dimensions=config.embedding_dimensions,
        embedding_provider_options=dict(config.embedding_provider_options),
        embedding_runtime=config.embedding_runtime,
        enable_collection_separation=bool(
            config.backend_options.get("enable_collection_separation", True)
        ),
    )


def _create_qdrant_backend(config: MemoryBackendConfig) -> MemoryBackend:
    from .long_term_memory import LongTermMemory

    return LongTermMemory(
        qdrant_url=config.qdrant_url,
        collection_name=config.collection_name,
        embedding_provider=config.embedding_provider or "openai",
        embedding_model=config.embedding_model or "text-embedding-3-small",
        embedding_dimensions=config.embedding_dimensions,
        embedding_provider_options=dict(config.embedding_provider_options),
        embedding_runtime=config.embedding_runtime,
    )


register_memory_backend("chromadb", _create_chromadb_backend)
register_memory_backend("qdrant", _create_qdrant_backend)
