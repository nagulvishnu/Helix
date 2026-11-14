"""The job-dispatch seam must be the real execution path, not a decoration.

Regression: ``Orchestrator.start`` created the drive task *and* submitted a job
whose worker called ``orchestrator.execute``, which asked a worker thread for an
event loop that does not exist. Every run therefore emitted ``job.failed`` while
the work actually ran somewhere else, so the "API -> dispatch -> worker ->
orchestrator" boundary existed on paper only.
"""
from __future__ import annotations

import asyncio

import pytest

from helix import jobs, store
from helix.agents import registry
from helix.agents.base import Agent, AgentContext, AgentResult
from helix.bus import bus
from helix.orchestrator.engine import Orchestrator
from helix.schemas import Project, RunStatus


@pytest.fixture(autouse=True)
def _registry_guard():
    saved = dict(registry.AGENTS)
    yield
    registry.AGENTS.clear()
    registry.AGENTS.update(saved)


class _Fast(Agent):
    def __init__(self, cap: str) -> None:
        self.capability = cap
        self.name = cap
        self.calls = 0

    def execute(self, ctx: AgentContext) -> AgentResult:
        self.calls += 1
        return AgentResult(ok=True, summary="stub", deterministic=True)


def _project(tmp_path) -> Project:
    root = tmp_path / "seam"
    root.mkdir(parents=True, exist_ok=True)
    p = Project(name="seam", slug="seam", root=str(root), owner_id="usr_tester")
    store.save_project(p)
    return p


def test_a_run_is_executed_exactly_once_and_through_the_dispatcher(tmp_path):
    for cap in list(registry.AGENTS):
        registry.AGENTS[cap] = _Fast(cap)
    orch = Orchestrator()
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")
    seen: list[str] = []

    class _Spy(jobs.InlineDispatcher):
        def submit(self, job):
            seen.append(job.run_id)
            return super().submit(job)

    original = jobs.dispatcher
    jobs.set_dispatcher(_Spy())
    try:
        async def scenario() -> None:
            task = orch.start(run)
            await asyncio.wait_for(task, 60)

        asyncio.run(scenario())
    finally:
        jobs.set_dispatcher(original)

    assert seen == [run.id], "the run must be submitted through the dispatcher"
    assert registry.AGENTS["repo_intelligence"].calls == 1, "the run was driven more than once"
    events = [e["type"] for e in bus.history(run.id, limit=4000)]
    assert "job.failed" not in events, "the dispatched job failed even though the run worked"
    assert "job.finished" in events
    assert run.status in (RunStatus.COMPLETED, RunStatus.FAILED)


def test_a_worker_process_can_execute_a_persisted_run_without_the_api_loop(tmp_path):
    """The queue-ready entry point: a fresh orchestrator with only a run id."""
    for cap in list(registry.AGENTS):
        registry.AGENTS[cap] = _Fast(cap)
    api_side = Orchestrator()
    run = api_side.create_run(_project(tmp_path), "x", [], max_iterations=1,
                              user_id="usr_tester")
    from helix.governance import governor
    governor.reset()

    worker_side = Orchestrator()
    worker_side.execute(run.id)
    final = store.get_run(run.id)
    assert final.status in (RunStatus.COMPLETED, RunStatus.FAILED)
    assert final.finished_at is not None


def test_a_run_that_cannot_be_dispatched_ends_failed_and_frees_its_slot(tmp_path, monkeypatch):
    from helix.governance import governor

    class _Broken(jobs.InlineDispatcher):
        def submit(self, job):
            raise RuntimeError("queue is down")

    original = jobs.dispatcher
    jobs.set_dispatcher(_Broken())
    try:
        orch = Orchestrator()
        run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")
        assert governor.usage("usr_tester")["active_runs"] == [run.id]
        with pytest.raises(RuntimeError):
            orch.start(run)
    finally:
        jobs.set_dispatcher(original)
    assert run.status == RunStatus.FAILED
    assert governor.usage("usr_tester")["active_runs"] == []
    assert store.get_run(run.id).status == RunStatus.FAILED
    assert any("dispatch" in str(e) for e in run.errors)
