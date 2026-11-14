"""Production hardening regression tests (part 2)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from helix.api.app import app
from helix.execution import commands
from helix.orchestrator import policy
from helix.orchestrator.engine import Orchestrator
from helix.schemas import ComparisonReport, Finding, RunState, RuntimeStatus, TestReport
from helix.workspace.fs import Workspace


def _run(**kw) -> RunState:
    run = RunState(project_id="prj_test", request="build it", **kw)
    run.runtime = RuntimeStatus(running=True, health="healthy", port=8600)
    return run


def test_command_cwd_must_stay_inside_workspaces(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    res = commands.run("python --version", outside)
    assert res.refused and "workspace" in res.refused.lower()


def test_shell_gate_blocks_shells_when_disabled(monkeypatch):
    from helix import config
    monkeypatch.setattr(config.settings, "allow_shell", False)
    assert commands.validate("sh -c 'echo hi'", config.WORKSPACES_DIR) is not None


def test_windows_shell_fragments_are_forbidden():
    low = " ".join(commands.FORBIDDEN_FRAGMENTS)
    assert "powershell -enc" in low and "downloadstring" in low


def test_workspace_write_is_atomic_and_prunes_backups(tmp_path):
    ws = Workspace(tmp_path / "p")
    ws.write("index.html", "<h1>v1</h1>")
    for i in range(3):
        ws.write("index.html", f"<h1>v{i}</h1>")
    assert ws.read("index.html").startswith("<h1>")
    for i in range(5):
        ws.write("index.html", f"<h1>w{i}</h1>")
    ws._prune_backups(keep=2)
    assert len(list((ws.root / ".helix" / "backups").glob("*"))) <= 2


def _scored_run(**kw) -> RunState:
    run = _run(**kw)
    run.tests.append(TestReport(iteration=1, passed=10, failed=0))
    run.comparisons.append(ComparisonReport(iteration=1, overall_score=0.5,
                                            structural_score=0.5))
    run.quality_history = [{"iteration": 1, "overall": 0.5, "open_findings": 1}]
    run.findings.append(Finding(kind="layout_mismatch", severity="major", title="t"))
    run.iteration = run.max_iterations
    return run


def test_supervised_budget_returns_checkpoint_not_stop():
    assert policy.evaluate(_scored_run(mode="supervised")).decision == "checkpoint"
    assert policy.evaluate(_scored_run(mode="autonomous")).decision == "stop_budget"


def test_regressed_findings_flip_back_to_open():
    orch = Orchestrator()
    run = _run()
    run.findings.append(Finding(kind="layout_mismatch", severity="major", title="gap",
                                component="chart", status="resolved"))
    orch._merge_findings(run, [Finding(kind="layout_mismatch", severity="major",
                                       title="gap", component="chart")])
    assert run.findings[0].status == "regressed"
    assert len(run.open_findings()) == 1


def test_ready_probe_and_request_id():
    with TestClient(app) as client:
        assert client.get("/api/ready").json()["db"]["ok"] is True
        res = client.get("/api/health")
        assert res.headers.get("x-request-id")
        assert res.headers.get("x-content-type-options") == "nosniff"
