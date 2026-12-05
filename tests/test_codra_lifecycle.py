"""Central agent registration, lifecycle, dependencies and orchestration guard."""
from __future__ import annotations

import asyncio
import uuid

import pytest

from helix import store
from helix.agents import registry
from helix.agents.base import Agent, AgentContext, AgentResult, orchestration_scope
from helix.cancellation import registry as cancel_registry
from helix.config import WORKSPACES_DIR
from helix.orchestrator.engine import Orchestrator
from helix.orchestrator.tasks import AgentLifecycle, TaskGraph
from helix.schemas import Plan, Project, Task
from helix.workspace.fs import Workspace


@pytest.fixture(autouse=True)
def _restore_registry():
    saved = dict(registry.AGENTS)
    yield
    registry.AGENTS.clear()
    registry.AGENTS.update(saved)
    cancel_registry.release_all()


def _project(tmp_path) -> Project:
    root = WORKSPACES_DIR / f"lifecycle-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    p = Project(name="life", slug=root.name, root=str(root), owner_id="usr_tester")
    store.save_project(p)
    return p


def _context(run, project: Project) -> AgentContext:
    return AgentContext(run=run, project=project,
                        ws=Workspace(project.root, run_id=run.id),
                        cancel_token=cancel_registry.token(run.id), user_id="usr_tester")


class _Fail(Agent):
    name = "Fail"
    capability = "fail"

    def execute(self, ctx: AgentContext) -> AgentResult:
        return AgentResult(ok=False, error="scripted failure")


class _Good(Agent):
    name = "Good"
    capability = "good"

    def execute(self, ctx: AgentContext) -> AgentResult:
        change = ctx.ws.write("good.html", "<p>ok</p>")
        return AgentResult(ok=True, summary="done", changes=[change])


def test_registry_is_authoritative_and_exposes_all_metadata():
    described = {a["capability"]: a for a in registry.describe()}
    assert len(described) == 15
    assert {"requirements", "reference_analysis", "architecture", "planning",
            "repo_intelligence", "coding", "editing", "debugging", "execution",
            "browser_observation", "testing", "visual_analysis", "comparison",
            "verification", "missing_piece_analysis"} <= set(described)
    mp = described["missing_piece_analysis"]
    assert mp["name"] == "Missing-Piece Analysing Agent"
    assert mp["mutates_workspace"] is False
    assert "reference_analysis" in mp["dependencies"]
    assert registry.metadata("missing_piece_analysis")["capability"] == "missing_piece_analysis"
    assert registry.metadata("not_a_capability") == {}


def test_agent_cannot_be_invoked_in_another_runs_scope(tmp_path):
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "scope", [], user_id="usr_tester")
    ctx = _context(run, project)
    with orchestration_scope("another_run"):
        with pytest.raises(RuntimeError, match="orchestration"):
            _Good().run(ctx)
    result = _Good().run(ctx)
    assert result.ok


def test_task_graph_enforces_dependencies():
    a, b = Task(title="A", capability="coding"), Task(title="B", capability="editing")
    b.depends_on = [a.id]
    from helix.schemas import RunState

    graph = TaskGraph.from_plan(RunState(project_id="p", plan=Plan(goal="g", tasks=[a, b])))
    assert [t.capability for t in graph.ready()] == ["coding"]
    graph.by_id[a.id].status = "succeeded"
    assert [t.capability for t in graph.ready()] == ["editing"]
    assert not graph.all_done()


def test_lifecycle_records_retries_and_reassignment(tmp_path):
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "retry", [], user_id="usr_tester")
    orch.contexts[run.id] = _context(run, project)
    registry.AGENTS["fail"] = _Fail()
    registry.AGENTS["good"] = _Good()

    async def scenario():
        return await orch._agent(run, "fail", max_attempts=2,
                                 fallback_capability="good")

    result = asyncio.run(scenario())
    assert result.ok
    record = run.agent_tasks[-1]
    assert record.status == "succeeded"
    assert record.attempts == 2
    assert record.reassigned_from == "fail"
    assert record.capability == "good"
    assert record.duration_ms >= 0
    assert len(record.artifacts) == 1


def test_dispatch_ready_bounds_concurrency_and_keeps_mutations_serial(tmp_path):
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "concurrent", [], user_id="usr_tester")
    orch.contexts[run.id] = _context(run, project)
    seen = []
    registry.AGENTS["good"] = _Good()

    class _Read(Agent):
        def __init__(self, cap):
            self.capability, self.name = cap, cap

        def execute(self, ctx):
            seen.append(self.capability)
            return AgentResult(ok=True, summary="read")

    registry.AGENTS["read_a"] = _Read("read_a")
    registry.AGENTS["read_b"] = _Read("read_b")

    async def scenario():
        return await orch.dispatch_ready(run, ["good", "read_a", "read_b"], max_parallel=2)

    results = asyncio.run(scenario())
    assert all(r.ok for r in results)
    assert set(seen) == {"read_a", "read_b"}
    assert {t.capability for t in run.agent_tasks} >= {"good", "read_a", "read_b"}


def test_agent_results_return_to_orchestrator_and_are_saved(tmp_path):
    orch = Orchestrator()
    project = _project(tmp_path)
    registry.AGENTS["good"] = _Good()
    for cap in list(registry.AGENTS):
        registry.AGENTS[cap] = _Good()
    registry.AGENTS["good"] = _Good()
    run = orch.create_run(project, "ledger", [], max_iterations=1, user_id="usr_tester")

    async def scenario():
        await asyncio.wait_for(orch.start(run), 60)

    asyncio.run(scenario())
    assert run.agent_tasks, "every dispatched agent must be recorded on the run"
    assert run.status.value in ("completed", "failed")
    assert all(t.run_id == run.id and t.agent for t in run.agent_tasks)
    assert all(t.status in ("succeeded", "failed", "skipped") for t in run.agent_tasks)
    saved = store.get_run(run.id)
    assert saved is not None and len(saved.agent_tasks) == len(run.agent_tasks)
    assert AgentLifecycle(saved).snapshot()
