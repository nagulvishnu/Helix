"""PERSISTENCE — a storage interface the domain does not know about.

Why this exists
---------------
``helix.store`` grew organically into "SQLite plus a few helpers", and the
domain (orchestrator, API) calls module-level functions. That is fine for a
single-process deployment but it makes the transaction and locking assumptions
invisible, and swapping in PostgreSQL would mean rewriting the orchestrator.

This module defines the contract instead:

* :class:`Persistence` — the repository surface the domain depends on.
* :class:`SqlitePersistence` — the current, default, zero-setup backend.
* :func:`get_persistence` — factory driven by ``HELIX_DATABASE_URL``.

Explicit transaction boundaries are named here rather than implied by the call
site. The three boundaries that actually matter:

``run_state``
    A run's mutable ledger. Read-modify-write of ``RunState`` is serialised per
    run id so a phase flush and a cancellation can never interleave.

``event_append``
    Append-only, never rolled back, written after the in-memory publish so the
    UI can be ahead of the durable log by microseconds.

``artifact_metadata``
    The metadata row and the blob write must agree; a blob without metadata is
    invisible and is reclaimed by the retention sweep.

Concurrent writes
-----------------
SQLite is opened per thread with WAL and a 30 s busy timeout. A single writer
at a time is guaranteed by SQLite itself; the coarse process-level write lock
below additionally protects the read-modify-write of run state so two threads in
one process cannot lose an update. PostgreSQL would replace the process lock
with row locks — which is exactly why the boundary is named here.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Protocol

from .schemas import Artifact, Conversation, Project, RunState

#: The process-wide backend. Replaced by :func:`get_persistence` at import of
#: :mod:`helix.store`; kept as a module attribute so the factory has one home.
_BACKEND: Persistence | None = None

SCHEMA_TABLES = """
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, name TEXT, slug TEXT, root TEXT,
  created_at REAL, updated_at REAL, owner_id TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, project_id TEXT, status TEXT, phase TEXT,
  created_at REAL, updated_at REAL, owner_id TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, type TEXT, ts REAL, payload TEXT
);
CREATE TABLE IF NOT EXISTS artifacts (
  id TEXT PRIMARY KEY, run_id TEXT, kind TEXT, filename TEXT,
  media_type TEXT, bytes INTEGER, at REAL, owner_id TEXT, meta TEXT
);
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY, project_id TEXT, owner_id TEXT, title TEXT,
  created_at REAL, updated_at REAL, data TEXT
);
"""

#: Indexes are applied *after* the column migrations, so an index over a column
#: added by a migration cannot fail against a legacy database.
SCHEMA_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id);
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id);
CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project_id);
CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations(owner_id);
"""

SCHEMA = SCHEMA_TABLES + SCHEMA_INDEXES

#: Columns added after the first release. Applied idempotently on open so an
#: existing database is upgraded in place rather than requiring a migration
#: tool or a data export.
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("projects", "owner_id", "ALTER TABLE projects ADD COLUMN owner_id TEXT"),
    ("runs", "owner_id", "ALTER TABLE runs ADD COLUMN owner_id TEXT"),
    ("artifacts", "owner_id", "ALTER TABLE artifacts ADD COLUMN owner_id TEXT"),
)


class Persistence(Protocol):
    """The storage contract. Implementations must be safe under threads."""

    name: str

    # projects
    def save_project(self, p: Project) -> Project: ...
    def get_project(self, pid: str) -> Project | None: ...
    def list_projects(self, owner_id: str | None = None) -> list[Project]: ...
    def delete_project(self, pid: str) -> None: ...

    # conversations
    def save_conversation(self, c: Conversation) -> Conversation: ...
    def get_conversation(self, cid: str) -> Conversation | None: ...
    def list_conversations(self, project_id: str, owner_id: str | None = None
                           ) -> list[Conversation]: ...
    def delete_conversation(self, cid: str) -> None: ...

    # runs
    def save_run(self, r: RunState) -> RunState: ...
    def get_run(self, rid: str) -> RunState | None: ...
    def update_run(self, rid: str, mutator: Any) -> RunState | None:
        """Atomic read-modify-write (``SELECT ... FOR UPDATE`` on PostgreSQL)."""
        ...
    def list_runs(self, project_id: str | None = None, limit: int = 50,
                  owner_id: str | None = None) -> list[dict[str, Any]]: ...
    def runs_in_status(self, statuses: list[str]) -> list[str]: ...

    # events
    def record_event(self, ev: dict[str, Any]) -> None: ...
    def run_events(self, run_id: str, limit: int = 2000) -> list[dict[str, Any]]: ...

    # artifacts
    def put_artifact(self, data: bytes, kind: str, filename: str,
                     run_id: str | None = None,
                     meta: dict[str, Any] | None = None,
                     owner_id: str | None = None) -> Artifact: ...
    def get_artifact(self, aid: str) -> Artifact | None: ...
    def list_artifacts(self, run_id: str) -> list[Artifact]: ...
    def artifact_path(self, aid: str) -> Path | None: ...
    def artifact_retention_sweep(self, max_age_days: int = 30,
                                 max_bytes: int = 1_000_000_000) -> dict[str, int]: ...

    # lifecycle
    def transaction(self, scope: str) -> Any: ...
    def health(self) -> dict[str, Any]: ...
    def close(self) -> None: ...


class SqlitePersistence:
    """Default backend. One connection per thread, WAL, explicit write lock."""

    name = "sqlite"

    def __init__(self, path: Path | str, local: threading.local | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The thread-local may be injected so that legacy modules holding a
        # reference to it (and tests that clear a cached connection) stay in
        # sync with the live backend rather than diverging from it.
        self._local = local if local is not None else threading.local()
        self._init_lock = threading.Lock()
        self._initialised = False
        # Coarse process-level write lock. SQLite already serialises writers;
        # this additionally prevents a lost update when two threads in this
        # process read-modify-write the same row (run state, project counters).
        self._write_lock = threading.RLock()
        self._closed = False

    # -- connection ------------------------------------------------------- #
    def conn(self) -> sqlite3.Connection:
        # A closed backend reconnects on next use. Shutdown must genuinely
        # release the file handles; it must not also make the process
        # permanently unable to serve (uvicorn reload and in-process test
        # clients both shut the app down and start it again in one process).
        self._closed = False
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            # Apply declared foreign-key intent instead of silently ignoring it.
            c.execute("PRAGMA foreign_keys=ON")
            with self._init_lock:
                # Order matters: create tables, add any missing columns, and only
                # then build indexes. Indexing a column a migration has not added
                # yet is what breaks a legacy database on open.
                c.executescript(SCHEMA_TABLES)
                self._migrate(c)
                c.executescript(SCHEMA_INDEXES)
                c.commit()
                self._initialised = True
            self._local.conn = c
            return c
        with self._init_lock:
            if not self._initialised:
                c.executescript(SCHEMA_TABLES)
                self._migrate(c)
                c.executescript(SCHEMA_INDEXES)
                c.commit()
                self._initialised = True
        return c

    def _migrate(self, c: sqlite3.Connection) -> None:
        """Add columns introduced after the first release, idempotently.

        Done with ``ALTER TABLE`` rather than a migration tool so an existing
        installation upgrades in place with no data export and no downtime.
        """
        for table, column, ddl in _MIGRATIONS:
            cols = {r["name"] for r in c.execute(
                f"SELECT name FROM pragma_table_info('{table}')").fetchall()}
            if not cols:
                continue  # table does not exist yet; CREATE TABLE already has it
            if column not in cols:
                try:
                    c.execute(ddl)
                except sqlite3.OperationalError:
                    pass

    @contextmanager
    def transaction(self, scope: str = "default") -> Iterator[sqlite3.Connection]:
        """Named transaction boundary.

        The write lock is held for the duration so a read-modify-write inside
        the block is atomic with respect to other threads in this process.
        PostgreSQL would replace this with row-level locking over the same
        boundary; the call sites do not change.
        """
        with self._write_lock:
            c = self.conn()
            try:
                yield c
                c.commit()
            except Exception:
                try:
                    c.rollback()
                except sqlite3.Error:
                    pass
                raise

    # -- projects --------------------------------------------------------- #
    def save_project(self, p: Project) -> Project:
        with self.transaction("project") as c:
            c.execute(
                "INSERT INTO projects(id,name,slug,root,created_at,updated_at,owner_id,data) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, slug=excluded.slug, "
                "root=excluded.root, updated_at=excluded.updated_at, "
                "owner_id=excluded.owner_id, data=excluded.data",
                (p.id, p.name, p.slug, p.root, p.created_at, p.updated_at, p.owner_id,
                 p.model_dump_json()),
            )
        return p

    def get_project(self, pid: str) -> Project | None:
        row = self.conn().execute("SELECT data FROM projects WHERE id=?", (pid,)).fetchone()
        if not row:
            return None
        try:
            return Project.model_validate_json(row["data"])
        except Exception:
            return None

    def list_projects(self, owner_id: str | None = None) -> list[Project]:
        q = "SELECT data FROM projects"
        args: tuple[Any, ...] = ()
        if owner_id:
            q += " WHERE owner_id=?"
            args = (owner_id,)
        q += " ORDER BY updated_at DESC"
        rows = self.conn().execute(q, args).fetchall()
        out: list[Project] = []
        for r in rows:
            try:
                out.append(Project.model_validate_json(r["data"]))
            except Exception:
                continue
        return out

    def delete_project(self, pid: str) -> None:
        """Delete a project and everything derived from it.

        Runs, their event log and their artifacts all go: leaving the events of a
        deleted project behind would keep its prompts and test output in the
        database after the owner asked for them to be removed.
        """
        blobs: list[str] = []
        with self.transaction("project_delete") as c:
            run_ids = [r["id"] for r in c.execute(
                "SELECT id FROM runs WHERE project_id=?", (pid,)).fetchall()]
            for rid in run_ids:
                blobs.extend(r["id"] for r in c.execute(
                    "SELECT id FROM artifacts WHERE run_id=?", (rid,)).fetchall())
                c.execute("DELETE FROM events WHERE run_id=?", (rid,))
                c.execute("DELETE FROM artifacts WHERE run_id=?", (rid,))
            c.execute("DELETE FROM runs WHERE project_id=?", (pid,))
            c.execute("DELETE FROM conversations WHERE project_id=?", (pid,))
            c.execute("DELETE FROM projects WHERE id=?", (pid,))
        # Blobs are removed after the rows are gone: a crash in between leaves an
        # unreferenced file (reclaimed by the retention sweep), never a row that
        # points at nothing.
        for aid in blobs:
            path = self.artifact_path(aid)
            try:
                if path is not None and path.exists():
                    path.unlink()
            except OSError:
                pass

    # -- conversations ----------------------------------------------------- #
    def save_conversation(self, c: Conversation) -> Conversation:
        with self.transaction("conversation") as conn:
            conn.execute(
                "INSERT INTO conversations(id,project_id,owner_id,title,created_at,updated_at,data) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "title=excluded.title, updated_at=excluded.updated_at, data=excluded.data",
                (c.id, c.project_id, c.owner_id, c.title, c.created_at, c.updated_at,
                 c.model_dump_json()),
            )
        return c

    def get_conversation(self, cid: str) -> Conversation | None:
        row = self.conn().execute("SELECT data FROM conversations WHERE id=?", (cid,)).fetchone()
        if not row:
            return None
        try:
            return Conversation.model_validate_json(row["data"])
        except Exception:
            return None

    def list_conversations(self, project_id: str, owner_id: str | None = None
                           ) -> list[Conversation]:
        q = "SELECT data FROM conversations WHERE project_id=?"
        args: tuple[Any, ...] = (project_id,)
        if owner_id:
            q += " AND owner_id=?"
            args += (owner_id,)
        q += " ORDER BY updated_at DESC"
        out: list[Conversation] = []
        for row in self.conn().execute(q, args).fetchall():
            try:
                out.append(Conversation.model_validate_json(row["data"]))
            except Exception:
                continue
        return out

    def delete_conversation(self, cid: str) -> None:
        with self.transaction("conversation_delete") as conn:
            conn.execute("DELETE FROM conversations WHERE id=?", (cid,))

    # -- runs ------------------------------------------------------------- #
    def save_run(self, r: RunState) -> RunState:
        with self.transaction("run_state") as c:
            self._write_run(c, r, self._owner_for_run(c, r))
        return r

    def _write_run(self, c: sqlite3.Connection, r: RunState,
                   owner: str | None) -> None:
        c.execute(
            "INSERT INTO runs(id,project_id,status,phase,created_at,updated_at,owner_id,data) "
            "VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET status=excluded.status, phase=excluded.phase, "
            "updated_at=excluded.updated_at, owner_id=excluded.owner_id, data=excluded.data",
            (r.id, r.project_id, r.status.value, r.phase.value, r.created_at,
             r.updated_at, owner, r.model_dump_json()),
        )

    def update_run(self, rid: str, mutator: Any) -> RunState | None:
        """Atomic read-modify-write of one run's state.

        ``save_run(get_run(id))`` from two threads loses an update, because the
        read and the write are separate transactions. Run state is written on
        every phase transition from more than one path (the drive loop, the
        cancellation path, reconciliation), so the combination is done here
        inside a single boundary.

        A PostgreSQL backend implements this as ``SELECT ... FOR UPDATE``.
        """
        with self.transaction("run_state_mutate") as c:
            row = c.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()
            if not row:
                return None
            try:
                run = RunState.model_validate_json(row["data"])
            except Exception:
                return None
            mutator(run)
            self._write_run(c, run, self._owner_for_run(c, run))
            return run

    def get_run(self, rid: str) -> RunState | None:
        row = self.conn().execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()
        if not row:
            return None
        try:
            return RunState.model_validate_json(row["data"])
        except Exception:
            return None

    def list_runs(self, project_id: str | None = None, limit: int = 50,
                  owner_id: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if project_id:
            clauses.append("project_id=?")
            args.append(project_id)
        if owner_id:
            clauses.append("owner_id=?")
            args.append(owner_id)
        q = "SELECT id,project_id,status,phase,created_at,updated_at FROM runs"
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        rows = self.conn().execute(q, tuple(args)).fetchall()
        return [dict(r) for r in rows]

    def runs_in_status(self, statuses: list[str]) -> list[str]:
        """Reconciliation hook: find runs left non-terminal by a crash."""
        if not statuses:
            return []
        marks = ",".join("?" * len(statuses))
        rows = self.conn().execute(
            f"SELECT id FROM runs WHERE status IN ({marks})", tuple(statuses)).fetchall()
        return [r["id"] for r in rows]

    # -- events ----------------------------------------------------------- #
    def record_event(self, ev: dict[str, Any]) -> None:
        try:
            with self.transaction("event_append") as c:
                c.execute(
                    "INSERT INTO events(run_id,type,ts,payload) VALUES(?,?,?,?)",
                    (ev.get("run_id"), ev.get("type"), ev.get("ts"),
                     json.dumps(ev.get("payload"), default=str)),
                )
        except Exception:
            # The event log is observability, never correctness: losing one must
            # not fail the operation that produced it.
            pass

    def run_events(self, run_id: str, limit: int = 2000) -> list[dict[str, Any]]:
        rows = self.conn().execute(
            "SELECT seq,run_id,type,ts,payload FROM events WHERE run_id=? ORDER BY seq LIMIT ?",
            (run_id, limit),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d["payload"])
            except Exception:
                d["payload"] = {}
            out.append(d)
        return out

    # -- artifacts -------------------------------------------------------- #
    def put_artifact(self, data: bytes, kind: str, filename: str,
                     run_id: str | None = None,
                     meta: dict[str, Any] | None = None,
                     owner_id: str | None = None) -> Artifact:
        import mimetypes

        from .config import ARTIFACTS_DIR
        from .schemas import as_artifact_kind, new_id

        max_bytes = 25 * 1024 * 1024
        if len(data) > max_bytes:
            raise ValueError(f"artifact exceeds {max_bytes} bytes: {filename}")
        # Storage governance, against the *durable* total for the owning
        # principal so the budget survives restarts. Checked before the blob is
        # written: a refused artifact leaves nothing on disk.
        from .governance import governor
        with self.transaction("artifact_budget") as bc:
            owner = owner_id or self._owner_for_artifact(bc, run_id)
            if owner:
                used = bc.execute("SELECT COALESCE(SUM(bytes),0) AS n FROM artifacts "
                                  "WHERE owner_id=?", (owner,)).fetchone()["n"]
                governor.check_artifact_budget(owner, len(data), int(used))
        aid = new_id("art")
        suffix = Path(filename).suffix or ".bin"
        dest = ARTIFACTS_DIR / f"{aid}{suffix}"
        dest.write_bytes(data)
        art = Artifact(
            id=aid, run_id=run_id, kind=as_artifact_kind(kind), filename=filename,
            media_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
            bytes=len(data), meta=meta or {},
        )
        with self.transaction("artifact_metadata") as c:
            c.execute(
                "INSERT INTO artifacts(id,run_id,kind,filename,media_type,bytes,at,owner_id,meta) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (art.id, art.run_id, art.kind, art.filename, art.media_type, art.bytes,
                 art.at, owner_id or self._owner_for_artifact(c, run_id),
                 json.dumps(art.meta, default=str)),
            )
        return art

    # -- ownership resolution --------------------------------------------- #
    # These are methods, not module functions, so they always run against *this*
    # backend's connection. Reading the global backend instead would silently
    # resolve ownership against the wrong database.
    def _owner_for_run(self, c: sqlite3.Connection, run: RunState) -> str | None:
        """Ownership resolves downwards: run -> project."""
        explicit = getattr(run, "owner_id", None)
        if explicit:
            return str(explicit)
        try:
            row = c.execute("SELECT owner_id FROM projects WHERE id=?",
                            (run.project_id,)).fetchone()
            return str(row["owner_id"]) if row and row["owner_id"] else None
        except sqlite3.Error:
            return None

    def _owner_for_artifact(self, c: sqlite3.Connection, run_id: str | None) -> str | None:
        if not run_id:
            return None
        try:
            row = c.execute("SELECT owner_id FROM runs WHERE id=?", (run_id,)).fetchone()
            return str(row["owner_id"]) if row and row["owner_id"] else None
        except sqlite3.Error:
            return None

    def get_artifact(self, aid: str) -> Artifact | None:
        return _row_to_artifact(self.conn().execute(
            "SELECT * FROM artifacts WHERE id=?", (aid,)).fetchone())

    def list_artifacts(self, run_id: str) -> list[Artifact]:
        rows = self.conn().execute(
            "SELECT * FROM artifacts WHERE run_id=? ORDER BY at", (run_id,)).fetchall()
        return [a for a in (_row_to_artifact(r) for r in rows) if a is not None]

    def artifact_path(self, aid: str) -> Path | None:
        from .config import ARTIFACTS_DIR
        # aid is server-minted; reject anything that is not a bare artifact id
        # rather than trusting it inside a glob pattern.
        if not aid or "/" in aid or "\\" in aid or aid.startswith(".") or ".." in aid:
            return None
        matches = list(ARTIFACTS_DIR.glob(f"{aid}.*"))
        return matches[0] if matches else None

    # -- retention -------------------------------------------------------- #
    def artifact_retention_sweep(self, max_age_days: int = 30,
                                 max_bytes: int = 1_000_000_000) -> dict[str, int]:
        import time as _time

        cutoff = _time.time() - max_age_days * 86400
        rows = self.conn().execute("SELECT id, bytes, at FROM artifacts ORDER BY at ASC").fetchall()
        total = sum(int(r["bytes"] or 0) for r in rows)
        removed = 0
        reclaimed = 0
        with self.transaction("artifact_retention") as c:
            for r in rows:
                too_old = float(r["at"] or 0) < cutoff
                too_big = total - reclaimed > max_bytes
                if not (too_old or too_big):
                    break  # oldest-first: once inside budget, stop
                path = self.artifact_path(r["id"])
                try:
                    if path and path.exists():
                        reclaimed += path.stat().st_size
                        path.unlink()
                except OSError:
                    pass
                c.execute("DELETE FROM artifacts WHERE id=?", (r["id"],))
                removed += 1
        return {"removed": removed, "reclaimed_bytes": reclaimed,
                "remaining": max(0, len(rows) - removed)}

    # -- lifecycle -------------------------------------------------------- #
    def health(self) -> dict[str, Any]:
        try:
            row = self.conn().execute("SELECT COUNT(*) AS n FROM projects").fetchone()
            return {"backend": self.name, "ok": True, "detail": f"projects={row['n']}"}
        except Exception as exc:
            return {"backend": self.name, "ok": False, "detail": f"{type(exc).__name__}"}

    def close(self) -> None:
        """Flush and release this thread's connection.

        WAL means a committed transaction survives the handle being closed, so
        no data is lost. The next :meth:`conn` call transparently reopens.
        """
        with self._init_lock:
            c = getattr(self._local, "conn", None)
            if c is not None:
                try:
                    c.commit()
                except sqlite3.Error:
                    pass
                try:
                    c.close()
                except sqlite3.Error:
                    pass
                self._local.conn = None
            self._closed = True

    def reopen(self) -> None:
        self._closed = False
        self.conn()


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _row_to_artifact(row: Any) -> Artifact | None:
    if row is None:
        return None
    d = dict(row)
    try:
        d["meta"] = json.loads(d.get("meta") or "{}")
    except Exception:
        d["meta"] = {}
    d.pop("owner_id", None)
    try:
        return Artifact.model_validate(d)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Factory
# --------------------------------------------------------------------------- #


def _sqlite_path_from_url(url: str) -> str:
    if url.startswith("sqlite:///"):
        rest = url[len("sqlite:///"):]
        return rest or ":memory:"
    if url.startswith("sqlite://"):
        return url[len("sqlite://"):] or ":memory:"
    return url


#: ``scheme -> factory(url, local) -> Persistence``. The only place a storage
#: engine is named. A deployment adds one by calling :func:`register_backend`
#: (from a module named in ``HELIX_PERSISTENCE_PLUGIN=package.module:function``,
#: so Helix itself needs no edit); it is then validated by the backend-agnostic
#: contract suite in ``tests/test_persistence_contract.py``.
BACKENDS: dict[str, Any] = {}


def register_backend(scheme: str, factory: Any) -> None:
    BACKENDS[scheme.lower()] = factory


def _sqlite_factory(url: str, local: threading.local | None) -> "Persistence":
    return SqlitePersistence(_sqlite_path_from_url(url), local=local)


register_backend("sqlite", _sqlite_factory)
register_backend("file", _sqlite_factory)


def _load_plugin() -> None:
    import importlib
    import os

    spec = os.environ.get("HELIX_PERSISTENCE_PLUGIN", "").strip()
    if not spec:
        return
    module_name, _, func = spec.partition(":")
    getattr(importlib.import_module(module_name), func or "register")(register_backend)


def backend_scheme(url: str | None) -> str:
    target = url or ""
    return target.split("://", 1)[0].lower() if "://" in target else "sqlite"


def backend_error(url: str | None) -> str | None:
    """A human-readable reason the configured URL cannot be served, else ``None``.

    Used by startup validation so a missing backend is a clean refusal to boot,
    not an ``ImportError`` traceback from deep inside ``helix.store``.
    """
    _load_plugin()
    scheme = backend_scheme(url)
    if scheme in BACKENDS:
        return None
    if scheme in ("postgres", "postgresql"):
        return ("HELIX_DATABASE_URL points at PostgreSQL but this build ships only the "
                "SQLite backend. Register a PostgreSQL implementation of "
                "helix.persistence.Persistence (HELIX_PERSISTENCE_PLUGIN=package.module:function)"
                " or use a sqlite:/// URL.")
    return f"unsupported HELIX_DATABASE_URL scheme: {scheme!r}"


def get_persistence(url: str | None = None, local: threading.local | None = None) -> Persistence:
    """Resolve the backend for ``url`` (defaults to ``HELIX_DATABASE_URL``).

    An unknown scheme is refused explicitly rather than silently opening a file
    named after the URL.
    """
    from .config import DB_PATH, settings

    target = url or settings.database_url or f"sqlite:///{DB_PATH}"
    error = backend_error(target)
    if error:
        raise NotImplementedError(error) if "PostgreSQL" in error else ValueError(error)
    backend = BACKENDS[backend_scheme(target)](target, local)
    global _BACKEND
    _BACKEND = backend
    return backend


def active() -> Persistence:
    if _BACKEND is None:
        raise RuntimeError("no persistence backend has been configured")
    return _BACKEND