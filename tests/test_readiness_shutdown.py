"""Operational endpoints and process lifecycle.

Liveness answers "is the process up", readiness answers "should traffic be sent
here", and neither may launch a browser, open a process or leak configuration.
Shutdown must leave no run stranded in RUNNING.
"""
from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from _live import live_server
from helix import store
from helix.api.app import app
from helix.config import settings
from helix.identity import token_store
from helix.orchestrator.engine import orchestrator
from helix.schemas import Project, RunState, RunStatus


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_ready_is_200_when_healthy(client):
    res = client.get("/api/ready")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    names = {c["name"] for c in body["checks"]}
    assert {"persistence", "configuration", "workspaces", "accepting_work"} <= names


def test_ready_is_503_when_a_required_dependency_is_down(client, monkeypatch):
    from helix import health

    monkeypatch.setattr(store, "health", lambda: {"ok": False, "detail": "OperationalError"})
    health._ready_cache._value = None
    res = client.get("/api/ready")
    assert res.status_code == 503
    assert res.json()["ok"] is False
    assert "persistence" in res.json()["failing"]
    health._ready_cache._value = None


def test_health_endpoints_never_launch_a_browser(client, monkeypatch):
    from helix import health
    from helix.observe import browser

    def forbidden(*a, **k):
        raise AssertionError("a health endpoint launched a browser")

    monkeypatch.setattr(browser, "available", forbidden)
    health._browser_cache._value = None
    health._ready_cache._value = None
    assert client.get("/api/ready").status_code == 200
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/live").status_code == 200
    health._browser_cache._value = None
    health._ready_cache._value = None


def test_unprobed_browser_is_reported_as_unprobed_not_as_available_or_missing(monkeypatch):
    from helix import health
    from helix.observe import browser

    monkeypatch.setattr(settings, "browser_enabled", True)
    monkeypatch.setattr(browser, "_AVAILABILITY", None)
    health._browser_cache._value = None
    ok, detail = health.browser_status()
    assert "not yet probed" in detail or "not installed" in detail
    monkeypatch.setattr(browser, "_AVAILABILITY", (True, "chromium 1 ready"))
    health._browser_cache._value = None
    assert health.browser_status() == (True, "chromium 1 ready")
    health._browser_cache._value = None


def test_draining_flips_readiness_immediately_and_refuses_new_runs(client, monkeypatch):
    from helix import health

    monkeypatch.setattr(settings.auth, "mode", "token")
    tok = token_store.mint("usr_drain", roles=("developer",))[0]
    h = {"x-helix-token": tok}
    pid = client.post("/api/projects", json={"name": "drain"}, headers=h).json()["id"]
    assert client.get("/api/ready").status_code == 200       # populates the cache
    orchestrator.accepting = False
    try:
        res = client.get("/api/ready")
        assert res.status_code == 503, "readiness must not be served from a stale cache"
        assert "accepting_work" in res.json()["failing"]
        refused = client.post(f"/api/projects/{pid}/runs", data={"request": "x"}, headers=h)
        assert refused.status_code == 503
        assert client.get("/api/live").status_code == 200, "liveness is independent of draining"
    finally:
        orchestrator.accepting = True
        health._ready_cache._value = None


def test_liveness_and_readiness_do_not_leak_configuration(client):
    text = client.get("/api/live").text + client.get("/api/ready").text
    for fragment in ("secret", "api_key", "password", "token", str(settings.auth.tokens_path),
                     "HELIX_"):
        assert fragment.lower() not in text.lower(), fragment


def test_startup_reconciles_runs_stranded_by_a_crash():
    project = Project(name="crash", slug="crash", root=".", owner_id="usr_crash")
    store.save_project(project)
    ghosts = []
    for status in (RunStatus.RUNNING, RunStatus.PAUSED, RunStatus.QUEUED):
        r = RunState(project_id=project.id, request="x", owner_id="usr_crash", status=status)
        store.save_run(r)
        ghosts.append(r.id)
    cancelling = RunState(project_id=project.id, request="x", owner_id="usr_crash",
                          status=RunStatus.RUNNING, cancel_requested=True,
                          cancel_reason="operator")
    store.save_run(cancelling)

    with TestClient(app):          # startup runs reconcile
        pass
    for rid in ghosts:
        got = store.get_run(rid)
        assert got.status == RunStatus.FAILED, (rid, got.status)
        assert got.finished_at is not None
        assert any("ShutdownRecovery" in str(e) for e in got.errors)
    assert store.get_run(cancelling.id).status == RunStatus.CANCELLED


def test_graceful_shutdown_never_leaves_a_run_running(monkeypatch):
    """A rolling restart in the middle of a real run: it ends CANCELLED, with a reason."""
    monkeypatch.setattr(settings.auth, "mode", "token")
    tok = token_store.mint("usr_roll", roles=("developer",))[0]
    h = {"x-helix-token": tok}
    run_id = None
    with live_server() as base:
        pid = httpx.post(f"{base}/api/projects", json={"name": "rolling"}, headers=h,
                         timeout=15).json()["id"]
        created = httpx.post(f"{base}/api/projects/{pid}/runs",
                             data={"request": "a landing page with hero and pricing"},
                             headers=h, timeout=15)
        assert created.status_code == 200, created.text
        run_id = created.json()["id"]
        time.sleep(1.0)       # the run is genuinely in flight
    final = store.get_run(run_id)
    assert final.status == RunStatus.CANCELLED, final.status
    assert final.finished_at is not None
    assert "shutdown" in (final.cancel_reason or "")
    from helix.governance import governor
    assert governor.usage("usr_roll")["active_runs"] == []
    # The first thing shutdown does is stop admitting work.
    assert orchestrator.accepting is False
    orchestrator.accepting = True
