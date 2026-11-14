"""Deleting a project deletes what it owns, and nothing it does not.

Regression / hardening: events and artifacts of a deleted project survived in the
database; a run still unwinding could re-create state for a deleted project; and
there was no safe way to remove a Helix-owned workspace directory. Files are
never deleted unless explicitly requested, and never for an adopted project.
"""
from __future__ import annotations

import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.agents import registry
from helix.agents.base import Agent, AgentContext, AgentResult
from helix.api.app import app
from helix.config import WORKSPACES_DIR, settings
from helix.identity import token_store
from helix.orchestrator.engine import orchestrator


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    with TestClient(app) as c:
        yield c


def _h(user, roles=("developer",)):
    return {"x-helix-token": token_store.mint(user, label=user, roles=tuple(roles))[0]}


def _make_project(client, headers, **body) -> dict:
    res = client.post("/api/projects", json={"name": "Del " + uuid.uuid4().hex[:5], **body},
                      headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def _seed_run(project_id: str, owner: str):
    from helix.schemas import RunState
    run = RunState(project_id=project_id, request="x", owner_id=owner)
    store.save_run(run)
    art = store.put_artifact(b"data", "report", "r.md", run_id=run.id)
    store.record_event({"run_id": run.id, "type": "x", "ts": 1.0, "payload": {"p": "private"}})
    return run, art


def test_deleting_removes_records_events_artifacts_and_keeps_the_files(client):
    alice = _h("usr_alice")
    project = _make_project(client, alice)
    run, art = _seed_run(project["id"], "usr_alice")
    blob = store.artifact_path(art.id)
    root = WORKSPACES_DIR / project["slug"]
    (root / "keep.html").write_text("<p>mine</p>")

    res = client.delete(f"/api/projects/{project['id']}", headers=alice)
    assert res.status_code == 200 and res.json()["files_purged"] is False

    assert store.get_project(project["id"]) is None
    assert store.get_run(run.id) is None
    assert store.run_events(run.id) == []
    assert store.get_artifact(art.id) is None and not blob.exists()
    assert (root / "keep.html").exists(), "files are only deleted when explicitly requested"
    assert client.get(f"/api/projects/{project['id']}", headers=alice).status_code == 404


def test_purge_files_removes_only_a_helix_owned_workspace(client):
    alice = _h("usr_alice")
    project = _make_project(client, alice)
    root = WORKSPACES_DIR / project["slug"]
    (root / "index.html").write_text("x")
    res = client.delete(f"/api/projects/{project['id']}?purge_files=true", headers=alice)
    assert res.status_code == 200 and res.json()["files_purged"] is True
    assert not root.exists()


def test_an_adopted_workspace_is_never_purged(client):
    alice = _h("usr_alice")
    existing = WORKSPACES_DIR / f"adopted-{uuid.uuid4().hex[:6]}"
    existing.mkdir(parents=True)
    (existing / "app.py").write_text("print('user code')")
    project = client.post("/api/projects", json={"name": "Adopted", "adopt": True}, headers=alice)
    # The API creates under its own slug; make one explicitly adopted via the store.
    from helix.schemas import Project
    adopted = Project(name="A", slug=existing.name, root=str(existing), owner_id="usr_alice",
                      adopted=True, helix_owned=False)
    store.save_project(adopted)
    res = client.delete(f"/api/projects/{adopted.id}?purge_files=true", headers=alice)
    assert res.status_code == 409
    assert (existing / "app.py").read_text() == "print('user code')"
    assert store.get_project(adopted.id) is not None, "a refused purge must not half-delete"
    del project


def test_purge_cannot_be_aimed_outside_the_workspace_root(client, tmp_path):
    alice = _h("usr_alice")
    from helix.schemas import Project
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "data.txt").write_text("do not delete")
    for root in (outside, WORKSPACES_DIR, WORKSPACES_DIR.parent):
        p = Project(name="evil", slug="evil", root=str(root), owner_id="usr_alice",
                    helix_owned=True, adopted=False)
        store.save_project(p)
        res = client.delete(f"/api/projects/{p.id}?purge_files=true", headers=alice)
        assert res.status_code == 409, f"purge allowed for {root}"
    assert (outside / "data.txt").exists()
    assert WORKSPACES_DIR.exists()


def test_a_stranger_cannot_delete_or_probe_a_project(client):
    alice, mallory = _h("usr_alice"), _h("usr_mallory")
    project = _make_project(client, alice)
    assert client.delete(f"/api/projects/{project['id']}", headers=mallory).status_code == 404
    assert client.delete(f"/api/projects/{project['id']}?purge_files=true",
                         headers=mallory).status_code == 404
    assert client.delete("/api/projects/prj_nope", headers=mallory).status_code == 404
    assert store.get_project(project["id"]) is not None


class _Blocker(Agent):
    name = "Blocker"
    capability = "repo_intelligence"
    entered = threading.Event()

    def execute(self, ctx: AgentContext) -> AgentResult:
        _Blocker.entered.set()
        while True:
            ctx.check_cancelled("blocker")
            time.sleep(0.02)


def test_deleting_a_project_with_a_live_run_unwinds_it_first(client):
    saved = dict(registry.AGENTS)
    registry.AGENTS["repo_intelligence"] = _Blocker()
    _Blocker.entered.clear()
    try:
        alice = _h("usr_alice")
        project = _make_project(client, alice)
        created = client.post(f"/api/projects/{project['id']}/runs", data={"request": "x"},
                              headers=alice)
        assert created.status_code == 200, created.text
        run_id = created.json()["id"]
        assert _Blocker.entered.wait(15)

        res = client.delete(f"/api/projects/{project['id']}", headers=alice)
        assert res.status_code == 200
        time.sleep(0.5)
        assert store.get_project(project["id"]) is None, "the unwinding run re-created its project"
        assert store.get_run(run_id) is None, "the unwinding run re-created its own row"
        from helix.governance import governor
        assert governor.usage("usr_alice")["active_runs"] == []
        assert orchestrator.tasks[run_id].done()
    finally:
        registry.AGENTS.clear()
        registry.AGENTS.update(saved)
