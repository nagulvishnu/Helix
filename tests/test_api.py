"""HTTP contract tests: shapes, guards and credential protection.

The run endpoints are exercised without starting a build, so the suite stays fast
and hermetic; the end-to-end loop is covered by `scripts/demo_run.py`.
"""
from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

from helix.api.app import app


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_health_reports_capabilities(client):
    body = client.get("/api/health").json()
    assert body["ok"] is True
    assert "browser" in body and "available" in body["browser"]
    assert body["routing_policy"] in ("quality", "balanced", "economy")
    assert body["budgets"]["max_iterations"] >= 1


def test_agents_are_described_by_capability(client):
    agents = client.get("/api/agents").json()
    caps = {a["capability"] for a in agents}
    assert {"requirements", "reference_analysis", "architecture", "planning", "coding",
            "editing", "execution", "browser_observation", "testing", "comparison",
            "visual_analysis", "verification"} <= caps
    for a in agents:
        assert a["name"] and a["description"]


def test_model_catalogue_exposes_capabilities_and_health(client):
    body = client.get("/api/models").json()
    assert body["models"], "the catalogue must not be empty"
    for m in body["models"]:
        assert m["id"].count(":") == 1, "model ids are namespaced provider:model"
        assert m["capabilities"]
        assert "available" in m and "health" in m
    assert any(m["provider"] == "helix_local" for m in body["models"]), \
        "a dependency-free fallback engine must always exist"


def test_routing_simulation_explains_itself(client):
    res = client.post("/api/models/simulate", json={
        "needs": {"coding": 0.9, "structured_output": 0.85}, "label": "code.synthesize"})
    body = res.json()
    assert res.status_code == 200
    assert body["chosen"]
    assert body["rationale"]
    assert body["chain"]
    assert isinstance(body["scores"], dict)


def test_policy_switch_is_validated(client):
    assert client.post("/api/models/policy", json={"policy": "economy"}).status_code == 200
    assert client.post("/api/models/policy", json={"policy": "cheapest"}).status_code == 400
    client.post("/api/models/policy", json={"policy": "balanced"})


def test_credentials_are_never_returned_to_the_client(client):
    client.post("/api/providers/openai/credentials", json={"api_key": "sk-secret-value-123456"})
    body = client.get("/api/providers").json()
    openai = next(p for p in body if p["provider"] == "openai")
    serialised = str(body)
    assert "sk-secret-value-123456" not in serialised
    assert openai["credential"], "a masked fingerprint should still be shown"
    assert "secret" not in str(openai["credential"]).lower()


def test_unknown_provider_is_rejected(client):
    assert client.post("/api/providers/nope/credentials", json={"api_key": "x"}).status_code == 404


def test_project_lifecycle_and_workspace_isolation(client, tmp_path):
    project = client.post("/api/projects", json={"name": "API Test Project"}).json()
    pid = project["id"]
    assert project["slug"].startswith("api-test-project")

    detail = client.get(f"/api/projects/{pid}").json()
    assert detail["files"] == [] or isinstance(detail["files"], list)
    assert detail["running"] is False

    # path traversal through the file reader is refused
    escaped = client.get(f"/api/projects/{pid}/file", params={"path": "../../etc/passwd"})
    assert escaped.status_code in (400, 404)

    assert client.delete(f"/api/projects/{pid}").status_code == 200
    assert client.get(f"/api/projects/{pid}").status_code == 404


def test_run_creation_validates_input(client):
    project = client.post("/api/projects", json={"name": "Validation Project"}).json()
    pid = project["id"]
    blank = client.post(f"/api/projects/{pid}/runs", data={"request": "   "})
    assert blank.status_code == 400

    bad_type = client.post(
        f"/api/projects/{pid}/runs",
        data={"request": "build something"},
        files={"references": ("payload.svg", io.BytesIO(b"<svg/>"), "image/svg+xml")})
    assert bad_type.status_code == 415
    client.delete(f"/api/projects/{pid}")


def test_missing_entities_return_404(client):
    assert client.get("/api/runs/run_does_not_exist").status_code == 404
    assert client.get("/api/artifacts/art_nope").status_code == 404
    assert client.get("/api/projects/prj_nope").status_code == 404


def test_preview_of_a_stopped_app_is_explicit_not_blank(client):
    project = client.post("/api/projects", json={"name": "Preview Project"}).json()
    res = client.get(f"/preview/{project['id']}/")
    assert res.status_code == 503
    assert "not running" in res.text.lower()
    client.delete(f"/api/projects/{project['id']}")


def test_frontend_is_served(client):
    index = client.get("/")
    assert index.status_code == 200
    assert "HELIX" in index.text
    assert client.get("/static/js/app.js").status_code == 200
