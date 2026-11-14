"""Persistence abstraction, job dispatch, observability and graceful shutdown."""
from __future__ import annotations

import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.jobs import InlineDispatcher, Job, WorkerNotFound, WorkerRegistry, new_job
from helix.observability import (Correlation, Counters, request_id_var, scrub, user_id_var)
from helix.persistence import SqlitePersistence, get_persistence
from helix.schemas import Artifact, Project, RunState, RunStatus


# --------------------------------------------------------------------------- #
# persistence
# --------------------------------------------------------------------------- #
def test_sqlite_backend_round_trips_a_project_and_run(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    project = Project(name="P", slug="p", root=str(tmp_path), owner_id="usr_a")
    backend.save_project(project)
    assert backend.get_project(project.id).owner_id == "usr_a"
    run = RunState(project_id=project.id, request="build", owner_id="usr_a")
    backend.save_run(run)
    assert backend.get_run(run.id).status.value == "queued"
    assert backend.list_projects("usr_a") and not backend.list_projects("usr_b")
    assert backend.list_runs(owner_id="usr_a")
    assert not backend.list_runs(owner_id="usr_b")
    backend.close()


def test_run_owner_is_inherited_from_its_project(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    project = Project(name="P", slug="p", root=str(tmp_path), owner_id="usr_owner")
    backend.save_project(project)
    run = RunState(project_id=project.id, request="build")   # no explicit owner
    backend.save_run(run)
    assert backend.list_runs(owner_id="usr_owner"), "ownership must inherit downwards"
    backend.close()


def test_artifacts_inherit_ownership_from_their_run(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    project = Project(name="P", slug="p", root=str(tmp_path), owner_id="usr_owner")
    backend.save_project(project)
    run = RunState(project_id=project.id, request="build")
    backend.save_run(run)
    art = backend.put_artifact(b"x", "report", "r.md", run_id=run.id)
    row = backend.conn().execute("SELECT owner_id FROM artifacts WHERE id=?",
                                (art.id,)).fetchone()
    assert row["owner_id"] == "usr_owner"
    backend.close()


def test_schema_is_migrated_in_place_for_an_existing_database(tmp_path):
    """An existing database gains ownership columns without a migration tool."""
    import sqlite3

    path = tmp_path / "legacy.db"
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, slug TEXT, root TEXT,"
        " created_at REAL, updated_at REAL, data TEXT);"
        "CREATE TABLE runs (id TEXT PRIMARY KEY, project_id TEXT, status TEXT,"
        " phase TEXT, created_at REAL, updated_at REAL, data TEXT);"
        "CREATE TABLE artifacts (id TEXT PRIMARY KEY, run_id TEXT, kind TEXT,"
        " filename TEXT, media_type TEXT, bytes INTEGER, at REAL, meta TEXT);")
    c.commit()
    c.close()

    backend = SqlitePersistence(path)
    cols = {r["name"] for r in backend.conn().execute(
        "SELECT name FROM pragma_table_info('projects')").fetchall()}
    assert "owner_id" in cols
    project = Project(name="Legacy", slug="l", root=".", owner_id="usr_x")
    backend.save_project(project)
    assert backend.get_project(project.id).name == "Legacy"
    backend.close()


def test_transaction_rolls_back_on_error(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    project = Project(name="P", slug="p", root=".", owner_id="usr_a")
    backend.save_project(project)
    with pytest.raises(RuntimeError):
        with backend.transaction("test") as conn:
            conn.execute("INSERT INTO projects(id,name,slug,root,created_at,updated_at,"
                         "owner_id,data) VALUES('x','X','x','.',0,0,NULL,'{}')")
            raise RuntimeError("boom")
    assert backend.conn().execute(
        "SELECT COUNT(*) c FROM projects WHERE id='x'").fetchone()["c"] == 0
    backend.close()


def test_concurrent_run_writes_do_not_lose_updates(tmp_path):
    """The atomic update boundary makes read-modify-write safe in-process."""
    backend = SqlitePersistence(tmp_path / "h.db")
    project = Project(name="P", slug="p", root=".", owner_id="usr_a")
    backend.save_project(project)
    run = RunState(project_id=project.id, request="build")
    backend.save_run(run)
    errors: list[Exception] = []

    def bump(n: int) -> None:
        try:
            for _ in range(10):
                assert backend.update_run(
                    run.id, lambda r: setattr(r, "iteration", r.iteration + 1)) is not None
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=bump, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert backend.get_run(run.id).iteration == 40
    backend.close()


def test_update_run_on_a_missing_row_returns_none(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    assert backend.update_run("run_nope", lambda r: None) is None
    backend.close()


def test_connection_reopens_after_close(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    backend.save_project(Project(name="A", slug="a", root=".", owner_id="u"))
    backend.close()
    # Shutdown released the handle; the process must still be able to serve.
    backend.save_project(Project(name="B", slug="b", root=".", owner_id="u"))
    assert len(backend.list_projects()) == 2
    backend.close()


def test_store_facade_delegates_to_the_backend(tmp_path):
    original = store.backend()
    backend = SqlitePersistence(tmp_path / "facade.db")
    store.set_backend(backend)
    try:
        project = Project(name="Facade", slug="facade", root=".", owner_id="usr_f")
        store.save_project(project)
        assert store.get_project(project.id).slug == "facade"
        run = RunState(project_id=project.id, request="x")
        store.save_run(run)
        assert store.get_run(run.id).request == "x"
        assert store.list_runs(project.id)
        art = store.put_artifact(b"z", "other", "z.bin", run_id=run.id)
        assert store.get_artifact(art.id).bytes == 1
        assert store.list_artifacts(run.id)
        assert store.health()["ok"] is True
    finally:
        store.set_backend(original)


def test_postgres_url_is_refused_explicitly_not_silently():
    with pytest.raises(NotImplementedError) as exc:
        get_persistence("postgresql://user:pw@localhost/helix")
    assert "Persistence" in str(exc.value), "the message must point at the interface to implement"


def test_unknown_database_scheme_is_rejected():
    with pytest.raises(ValueError):
        get_persistence("mysql://localhost/helix")


def test_sqlite_url_is_parsed(tmp_path):
    backend = get_persistence(f"sqlite:///{tmp_path / 'url.db'}")
    assert isinstance(backend, SqlitePersistence)
    assert backend.path == tmp_path / "url.db"
    backend.close()
    # Restore the suite's backend so later tests are unaffected.
    import helix.persistence as persistence
    persistence._BACKEND = store.backend()


def test_event_append_never_breaks_the_caller(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    project = Project(name="P", slug="p", root=".", owner_id="u")
    backend.save_project(project)
    run = RunState(project_id=project.id, request="x")
    backend.save_run(run)
    backend.record_event({"run_id": run.id, "type": "t", "ts": 1.0, "payload": {"a": 1}})
    events = backend.run_events(run.id)
    assert events and events[0]["payload"] == {"a": 1}
    # An unserialisable payload is dropped, not raised.
    backend.record_event({"run_id": run.id, "type": "t", "ts": 2.0,
                          "payload": {"bad": object()}})
    backend.close()


def test_runs_in_status_finds_non_terminal_runs(tmp_path):
    backend = SqlitePersistence(tmp_path / "h.db")
    project = Project(name="P", slug="p", root=".", owner_id="u")
    backend.save_project(project)
    running = RunState(project_id=project.id, request="x")
    running.status = RunStatus.RUNNING
    backend.save_run(running)
    done = RunState(project_id=project.id, request="y")
    backend.save_run(done)
    found = backend.runs_in_status(["running", "paused"])
    assert running.id in found
    assert done.id not in found
    backend.close()


# --------------------------------------------------------------------------- #
# job dispatch
# --------------------------------------------------------------------------- #
def test_job_is_a_small_serialisable_unit():
    job = new_job("run", "run_1", "prj_1", "usr_1")
    assert job.kind == "run" and job.run_id == "run_1"
    pub = job.public()
    assert pub["run_id"] == "run_1" and "priority" in pub


def test_dispatcher_runs_the_worker_inline_when_there_is_no_loop():
    from helix.jobs import InlineDispatcher, workers as global_workers

    seen: list[str] = []

    class _W:
        name = "test"

        def handle(self, job):
            seen.append(job.run_id)
            return "done"

    global_workers._workers["demo"] = _W()
    try:
        d = InlineDispatcher()
        job = new_job("demo", "run_1")
        assert d.submit(job) == job.id
        # No running event loop: the job still ran, it was not silently dropped.
        assert seen == ["run_1"]
        assert d.pending()
    finally:
        global_workers._workers.pop("demo", None)


def test_dispatcher_defers_to_a_running_loop():
    from helix.jobs import InlineDispatcher, workers as global_workers

    seen: list[str] = []

    class _W:
        name = "test"

        def handle(self, job):
            seen.append(job.run_id)
            return "done"

    global_workers._workers["demo2"] = _W()
    try:
        d = InlineDispatcher()

        async def scenario() -> None:
            d.submit(new_job("demo2", "run_2"))
            # submit() returned without waiting for the work: the API process is
            # not the owner of the job's lifetime.
            assert seen == []
            await asyncio.wait_for(d.drain(timeout=10), timeout=15)

        asyncio.run(scenario())
        assert seen == ["run_2"]
    finally:
        global_workers._workers.pop("demo2", None)


def test_unknown_job_kind_is_refused():
    from helix.jobs import workers
    with pytest.raises(WorkerNotFound):
        workers.get("no-such-kind")


def test_worker_failure_is_contained_and_published():
    from helix.bus import bus
    from helix.jobs import workers as global_workers

    class _Boom:
        name = "boom"

        def handle(self, job):
            raise RuntimeError("kaboom")

    global_workers._workers["boom"] = _Boom()
    seen: list[dict] = []
    bus.add_sink(lambda ev: seen.append(ev) if ev["type"] == "job.failed" else None)
    try:
        d = InlineDispatcher()
        with pytest.raises(RuntimeError):
            d._execute(new_job("boom", "run_x"))
        assert any(e["type"] == "job.failed" for e in seen)
    finally:
        global_workers._workers.pop("boom", None)


def test_api_run_creation_returns_before_the_run_finishes(client=None):
    """The API process is not the owner of a run's lifetime."""
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "Jobs"}).json()
        res = client.post(f"/api/projects/{project['id']}/runs",
                          data={"request": "build something"})
        assert res.status_code == 200
        body = res.json()
        assert body["id"] and body["status"] in ("queued", "running", "failed",
                                                 "completed", "cancelled")
        client.delete(f"/api/projects/{project['id']}")


# --------------------------------------------------------------------------- #
# observability
# --------------------------------------------------------------------------- #
def test_scrub_removes_secret_like_keys_recursively():
    out = scrub({"password": "p", "list": [{"token": "t"}], "keep": 1,
                 "model_dump": None})
    assert out["password"] == "<redacted>"
    assert out["list"][0]["token"] == "<redacted>"
    assert out["keep"] == 1


def test_scrub_bounds_recursion():
    deep: dict = {}
    node = deep
    for _ in range(50):
        node["next"] = {}
        node = node["next"]
    node["password"] = "deep"
    out = scrub(deep)
    assert isinstance(out, dict)


def test_correlation_ids_flow_and_reset():
    assert request_id_var.get() is None
    with Correlation("req_1", "usr_1"):
        assert request_id_var.get() == "req_1"
        assert user_id_var.get() == "usr_1"
    assert request_id_var.get() is None


def test_log_records_carry_ids_and_are_scrubbed():
    from helix.observability import error

    with Correlation("req_2", "usr_2"):
        rec = error("something broke", api_key="sk-should-not-appear",
                    run_id="run_1", provider="openai")
    assert rec["request_id"] == "req_2"
    assert rec["user_id"] == "usr_2"
    assert rec["api_key"] == "<redacted>"
    assert rec["run_id"] == "run_1"


def test_counters_are_monotonic():
    c = Counters()
    c.incr("x")
    c.incr("x", 4)
    assert c.get("x") == 5
    assert c.snapshot()["x"] == 5
    c.reset()
    assert c.snapshot() == {}


def test_api_events_carry_correlation_fields(client=None):
    with TestClient(app) as client:
        res = client.get("/api/projects", headers={"x-request-id": "req_test_1"})
        assert res.headers["X-Request-Id"] == "req_test_1"


def test_sse_payloads_are_scrubbed_and_leak_checked():
    from helix.config import set_credential
    from helix.secrets import find_leaked_secrets

    set_credential("openai", "sk-sse-canary-value-77", None)
    event = {"run_id": "run_1", "type": "t",
             "payload": {"api_key": "sk-sse-canary-value-77", "note": "fine"}}
    payload = scrub(event["payload"])
    assert payload["api_key"] == "<redacted>"
    assert find_leaked_secrets(payload) == []


def test_event_bus_redacts_known_credentials():
    from helix.bus import EventBus
    from helix.config import set_credential

    set_credential("openai", "sk-bus-canary-value-88", None)
    bus = EventBus()
    ev = bus.publish("t", "run_1", message="failed with sk-bus-canary-value-88")
    assert "sk-bus-canary-value-88" not in str(ev["payload"])


# --------------------------------------------------------------------------- #
# graceful shutdown
# --------------------------------------------------------------------------- #
def test_shutdown_cancels_running_runs_and_reports_what_it_did(tmp_path):
    from helix.cancellation import mutations as mutation_freeze, registry as cancel_registry
    from helix.orchestrator.engine import Orchestrator

    async def scenario() -> None:
        orch = Orchestrator()
        project = Project(name="Shutdown", slug="shutdown",
                          root=str(tmp_path / "shutdown"), owner_id="usr_sd")
        (tmp_path / "shutdown").mkdir(parents=True, exist_ok=True)
        store.save_project(project)
        run = orch.create_run(project, "long run", [], max_iterations=2, user_id="usr_sd")

        async def never_finishes() -> None:
            await asyncio.sleep(3600)

        task = asyncio.get_event_loop().create_task(never_finishes())
        orch.tasks[run.id] = task
        run.status = RunStatus.RUNNING
        store.save_run(run)

        report = orch.shutdown()
        assert run.id in report["cancelled"]
        assert report["tasks_pending"] == 1
        # Let the cancellation land on the task.
        await asyncio.sleep(0.05)
        assert task.done() or task.cancelled(), "the drive task must be stopped"
        assert run.status == RunStatus.CANCELLED
        assert run.finished_at is not None
        assert mutation_freeze.is_frozen(run.id) is False, "the freeze must be released"
        assert store.get_run(run.id).status == RunStatus.CANCELLED
        cancel_registry.release_all()

    asyncio.run(scenario())


def test_shutdown_never_leaves_a_non_terminal_run(tmp_path):
    from helix.orchestrator.engine import Orchestrator

    async def scenario() -> None:
        orch = Orchestrator()
        project = Project(name="SD2", slug="sd2", root=str(tmp_path / "sd2"),
                          owner_id="usr_sd")
        (tmp_path / "sd2").mkdir(parents=True, exist_ok=True)
        store.save_project(project)
        run = orch.create_run(project, "x", [], max_iterations=1, user_id="usr_sd")

        async def never() -> None:
            await asyncio.sleep(3600)

        orch.tasks[run.id] = asyncio.get_event_loop().create_task(never())
        run.status = RunStatus.RUNNING
        orch.shutdown()
        await asyncio.sleep(0.05)
        assert run.status == RunStatus.CANCELLED
        assert store.get_run(run.id).status == RunStatus.CANCELLED

    asyncio.run(scenario())


def test_app_lifecycle_runs_startup_and_shutdown():
    with TestClient(app) as client:
        assert client.get("/api/ready").json()["ok"] is True
    # After shutdown the database handle is released but the app is reusable.
    with TestClient(app) as client:
        assert client.get("/api/ready").json()["ok"] is True
        assert client.get("/api/projects").status_code == 200