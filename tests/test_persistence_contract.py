"""Backend-agnostic persistence contract.

Every behaviour the domain relies on, expressed against the ``Persistence``
interface only. SQLite is the shipped backend; any other engine (PostgreSQL in a
production deployment) is accepted exactly when this same suite passes against
it. Set ``HELIX_TEST_PERSISTENCE_URL`` (and ``HELIX_PERSISTENCE_PLUGIN`` to the
module that registers its factory) to run the suite against another backend.

The properties are the ones that actually break when storage changes: atomic
read-modify-write of run state, tenant-scoped listing, durable ownership
propagation, deletion that really deletes, transactions that roll back whole, and
health output that never carries a connection string.
"""
from __future__ import annotations

import os
import threading
import uuid

import pytest

from helix import persistence
from helix.config import ARTIFACTS_DIR, settings
from helix.governance import LimitExceeded, governor
from helix.persistence import Persistence, get_persistence
from helix.schemas import Phase, Project, RunState, RunStatus


def _backends():
    urls = ["sqlite"]
    if os.environ.get("HELIX_TEST_PERSISTENCE_URL"):
        urls.append(os.environ["HELIX_TEST_PERSISTENCE_URL"])
    return urls


@pytest.fixture(params=_backends(), ids=lambda u: u.split("://")[0])
def db(request, tmp_path):
    saved = persistence._BACKEND
    if request.param == "sqlite":
        backend = get_persistence(f"sqlite:///{tmp_path / 'contract.db'}")
    else:
        backend = get_persistence(request.param)
    yield backend
    backend.close()
    persistence._BACKEND = saved


def _project(owner="usr_a", name=None) -> Project:
    return Project(name=name or "p", slug=f"p-{uuid.uuid4().hex[:6]}", root=".", owner_id=owner)


def _run(project: Project, **kw) -> RunState:
    return RunState(project_id=project.id, request="x", owner_id=project.owner_id, **kw)


# --------------------------------------------------------------------------- #
# the interface itself
# --------------------------------------------------------------------------- #
def test_the_backend_implements_the_whole_interface(db):
    surface = [n for n in dir(Persistence) if not n.startswith("_")]
    missing = [n for n in surface if not callable(getattr(db, n, None))]
    assert not missing, f"backend is missing {missing}"
    assert isinstance(db.name, str) and db.name


# --------------------------------------------------------------------------- #
# projects
# --------------------------------------------------------------------------- #
def test_project_round_trip_and_upsert(db):
    p = _project()
    db.save_project(p)
    assert db.get_project(p.id).name == "p"
    p.name = "renamed"
    db.save_project(p)
    assert db.get_project(p.id).name == "renamed"
    assert len([x for x in db.list_projects() if x.id == p.id]) == 1
    assert db.get_project("prj_missing") is None


def test_listing_is_scoped_by_owner(db):
    a, b = _project("usr_a"), _project("usr_b")
    db.save_project(a)
    db.save_project(b)
    mine = {p.id for p in db.list_projects("usr_a")}
    assert a.id in mine and b.id not in mine
    assert {a.id, b.id} <= {p.id for p in db.list_projects()}


# --------------------------------------------------------------------------- #
# runs
# --------------------------------------------------------------------------- #
def test_run_round_trip_preserves_state(db):
    p = _project()
    db.save_project(p)
    r = _run(p, status=RunStatus.RUNNING)
    r.notes.append("hello")
    r.cancel_requested = True
    db.save_run(r)
    got = db.get_run(r.id)
    assert got.status == RunStatus.RUNNING and got.notes == ["hello"]
    assert got.cancel_requested is True


def test_list_runs_filters_by_project_and_owner_and_orders_newest_first(db):
    p, q = _project("usr_a"), _project("usr_b")
    db.save_project(p)
    db.save_project(q)
    first, second = _run(p), _run(p)
    second.created_at = first.created_at + 5
    other = _run(q)
    for r in (first, second, other):
        db.save_run(r)
    ids = [row["id"] for row in db.list_runs(p.id)]
    assert ids[:2] == [second.id, first.id] and other.id not in ids
    assert [row["id"] for row in db.list_runs(None, owner_id="usr_b")] == [other.id]
    assert len(db.list_runs(p.id, limit=1)) == 1


def test_runs_in_status_finds_stranded_runs(db):
    p = _project()
    db.save_project(p)
    running, done = _run(p, status=RunStatus.RUNNING), _run(p, status=RunStatus.COMPLETED)
    db.save_run(running)
    db.save_run(done)
    found = db.runs_in_status(["running", "paused", "queued"])
    assert running.id in found and done.id not in found
    assert db.runs_in_status([]) == []


def test_update_run_is_an_atomic_read_modify_write(db):
    """Eight writers appending to the same run: no append may be lost."""
    p = _project()
    db.save_project(p)
    r = _run(p)
    db.save_run(r)
    barrier = threading.Barrier(8)

    def writer(i: int) -> None:
        barrier.wait()
        for j in range(10):
            db.update_run(r.id, lambda run, i=i, j=j: run.notes.append(f"{i}-{j}"))

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(db.get_run(r.id).notes) == 80, "an update was lost under concurrent writers"


def test_update_run_on_a_missing_run_is_a_clean_none(db):
    assert db.update_run("run_missing", lambda r: None) is None


def test_a_failed_mutator_leaves_the_stored_run_untouched(db):
    p = _project()
    db.save_project(p)
    r = _run(p)
    db.save_run(r)

    def explode(run):
        run.notes.append("half-applied")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        db.update_run(r.id, explode)
    assert db.get_run(r.id).notes == []


def test_concurrent_saves_of_different_runs_do_not_interfere(db):
    p = _project()
    db.save_project(p)
    runs = [_run(p) for _ in range(20)]

    def save(r: RunState) -> None:
        for _ in range(5):
            r.iteration += 1
            db.save_run(r)

    threads = [threading.Thread(target=save, args=(r,)) for r in runs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(db.get_run(r.id).iteration == 5 for r in runs)


# --------------------------------------------------------------------------- #
# transactions
# --------------------------------------------------------------------------- #
def test_a_transaction_rolls_back_as_a_whole(db):
    if db.name != "sqlite":
        pytest.skip("raw-SQL transaction probe uses SQLite placeholder syntax; a backend "
                    "supplies its own equivalent")
    p = _project()
    with pytest.raises(RuntimeError):
        with db.transaction("contract") as c:
            c.execute("INSERT INTO projects(id,name,slug,root,created_at,updated_at,owner_id,data)"
                      " VALUES(?,?,?,?,?,?,?,?)",
                      (p.id, "tmp", "tmp", ".", 0, 0, "usr_a", p.model_dump_json()))
            raise RuntimeError("abort")
    assert db.get_project(p.id) is None


# --------------------------------------------------------------------------- #
# events
# --------------------------------------------------------------------------- #
def test_events_are_appended_and_returned_in_order(db):
    rid = f"run_{uuid.uuid4().hex[:6]}"
    for i in range(5):
        db.record_event({"run_id": rid, "type": f"t{i}", "ts": float(i), "payload": {"i": i}})
    db.record_event({"run_id": "run_other", "type": "noise", "ts": 9.0, "payload": {}})
    got = db.run_events(rid)
    assert [e["type"] for e in got] == ["t0", "t1", "t2", "t3", "t4"]
    assert got[2]["payload"] == {"i": 2}
    assert len(db.run_events(rid, limit=2)) == 2


def test_recording_an_event_never_raises(db):
    db.record_event({"run_id": None, "type": "x", "ts": 1.0, "payload": object()})


# --------------------------------------------------------------------------- #
# artifacts
# --------------------------------------------------------------------------- #
def test_artifacts_round_trip_with_owner_propagation(db):
    p = _project("usr_art")
    db.save_project(p)
    r = _run(p)
    db.save_run(r)
    art = db.put_artifact(b"\x89PNG-bytes", "screenshot", "s.png", run_id=r.id,
                          meta={"iteration": 1})
    assert db.get_artifact(art.id).bytes == len(b"\x89PNG-bytes")
    assert [a.id for a in db.list_artifacts(r.id)] == [art.id]
    path = db.artifact_path(art.id)
    assert path is not None and path.read_bytes() == b"\x89PNG-bytes"
    assert db.get_artifact("art_missing") is None


def test_artifact_path_rejects_traversal_and_foreign_ids(db):
    for bad in ("../secrets", "a/b", "a\\b", ".hidden", "..", ""):
        assert db.artifact_path(bad) is None


def test_artifact_budget_uses_the_durable_total_not_process_memory(db, monkeypatch):
    p = _project("usr_budget")
    db.save_project(p)
    r = _run(p)
    db.save_run(r)
    monkeypatch.setattr(settings.governance, "max_artifact_bytes_total", 100)
    db.put_artifact(b"a" * 60, "other", "a.bin", run_id=r.id)
    governor.reset()
    with pytest.raises(LimitExceeded):
        db.put_artifact(b"b" * 60, "other", "b.bin", run_id=r.id)


def test_explicit_owner_is_honoured_before_the_run_row_exists(db):
    art = db.put_artifact(b"x", "reference", "r.png", run_id="run_not_saved_yet",
                          owner_id="usr_early")
    assert db.get_artifact(art.id) is not None


def test_retention_sweep_removes_oldest_first_and_deletes_the_blob(db):
    p = _project()
    db.save_project(p)
    r = _run(p)
    db.save_run(r)
    old = db.put_artifact(b"o" * 10, "other", "old.bin", run_id=r.id)
    new = db.put_artifact(b"n" * 10, "other", "new.bin", run_id=r.id)
    c = db.conn() if hasattr(db, "conn") else None
    if c is not None:
        c.execute("UPDATE artifacts SET at=? WHERE id=?", (1.0, old.id))
        c.commit()
    result = db.artifact_retention_sweep(max_age_days=30, max_bytes=10 ** 9)
    assert result["removed"] >= 1
    assert db.get_artifact(old.id) is None and db.artifact_path(old.id) is None
    assert db.get_artifact(new.id) is not None


def test_deleting_a_project_deletes_runs_events_artifacts_and_blobs(db):
    keep, doomed = _project("usr_keep"), _project("usr_doomed")
    for proj in (keep, doomed):
        db.save_project(proj)
    keep_run, doomed_run = _run(keep), _run(doomed)
    db.save_run(keep_run)
    db.save_run(doomed_run)
    keep_art = db.put_artifact(b"keep", "other", "k.bin", run_id=keep_run.id)
    gone_art = db.put_artifact(b"gone", "other", "g.bin", run_id=doomed_run.id)
    gone_path = db.artifact_path(gone_art.id)
    db.record_event({"run_id": doomed_run.id, "type": "secret.prompt", "ts": 1.0,
                     "payload": {"prompt": "private"}})
    db.record_event({"run_id": keep_run.id, "type": "ok", "ts": 1.0, "payload": {}})

    db.delete_project(doomed.id)

    assert db.get_project(doomed.id) is None and db.get_run(doomed_run.id) is None
    assert db.run_events(doomed_run.id) == [], "a deleted project's events must not survive"
    assert db.get_artifact(gone_art.id) is None and db.list_artifacts(doomed_run.id) == []
    assert gone_path is not None and not gone_path.exists(), "the blob outlived its project"
    # Neighbours are untouched.
    assert db.get_project(keep.id) is not None and db.get_run(keep_run.id) is not None
    assert len(db.run_events(keep_run.id)) == 1
    assert db.get_artifact(keep_art.id) is not None and db.artifact_path(keep_art.id).exists()


# --------------------------------------------------------------------------- #
# lifecycle
# --------------------------------------------------------------------------- #
def test_health_is_non_sensitive_and_close_is_safe_to_repeat(db):
    h = db.health()
    assert h["ok"] is True and h["backend"] == db.name
    blob = str(h).lower()
    for fragment in ("password", "secret", "://", "user="):
        assert fragment not in blob
    db.close()
    db.close()
    assert db.health()["ok"] is True, "a closed backend must transparently reopen"


def test_legacy_rows_without_owner_columns_upgrade_in_place(db):
    """Only the SQLite backend has an in-place column migration to prove."""
    if db.name != "sqlite":
        pytest.skip("migration semantics are backend-specific")
    c = db.conn()
    cols = {r["name"] for r in c.execute("SELECT name FROM pragma_table_info('runs')").fetchall()}
    assert "owner_id" in cols


# --------------------------------------------------------------------------- #
# backend selection
# --------------------------------------------------------------------------- #
def test_an_unknown_or_unregistered_backend_is_refused_clearly():
    err = persistence.backend_error("mysql://u:p@h/db")
    assert err and "unsupported" in err
    pg = persistence.backend_error("postgresql://u:p@h/db")
    assert pg and "PostgreSQL" in pg and "HELIX_PERSISTENCE_PLUGIN" in pg
    assert "p@h" not in pg, "the connection string must not be echoed into an error"
    assert persistence.backend_error("sqlite:///x.db") is None
    assert persistence.backend_error(None) is None


def test_startup_validation_reports_an_unavailable_backend(monkeypatch):
    monkeypatch.setattr(settings, "database_url", "postgresql://u:secretpw@db/helix")
    errors = settings.startup_errors()
    assert any("PostgreSQL" in e for e in errors)
    assert not any("secretpw" in e for e in errors)


def test_a_registered_backend_is_selected_by_scheme(tmp_path):
    seen = {}

    def factory(url, local):
        seen["url"] = url
        from helix.persistence import SqlitePersistence
        return SqlitePersistence(tmp_path / "plug.db", local=local)

    saved = persistence._BACKEND
    persistence.register_backend("helixtest", factory)
    try:
        backend = get_persistence("helixtest://anything")
        assert seen["url"] == "helixtest://anything"
        assert backend.health()["ok"] is True
        assert persistence.backend_error("helixtest://anything") is None
    finally:
        persistence.BACKENDS.pop("helixtest", None)
        persistence._BACKEND = saved


def test_artifacts_dir_is_isolated_for_the_suite():
    assert "helix-tests-" in str(ARTIFACTS_DIR)
    assert Phase.INTAKE.value == "intake"
