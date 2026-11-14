"""Resource governance that existed as configuration but was enforced nowhere.

Audit finding: ``max_artifact_bytes_total``, ``max_execution_seconds_per_run``
and ``max_files_touched`` were declared and documented, and no code path ever
consulted them. Browser sessions were governed for observation only.
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid

import httpx
import pytest

from _live import live_server
from helix import store
from helix.agents import registry
from helix.agents.base import AgentContext
from helix.agents.runtime import browser_slot
from helix.config import ARTIFACTS_DIR, WORKSPACES_DIR, settings
from helix.governance import LimitExceeded, governor
from helix.identity import token_store
from helix.orchestrator.engine import Orchestrator
from helix.schemas import Project, RunState, RunStatus
from helix.workspace.fs import Workspace, WorkspaceError


def _owned_run(owner="usr_gov") -> RunState:
    project = Project(name="g", slug=f"g-{uuid.uuid4().hex[:6]}", root=".", owner_id=owner)
    store.save_project(project)
    run = RunState(project_id=project.id, request="x", owner_id=owner)
    store.save_run(run)
    return run


# --------------------------------------------------------------------------- #
# artifact storage
# --------------------------------------------------------------------------- #
def test_artifact_storage_budget_is_enforced_and_survives_a_restart(monkeypatch):
    monkeypatch.setattr(settings.governance, "max_artifact_bytes_total", 1000)
    run = _owned_run()
    store.put_artifact(b"a" * 600, "screenshot", "one.png", run_id=run.id)
    governor.reset()              # a restart forgets every in-memory counter
    before = len(list(ARTIFACTS_DIR.glob("*")))
    with pytest.raises(LimitExceeded) as exc:
        store.put_artifact(b"b" * 600, "screenshot", "two.png", run_id=run.id)
    assert exc.value.limit == "artifact_storage"
    assert len(list(ARTIFACTS_DIR.glob("*"))) == before, "a refused artifact left a blob behind"
    # Another principal's budget is separate.
    other = _owned_run("usr_other")
    store.put_artifact(b"c" * 600, "screenshot", "three.png", run_id=other.id)


def test_a_refused_upload_reaches_the_client_as_a_structured_429(monkeypatch):
    from fastapi.testclient import TestClient

    from helix.api.app import app

    monkeypatch.setattr(settings.governance, "max_artifact_bytes_total", 50)
    monkeypatch.setattr(settings.auth, "mode", "token")
    tok = token_store.mint("usr_cap", roles=("developer",))[0]
    h = {"x-helix-token": tok}
    with TestClient(app) as c:
        pid = c.post("/api/projects", json={"name": "cap"}, headers=h).json()["id"]
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
        res = c.post(f"/api/projects/{pid}/runs", data={"request": "x"},
                     files=[("references", ("r.png", png, "image/png"))], headers=h)
    assert res.status_code == 429, res.text
    assert res.json()["limit"] == "artifact_storage"
    assert "usr_cap" not in res.text, "the response must not echo other identifiers"


# --------------------------------------------------------------------------- #
# execution time
# --------------------------------------------------------------------------- #
def test_execution_time_ceiling_ends_the_run_failed_with_the_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(settings.governance, "max_execution_seconds_per_run", 0)
    root = tmp_path / "exec"
    root.mkdir()
    project = Project(name="e", slug="e", root=str(root), owner_id="usr_gov")
    store.save_project(project)
    orch = Orchestrator()
    run = orch.create_run(project, "x", [], max_iterations=1, user_id="usr_gov")

    async def go() -> None:
        await asyncio.wait_for(orch.start(run), 60)

    asyncio.run(go())
    assert run.status == RunStatus.FAILED
    assert any("execution time ceiling" in str(e.get("error", "")) for e in run.errors), run.errors
    assert governor.usage("usr_gov")["active_runs"] == []


# --------------------------------------------------------------------------- #
# files touched
# --------------------------------------------------------------------------- #
def test_a_run_cannot_touch_more_files_than_its_budget(monkeypatch):
    monkeypatch.setattr(settings.budgets, "max_files_touched", 3)
    root = WORKSPACES_DIR / f"files-{uuid.uuid4().hex[:8]}"
    ws = Workspace(root, run_id=f"run_{uuid.uuid4().hex[:8]}")
    for name in ("a.html", "b.html", "c.html"):
        ws.write(name, "<p>x</p>")
    ws.write("a.html", "<p>rewritten</p>")           # same file: not a new one
    with pytest.raises(WorkspaceError, match="file budget"):
        ws.write("d.html", "<p>one too many</p>")
    with pytest.raises(WorkspaceError, match="file budget"):
        ws.write_bytes("e.png", b"\x89PNG")
    assert not (root / "d.html").exists()


def test_the_file_budget_is_per_run_not_per_process(monkeypatch):
    monkeypatch.setattr(settings.budgets, "max_files_touched", 1)
    root = WORKSPACES_DIR / f"files2-{uuid.uuid4().hex[:8]}"
    Workspace(root, run_id="run_one").write("a.html", "1")
    Workspace(root, run_id="run_two").write("b.html", "2")


# --------------------------------------------------------------------------- #
# the freeze really is a barrier
# --------------------------------------------------------------------------- #
def test_freeze_waits_for_an_in_flight_write_and_blocks_every_later_one(monkeypatch):
    """``freeze`` returning means no write is mid-rename and none can start."""
    import helix.workspace.fs as fs
    from helix.cancellation import mutations

    run_id = f"run_{uuid.uuid4().hex[:8]}"
    root = WORKSPACES_DIR / f"barrier-{uuid.uuid4().hex[:8]}"
    ws = Workspace(root, run_id=run_id)
    entered, release = threading.Event(), threading.Event()
    real_replace = fs.os.replace

    def slow_replace(src, dst):
        entered.set()
        release.wait(5)
        return real_replace(src, dst)

    monkeypatch.setattr(fs.os, "replace", slow_replace)
    outcome: dict = {}

    def writer() -> None:
        try:
            ws.write("late.html", "<p>x</p>")
            outcome["wrote"] = True
        except Exception as exc:        # noqa: BLE001
            outcome["error"] = exc

    t = threading.Thread(target=writer)
    t.start()
    assert entered.wait(5)

    froze = threading.Event()

    def freezer() -> None:
        mutations.freeze(run_id, "cancelled")
        froze.set()

    f = threading.Thread(target=freezer)
    f.start()
    time.sleep(0.2)
    assert not froze.is_set(), "freeze completed while a write was still in flight"
    release.set()
    t.join(5)
    f.join(5)
    assert froze.is_set()
    assert outcome.get("wrote") is True
    monkeypatch.undo()
    with pytest.raises(Exception, match="frozen"):
        ws.write("after.html", "<p>no</p>")
    assert not (root / "after.html").exists()


# --------------------------------------------------------------------------- #
# browser sessions
# --------------------------------------------------------------------------- #
def _ctx(user="usr_br") -> AgentContext:
    run = RunState(project_id="prj_x", request="x", owner_id=user)
    return AgentContext(run=run, project=Project(name="p", slug="p", root="."),
                        ws=None, user_id=user)    # type: ignore[arg-type]


def test_browser_slot_enforces_the_concurrent_session_limit_and_releases(monkeypatch):
    monkeypatch.setattr(settings.governance, "max_browser_sessions", 1)
    ctx = _ctx()
    with browser_slot(ctx, "a") as first:
        assert first is True
        with browser_slot(ctx, "b") as second:
            assert second is False
        assert any("skipped" in n for n in ctx.run.notes)
    with browser_slot(ctx, "c") as again:
        assert again is True, "the slot must be released on exit"


def test_browser_slot_releases_on_error_and_respects_the_rate_tier(monkeypatch):
    ctx = _ctx("usr_rate")
    with pytest.raises(RuntimeError):
        with browser_slot(ctx, "boom"):
            raise RuntimeError("x")
    assert governor.usage("usr_rate")["browser_sessions"] == 0

    monkeypatch.setattr(settings.rate_limits.browser_session, "limit", 1)
    from helix.ratelimit import limiter
    limiter.reset()
    with browser_slot(ctx, "one") as a:
        assert a is True
    with browser_slot(ctx, "two") as b:
        assert b is False
    assert governor.usage("usr_rate")["browser_sessions"] == 0


# --------------------------------------------------------------------------- #
# event streams
# --------------------------------------------------------------------------- #
def test_open_event_streams_are_capped_per_principal(monkeypatch):
    monkeypatch.setattr(settings.governance, "max_streams_per_principal", 2)
    monkeypatch.setattr(settings.auth, "mode", "token")
    tok = token_store.mint("usr_streams", roles=("developer",))[0]
    other = token_store.mint("usr_other_streams", roles=("developer",))[0]
    with live_server() as base:
        h = {"x-helix-token": tok}
        with httpx.stream("GET", f"{base}/api/stream", headers=h, timeout=10) as s1, \
                httpx.stream("GET", f"{base}/api/stream", headers=h, timeout=10) as s2:
            assert s1.status_code == 200 and s2.status_code == 200
            third = httpx.get(f"{base}/api/stream", headers=h, timeout=10)
            assert third.status_code == 429
            assert third.json()["limit"] == "event_streams"
            # Another principal is unaffected.
            with httpx.stream("GET", f"{base}/api/stream",
                              headers={"x-helix-token": other}, timeout=10) as s3:
                assert s3.status_code == 200
        # Both released: a new stream is admitted again.
        deadline = time.time() + 10
        status = 429
        while time.time() < deadline and status == 429:
            with httpx.stream("GET", f"{base}/api/stream", headers=h, timeout=10) as s4:
                status = s4.status_code
            time.sleep(0.2)
        assert status == 200


def test_registry_is_untouched_by_these_tests():
    assert "verification" in registry.AGENTS
