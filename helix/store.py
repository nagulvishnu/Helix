"""Durable state: projects, runs, events and artifacts.

This module is now a *facade*. The storage contract, the transaction boundaries
and the backend selection live in :mod:`helix.persistence`; this file keeps the
module-level call surface the orchestrator, agents and API already depend on so
no caller had to be rewritten.

Transaction boundaries, by name:

* ``project``        — a project row upsert.
* ``run_state``      — a ``RunState`` flush (the hot path: several per iteration).
* ``event_append``   — one event row, append-only, never rolled back.
* ``artifact_metadata`` — metadata row paired with the blob write.

Locking: SQLite serialises writers; the backend additionally holds a process
write lock around each named boundary so a read-modify-write of run state cannot
lose an update between two threads of this process. A PostgreSQL backend would
replace that lock with row-level locking over the same boundary.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .config import DB_PATH
from .persistence import Persistence, get_persistence
from .persistence import SqlitePersistence as SqlitePersistence  # re-export
from .schemas import Artifact, Conversation, Project, RunState

#: Legacy per-thread connection cache. The default backend is constructed with
#: *this* object so that clearing a cached connection here actually clears it in
#: the live backend instead of silently diverging.
_local = threading.local()

_backend: Persistence = get_persistence(local=_local)


def backend() -> Persistence:
    return _backend


def set_backend(p: Persistence) -> Persistence:
    """Swap the persistence backend (tests, ops tooling, future backends)."""
    global _backend
    _backend = p
    return _backend


def conn():  # pragma: no cover - thin shim over the backend connection
    """The raw SQLite connection for the calling thread.

    Kept for introspection and for code that legitimately needs to run its own
    read query. New code should use the functions below.
    """
    return _backend.conn()  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# Projects
# --------------------------------------------------------------------------- #
def save_project(p: Project) -> Project:
    return _backend.save_project(p)


def get_project(pid: str) -> Project | None:
    return _backend.get_project(pid)


def list_projects(owner_id: str | None = None) -> list[Project]:
    return _backend.list_projects(owner_id)


def delete_project(pid: str) -> None:
    _backend.delete_project(pid)


# --------------------------------------------------------------------------- #
# Conversations
# --------------------------------------------------------------------------- #
def save_conversation(c: Conversation) -> Conversation:
    return _backend.save_conversation(c)


def get_conversation(cid: str) -> Conversation | None:
    return _backend.get_conversation(cid)


def list_conversations(project_id: str, owner_id: str | None = None) -> list[Conversation]:
    return _backend.list_conversations(project_id, owner_id)


def delete_conversation(cid: str) -> None:
    _backend.delete_conversation(cid)


# --------------------------------------------------------------------------- #
# Runs
# --------------------------------------------------------------------------- #
def save_run(r: RunState) -> RunState:
    return _backend.save_run(r)


def get_run(rid: str) -> RunState | None:
    return _backend.get_run(rid)


def update_run(rid: str, mutator: Any) -> RunState | None:
    """Atomic read-modify-write of a run's state.

    Use this instead of ``save_run(get_run(id))`` whenever the new value depends
    on the current one: the read and the write happen inside one transaction, so
    a concurrent phase flush or cancellation cannot lose the update.
    """
    fn = getattr(_backend, "update_run", None)
    if fn is None:
        run = _backend.get_run(rid)
        if run is None:
            return None
        mutator(run)
        return _backend.save_run(run)
    return fn(rid, mutator)


def list_runs(project_id: str | None = None, limit: int = 50,
              owner_id: str | None = None) -> list[dict[str, Any]]:
    return _backend.list_runs(project_id, limit, owner_id)


def runs_in_status(statuses: list[str]) -> list[str]:
    """Reconciliation: ids of runs left in a non-terminal status."""
    fn = getattr(_backend, "runs_in_status", None)
    return fn(statuses) if fn else []


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #
def record_event(ev: dict[str, Any]) -> None:
    _backend.record_event(ev)


def run_events(run_id: str, limit: int = 2000) -> list[dict[str, Any]]:
    return _backend.run_events(run_id, limit)


# --------------------------------------------------------------------------- #
# Artifacts (binary blobs on disk, metadata in the database)
# --------------------------------------------------------------------------- #
def put_artifact(data: bytes, kind: str, filename: str, run_id: str | None = None,
                 meta: dict[str, Any] | None = None, owner_id: str | None = None) -> Artifact:
    """Persist a blob on disk plus its metadata row.

    ``kind`` is narrowed through the shared vocabulary so an unknown label can
    never corrupt the artifact index.
    """
    return _backend.put_artifact(data, kind, filename, run_id=run_id, meta=meta,
                                 owner_id=owner_id)


def artifact_path(aid: str) -> Path | None:
    return _backend.artifact_path(aid)


def get_artifact(aid: str) -> Artifact | None:
    return _backend.get_artifact(aid)


def list_artifacts(run_id: str) -> list[Artifact]:
    return _backend.list_artifacts(run_id)


def artifact_retention_sweep(max_age_days: int = 30, max_bytes: int = 1_000_000_000) -> dict[str, int]:
    """Bound artifact storage: delete oldest runs' blobs past age/size budgets.

    Returns a summary so the API layer can report what was reclaimed.
    """
    fn = getattr(_backend, "artifact_retention_sweep", None)
    if fn is None:
        return {"removed": 0, "reclaimed_bytes": 0, "remaining": 0}
    return fn(max_age_days, max_bytes)


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #
def health() -> dict[str, Any]:
    return _backend.health()


def close() -> None:
    _backend.close()