"""A repair that makes the application worse is undone, verified and re-evaluated.

Drives the real orchestrator loop with scripted agents so the *decision logic* is
what is under test: when a rollback fires, that Helix's own state is restored
with the files, that the loop only continues when the policy permits, and that an
unverifiable rollback ends the run instead of being papered over.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

from helix import store
from helix.agents import registry
from helix.agents.base import Agent, AgentContext, AgentResult
from helix.config import WORKSPACES_DIR, settings
from helix.orchestrator import policy
from helix.orchestrator.engine import Orchestrator
from helix.schemas import (ComparisonReport, Finding, Observation, Project, ProjectSpec,
                           RunStatus, RuntimeStatus, TestReport, VerificationReport)


@pytest.fixture(autouse=True)
def _registry_guard():
    saved = dict(registry.AGENTS)
    yield
    registry.AGENTS.clear()
    registry.AGENTS.update(saved)


def _project() -> Project:
    root = WORKSPACES_DIR / f"auto-rb-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    p = Project(name="rb", slug=root.name, root=str(root), owner_id="usr_tester")
    store.save_project(p)
    return p


def _state(ctx: AgentContext) -> str:
    text = ctx.ws.read("index.html") if ctx.ws.exists("index.html") else ""
    for marker in ("GOOD", "BAD", "MEDIOCRE"):
        if marker in text:
            return marker
    return "EMPTY"


class _Step(Agent):
    def __init__(self, cap: str, fn) -> None:
        self.capability = cap
        self.name = cap
        self._fn = fn

    def execute(self, ctx: AgentContext) -> AgentResult:
        return self._fn(ctx)


def _ok(summary: str = "stub") -> AgentResult:
    return AgentResult(ok=True, summary=summary, deterministic=True)


def _install(edit_script) -> dict:
    """Install a scripted pipeline. ``edit_script(call_no, ctx)`` returns file content."""
    seen: dict = {"edit_calls": 0, "spec_titles_at_edit": [], "states_at_edit": []}

    def coding(ctx):
        ctx.run.changes.append(ctx.ws.write("index.html", "<p>MEDIOCRE</p>"))
        return _ok("wrote MEDIOCRE")

    def architecture(ctx):
        ctx.run.spec = ProjectSpec(title="Original")
        return _ok()

    def editing(ctx):
        seen["edit_calls"] += 1
        seen["spec_titles_at_edit"].append(ctx.run.spec.title if ctx.run.spec else None)
        seen["states_at_edit"].append(_state(ctx))
        content = edit_script(seen["edit_calls"], ctx)
        ctx.run.changes.append(ctx.ws.write("index.html", f"<p>{content}</p>"))
        if ctx.run.spec:
            ctx.run.spec.title = f"Mutated-{content}"
        for f in ctx.run.open_findings():
            f.status = "fixing"
            f.attempts += 1
        return _ok(f"wrote {content}")

    def execution(ctx):
        healthy = _state(ctx) != "BAD"
        ctx.run.runtime = RuntimeStatus(running=healthy, health="healthy" if healthy else "unhealthy",
                                        url="http://127.0.0.1:1/")
        return AgentResult(ok=healthy, error=None if healthy else "boom", deterministic=True)

    def observe(ctx):
        ctx.run.observations.append(Observation(iteration=ctx.iteration, url="x",
                                                viewport="desktop", width=1, height=1))
        return _ok()

    def testing(ctx):
        ctx.run.tests.append(TestReport(iteration=ctx.iteration, passed=3, failed=0))
        return _ok()

    def comparison(ctx):
        state = _state(ctx)
        score = {"GOOD": 0.95, "MEDIOCRE": 0.5}.get(state, 0.2)
        ctx.run.comparisons.append(ComparisonReport(iteration=ctx.iteration, overall_score=score))
        ctx.run.quality_history.append({"iteration": ctx.iteration, "overall": score,
                                        "open_findings": len(ctx.run.open_findings())})
        existing = next((f for f in ctx.run.findings if f.title == "needs polish"), None)
        if state == "GOOD":
            if existing:
                existing.status = "resolved"
        elif existing is None:
            ctx.run.findings.append(Finding(kind="layout", severity="major", title="needs polish",
                                            component="hero", iteration=ctx.iteration))
        elif existing.status in ("fixing", "resolved"):
            existing.status = "open"
        return _ok()

    def verification(ctx):
        ctx.run.verification = VerificationReport(verdict="verified", confidence=0.9,
                                                  summary="scripted verification")
        return _ok()

    for cap, fn in (("repo_intelligence", lambda c: _ok()), ("requirements", lambda c: _ok()),
                    ("architecture", architecture), ("planning", lambda c: _ok()),
                    ("coding", coding), ("editing", editing), ("execution", execution),
                    ("browser_observation", observe), ("visual_analysis", lambda c: _ok()),
                    ("testing", testing), ("comparison", comparison),
                    ("verification", verification), ("debugging", lambda c: _ok())):
        registry.AGENTS[cap] = _Step(cap, fn)
    return seen


def _run(orch: Orchestrator, project: Project, iterations: int = 5):
    run = orch.create_run(project, "scripted", [], max_iterations=iterations,
                          user_id="usr_tester")

    async def go() -> None:
        await asyncio.wait_for(orch.start(run), 120)

    asyncio.run(go())
    return run


# --------------------------------------------------------------------------- #
# pure regression detector
# --------------------------------------------------------------------------- #
def test_regression_detector_is_conservative():
    base = {"healthy": True, "tests_failed": 0, "blocking": 1, "score": 0.6}
    assert policy.regression_between(base, dict(base)) == []
    # Noise does not trigger a rollback.
    assert policy.regression_between(base, {**base, "score": 0.58}) == []
    # Hard evidence does.
    assert policy.regression_between(base, {**base, "healthy": False})
    assert policy.regression_between(base, {**base, "tests_failed": 2})
    assert policy.regression_between(base, {**base, "blocking": 3})
    assert policy.regression_between(base, {**base, "score": 0.4})
    # A bigger score drop is forgiven when it buys fewer blocking findings.
    assert policy.regression_between(base, {**base, "score": 0.4, "blocking": 0}) == []


# --------------------------------------------------------------------------- #
# the loop
# --------------------------------------------------------------------------- #
def test_a_repair_that_breaks_the_app_is_rolled_back_then_the_loop_recovers():
    seen = _install(lambda n, ctx: "BAD" if n == 1 else "GOOD")
    project = _project()
    orch = Orchestrator()
    run = _run(orch, project)

    assert seen["edit_calls"] == 2
    assert run.auto_rollbacks == 1
    rb = run.rollbacks[0]
    assert rb["ok"] is True and rb["verified"] is True
    assert "automatic" in rb["reason"]
    # The second repair started from the *restored* state, with Helix's own
    # state restored alongside the files.
    assert seen["states_at_edit"] == ["MEDIOCRE", "MEDIOCRE"]
    assert seen["spec_titles_at_edit"] == ["Original", "Original"]
    assert (WORKSPACES_DIR / project.slug / "index.html").read_text().count("GOOD") == 1
    # The loop continued, the policy approved the recovered state, the gate passed.
    assert run.status == RunStatus.COMPLETED, (run.status, run.notes, run.errors)
    assert any("rolled back" in n for n in run.notes)
    persisted = store.get_run(run.id)
    assert persisted.auto_rollbacks == 1 and persisted.status == RunStatus.COMPLETED


def test_repeated_regressions_stop_the_loop_and_never_complete(monkeypatch):
    monkeypatch.setattr(settings.checkpoints, "max_auto_rollbacks", 2)
    seen = _install(lambda n, ctx: "BAD")
    project = _project()
    run = _run(Orchestrator(), project, iterations=6)

    assert run.auto_rollbacks == 2
    assert seen["edit_calls"] == 2, "no repair may run after the rollback budget is spent"
    assert run.last_policy_decision == "stop_regression"
    assert run.status == RunStatus.FAILED
    assert any("Quality gate refused COMPLETED" in n for n in run.notes)
    # The workspace was restored to the last good state, not left broken.
    assert "MEDIOCRE" in (WORKSPACES_DIR / project.slug / "index.html").read_text()


def test_an_unverifiable_rollback_ends_the_run_as_unverified(monkeypatch):
    from helix.checkpoints import RollbackResult

    _install(lambda n, ctx: "BAD")
    project = _project()
    orch = Orchestrator()
    monkeypatch.setattr(orch.checkpoints, "rollback", lambda *a, **k: RollbackResult(
        ok=False, verified=False, backend="filesystem", checkpoint_id="x", run_id=None,
        reason="restore did not land"))
    run = _run(orch, project)

    assert run.last_policy_decision == "stop_rollback_failed"
    assert run.auto_rollbacks == 0, "a rollback that did not verify must not be counted"
    assert run.status == RunStatus.FAILED
    assert any("UNVERIFIED" in n for n in run.notes)
    assert run.rollbacks and run.rollbacks[0]["ok"] is False


def test_automatic_rollback_can_be_disabled_by_policy(monkeypatch):
    monkeypatch.setattr(settings.checkpoints, "auto_rollback", False)
    seen = _install(lambda n, ctx: "BAD" if n == 1 else "GOOD")
    run = _run(Orchestrator(), _project())
    assert run.auto_rollbacks == 0
    assert run.rollbacks == []
    assert seen["states_at_edit"][1] == "BAD", "the second repair saw the broken state"


def test_a_regression_never_turns_into_completed_without_evidence():
    """Even after a rollback the completion gate is evaluated on fresh evidence."""
    _install(lambda n, ctx: "BAD" if n == 1 else "MEDIOCRE")
    run = _run(Orchestrator(), _project(), iterations=4)
    assert run.status != RunStatus.COMPLETED
    assert run.verification is not None
