"""Targeted correction: findings return to the Orchestrator and are re-verified."""
from __future__ import annotations

import asyncio
import uuid

import pytest

from helix import store
from helix.agents import registry
from helix.agents.base import Agent, AgentContext, AgentResult
from helix.config import WORKSPACES_DIR
from helix.orchestrator.engine import Orchestrator
from helix.schemas import (ComponentSpec, ComparisonReport, Finding, Observation, ObservedNode,
                           PageSpec, Plan, Project, ProjectSpec, RunStatus, RuntimeStatus,
                           Task, TestReport, VerificationReport)


@pytest.fixture(autouse=True)
def _restore_registry():
    saved = dict(registry.AGENTS)
    yield
    registry.AGENTS.clear()
    registry.AGENTS.update(saved)


def _project() -> Project:
    root = WORKSPACES_DIR / f"correction-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    p = Project(name="corr", slug=root.name, root=str(root), owner_id="usr_tester")
    store.save_project(p)
    return p


class _Step(Agent):
    def __init__(self, cap, fn):
        self.capability, self.name, self._fn = cap, cap, fn

    def execute(self, ctx):
        return self._fn(ctx)


def _ok():
    return AgentResult(ok=True, deterministic=True, summary="ok")


def _install(state):
    def requirements(ctx):
        ctx.run.requirements = {
            "product_title": "Panel", "domain": "generic",
            "components": ["navbar", "chart"], "explicit_components": ["navbar", "chart"],
            "excluded_components": [], "features": [], "entities": [],
            "acceptance_criteria": ["A chart is visible"], "ambiguities": [],
        }
        return _ok()

    def architecture(ctx):
        ctx.run.spec = ProjectSpec(
            title="Panel", pages=[PageSpec(components=[
                ComponentSpec(type="navbar", region="top"),
                ComponentSpec(type="chart", region="main")])])
        return _ok()

    def planning(ctx):
        ctx.run.plan = Plan(goal="build", tasks=[Task(title="build", capability="coding")])
        return _ok()

    def coding(ctx):
        state["coding"] += 1
        ctx.ws.write("index.html", "<p>navbar</p>")
        return _ok()

    def editing(ctx):
        state["editing"] += 1
        state["edit_findings"] = [f.title for f in ctx.run.open_findings()]
        ctx.ws.write("index.html", "<p>navbar</p><p>chart</p>")
        return _ok()

    def execution(ctx):
        ctx.run.runtime = RuntimeStatus(running=True, health="healthy", url="http://x/", port=1)
        return _ok()

    def observation(ctx):
        present = ["navbar"] if ctx.iteration == 1 else ["navbar", "chart"]
        obs = Observation(iteration=ctx.iteration, url="x", viewport="desktop",
                          width=1440, height=900, components_present=present,
                          screenshot_artifact=f"shot-{ctx.iteration}")
        for component in present:
            obs.nodes.append(ObservedNode(component=component, tag="div", x=0, y=0,
                                          w=100, h=20, visible=True))
        ctx.run.observations.append(obs)
        return _ok()

    def comparison(ctx):
        score = 0.6 if ctx.iteration == 1 else 0.96
        ctx.run.comparisons.append(ComparisonReport(iteration=ctx.iteration,
                                                    overall_score=score))
        ctx.run.quality_history.append({"iteration": ctx.iteration, "overall": score,
                                        "open_findings": len(ctx.run.open_findings())})
        if ctx.iteration > 1:
            for f in ctx.run.findings:
                if f.status in ("open", "fixing", "regressed"):
                    f.status = "resolved"
        return _ok()

    def verification(ctx):
        ctx.run.verification = VerificationReport(verdict="verified", confidence=0.95)
        return _ok()

    script = {
        "repo_intelligence": lambda ctx: _ok(),
        "requirements": requirements, "architecture": architecture, "planning": planning,
        "coding": coding, "editing": editing, "execution": execution,
        "browser_observation": observation, "visual_analysis": lambda ctx: _ok(),
        "testing": lambda ctx: (ctx.run.tests.append(
            TestReport(iteration=ctx.iteration, passed=3, failed=0)) or _ok()),
        "comparison": comparison, "verification": verification,
        "debugging": lambda ctx: _ok(),
    }
    for cap, fn in script.items():
        registry.AGENTS[cap] = _Step(cap, fn)


def test_correction_loop_assigns_repairs_and_reverifies_with_fresh_evidence():
    state = {"coding": 0, "editing": 0, "edit_findings": []}
    _install(state)
    orch = Orchestrator()
    project = _project()
    run = orch.create_run(project, "build a panel with a chart", [],
                          max_iterations=4, user_id="usr_tester")

    async def go():
        await asyncio.wait_for(orch.start(run), 90)

    asyncio.run(go())

    assert state["coding"] == 1, "successful synthesis must not be repeated"
    assert state["editing"] >= 1
    assert any("chart" in t for t in state["edit_findings"]), \
        "the editor must receive the missing-piece finding"
    assert run.corrections, "the Orchestrator must record targeted correction assignments"
    assert len(run.output_report.screenshots) == 2 or len(run.observations) >= 2
    assert len(run.missing_piece_reports) >= 2, "each iteration must be re-analysed"
    assert run.missing_piece_reports[-1].summary.get("SATISFIED", 0) >= \
        run.missing_piece_reports[0].summary.get("SATISFIED", 0)
    assert run.status == RunStatus.COMPLETED
    assert run.verification is not None
    assert all(c.accepted for c in run.corrections if c.requirement_id in {
        a.requirement_id for a in run.missing_piece_reports[-1].assessments
        if a.status == "SATISFIED"})
