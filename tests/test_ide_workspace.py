"""IDE workspace tests: file operations, AI assistant, diff review, terminal,
checkpoint fix, verification reliability."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.schemas import (Project, RequirementRecord, RequirementStatus, Severity,
                           MissingPieceReport, RequirementAssessment)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _seed_project(owner: str = "usr_ide") -> Project:
    name = f"ide-{uuid.uuid4().hex[:8]}"
    from helix.config import WORKSPACES_DIR
    root_path = WORKSPACES_DIR / name
    root_path.mkdir(parents=True, exist_ok=True)
    project = Project(name=name, slug=name, root=str(root_path), owner_id=owner)
    store.save_project(project)
    return project


# ═════════════════════════════════════════════════════════════════════
# Checkpoint rejection fix: 404 when answering after SQLite load
# ═════════════════════════════════════════════════════════════════════

def test_checkpoint_answer_after_store_load(client):
    """A run loaded from SQLite (not in memory) can still answer checkpoints."""
    from helix.orchestrator.engine import orchestrator

    project = _seed_project()
    from helix.schemas import RunState, RunStatus, Checkpoint
    run = RunState(project_id=project.id, request="build a thing", status="paused",
                   owner_id="usr_ide", mode="autonomous")
    run.checkpoints.append(Checkpoint(
        id="ckpt_test_123", kind="plan_approval", question="Approve plan?",
        options=["approve", "reject"]))
    store.save_run(run)

    # Simulate the run NOT being in orchestrator's in-memory cache
    orchestrator.runs.pop(run.id, None)

    # _run_or_404 loads from store and caches to orchestrator.runs
    # Then answer_checkpoint should find it
    resp = client.post(f"/api/runs/{run.id}/checkpoints/ckpt_test_123",
                       json={"answer": "approve"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True


def test_checkpoint_answer_missing_run(client):
    """Answering a checkpoint for a non-existent run returns 404."""
    resp = client.post("/api/runs/run_nonexistent/checkpoints/ckpt_x",
                       json={"answer": "approve"})
    assert resp.status_code == 404


def test_checkpoint_answer_wrong_checkpoint(client):
    """Answering a non-existent checkpoint returns 404."""
    project = _seed_project()
    from helix.schemas import RunState, RunStatus
    run = RunState(project_id=project.id, request="x", status="paused",
                   owner_id="usr_ide", mode="autonomous")
    store.save_run(run)
    resp = client.post(f"/api/runs/{run.id}/checkpoints/ckpt_nonexistent",
                       json={"answer": "approve"})
    assert resp.status_code == 404


# ═════════════════════════════════════════════════════════════════════
# Verification reliability: UNVERIFIABLE blocks VERIFIED
# ═════════════════════════════════════════════════════════════════════

def test_unverifiable_requirement_blocks_verified():
    """UNVERIFIABLE blocker/major requirements must not allow VERIFIED."""
    assessments = [
        RequirementAssessment(
            requirement_id="req_1", status="SATISFIED", severity="major",
            description="sidebar present"),
        RequirementAssessment(
            requirement_id="req_2", status="UNVERIFIABLE", severity="blocker",
            description="gaming mechanic not verifiable"),
    ]
    report = MissingPieceReport(
        run_id="run_x", assessments=assessments,
        summary={"SATISFIED": 1, "UNVERIFIABLE": 1})
    critical = report.critical_unresolved()
    assert len(critical) == 1
    assert critical[0].status == "UNVERIFIABLE"
    assert critical[0].severity == "blocker"


def test_unverifiable_minor_does_not_block_verified():
    """UNVERIFIABLE minor severity should not block VERIFIED."""
    assessments = [
        RequirementAssessment(
            requirement_id="req_1", status="UNVERIFIABLE", severity="minor",
            description="font choice not checked"),
    ]
    report = MissingPieceReport(
        run_id="run_x", assessments=assessments,
        summary={"UNVERIFIABLE": 1})
    critical = report.critical_unresolved()
    assert len(critical) == 0


def test_missing_incorrect_blocks_verified():
    """MISSING and INCORRECT blocker/major requirements still block VERIFIED."""
    assessments = [
        RequirementAssessment(
            requirement_id="req_1", status="MISSING", severity="blocker",
            description="component absent"),
        RequirementAssessment(
            requirement_id="req_2", status="INCORRECT", severity="major",
            description="wrong accent colour"),
    ]
    report = MissingPieceReport(
        run_id="run_x", assessments=assessments,
        summary={"MISSING": 1, "INCORRECT": 1})
    critical = report.critical_unresolved()
    assert len(critical) == 2


# ═════════════════════════════════════════════════════════════════════
# File tree listing
# ═════════════════════════════════════════════════════════════════════

def test_file_tree_returns_project_files(client):
    project = _seed_project()
    # Create some files via the API
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "hello.txt", "content": "hello world", "by": "test"})
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "sub/app.js", "content": "console.log(1)", "by": "test"})
    client.post(f"/api/projects/{project.id}/file/mkdir",
                json={"path": "src", "by": "test"})

    resp = client.get(f"/api/projects/{project.id}/files")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    paths = {f["path"] for f in data["files"]}
    assert "hello.txt" in paths
    assert "sub/app.js" in paths


# ═════════════════════════════════════════════════════════════════════
# File write / read / delete
# ═════════════════════════════════════════════════════════════════════

def test_file_write_then_read(client):
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/file",
                       json={"path": "test.txt", "content": "hello IDE", "by": "test"})
    assert resp.status_code == 200, resp.text

    resp = client.get(f"/api/projects/{project.id}/file?path=test.txt")
    assert resp.status_code == 200
    assert resp.json()["content"] == "hello IDE"


def test_file_delete(client):
    project = _seed_project()
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "todelete.txt", "content": "bye", "by": "test"})
    resp = client.request("DELETE", f"/api/projects/{project.id}/file",
                          content='{"path": "todelete.txt", "by": "test"}',
                          headers={"content-type": "application/json"})
    assert resp.status_code == 200, resp.text

    resp = client.get(f"/api/projects/{project.id}/file?path=todelete.txt")
    assert resp.status_code == 404


def test_file_write_invalid_path(client):
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/file",
                       json={"path": "", "content": "x", "by": "test"})
    assert resp.status_code == 400


# ═════════════════════════════════════════════════════════════════════
# File rename / copy / mkdir
# ═════════════════════════════════════════════════════════════════════

def test_file_rename(client):
    project = _seed_project()
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "old.txt", "content": "data", "by": "test"})
    resp = client.post(f"/api/projects/{project.id}/file/rename",
                       json={"from": "old.txt", "to": "new.txt", "by": "test"})
    assert resp.status_code == 200, resp.text

    resp = client.get(f"/api/projects/{project.id}/file?path=new.txt")
    assert resp.status_code == 200
    assert resp.json()["content"] == "data"

    resp = client.get(f"/api/projects/{project.id}/file?path=old.txt")
    assert resp.status_code == 404


def test_file_copy(client):
    project = _seed_project()
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "source.txt", "content": "copy me", "by": "test"})
    resp = client.post(f"/api/projects/{project.id}/file/copy",
                       json={"from": "source.txt", "to": "dest.txt", "by": "test"})
    assert resp.status_code == 200, resp.text

    resp = client.get(f"/api/projects/{project.id}/file?path=dest.txt")
    assert resp.status_code == 200
    assert resp.json()["content"] == "copy me"


def test_file_mkdir(client):
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/file/mkdir",
                       json={"path": "newfolder", "by": "test"})
    assert resp.status_code == 200, resp.text

    # Create a file inside the new folder to verify it exists
    resp = client.post(f"/api/projects/{project.id}/file",
                       json={"path": "newfolder/inside.txt", "content": "inside",
                             "by": "test"})
    assert resp.status_code == 200, resp.text

    resp = client.get(f"/api/projects/{project.id}/files")
    paths = {f["path"] for f in resp.json()["files"]}
    assert "newfolder/inside.txt" in paths


# ═════════════════════════════════════════════════════════════════════
# AI chat endpoint
# ═════════════════════════════════════════════════════════════════════

def test_ai_chat_without_a_model_reports_failure_truthfully(client):
    """BUG-012: with no external model configured the chat must not claim success.

    This test previously asserted ``ok is True`` for a request that executed no
    model at all (the response text itself said "AI assistant unavailable").
    The corrected contract: a 503 ``no_model_available`` with ``ok: false`` and
    the real offline alternatives. The success path is covered with a stub
    provider in ``tests/test_repair_ai_chat.py``.
    """
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/ai/chat",
                       json={"action": "explain", "message": "what does this do?",
                             "file_path": None, "mode": "manual"})
    assert resp.status_code == 503, resp.text
    data = resp.json()
    assert data["ok"] is False
    assert data["error"] == "no_model_available"
    assert data["model"] is None
    assert data["proposed_changes"] == []
    assert data["deterministic_alternatives"]


def test_ai_chat_requires_message(client):
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/ai/chat",
                       json={"action": "explain", "message": "", "mode": "manual"})
    assert resp.status_code == 400


# ═════════════════════════════════════════════════════════════════════
# Diff review accept / reject
# ═════════════════════════════════════════════════════════════════════

def test_ai_diff_accept_and_reject(client):
    project = _seed_project()
    # First create a file
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "target.txt", "content": "original content", "by": "test"})

    # Request diff review
    resp = client.post(f"/api/projects/{project.id}/ai/diff",
                       json={"changes": [{
                           "path": "target.txt",
                           "old_content": "original content",
                           "new_content": "modified content",
                           "action": "update",
                       }]})
    assert resp.status_code == 200, resp.text
    diff_id = resp.json()["diff_id"]

    # Accept
    resp = client.post(f"/api/projects/{project.id}/ai/diff/accept",
                       json={"diff_id": diff_id, "accept_all": True})
    assert resp.status_code == 200, resp.text
    assert "target.txt" in resp.json()["accepted"]

    # Verify file was updated
    resp = client.get(f"/api/projects/{project.id}/file?path=target.txt")
    assert resp.status_code == 200
    assert resp.json()["content"] == "modified content"

    # Reject a new diff
    resp = client.post(f"/api/projects/{project.id}/ai/diff",
                       json={"changes": [{
                           "path": "target.txt",
                           "old_content": "modified content",
                           "new_content": "rejected content",
                           "action": "update",
                       }]})
    diff_id2 = resp.json()["diff_id"]
    resp = client.post(f"/api/projects/{project.id}/ai/diff/reject",
                       json={"diff_id": diff_id2, "reject_all": True})
    assert resp.status_code == 200, resp.text
    assert "target.txt" in resp.json()["rejected"]

    # File should be unchanged after reject
    resp = client.get(f"/api/projects/{project.id}/file?path=target.txt")
    assert resp.json()["content"] == "modified content"


def test_ai_diff_conflict_protection(client):
    project = _seed_project()
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "conflict.txt", "content": "original", "by": "test"})

    # User modifies the file externally
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "conflict.txt", "content": "user changed", "by": "user"})

    # AI tries to apply diff based on old content
    resp = client.post(f"/api/projects/{project.id}/ai/diff",
                       json={"changes": [{
                           "path": "conflict.txt",
                           "old_content": "original",
                           "new_content": "ai wanted this",
                           "action": "update",
                       }]})
    diff_id = resp.json()["diff_id"]

    # Accept should fail with conflict
    resp = client.post(f"/api/projects/{project.id}/ai/diff/accept",
                       json={"diff_id": diff_id, "accept_all": True})
    assert resp.status_code == 409, resp.text


# ═════════════════════════════════════════════════════════════════════
# Terminal execution
# ═════════════════════════════════════════════════════════════════════

@pytest.fixture
def host_terminal(monkeypatch):
    """The terminal is disabled by default (fail-closed, BUG-003). These tests
    exercise the explicit single-operator opt-in (``HELIX_TERMINAL=host``)."""
    from helix.config import settings
    monkeypatch.setattr(settings, "terminal_mode", "host")
    yield


def test_terminal_is_disabled_by_default(client):
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/terminal/exec",
                       json={"command": "python -c print(42)"})
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "terminal_disabled"
    status = client.get("/api/terminal/status").json()
    assert status["enabled"] is False and status["sandboxed"] is False


def test_terminal_exec_simple_command(client, host_terminal):
    project = _seed_project()
    from pathlib import Path
    resp = client.post(f"/api/projects/{project.id}/terminal/exec",
                       json={"command": "python -c print(42)",
                             "cwd": str(Path(project.root))})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True
    assert "42" in data["output"]


def test_terminal_exec_forbidden_binary(client, host_terminal):
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/terminal/exec",
                       json={"command": "rm -rf /", "cwd": str(project.root)})
    assert resp.status_code == 400


def test_terminal_exec_empty_command(client, host_terminal):
    project = _seed_project()
    resp = client.post(f"/api/projects/{project.id}/terminal/exec",
                       json={"command": "", "cwd": str(project.root)})
    assert resp.status_code == 400


# ═════════════════════════════════════════════════════════════════════
# Shared filesystem: agent-created files visible via API
# ═════════════════════════════════════════════════════════════════════

def test_agent_file_visible_in_explorer(client):
    project = _seed_project()
    # Simulate an agent writing a file
    client.post(f"/api/projects/{project.id}/file",
                json={"path": "agent_generated.js", "content": "console.log('agent');",
                      "by": "agent", "iteration": 1})
    resp = client.get(f"/api/projects/{project.id}/files")
    paths = {f["path"] for f in resp.json()["files"]}
    assert "agent_generated.js" in paths

    # The same file is readable via the editor API
    resp = client.get(f"/api/projects/{project.id}/file?path=agent_generated.js")
    assert resp.status_code == 200
    assert "agent" in resp.json()["content"]
