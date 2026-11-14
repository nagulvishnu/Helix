"""Cancellation races against the *real* orchestrator task lifecycle.

``test_cancellation.py`` drives ``Orchestrator._drive`` directly. These tests go
through ``Orchestrator.start`` and the same cancel sequence the HTTP endpoint
uses, because the interesting failures live in the seams: a task cancelled
before it ever ran, an operator's reason overwritten by the shutdown path, a
workspace unfrozen while an abandoned thread is still alive, a timeout reported
as an operator cancellation.
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from helix import store
from helix.agents import registry
from helix.agents.base import Agent, AgentContext, AgentResult
from helix.cancellation import (RunCancelledError, mutations as mutation_freeze,
                                registry as cancel_registry, terminal_guard)
from helix.governance import governor
from helix.orchestrator.engine import Orchestrator
from helix.schemas import Phase, Project, RunStatus


@pytest.fixture(autouse=True)
def _registry_guard():
    saved = dict(registry.AGENTS)
    yield
    registry.AGENTS.clear()
    registry.AGENTS.update(saved)


def _project(tmp_path, name="race") -> Project:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    p = Project(name=name, slug=name, root=str(root), owner_id="usr_tester")
    store.save_project(p)
    return p


class _Blocking(Agent):
    name = "Blocking"
    capability = "repo_intelligence"

    def __init__(self, hold: float = 20.0, honours_cancel: bool = True) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.hold = hold
        self.honours_cancel = honours_cancel
        self.write_refused = threading.Event()
        self.write_landed = threading.Event()
        self.exited = threading.Event()

    def execute(self, ctx: AgentContext) -> AgentResult:
        self.entered.set()
        try:
            if self.honours_cancel:
                while not self.release.wait(0.02):
                    ctx.check_cancelled("blocking")
            else:
                self.release.wait(self.hold)
            try:
                ctx.ws.write("late.html", "<p>late</p>")
                self.write_landed.set()
            except RunCancelledError:
                self.write_refused.set()
            return AgentResult(ok=True, summary="done")
        finally:
            self.exited.set()


def _api_style_cancel(orch: Orchestrator, run_id: str, reason: str) -> bool:
    """The entry point ``POST /api/runs/{id}/cancel`` uses (cancel + task cancel)."""
    return orch.request_cancel(run_id, reason)


async def _settle(task: asyncio.Task, timeout: float = 30.0) -> None:
    try:
        await asyncio.wait_for(task, timeout=timeout)
    except asyncio.CancelledError:
        pass


def _assert_clean_cancelled(orch: Orchestrator, run, reason_fragment: str | None = None) -> None:
    assert run.status == RunStatus.CANCELLED
    assert run.phase == Phase.CANCELLED
    assert run.finished_at is not None
    persisted = store.get_run(run.id)
    assert persisted is not None and persisted.status == RunStatus.CANCELLED, \
        "the persisted state must agree with the in-memory state"
    assert persisted.phase == Phase.CANCELLED
    assert governor.usage("usr_tester")["active_runs"] == [], "governance slot leaked"
    assert cancel_registry.peek(run.id) is None, "cancellation token leaked"
    if reason_fragment:
        assert reason_fragment in (run.cancel_reason or "")


def test_cancel_before_the_drive_task_ever_runs_is_finalised(tmp_path):
    """Cancel + task.cancel() on a task that has not taken its first step.

    The coroutine body never executes in that case, so nothing inside ``_drive``
    can record the outcome; the run used to stay QUEUED forever and leak its
    governance slot.
    """
    orch = Orchestrator()
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")

    async def scenario() -> None:
        task = orch.start(run)
        assert _api_style_cancel(orch, run.id, "operator cancelled early") is True
        await _settle(task)

    asyncio.run(scenario())
    _assert_clean_cancelled(orch, run, "operator cancelled early")


def test_operator_reason_survives_task_cancellation(tmp_path):
    """The task-cancel path must not rewrite the reason as a shutdown."""
    agent = _Blocking()
    registry.AGENTS["repo_intelligence"] = agent
    orch = Orchestrator()
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")

    async def scenario() -> None:
        task = orch.start(run)
        assert await asyncio.to_thread(agent.entered.wait, 10)
        assert _api_style_cancel(orch, run.id, "operator pressed cancel") is True
        await _settle(task)

    asyncio.run(scenario())
    agent.release.set()
    _assert_clean_cancelled(orch, run)
    assert run.cancel_reason == "operator pressed cancel"
    assert "shutdown" not in (run.cancel_reason or "")


def test_workspace_stays_frozen_for_an_abandoned_thread_after_the_run_ends(tmp_path):
    """An uninterruptible worker that wakes *after* the run is terminal.

    ``_drive`` used to unfreeze the workspace in its ``finally``; a thread that
    outlived the run then wrote into a CANCELLED run's workspace.
    """
    agent = _Blocking(honours_cancel=False)
    registry.AGENTS["repo_intelligence"] = agent
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "x", [], max_iterations=1, user_id="usr_tester")

    async def scenario() -> None:
        task = orch.start(run)
        assert await asyncio.to_thread(agent.entered.wait, 10)
        assert _api_style_cancel(orch, run.id, "stop") is True
        await _settle(task)
        assert run.status == RunStatus.CANCELLED
        agent.release.set()
        assert await asyncio.to_thread(agent.exited.wait, 10)

    asyncio.run(scenario())
    assert agent.write_refused.is_set(), "abandoned thread was allowed to write"
    assert not agent.write_landed.is_set()
    assert not (tmp_path / "race" / "late.html").exists()
    assert store.get_run(run.id).status == RunStatus.CANCELLED


def test_agent_timeout_is_a_failure_not_an_operator_cancellation(tmp_path):
    """A timeout is the platform giving up, which is FAILED with a reason."""
    agent = _Blocking(honours_cancel=False)
    registry.AGENTS["repo_intelligence"] = agent
    orch = Orchestrator()
    orch.AGENT_TIMEOUT_S = 0.4
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")

    async def scenario() -> None:
        task = orch.start(run)
        await _settle(task, 30)

    asyncio.run(scenario())
    agent.release.set()
    assert run.status == RunStatus.FAILED
    assert run.cancel_requested is False
    assert any("timed out" in str(e.get("error", "")).lower() for e in run.errors)
    assert governor.usage("usr_tester")["active_runs"] == []
    assert store.get_run(run.id).status == RunStatus.FAILED
    # The timed-out thread is abandoned, so the workspace must stay frozen.
    assert agent.exited.wait(10)
    assert agent.write_refused.is_set()


def test_cancel_during_verification_is_cancelled(tmp_path):
    class _SlowVerify(_Blocking):
        capability = "verification"

    verify = _SlowVerify()
    orch = Orchestrator()
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")

    # Fast, successful stand-ins for everything before verification.
    class _Fast(Agent):
        def __init__(self, cap: str, ok: bool = True) -> None:
            self.capability = cap
            self.name = cap
            self._ok = ok

        def execute(self, ctx: AgentContext) -> AgentResult:
            return AgentResult(ok=self._ok, summary="stub", deterministic=True)

    for cap in ("repo_intelligence", "requirements", "architecture", "planning",
                "coding", "execution", "browser_observation", "visual_analysis",
                "testing", "comparison"):
        registry.AGENTS[cap] = _Fast(cap)
    registry.AGENTS["verification"] = verify

    async def scenario() -> None:
        task = orch.start(run)
        assert await asyncio.to_thread(verify.entered.wait, 15)
        assert _api_style_cancel(orch, run.id, "cancel while verifying") is True
        await _settle(task)

    asyncio.run(scenario())
    verify.release.set()
    _assert_clean_cancelled(orch, run, "cancel while verifying")


def test_completed_run_is_not_resurrected_or_corrupted_by_a_late_cancel(tmp_path):
    """Cancel immediately after a legitimate terminal state is a no-op."""
    orch = Orchestrator()
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")

    class _Fast(Agent):
        def __init__(self, cap: str) -> None:
            self.capability = cap
            self.name = cap

        def execute(self, ctx: AgentContext) -> AgentResult:
            return AgentResult(ok=True, summary="stub", deterministic=True)

    for cap in list(registry.AGENTS):
        registry.AGENTS[cap] = _Fast(cap)

    async def scenario() -> None:
        task = orch.start(run)
        await _settle(task)

    asyncio.run(scenario())
    final = run.status
    assert final in (RunStatus.COMPLETED, RunStatus.FAILED)
    snapshot = (run.status, run.phase, run.cancel_requested, run.cancel_reason)
    assert orch.cancel(run.id, "far too late") is False
    assert (run.status, run.phase, run.cancel_requested, run.cancel_reason) == snapshot
    persisted = store.get_run(run.id)
    assert persisted.status == final and persisted.cancel_requested is False


def test_cancel_storm_during_a_real_run_always_lands_in_one_consistent_state(tmp_path):
    """Cancel at many different instants of a real run: never RUNNING, never torn."""
    outcomes = set()
    for delay in (0.0, 0.05, 0.2, 0.5, 1.0, 1.7):
        orch = Orchestrator()
        project = _project(tmp_path, f"storm-{int(delay * 100)}")
        run = orch.create_run(project, "a small landing page with a hero and pricing",
                              [], max_iterations=2, user_id="usr_tester")

        async def scenario() -> None:
            task = orch.start(run)
            await asyncio.sleep(delay)
            _api_style_cancel(orch, run.id, f"storm {delay}")
            await _settle(task, 120)

        asyncio.run(scenario())
        assert run.status in (RunStatus.CANCELLED, RunStatus.COMPLETED, RunStatus.FAILED), \
            (delay, run.status)
        persisted = store.get_run(run.id)
        assert persisted.status == run.status, (delay, run.status, persisted.status)
        assert persisted.finished_at is not None
        if run.status == RunStatus.CANCELLED:
            assert run.cancel_requested is True
            assert run.phase == Phase.CANCELLED
        else:
            assert run.phase != Phase.CANCELLED
        assert governor.usage("usr_tester")["active_runs"] == []
        assert cancel_registry.peek(run.id) is None
        outcomes.add(run.status)
    assert RunStatus.CANCELLED in outcomes, "cancellation never took effect in any timing"


def test_reconcile_finalises_a_run_that_never_left_queued(tmp_path):
    """A crash between create and first step must not leave a ghost QUEUED run."""
    orch = Orchestrator()
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")
    assert run.status == RunStatus.QUEUED
    assert store.get_run(run.id).status == RunStatus.QUEUED
    fresh = Orchestrator()
    assert fresh.reconcile() >= 1
    recovered = store.get_run(run.id)
    assert recovered.status == RunStatus.FAILED
    assert recovered.finished_at is not None
