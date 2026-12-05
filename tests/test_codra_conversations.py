"""Project-scoped conversation persistence, ownership and follow-up context."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.config import WORKSPACES_DIR, settings
from helix.identity import token_store
from helix.orchestrator.engine import Orchestrator
from helix.schemas import Project
from helix.synthesis.engine import h_requirements


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_conversation_crud_and_message_persistence(client):
    project = client.post("/api/projects", json={"name": "Chat Project"}).json()
    pid = project["id"]
    conv = client.post(f"/api/projects/{pid}/conversations",
                       json={"title": "First build"}).json()
    cid = conv["id"]
    assert conv["owner_id"] == "usr_local" and conv["project_id"] == pid

    for role, text in (("user", "Build a dashboard"),
                       ("assistant", "Requirements extracted — 6 components.")):
        res = client.post(f"/api/conversations/{cid}/messages",
                          json={"role": role, "content": text, "meta": {"event": "test"}})
        assert res.status_code == 200 and res.json()["role"] == role

    renamed = client.patch(f"/api/conversations/{cid}", json={"title": "Dashboard"}).json()
    assert renamed["title"] == "Dashboard"
    body = client.get(f"/api/conversations/{cid}").json()
    assert [m["content"] for m in body["messages"]] == [
        "Build a dashboard", "Requirements extracted — 6 components."]
    assert body["messages"][0]["meta"] == {"event": "test"}
    assert [c["id"] for c in client.get(f"/api/projects/{pid}/conversations").json()] == [cid]
    assert store.get_conversation(cid).title == "Dashboard"

    assert client.delete(f"/api/conversations/{cid}").status_code == 200
    assert store.get_conversation(cid) is None
    assert client.get(f"/api/conversations/{cid}").status_code == 404


def test_conversation_ownership_is_enforced(client, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    admin, _ = token_store.mint("usr_owner", roles=("owner", "admin"))
    other, _ = token_store.mint("usr_other", roles=("developer",))
    admin_h = {"Authorization": f"Bearer {admin}"}
    other_h = {"Authorization": f"Bearer {other}"}
    project = client.post("/api/projects", json={"name": "Owned"}, headers=admin_h).json()
    conv = client.post(f"/api/projects/{project['id']}/conversations",
                       json={"title": "Private"}, headers=admin_h).json()
    assert client.get(f"/api/conversations/{conv['id']}", headers=admin_h).status_code == 200
    assert client.get(f"/api/conversations/{conv['id']}", headers=other_h).status_code == 404
    assert client.post(f"/api/conversations/{conv['id']}/messages",
                       json={"role": "user", "content": "hello"}, headers=other_h).status_code == 404
    assert client.delete(f"/api/conversations/{conv['id']}", headers=other_h).status_code == 404
    assert client.get(f"/api/projects/{project['id']}/conversations",
                      headers=other_h).status_code == 404


def test_follow_up_context_reaches_the_run_and_requirement_extraction():
    from pathlib import Path

    root = WORKSPACES_DIR / "followup-test"
    root.mkdir(parents=True, exist_ok=True)
    project = Project(name="follow", slug="follow", root=str(root), owner_id="usr_local")
    store.save_project(project)
    orch = Orchestrator()
    run = orch.create_run(project, "now add a dark theme", [], user_id="usr_local",
                          conversation_id="conv_1",
                          conversation_context=["Build an analytics dashboard"])
    assert run.conversation_id == "conv_1"
    assert run.conversation_context == ["Build an analytics dashboard"]
    stored = store.get_run(run.id)
    assert stored is not None and stored.conversation_context == run.conversation_context

    req = h_requirements({"request": "now add a dark theme",
                          "reference_components": [],
                          "conversation_context": ["Build an analytics dashboard"]})
    assert req["conversation_context"] == ["Build an analytics dashboard"]
    assert "Build an analytics dashboard" in req["summary"]


def test_deleting_project_removes_its_conversations(client):
    project = client.post("/api/projects", json={"name": "Disposable"}).json()
    client.post(f"/api/projects/{project['id']}/conversations", json={"title": "Temp"})
    assert store.list_conversations(project["id"])
    assert client.delete(f"/api/projects/{project['id']}").status_code == 200
    assert store.list_conversations(project["id"]) == []
