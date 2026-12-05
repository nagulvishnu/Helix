"""Orchestrator-owned task graph and agent lifecycle ledger.

The registry answers *which* agent implements a capability. This module answers
*when* a task may run, what its prerequisites are, how many times it was tried,
and what it produced. Agents never own this state: it lives on ``RunState`` so
it survives restarts and is visible through the API.
"""
from __future__ import annotations

from typing import Any

from ..agents import registry
from ..schemas import AgentTaskRecord, Plan, RunState

#: Safe prerequisite order for capabilities that touch or judge the same tree.
#: Where two capabilities could conflict, ordering is deterministic rather than
#: concurrent. Read-only capabilities may be grouped by the Orchestrator.
CAPABILITY_ORDER: tuple[str, ...] = (
    "repo_intelligence", "reference_analysis", "requirements", "architecture",
    "planning", "coding", "editing", "execution", "browser_observation",
    "visual_analysis", "testing", "comparison", "missing_piece_analysis",
    "verification", "debugging",
)

MUTATING = frozenset({"coding", "editing", "debugging"})
READ_ONLY = frozenset({"repo_intelligence", "reference_analysis", "visual_analysis",
                       "browser_observation", "testing", "comparison",
                       "missing_piece_analysis", "verification"})

#: Recovery specialists exist precisely because an upstream capability failed.
#: They bypass only the named prerequisite they are responsible for diagnosing
#: or reporting; every other prerequisite still applies to them.
RECOVERY_BYPASS: dict[str, frozenset[str]] = {
    "debugging": frozenset({"execution"}),
    "verification": frozenset({"execution"}),
    "missing_piece_analysis": frozenset({"execution"}),
}
RECOVERY_CAPABILITIES = frozenset(RECOVERY_BYPASS)


class TaskGraph:
    """Dependency-aware view of the plan's capability-tagged tasks."""

    def __init__(self, records: list[AgentTaskRecord]) -> None:
        self.records = records
        self.by_id = {r.plan_task_id or r.capability: r for r in records}

    @classmethod
    def from_plan(cls, run: RunState, plan: Plan | None = None) -> "TaskGraph":
        plan = plan or run.plan
        records: list[AgentTaskRecord] = []
        if plan is None:
            return cls(records)
        # Reuse records already created by the Orchestrator for this iteration.
        existing = {(r.plan_task_id, r.capability): r for r in run.agent_tasks}
        for task in plan.tasks:
            capability = str(task.capability)
            if capability not in registry.AGENTS:
                continue  # unknown capability is never dispatched
            key = (task.id, capability)
            record = existing.get(key)
            if record is None:
                deps = [d for d in task.depends_on if d]
                if not deps:
                    deps = cls._implicit_dependencies(capability, plan)
                record = AgentTaskRecord(
                    run_id=run.id, plan_task_id=task.id, capability=capability,
                    dependencies=deps, status="pending")
            records.append(record)
        return cls(records)

    @staticmethod
    def _implicit_dependencies(capability: str, plan: Plan) -> list[str]:
        """Infer prerequisites from declared task capabilities and safe order."""
        if capability not in CAPABILITY_ORDER:
            return []
        index = CAPABILITY_ORDER.index(capability)
        prior = [t for t in plan.tasks
                 if str(t.capability) in CAPABILITY_ORDER[:index]
                 and str(t.capability) in registry.AGENTS]
        return [t.id for t in prior[-2:]]  # nearest two, enough to prevent inversions

    def ready(self) -> list[AgentTaskRecord]:
        done = {r.plan_task_id for r in self.records
                if r.status in ("succeeded", "skipped", "blocked")}
        return [r for r in self.records
                if r.status == "pending"
                and all(dep in done for dep in r.dependencies)]

    def pending(self) -> list[AgentTaskRecord]:
        return [r for r in self.records if r.status == "pending"]

    def all_done(self) -> bool:
        return all(r.status in ("succeeded", "failed", "skipped") for r in self.records)

    #: Failures in these capabilities invalidate downstream work. Optional
    #: observation aids (for example visual_analysis without a screenshot) do
    #: not block the pipeline.
    CRITICAL = frozenset({"requirements", "architecture", "planning", "coding", "execution"})

    def prerequisite_status(self, capability: str, *, recovery: bool = False
                            ) -> tuple[bool, str]:
        """Check prerequisites and explain any refusal.

        ``recovery`` enables the explicit bypass declared for recovery agents:
        debugging and verification may proceed past a failed ``execution`` task
        because diagnosing and recording that failure is their purpose. They do
        not gain a general exemption from other prerequisites.
        """
        if capability not in CAPABILITY_ORDER:
            return True, ""
        bypass = RECOVERY_BYPASS.get(capability, frozenset()) if recovery else frozenset()
        index = CAPABILITY_ORDER.index(capability)
        for name in CAPABILITY_ORDER[:index]:
            if name not in self.CRITICAL:
                continue
            # Judge by the most recent *terminal* outcome of the capability: a
            # failure that a later attempt or iteration repaired no longer
            # blocks everything downstream (BUG-023). Records are appended
            # chronologically, so the last terminal record is the current truth.
            terminal = [r for r in self.records
                        if r.capability == name and r.status in ("succeeded", "failed")]
            if terminal and terminal[-1].status == "failed":
                if name in bypass:
                    continue
                return False, f"failed prerequisite: {name}"
        return True, ""

    def prerequisites_met(self, capability: str) -> bool:
        """Backward-compatible boolean view of :meth:`prerequisite_status`."""
        return self.prerequisite_status(capability)[0]


class AgentLifecycle:
    """Mutable per-run ledger persisted as ``RunState.agent_tasks``."""

    def __init__(self, run: RunState) -> None:
        self.run = run

    def register(self, capability: str, *, plan_task_id: str = "",
                 dependencies: list[str] | None = None,
                 max_attempts: int = 2) -> AgentTaskRecord:
        for record in self.run.agent_tasks:
            if (record.capability == capability and record.plan_task_id == plan_task_id
                    and record.iteration == self.run.iteration):
                return record
        agent = registry.get(capability)
        record = AgentTaskRecord(
            run_id=self.run.id, capability=capability, plan_task_id=plan_task_id,
            agent=agent.name, dependencies=list(dependencies or []),
            max_attempts=max(1, max_attempts), iteration=self.run.iteration,
        )
        self.run.agent_tasks.append(record)
        return record

    @staticmethod
    def start(record: AgentTaskRecord, agent_name: str) -> None:
        record.status = "running"
        record.agent = agent_name
        record.started_at = record.started_at or __import__("time").time()
        record.attempts += 1
        record.error = None

    @staticmethod
    def succeed(record: AgentTaskRecord, summary: str, artifacts: list[str],
                duration_ms: int) -> None:
        import time

        record.status = "succeeded"
        record.result_summary = summary[:400]
        record.artifacts = list(dict.fromkeys([*record.artifacts, *artifacts]))
        record.finished_at = time.time()
        record.duration_ms = duration_ms

    @staticmethod
    def fail(record: AgentTaskRecord, error: str, *, retryable: bool = True,
             duration_ms: int = 0) -> bool:
        """Record a failure; return True when the task should be retried/reassigned."""
        import time

        record.error = error[:500]
        record.status = "failed"
        record.retries += 1
        record.finished_at = time.time()
        record.duration_ms = duration_ms
        return retryable and record.attempts < record.max_attempts

    @staticmethod
    def reassign(record: AgentTaskRecord, capability: str) -> AgentTaskRecord:
        record.reassigned_from = record.capability
        record.capability = capability
        record.agent = registry.get(capability).name
        record.status = "pending"
        return record

    def snapshot(self) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in self.run.agent_tasks]
