"""API and persistence integration for the new reports and lifecycle records."""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.analysis import build_output_report, build_reference_report, compare_reports
from helix.api.app import app
from helix.schemas import (AgentTaskRecord, CorrectionAssignment, Project, RunState,
                           RuntimeStatus, TestReport)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _seed(owner: str = "usr_local") -> tuple[Project, RunState]:
    from helix.config import WORKSPACES_DIR

    name = f"codra-api-{uuid.uuid4().hex[:8]}"
    root_path = WORKSPACES_DIR / name
    root_path.mkdir(parents=True, exist_ok=True)
    project = Project(name=name, slug=name, root=str(root_path), owner_id=owner)
    store.save_project(project)
    run = RunState(project_id=project.id, request="x", status="completed",
                   owner_id=owner, runtime=RuntimeStatus(health="healthy", running=True))
    run.tests.append(TestReport(iteration=1, passed=3, failed=0))
    run.reference_report = build_reference_report(run)
    run.output_report = build_output_report(run)
    run.missing_piece_reports.append(compare_reports(run.reference_report, run.output_report, run))
    run.agent_tasks.append(AgentTaskRecord(run_id=run.id, capability="missing_piece_analysis",
                                           agent="Missing-Piece Analysing Agent",
                                           status="succeeded", attempts=1))
    run.corrections.append(CorrectionAssignment(run_id=run.id, requirement_id="req_x",
                                                capability="editing", reason="test"))
    store.save_run(run)
    return project, run


def test_agent_registry_endpoint_exposes_new_specialist(client):
    agents = {a["capability"]: a for a in client.get("/api/agents").json()}
    assert "missing_piece_analysis" in agents
    assert agents["missing_piece_analysis"]["mutates_workspace"] is False
    assert "dependencies" in agents["missing_piece_analysis"]


def test_report_endpoints_return_actual_stored_reports(client):
    project, run = _seed()
    body = client.get(f"/api/runs/{run.id}/reports").json()
    assert body["reference_report_id"] == run.reference_report.id
    assert body["output_report_id"] == run.output_report.id
    assert body["missing_piece_report_ids"] == [run.missing_piece_reports[0].id]
    assert "missing_piece" in body["kinds"]

    ref = client.get(f"/api/runs/{run.id}/reports/reference")
    assert ref.status_code == 200
    assert run.reference_report.id in ref.text
    out = client.get(f"/api/runs/{run.id}/reports/output")
    assert "Generated Output Analysis Report" in out.text
    missing = client.get(f"/api/runs/{run.id}/reports/missing-piece")
    assert run.missing_piece_reports[0].id in missing.text
    assert client.get(f"/api/runs/{run.id}/reports/nope").status_code == 404


def test_lifecycle_and_correction_endpoints(client):
    _project, run = _seed()
    agents = client.get(f"/api/runs/{run.id}/agents").json()
    assert agents["tasks"][0]["capability"] == "missing_piece_analysis"
    assert agents["registry"]
    corrections = client.get(f"/api/runs/{run.id}/corrections").json()
    assert corrections["corrections"][0]["requirement_id"] == "req_x"
    routing = client.get(f"/api/runs/{run.id}/routing").json()
    assert "decisions" in routing and "fallbacks" in routing


def test_reports_are_hidden_from_other_principals(client, monkeypatch):
    """A non-admin token cannot read another principal's evidence reports."""
    from helix.config import settings

    from helix.identity import token_store

    monkeypatch.setattr(settings.auth, "mode", "token")
    admin_token, _ = token_store.mint("usr_local", roles=("owner", "admin"))
    other_token, _ = token_store.mint("usr_other", roles=("developer",))
    admin = {"Authorization": f"Bearer {admin_token}"}
    other = {"Authorization": f"Bearer {other_token}"}
    _project, run = _seed(owner="usr_local")
    assert client.get(f"/api/runs/{run.id}/reports", headers=admin).status_code == 200
    assert client.get(f"/api/runs/{run.id}/reports", headers=other).status_code == 404
    assert client.get(f"/api/runs/{run.id}/reports/reference",
                      headers=other).status_code == 404
