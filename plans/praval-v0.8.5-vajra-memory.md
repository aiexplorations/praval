# Vajra as a Praval memory backend for v0.8.5

> Consolidated into [praval-v0.8.5-plan.md](praval-v0.8.5-plan.md) (WP7). Kept as the detailed memory contract and Vajra specification.

Status: planned, 2026-11-25, against `release/v0.8.5` at `447b1c3` (version 0.8.4 in
`pyproject.toml`). This document records requirements. Nothing described here is implemented.
See the [roadmap](praval-roadmap.md). The matching vajra-search plan is
`plans/vajra-search-v0.3.0-agent-memory.md` in the `vajra_search_engine` repository.

## Goal

An agent declared with `@agent("name", memory={"backend": "vajra", ...})` stores and recalls its
memories in vajra-search instead of ChromaDB or Qdrant. Agent code, `MemoryManager`,
`EpisodicMemory` and `SemanticMemory` keep their public API.

Vajra adds three things that the current backends do not give:

1. Hybrid recall: BM25 and vector search fused, so exact names, identifiers and tags are found
   when embeddings miss them.
2. Memory ranking that uses the `importance`, `access_count` and `accessed_at` fields that
   `MemoryEntry` already has.
3. An embedded store with no server and with crash-safe writes.

## Release split

The work has two parts, because Part B depends on a vajra-search release that does not exist yet.

- **Part A ships in v0.8.5:** the `MemoryBackend` Protocol, a backend registry, a backend
  contract test suite run against ChromaDB and Qdrant, and the defect fixes listed below. Part A
  is useful without Vajra: it makes the backend contract explicit and tested.
- **Part B is gated:** `backend="vajra"`, the `VajraMemoryStore` adapter and the `praval[vajra]`
  extra. Part B ships in v0.8.5 only if vajra-search 0.3.0 is on PyPI, with wheels for CPython
  3.10 to 3.14 on Linux, macOS and Windows, when the v0.8.5 release is cut. Otherwise Part B
  moves to the next release, and Part A ships alone.

## Evidence: how Praval memory works now

All references are to `release/v0.8.5` at `447b1c3`.

### Backend selection

`MemoryManager.__init__` (`src/praval/memory/memory_manager.py`) accepts
`backend="auto" | "chromadb" | "qdrant" | "memory"`. `auto` and `chromadb` create
`EmbeddedVectorStore` (ChromaDB, `src/praval/memory/embedded_store.py`). If that fails under
`auto`, or for `qdrant`, it creates `LongTermMemory` (Qdrant,
`src/praval/memory/long_term_memory.py`). If neither works, it uses short-term memory only. The
selected store is used through `vector_store = self.embedded_store or self.long_term_memory`.

### The interface that the code relies on

There is no declared interface. Both stores have these methods, and Praval calls them:

| Method | Called from | Required behaviour |
| --- | --- | --- |
| `store(memory) -> str` | `MemoryManager.store_memory`, `EpisodicMemory`, `SemanticMemory` | Upsert. `SemanticMemory.update_knowledge` stores an existing entry again to mark it outdated, so a second `store` with the same id must replace the entry. Both stores upsert today. |
| `retrieve(memory_id) -> MemoryEntry \| None` | `MemoryManager.retrieve_memory` | Exact lookup by id. |
| `search(MemoryQuery) -> MemorySearchResult` | `MemoryManager.search_memories`, `EpisodicMemory`, `SemanticMemory` | See "Search semantics". |
| `delete(memory_id) -> bool` | Public on both stores; `MemoryManager` has no caller | Never deletes knowledge-base entries (Chroma separates a knowledge collection). |
| `clear_agent_memories(agent_id)` | `MemoryManager.clear_agent_memories` | Removes that agent's conversational memories. |
| `get_stats() -> dict`, `health_check() -> bool` | `MemoryManager.get_memory_stats`, `health_check` | Diagnostics. |
| `index_knowledge_files(path, agent_id) -> int` | `MemoryManager._index_knowledge_base`, through `hasattr` | Optional. Only the Chroma store has it. |

### Search semantics

`EmbeddedVectorStore.search`:

- Embeds `query_text` and runs a cosine search in ChromaDB.
- Filters on `agent_id`, on `memory_types`, and on `temporal_filter` (`after` and `before`).
  `MemoryQuery.memory_types` defaults to all types, so a type filter is always present.
- The temporal filter compares `created_at` as ISO strings.
- Searches the knowledge collection for `SEMANTIC` and the memory collection for the other types.
- Converts distance to similarity (`1 - distance`) and drops results below
  `MemoryQuery.similarity_threshold`, which defaults to 0.7.
- Sorts by similarity and returns at most `limit` results.

`MemoryManager.search_memories` merges these results with the short-term memory results.

### Defects found while reading the code

These are fixes in Part A, independent of Vajra:

1. **`retrieve_memory_as_data` calls a method that does not exist.**
   `src/praval/storage/memory_integration.py:131` awaits
   `self.memory_manager.long_term_memory.get_memory(memory_id)`. No class in `src/` defines
   `get_memory`. The lookup also checks only `long_term_memory`, never `embedded_store`.
   - Under ChromaDB, `long_term_memory` is `None`, so the persistent lookup is skipped. A memory
     that is not in short-term memory is reported as "not found".
   - Under Qdrant, the call raises `AttributeError`. The method's `except` returns
     `StorageResult(success=False, error="Memory retrieval failed: ...")`.
   - Fix: call the selected store's synchronous `retrieve(memory_id)`, through the Protocol, and
     add a test for each backend.
2. **`EpisodicMemory.archive_old_episodes` does nothing.** The method body ends in `pass`
   (`src/praval/memory/episodic_memory.py:280`). Either implement it with the Protocol's
   `delete_where` (Part A adds this), or document it as not implemented and remove it from the
   documentation. Proposed: implement it, because Vajra and ChromaDB can both delete by filter.
3. **Access tracking is not saved.** `EmbeddedVectorStore.search` calls `memory.mark_accessed()`
   on the entry object that it returns, and does not write it back. `access_count` and
   `accessed_at` in the store therefore never change after the first `store`. Part A adds an
   optional `record_access` to the Protocol, and `MemoryManager.search_memories` calls it for
   returned persistent entries. This is new behaviour, not parity. It is needed before any
   backend ranks by access count.
4. **`get_active_backend` hardcodes the persistent backends.** It reports
   `"persistent" if self.backend in ["chromadb", "qdrant"]`
   (`src/praval/memory/memory_manager.py:513`). Use a `persistent` attribute on the backend
   instead, so a registered backend reports correctly.
5. **`MemoryManager.shutdown` does not shut down the persistent store.** It calls only
   `short_term_memory.shutdown()` (`src/praval/memory/memory_manager.py:648`); a comment says
   ChromaDB and Qdrant need no explicit shutdown. A store that buffers writes, such as Vajra
   with `durability="batch"`, would lose its last batch. Call the backend's `shutdown()` through
   the Protocol.
6. **The temporal filter uses ISO string comparison.** This is correct only while every
   timestamp has the same format and offset. The contract suite checks the current behaviour on
   ChromaDB. The Vajra adapter stores `created_at` as UTC epoch seconds. Change the ChromaDB
   adapter to numeric timestamps too, if the contract test shows a fault.

## Part A: backend contract

### `MemoryBackend` Protocol

New module `src/praval/memory/backend.py`:

```python
@runtime_checkable
class MemoryBackend(Protocol):
    name: str                 # "chromadb", "qdrant", "vajra", ...
    persistent: bool

    def store(self, memory: MemoryEntry) -> str: ...          # upsert
    def retrieve(self, memory_id: str) -> MemoryEntry | None: ...
    def search(self, query: MemoryQuery) -> MemorySearchResult: ...
    def delete(self, memory_id: str) -> bool: ...             # never removes knowledge entries
    def delete_where(self, *, agent_id: str | None = None,
                     memory_types: list[MemoryType] | None = None,
                     before: datetime | None = None) -> int: ...
    def clear_agent_memories(self, agent_id: str) -> None: ...
    def get_stats(self) -> dict[str, Any]: ...
    def health_check(self) -> bool: ...
    def shutdown(self) -> None: ...


class SupportsKnowledgeIndexing(Protocol):
    def index_knowledge_files(self, knowledge_path: str | Path, agent_id: str) -> int: ...


class SupportsAccessTracking(Protocol):
    def record_access(self, memory_ids: Sequence[str], at: datetime) -> None: ...
```

The optional capabilities are separate Protocols, so `MemoryManager` checks them with
`isinstance` instead of `hasattr`.

### Backend registry

```python
register_memory_backend(name: str, factory: Callable[[MemoryBackendConfig], MemoryBackend]) -> None
available_memory_backends() -> list[str]
```

- `MemoryBackendConfig` is a frozen dataclass with the arguments that `MemoryManager` accepts
  today: `storage_path`, `collection_name`, `qdrant_url`, embedding settings and the
  `embedding_runtime`, plus a `backend_options: dict` for backend-specific settings.
- `chromadb` and `qdrant` register at import. `vajra` registers in Part B.
- `MemoryManager` resolves `backend` through the registry. The `auto` order stays ChromaDB, then
  Qdrant, then memory-only. `auto` does not select Vajra in v0.8.5. Vajra is used only when
  `backend="vajra"` is set. This decision is reviewed after the Part B benchmarks.
- An unknown backend name raises `ValueError` and lists the registered names.

### Contract test suite

New folder `tests/memory_contract/`. The same tests run against each backend through a
parametrised fixture:

- ChromaDB: local, in a temporary directory, in the normal test run.
- Qdrant: with testcontainers, under the existing service marker.
- Vajra: Part B, skipped when `vajra_search` cannot be imported. One CI job installs
  `praval[vajra]` so that these tests run.

The suite uses a deterministic embedding runtime, so results do not depend on a model download.
It checks:

1. `store` then `retrieve` returns an equal entry (id, agent, type, content, metadata, importance,
   timestamps).
2. A second `store` with the same id replaces the entry (the `update_knowledge` path).
3. Filters: `agent_id` isolation; each `memory_types` combination; `temporal_filter` with
   `after`, `before` and both, including timestamps with different UTC offsets.
4. `similarity_threshold` drops entries below the threshold and keeps entries above it.
5. `limit` is respected, and results are in descending score order.
6. `delete` removes a conversational memory and refuses to remove a knowledge entry.
7. `delete_where` and `clear_agent_memories` remove only the matching agent's memories.
8. `record_access` (where supported) persists `access_count` and `accessed_at` across a reopen.
9. Persistence: entries survive `shutdown()` and a new backend instance on the same path.
10. `get_active_backend()["type"]` is `"persistent"` for every persistent backend.

## Part B: Vajra adapter (gated)

### Packaging

- New extra `praval[vajra] = ["vajra-search>=0.3,<0.4"]` in `pyproject.toml`.
- New module `src/praval/memory/vajra_store.py` with `VajraMemoryStore`. It imports
  `vajra_search` lazily and raises an `ImportError` that names the extra.

### Mapping

| Praval | vajra-search `VajraStore` |
| --- | --- |
| `MemoryEntry.id` | record id |
| `content` | record text (lexical side) |
| embedding from `EmbeddingRuntime` | record vector |
| `agent_id`, `memory_type.value` | `keyword` fields |
| knowledge or memory collection | `collection` keyword field: `"knowledge"` for `SEMANTIC` and indexed files, `"memory"` for other types |
| `created_at` | `timestamp` field, UTC epoch seconds |
| `importance` | `float` field |
| `accessed_at`, `access_count` | record fields, updated by `record_access` |
| `metadata` | free-form record metadata |

One `VajraStore` per storage path holds both collections, so the store has one log and one
writer lock. The adapter keeps one `VajraStore` instance per path in a process-wide map. All
agents in a process that use the same path share it. A second process that opens the same path
for writing gets a clear error from the store lock.

### Embeddings

The adapter embeds with the same `EmbeddingRuntime` code path as the ChromaDB adapter, and
passes vectors to vajra-search. The store dimension comes from the runtime. A mismatch with an
existing store raises an error that names both dimensions. It never re-embeds silently.

### Search

1. Build the filter from `agent_id`, `memory_types` (mapped to `collection` and `memory_type`)
   and `temporal_filter`.
2. Run `VajraStore.search(text=query_text, vector=query_vector, k=limit, candidates=max(50, 5 * limit), fusion="rrf", filter=...)`.
3. Keep a hit if its `vector_similarity >= similarity_threshold`, or if the lexical side returned
   it within the top `limit` BM25 results. The second rule is the reason to use hybrid search:
   an exact identifier match with low cosine similarity is kept.
4. Order the kept hits by the fused rank. `MemorySearchResult.scores` holds `vector_similarity`
   (0.0 for a lexical-only hit), so existing callers that compare scores with thresholds keep
   working.
5. Add the component scores (`bm25_score`, `fused_score`, `final_score`) to each entry's
   `metadata["_retrieval"]`, so applications and traces can see why an entry was returned.

Rule 3 is the proposed score contract. The alternative is a documented normalised score in
`scores`. That changes the meaning of `similarity_threshold` for one backend only, so it is not
proposed.

### Memory ranking

New optional `memory` configuration key `ranking`:

```python
@agent("assistant", memory={
    "backend": "vajra",
    "storage_path": "./memory",
    "ranking": {"relevance": 1.0, "recency": 0.3, "importance": 0.2, "access": 0.1,
                "half_life_days": 7},
})
```

The adapter passes it as a `RankSpec`. With no `ranking` key, the order is the fused order. Only
the Vajra backend supports `ranking` in v0.8.5. Other backends raise an error if it is set; they
never ignore it silently.

### Knowledge files

`VajraMemoryStore` implements `SupportsKnowledgeIndexing`. Move the file reading and chunking code
out of `EmbeddedVectorStore.index_knowledge_files` into a shared helper
(`src/praval/memory/knowledge_loader.py`), so both backends index the same chunks with the same
ids. Indexed chunks go to `collection="knowledge"`.

### Durability

The adapter opens the store with `durability="batch"` by default. `backend_options` can set
`"every_write"`. `shutdown()` calls `flush()` and `close()`. This is consistent with, and does not
replace, the v0.9 "Persistence guarantees" item in the roadmap; that item adds
`require_persistence` and durable-write reporting for every backend.

## Documentation and release items

- `CHANGELOG.md` under `[Unreleased]`: Added (Protocol, registry, `delete_where`,
  `record_access`, `backend="vajra"` if Part B ships), Fixed (defects 1 to 5, and 6 if the
  contract test shows a fault).
- `docs/memory-system.md` (linked as `docs/sphinx/guide/memory-system.md`): the backend table,
  the backend contract, `backend="vajra"`, the score contract, `ranking`, and the single-writer
  rule for a store path.
- `scripts/check_api_surface.py`: add the new public names (`MemoryBackend`,
  `register_memory_backend`, `available_memory_backends`, the capability Protocols).
- An offline example in `examples/` and `examples/manifest.toml`: two agents with
  `backend="vajra"` and a deterministic embedding runtime, recall of an identifier that an
  embedding alone misses. Part B only.
- `docs/releases/RELEASE_NOTES_0.8.5.md`, and `python scripts/check_release_metadata.py`, as
  `RELEASE.md` requires.

## Release gate

Part A:

1. The contract suite passes on ChromaDB on Python 3.10 to 3.14, and on Qdrant in the service job.
2. Existing memory tests pass unchanged: `test_memory_manager*.py`, `test_episodic_memory.py`,
   `test_semantic_memory.py`, `test_memory_enabled_agents.py`, `test_memory_hardening.py`.
3. Defect tests: `retrieve_memory_as_data` finds a persistent memory on each backend;
   `archive_old_episodes` removes episodes older than the cutoff; access counts persist;
   `MemoryManager.shutdown` calls the backend's `shutdown`.

Part B, in addition:

4. vajra-search 0.3.0 is on PyPI with wheels for CPython 3.10 to 3.14 on Linux, macOS and Windows.
   The Praval wheel and install smoke tests pass with `praval[vajra]`.
5. The contract suite passes on Vajra.
6. `tests/test_memory_enabled_agents.py` passes with `backend="vajra"`, including agents on Reef
   threads that write and search at the same time.
7. A process killed during writes reopens its store with every acknowledged write present.
8. Benchmark: LoCoMo and LongMemEval retrieval through Praval, with the ChromaDB backend and the
   Vajra backend on the same embedding model. Record recall of the evidence turns and the
   latency in `evidence/`. Vajra must be no worse than ChromaDB on recall. If it is worse, Part B
   does not ship in this release.

## Work order

1. Part A: Protocol and registry; move `MemoryManager` to the registry; defect fixes; contract
   suite on ChromaDB and Qdrant.
2. Shared knowledge loader.
3. Part B, after vajra-search 0.3.0 has a release candidate: adapter, mapping, search and score
   contract, ranking, contract suite on Vajra.
4. Benchmarks, documentation, example and release items.

## Open decisions

1. The score contract in "Search" step 3 (cosine in `scores`, with lexical hits kept). Owner
   confirmation needed.
2. Whether `auto` selects Vajra after the benchmarks. Proposed: not in v0.8.5.
3. Whether `ranking` raises an error on other backends (proposed) or falls back to the fused
   order with a warning.
