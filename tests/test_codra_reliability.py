"""Regression tests for CODRA reliability defects D1, D2, D3, D4 and D5."""
from __future__ import annotations

import asyncio
import socket
import types
import uuid
from pathlib import Path

import httpx
import pytest

from helix import store
from helix.agents import registry
from helix.agents.base import Agent, AgentResult
from helix.analysis import build_output_report, compare_reports
from helix.config import WORKSPACES_DIR
from helix.execution import runner
from helix.orchestrator.engine import Orchestrator
from helix.orchestrator.tasks import TaskGraph
from helix.schemas import (Observation, OutputAnalysisReport, Project, ReferenceAnalysisReport,
                           RequirementRecord, RunState, RuntimeStatus, TestReport)


@pytest.fixture(autouse=True)
def _restore_registry():
    saved = dict(registry.AGENTS)
    yield
    registry.AGENTS.clear()
    registry.AGENTS.update(saved)


def _project() -> Project:
    name = f"reliability-{uuid.uuid4().hex[:8]}"
    root = WORKSPACES_DIR / name
    root.mkdir(parents=True, exist_ok=True)
    p = Project(name=name, slug=name, root=str(root), owner_id="usr_tester")
    store.save_project(p)
    return p


class _OK(Agent):
    def __init__(self, cap):
        self.capability, self.name = cap, cap
        self.calls = 0

    def execute(self, ctx):
        self.calls += 1
        if self.capability == "verification":
            ctx.run.verification = __import__(
                "helix.schemas", fromlist=["VerificationReport"]).VerificationReport(
                    verdict="failed", confidence=0.9)
        return AgentResult(ok=True, summary="ok")


class _BrokenExecution(_OK):
    def execute(self, ctx):
        ctx.run.runtime = RuntimeStatus(running=False, health="unhealthy",
                                        command="python -m http.server 8600", port=8600,
                                        log_tail=["OSError: address already in use"])
        return AgentResult(ok=False, error="simulated health probe failure",
                           summary="application did not become healthy")


def _failed_run(monkeypatch):
    for cap in list(registry.AGENTS):
        if cap == "missing_piece_analysis":
            continue   # keep the real analyst: the failure report is under test
        registry.AGENTS[cap] = _OK(cap)
    registry.AGENTS["execution"] = _BrokenExecution("execution")
    orch = Orchestrator()
    run = orch.create_run(_project(), "build it", [], max_iterations=1,
                          user_id="usr_tester")

    async def go():
        await asyncio.wait_for(orch.start(run), 60)

    asyncio.run(go())
    return run, orch


def _record(cap, status):
    from helix.schemas import AgentTaskRecord

    return AgentTaskRecord(capability=cap, status=status, attempts=1)


# --------------------------------------------------------------------------- #
# D1 — recovery prerequisites
# --------------------------------------------------------------------------- #
def test_failed_execution_does_not_block_debugging_or_verification():
    run, orch = _failed_run(None)
    try:
        by_cap = {t.capability: t for t in run.agent_tasks}
        assert by_cap["execution"].status == "failed"
        assert "simulated health probe failure" in (by_cap["execution"].error or "")
        assert by_cap["debugging"].status == "succeeded"
        assert by_cap["debugging"].attempts >= 1
        assert by_cap["verification"].status == "succeeded"
        assert run.verification is not None
        assert run.verification.verdict == "failed"
        assert run.status.value == "failed"
    finally:
        orch.shutdown()


def test_failed_execution_result_remains_in_task_ledger():
    run, orch = _failed_run(None)
    try:
        failed = [t for t in run.agent_tasks if t.status == "failed"]
        assert failed and failed[0].capability == "execution"
        assert failed[0].error and failed[0].attempts >= 1 and failed[0].retries >= 1
        assert {t.status for t in run.agent_tasks} <= {"succeeded", "failed", "blocked"}
    finally:
        orch.shutdown()


def test_recovery_agents_bypass_only_execution_prerequisite():
    graph = TaskGraph([_record("execution", "failed")])
    assert graph.prerequisite_status("debugging", recovery=True)[0] is True
    assert graph.prerequisite_status("verification", recovery=True)[0] is True
    assert graph.prerequisite_status("browser_observation", recovery=False)[0] is False
    assert graph.prerequisite_status("verification", recovery=False)[0] is False

    graph2 = TaskGraph([_record("requirements", "failed")])
    assert graph2.prerequisite_status("debugging", recovery=True)[0] is False
    assert graph2.prerequisite_status("verification", recovery=True)[0] is False


def test_ordinary_agent_blocked_by_failed_prerequisite_is_marked_blocked():
    run = RunState(project_id="prj", request="x")
    run.agent_tasks.append(_record("requirements", "failed"))
    orch = Orchestrator()
    orch.runs[run.id] = run
    orch.contexts[run.id] = types.SimpleNamespace(run=run, extras={})

    async def go():
        return await orch._agent(run, "coding")

    result = asyncio.run(go())
    assert result.ok is False
    assert run.agent_tasks[-1].status == "blocked"
    assert "requirements" in (run.agent_tasks[-1].error or "")


def test_debugging_receives_structured_runtime_evidence():
    captured = {}

    class _Debug(Agent):
        capability = "debugging"
        name = "Debugger"

        def execute(self, ctx):
            captured.update(ctx.extras)
            return AgentResult(ok=True, summary="diagnosed")

    for cap in list(registry.AGENTS):
        registry.AGENTS[cap] = _OK(cap)
    registry.AGENTS["execution"] = _BrokenExecution("execution")
    registry.AGENTS["debugging"] = _Debug()
    orch = Orchestrator()
    run = orch.create_run(_project(), "build", [], max_iterations=1, user_id="usr_tester")

    async def go():
        await asyncio.wait_for(orch.start(run), 60)

    try:
        asyncio.run(go())
        assert captured.get("runtime_error") == "simulated health probe failure"
        assert captured.get("runtime_status", {}).get("health") == "unhealthy"
        assert captured.get("log_tail")
        assert isinstance(captured.get("artifacts"), list)
        assert captured.get("stage") == "runtime"
    finally:
        orch.shutdown()


# --------------------------------------------------------------------------- #
# D2 — failure-aware evidence reports
# --------------------------------------------------------------------------- #
def test_runtime_failure_generates_failure_aware_output_and_missing_reports():
    run, orch = _failed_run(None)
    try:
        assert run.output_report is not None
        out = run.output_report
        assert out.runtime["health"] == "unhealthy"
        assert out.runtime["error"] == "simulated health probe failure"
        assert out.failure and out.failure["error"]
        assert out.screenshots == []
        assert out.components == []
        assert out.computed_styles == []
        assert out.console_errors == []
        assert out.network_failures == []
        assert any("did not start" in u for u in out.unverified_properties)
        assert len(run.missing_piece_reports) == 1
        assert all(a.status in ("UNVERIFIABLE", "INCORRECT")
                   for a in run.missing_piece_reports[0].assessments)
        assert "output" in run.report_artifacts and "missing_piece" in run.report_artifacts
        assert run.last_policy_decision == "fail"
    finally:
        orch.shutdown()


def test_failure_reports_are_retrievable_by_owner_only():
    from fastapi.testclient import TestClient

    from helix.api.app import app
    from helix.config import settings
    from helix.identity import token_store

    run, orch = _failed_run(None)
    try:
        prior = settings.auth.mode
        settings.auth.mode = "token"
        admin, _ = token_store.mint("usr_tester", roles=("owner", "admin"))
        other, _ = token_store.mint("usr_other", roles=("developer",))
        with TestClient(app) as client:
            admin_h = {"Authorization": f"Bearer {admin}"}
            other_h = {"Authorization": f"Bearer {other}"}
            body = client.get(f"/api/runs/{run.id}/reports", headers=admin_h).json()
            assert body["output_report_id"] == run.output_report.id
            assert body["missing_piece_report_ids"]
            out = client.get(f"/api/runs/{run.id}/reports/output", headers=admin_h)
            assert out.status_code == 200 and "simulated health probe failure" in out.text
            missing = client.get(f"/api/runs/{run.id}/reports/missing-piece", headers=admin_h)
            assert missing.status_code == 200 and "Missing-Piece Analysis Report" in missing.text
            assert client.get(f"/api/runs/{run.id}/reports", headers=other_h).status_code == 404
        settings.auth.mode = prior
    finally:
        orch.shutdown()


# --------------------------------------------------------------------------- #
# D3 — ports and health probes
# --------------------------------------------------------------------------- #
def test_reserve_port_detects_collision_and_releases_on_close():
    sock, port = runner.reserve_port(*settings_range())
    try:
        with pytest.raises(OSError):
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                probe.bind(("127.0.0.1", port))
            finally:
                probe.close()
    finally:
        sock.close()
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
    finally:
        probe.close()


def settings_range():
    from helix.config import settings

    return settings.preview_port_range


def test_ensure_retries_on_address_in_use():
    calls = {"port": 0, "collision_checks": 0}

    def fake_start(self, run_id=None):
        calls["port"] = self.port

    def fake_address_in_use(self, detail=""):
        calls["collision_checks"] += 1
        return calls["collision_checks"] == 1

    def fake_healthy(self, timeout=25.0, path="/", cancel=None):
        return True, "HTTP 200 in 1ms"

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(runner.AppProcess, "start", fake_start)
    monkeypatch.setattr(runner.AppProcess, "address_in_use", fake_address_in_use)
    monkeypatch.setattr(runner.AppProcess, "wait_healthy", fake_healthy)
    monkeypatch.setattr(runner.AppProcess, "stop", lambda self: None)
    try:
        app, healthy, detail = runner.runtime_manager.ensure(
            "prj_collision", Path("."), "python -m http.server {port}")
        assert healthy is True and detail == "HTTP 200 in 1ms"
        assert calls["collision_checks"] == 2
        assert app.port > 0
    finally:
        monkeypatch.undo()
        runner.runtime_manager.apps.pop("prj_collision", None)


def test_transient_health_probe_errors_are_retried():
    responses = iter([
        httpx.RemoteProtocolError("connection reset"),
        types.SimpleNamespace(status_code=200,
                               elapsed=types.SimpleNamespace(total_seconds=lambda: 0.01)),
    ])

    def fake_get(url, timeout=2.5):
        item = next(responses)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(runner.httpx, "get", fake_get)
    try:
        app = runner.AppProcess("prj", Path("."), "", 1)
        healthy, detail = app.wait_healthy(timeout=6)
        assert healthy is True and "HTTP 200" in detail
        assert app.probe_errors and "RemoteProtocolError" in app.probe_errors[0]
    finally:
        monkeypatch.undo()


def test_stop_terminates_child_process():
    root = Path(_project().root)
    app = runner.AppProcess("prj_stop", root,
                            'python -c "import time; time.sleep(30)"', 1)
    app.start("run_stop")
    try:
        assert app.proc is not None and app.proc.poll() is None
    finally:
        app.stop()
        assert app.proc is None


# --------------------------------------------------------------------------- #
# D5 — mobile viewport metadata
# --------------------------------------------------------------------------- #
def _desktop_run() -> RunState:
    run = RunState(project_id="prj_view", request="x")
    obs = Observation(iteration=1, url="x", viewport="desktop", width=1440, height=900)
    run.observations.append(obs)
    return run


def test_desktop_dimensions_are_preserved():
    report = build_output_report(_desktop_run())
    assert report.viewports["desktop"] == {"width": 1440, "height": 900}
    assert "mobile" not in report.viewports


def test_mobile_dimensions_recorded_when_probe_exists():
    run = _desktop_run()
    run.observations[0].a11y = {
        "responsive": {"viewport": "mobile", "ok": True, "issues": []},
        "responsive_artifact": "art_mobile",
    }
    report = build_output_report(run)
    assert report.viewports["mobile"]["width"] == 390
    assert report.viewports["mobile"]["height"] == 844
    assert report.screenshots[-1]["artifact_id"] == "art_mobile"


def test_no_fabricated_mobile_metadata_without_probe():
    run = _desktop_run()
    run.observations[0].a11y = {"responsive_artifact": None}
    report = build_output_report(run)
    assert "mobile" not in report.viewports
    assert any("mobile responsive layout" in u for u in report.unverified_properties)


# --------------------------------------------------------------------------- #
# D4 — duplicate criterion aggregation
# --------------------------------------------------------------------------- #
def _reference_with_criteria(*descriptions: str) -> ReferenceAnalysisReport:
    return ReferenceAnalysisReport(
        run_id="run_agg", reference_artifact_id="art_agg",
        requirements=[RequirementRecord(
            id=f"req_{i}", description=d, subject="criterion",
            category="quality", source="inferred", mandatory=False)
            for i, d in enumerate(descriptions)],
    )


def test_equivalent_criteria_are_aggregated_preserving_stable_ids():
    ref = _reference_with_criteria("A chart is visible", "A chart is visible",
                                   "A  chart   is visible")
    run = RunState(project_id="prj_agg", request="x")
    run.runtime = RuntimeStatus(health="healthy")
    report = compare_reports(ref, build_output_report(run), run)
    assert report.original_requirement_count == 3
    assert report.aggregated_requirement_count == 1
    representative = next(iter(report.aggregated_requirement_ids))
    assert set(report.aggregated_requirement_ids[representative]) == {
        "req_0", "req_1", "req_2"}
    assert len(report.assessments) == 1
    assert report.assessments[0].status == "UNVERIFIABLE"
    assert any(e.get("kind") == "aggregation" for e in report.assessments[0].evidence)


def test_independent_requirements_remain_distinct():
    ref = _reference_with_criteria("A chart is visible", "No console errors")
    ref.requirements.append(RequirementRecord(
        id="component_nav", description="A navbar is visible", subject="navbar",
        category="component", source="explicit"))
    run = RunState(project_id="prj_agg", request="x")
    run.runtime = RuntimeStatus(health="healthy")
    # A real (successful) browser observation in which no navbar rendered.
    # BUG-011: before the repair this test passed *without* any observation,
    # i.e. it asserted "MISSING" for a page nobody looked at. The aggregation
    # behaviour under test is unchanged; the evidence is now real.
    run.observations.append(Observation(iteration=0))
    report = compare_reports(ref, build_output_report(run), run)
    assert report.original_requirement_count == 3
    assert report.aggregated_requirement_count == 3
    assert report.aggregated_requirement_ids == {}
    assert len(report.assessments) == 3
    statuses = {a.requirement_id: a.status for a in report.assessments}
    assert statuses["req_0"] == "UNVERIFIABLE"
    assert statuses["req_1"] == "UNVERIFIABLE"
    assert statuses["component_nav"] == "MISSING"


def test_no_observation_never_claims_a_component_missing():
    """BUG-011: without a browser observation or a static test, absence is unknown."""
    ref = _reference_with_criteria("A chart is visible")
    ref.requirements.append(RequirementRecord(
        id="component_nav", description="A navbar is visible", subject="navbar",
        category="component", source="explicit"))
    run = RunState(project_id="prj_agg", request="x")
    run.runtime = RuntimeStatus(health="healthy")
    report = compare_reports(ref, build_output_report(run), run)
    statuses = {a.requirement_id: a.status for a in report.assessments}
    assert statuses["component_nav"] == "UNVERIFIABLE"
