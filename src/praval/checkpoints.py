"""Durable run checkpoints and pluggable checkpoint hooks for ModelRuntime."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Literal,
    Optional,
    Protocol,
    Union,
    runtime_checkable,
)

CheckpointStage = Literal["after_tools", "after_round", "completed"]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class RunCheckpoint:
    """Serializable snapshot of a ModelRuntime tool-loop run."""

    run_id: str
    agent_name: Optional[str]
    provider: str
    model: str
    round_index: int
    stage: CheckpointStage
    state: Dict[str, Any]
    created_at: str = field(default_factory=_utc_now_iso)
    schema_version: str = "praval_checkpoint_v1"

    def to_dict(self) -> Dict[str, Any]:
        """Serialize this checkpoint to a plain JSON-safe dictionary."""
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "agent_name": self.agent_name,
            "provider": self.provider,
            "model": self.model,
            "round_index": self.round_index,
            "stage": self.stage,
            "state": self.state,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RunCheckpoint":
        """Deserialize a checkpoint from a plain dictionary."""
        return cls(
            run_id=str(data["run_id"]),
            agent_name=data.get("agent_name"),
            provider=str(data["provider"]),
            model=str(data["model"]),
            round_index=int(data.get("round_index", 0)),
            stage=data["stage"],
            state=dict(data.get("state") or {}),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            schema_version=str(data.get("schema_version") or "praval_checkpoint_v1"),
        )


@runtime_checkable
class CheckpointHook(Protocol):
    """Pluggable persistence interface for durable run checkpoints."""

    def save(self, checkpoint: RunCheckpoint) -> None:
        """Persist ``checkpoint``, overwriting any earlier stage for ``run_id``."""
        ...

    def load(self, run_id: str) -> Optional[RunCheckpoint]:
        """Load the latest checkpoint for ``run_id``, or ``None`` if absent."""
        ...

    def delete(self, run_id: str) -> None:
        """Delete the stored checkpoint for ``run_id`` if present."""
        ...


CheckpointCallback = Callable[[RunCheckpoint], None]
CheckpointTarget = Union[CheckpointHook, CheckpointCallback]


def emit_checkpoint(
    hook: Optional[CheckpointTarget], checkpoint: RunCheckpoint
) -> None:
    """Deliver ``checkpoint`` to either a ``CheckpointHook`` or a callable."""
    if hook is None:
        return
    if isinstance(hook, CheckpointHook):
        hook.save(checkpoint)
    elif callable(hook):
        hook(checkpoint)
    else:
        raise TypeError("checkpoint_hook must implement CheckpointHook or be callable")


class InMemoryCheckpointStore:
    """Thread-safe in-memory checkpoint store."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._store: Dict[str, RunCheckpoint] = {}

    def save(self, checkpoint: RunCheckpoint) -> None:
        with self._lock:
            self._store[checkpoint.run_id] = RunCheckpoint.from_dict(
                json.loads(json.dumps(checkpoint.to_dict()))
            )

    def load(self, run_id: str) -> Optional[RunCheckpoint]:
        with self._lock:
            cp = self._store.get(run_id)
            if cp is None:
                return None
            return RunCheckpoint.from_dict(json.loads(json.dumps(cp.to_dict())))

    def delete(self, run_id: str) -> None:
        with self._lock:
            self._store.pop(run_id, None)


class SQLiteCheckpointStore:
    """Durable SQLite-backed checkpoint store surviving process restarts."""

    def __init__(self, db_path: Union[str, Path]) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
        )
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS run_checkpoints (
                    run_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def save(self, checkpoint: RunCheckpoint) -> None:
        payload = json.dumps(checkpoint.to_dict())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO run_checkpoints (run_id, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (checkpoint.run_id, payload, checkpoint.created_at),
            )
            self._conn.commit()

    def load(self, run_id: str) -> Optional[RunCheckpoint]:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM run_checkpoints WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return RunCheckpoint.from_dict(json.loads(row[0]))

    def delete(self, run_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM run_checkpoints WHERE run_id = ?",
                (run_id,),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
