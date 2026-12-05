"""IDE AI chat is truthful (BUG-012/016/021).

PROVIDERS HERE ARE MOCKED. ``model_router.rank`` / ``model_router.invoke`` are
replaced with stubs so the endpoint's own logic — success reporting, error
classification, proposal parsing and review-before-apply — is tested without
network access or credentials. Real-provider behaviour is NOT covered here.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api import app as app_module
from helix.api.app import app, parse_proposed_changes
from helix.config import WORKSPACES_DIR
from helix.llm.base import ErrorKind, LLMResponse, ProviderError
from helix.schemas import Project, RoutingDecision


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _seed() -> Project:
    name = f"chat-{uuid.uuid4().hex[:8]}"
    root = WORKSPACES_DIR / name
    root.mkdir(parents=True)
    (root / "app.js").write_text("console.log('v1');\n")
    (root / ".env").write_text("OPENAI_API_KEY=sk-never-sent\n")
    project = Project(name=name, slug=name, root=str(root), owner_id="usr_local")
    store.save_project(project)
    return project


def _decision(chain=("openai:gpt-4.1-mini", "helix_local:deterministic")) -> RoutingDecision:
    return RoutingDecision(task_label="ai.coding.assist", chosen=chain[0], provider="openai",
                           chain=list(chain))


@pytest.fixture
def remote_model(monkeypatch):
    """Pretend one remote model is configured; record what is sent to it."""
    sent: dict = {}
    monkeypatch.setattr(app_module.model_router, "rank", lambda *a, **k: _decision())

    def stub(answer=None, error=None):
        def invoke(cap_req, req, run_id=None, max_models=4, retries=1, user_id=None):
            sent["prompt"] = req.messages[0].content
            if error is not None:
                raise error
            return (LLMResponse(text=answer, model_id="openai:gpt-4.1-mini", provider="openai"),
                    _decision())
        monkeypatch.setattr(app_module.model_router, "invoke", invoke)
    stub.sent = sent
    return stub


def test_success_is_reported_only_when_a_model_answered(client, remote_model):
    remote_model(answer="It logs v1.")
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/ai/chat",
                      json={"message": "what does app.js do?", "file_path": "app.js"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["ok"] is True and data["response"] == "It logs v1."
    assert data["model"] == "openai:gpt-4.1-mini"
    assert data["proposed_changes"] == [] and data["diff_id"] is None


def test_secret_files_are_never_sent_to_the_model(client, remote_model):
    remote_model(answer="ok")
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/ai/chat",
                      json={"message": "x", "file_path": "app.js", "context_files": [".env"]})
    assert res.status_code == 200
    assert "sk-never-sent" not in remote_model.sent["prompt"]
    assert any(s["path"] == ".env" for s in res.json()["skipped_context"])


def test_proposed_changes_become_a_reviewable_diff_and_nothing_is_written(client, remote_model):
    remote_model(answer="Change it:\n```file:app.js\nconsole.log('v2');\n```\n")
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/ai/chat",
                      json={"message": "bump to v2", "file_path": "app.js"})
    data = res.json()
    assert data["ok"] is True and data["diff_id"]
    assert data["proposed_changes"][0]["path"] == "app.js"
    assert (Path(project.root) / "app.js").read_text() == "console.log('v1');\n", \
        "proposals are never applied without review"
    acc = client.post(f"/api/projects/{project.id}/ai/diff/accept",
                      json={"diff_id": data["diff_id"], "accept_all": True})
    assert acc.status_code == 200, acc.text
    assert (Path(project.root) / "app.js").read_text() == "console.log('v2');\n"


@pytest.mark.parametrize("kind,status,code", [
    (ErrorKind.AUTH, 502, "provider_auth_failed"),
    (ErrorKind.RATE_LIMIT, 429, "provider_rate_limited"),
    (ErrorKind.TIMEOUT, 504, "provider_timeout"),
    (ErrorKind.NETWORK, None, None),
    (ErrorKind.NOT_CONFIGURED, None, None),
])
def test_failures_are_classified_and_never_ok(client, remote_model, kind, status, code):
    remote_model(error=ProviderError(kind, "boom: sk-secret-in-message", "openai",
                                     "openai:gpt-4.1-mini"))
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/ai/chat", json={"message": "hi"})
    data = res.json()
    assert res.status_code >= 400
    assert data["ok"] is False and data["error"]
    assert data["proposed_changes"] == []
    assert "sk-secret-in-message" not in res.text, "provider messages are not echoed"
    if status is not None:
        assert res.status_code == status and data["error"] == code


def test_no_remote_model_is_503_with_offline_alternatives(client, monkeypatch):
    monkeypatch.setattr(app_module.model_router, "rank",
                        lambda *a, **k: _decision(chain=("helix_local:deterministic",)))
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/ai/chat", json={"message": "hi"})
    assert res.status_code == 503
    assert res.json()["error"] == "no_model_available"
    assert res.json()["deterministic_alternatives"]


def test_parse_proposed_changes_handles_files_and_deletes():
    text = ("```file:src/a.js\nA\n```\n"
            "```delete:old.txt\n```\n"
            "```js\nnot a file block\n```\n")
    changes = parse_proposed_changes(text)
    assert {(c["path"], c.get("action", "update")) for c in changes} == {
        ("src/a.js", "update"), ("old.txt", "delete")}


def test_chat_and_diff_accept_are_refused_for_read_only_and_foreign_principals(
        client, remote_model, monkeypatch):
    """A viewer may read but never drive the assistant or apply its changes, and
    another user's project is invisible. Both are refused with 404 by design
    (``authz.check_owned``: a role or ownership failure never reveals whether the
    id exists). The model is never called."""
    from helix.config import settings
    from helix.identity import token_store
    monkeypatch.setattr(settings.auth, "mode", "token")
    remote_model(answer="should never be produced")
    project = _seed()
    store.save_project(project.model_copy(update={"owner_id": "usr_chat_owner"}))
    viewer = {"x-helix-token": token_store.mint("usr_chat_owner", roles=("viewer",))[0]}
    other = {"x-helix-token": token_store.mint("usr_chat_other", roles=("developer",))[0]}
    url = f"/api/projects/{project.id}/ai/chat"
    body = {"message": "rewrite app.js", "file_path": "app.js"}
    # The viewer genuinely has read access, so the refusals below are role-based.
    assert client.get(f"/api/projects/{project.id}/file", params={"path": "app.js"},
                      headers=viewer).status_code == 200
    assert client.post(url, json=body, headers=viewer).status_code == 404
    assert client.post(url, json=body, headers=other).status_code == 404
    assert client.post(f"/api/projects/{project.id}/ai/diff/accept",
                       json={"diff_id": "x"}, headers=viewer).status_code == 404
    assert "prompt" not in remote_model.sent, "no prompt (or file content) reached a model"
    assert (Path(project.root) / "app.js").read_text() == "console.log('v1');\n"


def test_chat_is_charged_to_the_model_call_tier(client, remote_model, monkeypatch):
    """BUG-021: chat spends the shared model_call budget and gets a structured 429."""
    from helix.ratelimit import limiter as rate_limiter
    tiers: list[str] = []
    real_charge = rate_limiter.charge

    def spy(tier, subject, cost, path, request_id=None):
        tiers.append(tier)
        return real_charge(tier, subject, cost, path, request_id)
    monkeypatch.setattr(rate_limiter, "charge", spy)
    remote_model(answer="ok")
    project = _seed()
    assert client.post(f"/api/projects/{project.id}/ai/chat",
                       json={"message": "hi"}).status_code == 200
    assert "model_call" in tiers

    class _Deny:
        allowed = False
        def body(self):
            return {"error": "rate_limited"}
        def headers(self):
            return {"Retry-After": "1"}
    monkeypatch.setattr(rate_limiter, "charge",
                        lambda tier, *a, **k: _Deny() if tier == "model_call" else real_charge(tier, *a, **k))
    remote_model.sent.clear()
    res = client.post(f"/api/projects/{project.id}/ai/chat", json={"message": "hi"})
    assert res.status_code == 429
    assert "prompt" not in remote_model.sent, "a refused request never reaches the model"
