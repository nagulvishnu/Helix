"""The orchestrator.

A stateful controller — not a prompt chain.  It owns the development state of a
run, decides which capability executes next, enforces budgets, converts failures
into recoverable states, and drives the closed loop:

    build → execute → observe → test → compare → evaluate → repair → re-verify

Every transition is published on the event bus and persisted, so the frontend
shows the real process rather than a progress animation.

Cancellation, checkpoints and terminal state
--------------------------------------------
Each run owns a :class:`~helix.cancellation.CancellationToken`. Cancelling a run
signals the token, freezes workspace mutation for that run id, tears down the
subprocess and closes the browser session, and lets the drive loop unwind at its
next cooperative checkpoint. The final status is written through
:class:`~helix.cancellation.TerminalStateGuard`, which makes the outcome
deterministic under races: one terminal transition per run, ``CANCELLED`` wins
over a completion that was already in flight, and a late cancellation cannot
corrupt a run that legitimately finished.

Workspace checkpoints (git where usable, filesystem snapshot otherwise) bracket
every autonomous modification so a bad repair can be rolled back to a verified
earlier state.
"""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

from ..agents import registry
from ..agents.base import AgentContext, AgentResult, orchestration_scope
from ..bus import bus
from ..cancellation import (RunCancelledError, mutations as mutation_freeze,
                            registry as cancellation_registry, terminal_guard)
from ..checkpoints import CheckpointManager, RollbackResult
from ..config import settings
from ..execution.runner import runtime_manager
from ..governance import governor
from ..observe import browser
from ..observability import info
from ..orchestrator import policy
from .tasks import AgentLifecycle, RECOVERY_CAPABILITIES, TaskGraph
from ..schemas import (Checkpoint, CorrectionAssignment, Finding, MissingPieceReport,
                       Phase, Project, RunState, RunStatus)
from ..store import list_artifacts, put_artifact, save_project, save_run
from ..workspace.fs import Workspace


class RunCancelled(Exception):
    pass


class AgentTimeoutError(Exception):
    """An agent exceeded its wall-clock budget.

    This is the platform giving up on a worker, not an operator decision, so it
    ends the run as FAILED with a reason. The worker's thread cannot be killed:
    the workspace is frozen and the token signalled so it can no longer mutate
    anything or keep a subprocess/browser alive.
    """


class ShuttingDown(Exception):
    """New work was refused because the platform is draining."""


class RunRefused(Exception):
    """A run could not be admitted (carries a client-safe message)."""


class Orchestrator:
    AGENT_TIMEOUT_S = 600.0

    def __init__(self) -> None:
        self.runs: dict[str, RunState] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.contexts: dict[str, AgentContext] = {}
        self._cancelled: set[str] = set()
        self._approvals: dict[str, asyncio.Event] = {}
        self._approval_loops: dict[str, asyncio.AbstractEventLoop] = {}
        # Serialises the cancel/finalize decision across threads. ``cancel`` can
        # be called from a worker thread (graceful shutdown) while the drive
        # loop is deciding the terminal state on the event loop.
        self._state_lock = threading.RLock()
        self._teardown_lock = threading.Lock()
        self._teardown_threads: dict[str, threading.Thread] = {}
        self._started: dict[str, float] = {}
        #: False once shutdown has begun: no new run may be admitted.
        self.accepting = True
        # Per-project mutual exclusion: two runs must never share one
        # workspace root / runtime slot (interleaved writes, restarted
        # servers, false test results).
        self._project_locks: dict[str, asyncio.Lock] = {}
        self.checkpoints = CheckpointManager()
        self._owners: dict[str, str] = {}          # run_id -> user_id
        self._torn_down: set[str] = set()

    def _project_lock(self, project_id: str) -> asyncio.Lock:
        lock = self._project_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._project_locks[project_id] = lock
        return lock

    def reconcile(self) -> int:
        """Crash recovery: finalize runs left non-terminal by a restart.

        Reloads persisted runs; any run still marked RUNNING/PAUSED without a
        live drive task is finalized. A run whose cancellation was persisted but
        whose terminal write never landed is finalized as ``CANCELLED`` — the
        operator's intent wins over the interrupted process. Everything else
        becomes ``FAILED`` with an explicit reason instead of lingering forever.

        Returns the number reconciled.
        """
        from ..store import get_run as _get_run, list_runs as _list_runs
        fixed = 0
        try:
            rows = _list_runs(None)
        except Exception:
            return 0
        for row in rows:
            rid = row.get("id")
            if not rid or rid in self.tasks and not self.tasks[rid].done():
                continue
            try:
                run = self.runs.get(rid) or _get_run(rid)
            except Exception:
                continue
            if run is None:
                continue
            if run.status in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.PAUSED):
                was_cancelling = bool(run.cancel_requested)
                if was_cancelling:
                    run.status = RunStatus.CANCELLED
                    run.phase = Phase.CANCELLED
                    run.notes.append("Recovered at startup: cancellation was in progress "
                                     "when the process ended; finalised as CANCELLED.")
                else:
                    run.status = RunStatus.FAILED
                    run.phase = Phase.FAILED
                    run.errors.append({"stage": run.phase.value,
                                       "error": "ShutdownRecovery: run was non-terminal at "
                                                "startup; marked failed."})
                    run.notes.append("Recovered at startup: previous process did not shut "
                                     "down cleanly.")
                run.finished_at = time.time()
                terminal_guard.finalize(rid, run.status.value,
                                        cancel_requested=was_cancelling)
                try:
                    save_run(run)
                except Exception:
                    pass
                self.runs[rid] = run
                governor.release_run(self._owners.get(rid, ""), rid)
                fixed += 1
                bus.publish("run.reconciled", rid, status=run.status.value)
        return fixed

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def create_run(self, project: Project, request: str, references: list[tuple[bytes, str]],
                   mode: str = "autonomous", max_iterations: int | None = None,
                   user_id: str | None = None, conversation_id: str | None = None,
                   conversation_context: list[str] | None = None) -> RunState:
        if not self.accepting:
            raise ShuttingDown("the platform is shutting down and is not accepting new runs")
        iterations = governor.clamp_iterations(
            max_iterations or settings.budgets.max_iterations)
        run = RunState(project_id=project.id, request=request.strip(), mode=mode,  # type: ignore[arg-type]
                       max_iterations=iterations,
                       owner_id=user_id or project.owner_id,
                       conversation_id=conversation_id,
                       conversation_context=list(conversation_context or []))
        # Governance: admission control *before* anything is written, so a
        # refused run leaves no artifacts, tokens or in-memory state behind.
        governor.admit_run(run.owner_id or "", run.id, project.id, mode, iterations)
        try:
            for data, filename in references:
                # The run row does not exist yet, so ownership (and with it the
                # storage budget) is passed explicitly rather than looked up.
                art = put_artifact(data, "reference", filename, run_id=run.id,
                                   owner_id=run.owner_id)
                run.reference_artifacts.append(art.id)
            # The workspace is bound to this run so that cancelling the run
            # freezes its mutations at the jail, not merely at the orchestrator.
            ws = Workspace(project.root, run_id=run.id)
            self.runs[run.id] = run
            self._owners[run.id] = run.owner_id or ""
            token = cancellation_registry.token(run.id)
            # Teardown (stop the application, flag the browser) is registered as
            # a hook so a cancellation request performs it immediately rather
            # than waiting for the drive loop to reach a checkpoint. It runs on
            # its own thread: it stops processes and must not block the caller,
            # which is usually the event loop.
            token.on_cancel(lambda reason: self._schedule_teardown(run.id, reason))
            self.contexts[run.id] = AgentContext(run=run, project=project, ws=ws,
                                                 cancel_token=token, user_id=run.owner_id)
            self.checkpoints.mark_ownership(project.id, bool(project.helix_owned))
            save_run(run)
        except BaseException:
            governor.release_run(run.owner_id or "", run.id)
            self.runs.pop(run.id, None)
            self.contexts.pop(run.id, None)
            cancellation_registry.release(run.id)
            raise
        bus.publish("run.created", run.id, project_id=project.id, request=run.request,
                    references=run.reference_artifacts, mode=mode,
                    max_iterations=run.max_iterations, user_id=run.owner_id)
        return run

    def start(self, run: RunState) -> asyncio.Task | None:
        """Dispatch the run as a background job through the job seam.

        The dispatcher is the only path work takes, so the API process is not
        structurally the owner of the run's lifetime. With the inline dispatcher
        the returned task is the one driving the run on this loop; a queue-backed
        dispatcher returns ``None`` and a worker process picks the run up.
        """
        from .. import jobs

        job = jobs.new_job("run", run.id, run.project_id, run.owner_id)
        jobs.run_worker.bind(run.id, self)
        try:
            job_id = jobs.dispatcher.submit(job)
        except Exception as exc:
            # A run that was admitted but could not be dispatched must not sit
            # QUEUED forever holding a governance slot: it ends FAILED, with why.
            run.errors.append({"stage": "dispatch",
                               "error": f"{type(exc).__name__}: dispatch failed"})
            with self._state_lock:
                verdict = terminal_guard.finalize(run.id, "failed")
                run.status = RunStatus(verdict.status)
            run.phase = Phase.FAILED
            run.finished_at = time.time()
            governor.release_run(self._owners.get(run.id, ""), run.id)
            cancellation_registry.release(run.id)
            save_run(run)
            raise
        task = jobs.dispatcher.task_for(job_id)
        if task is not None:
            self.tasks[run.id] = task
            # Safety net: whatever way this task ends — including being
            # cancelled before its first step, when no code inside it ever runs —
            # the run must reach a terminal state and release what it holds.
            task.add_done_callback(
                lambda t, rid=run.id: self._on_task_done(rid, t))
        return task

    async def run_coroutine(self, run_id: str) -> None:
        """The unit of work behind a ``run`` job: project lock, then the drive loop."""
        self._ensure_context(run_id)
        run = self.runs[run_id]
        async with self._project_lock(run.project_id):
            await self._drive(run_id)

    def execute(self, run_id: str) -> Any:
        """Synchronous worker entry point: drive a persisted run to a terminal state.

        This is what a worker process calls with nothing but a run id: the run,
        its project, workspace and cancellation token are rebuilt from the store.
        """
        return asyncio.run(self.run_coroutine(run_id))

    def _ensure_context(self, run_id: str) -> AgentContext:
        ctx = self.contexts.get(run_id)
        if ctx is not None:
            return ctx
        from ..store import get_project as _get_project, get_run as _get_run

        run = self.runs.get(run_id) or _get_run(run_id)
        if run is None:
            raise LookupError(f"run {run_id} not found for execution")
        project = _get_project(run.project_id)
        if project is None:
            raise LookupError(f"project {run.project_id} for run {run_id} not found")
        self.runs[run_id] = run
        self._owners.setdefault(run_id, run.owner_id or "")
        ws = Workspace(project.root, run_id=run_id)
        token = cancellation_registry.token(run_id)
        token.on_cancel(lambda reason: self._schedule_teardown(run_id, reason))
        self.checkpoints.mark_ownership(project.id, bool(project.helix_owned))
        ctx = AgentContext(run=run, project=project, ws=ws, cancel_token=token,
                           user_id=run.owner_id)
        self.contexts[run_id] = ctx
        return ctx

    def _on_task_done(self, run_id: str, task: asyncio.Task) -> None:
        """Finalise a run whose task ended without ``_drive`` reaching ``finally``."""
        run = self.runs.get(run_id)
        if run is None or self._is_terminal(run):
            return
        detail = ""
        if not task.cancelled():
            exc = task.exception()
            detail = (f"{type(exc).__name__}: {exc}" if exc is not None
                      else "run task ended without reaching a terminal state")
        try:
            if task.cancelled() or run.cancel_requested:
                run.cancel_requested = True
                self._finalize_cancelled(
                    run, run.cancel_reason or "cancelled before the run started",
                    swallow_errors=True)
            else:
                run.errors.append({"stage": run.phase.value, "error": detail})
                with self._state_lock:
                    verdict = terminal_guard.finalize(run_id, "failed")
                    run.status = RunStatus(verdict.status)
                run.phase = Phase.FAILED if run.status == RunStatus.FAILED else Phase.CANCELLED
            if run.finished_at is None:
                run.finished_at = time.time()
            save_run(run)
        except Exception:
            pass
        finally:
            governor.release_run(self._owners.get(run_id, ""), run_id)
            cancellation_registry.release(run_id)
            terminal_guard.release(run_id)
            mutation_freeze.freeze(run_id, "run ended")
            bus.publish("run.finished", run_id, status=run.status.value,
                        phase=run.phase.value, iterations=run.iteration,
                        verdict=run.verification.verdict if run.verification else None,
                        user_id=run.owner_id, cancel_reason=run.cancel_reason, duration_s=0)

    @staticmethod
    def _is_terminal(run: RunState) -> bool:
        return run.status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED)

    # ------------------------------------------------------------------ #
    # cancellation
    # ------------------------------------------------------------------ #
    def cancel(self, run_id: str, reason: str = "cancelled by request") -> bool:
        """Request cancellation of a run.

        Returns True when this call is what requested it. Returns False — and
        changes nothing — when the run does not exist, has already finished, or
        was already cancelled. A cancellation can never move a completed run.
        """
        with self._state_lock:
            run = self.runs.get(run_id)
            if run is None:
                return False
            if self._is_terminal(run) or terminal_guard.is_final(run_id):
                bus.publish("run.cancel_ignored", run_id, status=run.status.value,
                            reason="run already reached a terminal state")
                return False
            token = cancellation_registry.token(run_id)
            if token.cancelled:
                # Already cancelling: the first reason stands, nothing changes.
                return False
            run.cancel_requested = True
            run.cancel_reason = reason
            # Freeze first: from this instant the workspace jail refuses writes
            # for this run, even if a worker thread survives.
            mutation_freeze.freeze(run_id, reason)
            first = token.cancel(reason)
        if not first:
            return False
        self._wake_approval(run_id)
        save_run(run)
        info("run.cancel_requested", run_id=run_id, project_id=run.project_id,
             user_id=run.owner_id, reason=reason)
        bus.publish("run.cancel_requested", run_id, reason=reason,
                    user_id=run.owner_id, project_id=run.project_id)
        return True

    def request_cancel(self, run_id: str, reason: str = "cancelled by operator") -> bool:
        """Cancel a run *and* make it unwind promptly.

        Cooperative cancellation is the primary mechanism. Cancelling the drive
        task as well makes the unwind prompt when the loop is parked inside a
        blocking call: the worker thread cannot be killed, but it is abandoned,
        frozen out of the workspace, and the run reaches CANCELLED without
        waiting for it. This is the single entry point the HTTP layer uses.
        """
        accepted = self.cancel(run_id, reason)
        task = self.tasks.get(run_id)
        if accepted and task is not None and not task.done():
            try:
                task.cancel()
            except Exception:
                pass
        return accepted

    def _wake_approval(self, run_id: str) -> None:
        """Wake a run parked on an approval checkpoint, from any thread."""
        ev = self._approvals.get(run_id)
        if ev is None:
            return
        loop = self._approval_loops.get(run_id)
        try:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(ev.set)
            else:
                ev.set()
        except Exception:
            pass

    def _schedule_teardown(self, run_id: str, reason: str) -> None:
        """Start teardown on its own thread so a cancel never blocks its caller."""
        t = threading.Thread(target=self._teardown, args=(run_id, reason),
                             name=f"teardown:{run_id}", daemon=True)
        with self._teardown_lock:
            self._teardown_threads[run_id] = t
        t.start()

    def wait_for_teardown(self, run_id: str, timeout: float = 10.0) -> bool:
        """Block until this run's teardown finished. True when there was none pending."""
        with self._teardown_lock:
            t = self._teardown_threads.get(run_id)
        if t is None:
            return True
        t.join(timeout)
        return not t.is_alive()

    def _teardown(self, run_id: str, reason: str) -> None:
        """Stop everything this run started. Safe to call more than once."""
        with self._teardown_lock:
            if run_id in self._torn_down:
                return
            self._torn_down.add(run_id)
        run = self.runs.get(run_id)
        project_id = run.project_id if run else None
        try:
            if project_id:
                runtime_manager.stop(project_id)
        except Exception:
            pass
        sessions = 0
        try:
            # Per run: only the browser sessions bound to *this* run's cancel
            # event are flagged. The process-wide latch is for shutdown alone.
            token = cancellation_registry.peek(run_id)
            sessions = browser.request_close_for(getattr(token, "_event", None))
            if sessions:
                bus.publish("browser.close_requested", run_id, reason=reason,
                            sessions=sessions)
        except Exception:
            pass
        bus.publish("run.teardown", run_id, reason=reason, project_id=project_id,
                    browser_sessions=sessions)

    def answer_checkpoint(self, run_id: str, checkpoint_id: str, answer: str,
                          note: str | None = None) -> bool:
        run = self.runs.get(run_id)
        if not run:
            return False
        for c in run.checkpoints:
            if c.id == checkpoint_id and c.answered is None:
                c.answered = answer
                c.note = note
                bus.publish("checkpoint.answered", run_id, checkpoint=c.model_dump(mode="json"))
                ev = self._approvals.get(run_id)
                if ev:
                    ev.set()
                save_run(run)
                return True
        return False

    # ------------------------------------------------------------------ #
    # phase helpers
    # ------------------------------------------------------------------ #
    def _check_cancelled(self, run: RunState, where: str = "") -> None:
        """Cooperative checkpoint against this run's cancellation token."""
        token = cancellation_registry.peek(run.id)
        if token is None:
            if run.cancel_requested:
                raise RunCancelledError(run.cancel_reason or "cancelled")
            return
        if run.cancel_requested:
            token.cancel(run.cancel_reason or "cancelled")
        token.raise_if_cancelled(where or run.phase.value)

    def _set_phase(self, run: RunState, phase: Phase, note: str = "") -> None:
        run.phase = phase
        run.updated_at = time.time()
        run.timeline.append({"phase": phase.value, "iteration": run.iteration,
                             "at": run.updated_at, "note": note})
        bus.publish("run.phase", run.id, phase=phase.value, iteration=run.iteration, note=note)
        save_run(run)

    # ------------------------------------------------------------------ #
    # workspace checkpoints
    # ------------------------------------------------------------------ #
    def _checkpoint(self, run: RunState, label: str, **attribution: Any) -> Any:
        """Bracket an autonomous modification with a restorable point.

        Never raises and never blocks the run: if checkpointing fails the
        existing filesystem backup mechanism remains the fallback.
        """
        try:
            return self.checkpoints.checkpoint(
                self.contexts[run.id].ws.root, run_id=run.id, iteration=run.iteration,
                label=label, project_id=run.project_id,
                helix_owned=self.checkpoints.is_helix_owned(run.project_id,
                                                            self.contexts[run.id].project),
                **attribution)
        except Exception as exc:
            bus.publish("checkpoint.unavailable", run.id, label=label,
                        error=f"{type(exc).__name__}: {exc}")
            return None

    def _record_checkpoint(self, run: RunState, ck: Any, label: str) -> None:
        if ck is None:
            return
        meta = ck.public()
        meta["label"] = label
        run.workspace_checkpoints.append(meta)

    def _store_report(self, run: RunState, kind: str, markdown: str,
                      name: str) -> str:
        """Persist a report as a run artifact and index it by report kind."""
        art = put_artifact(markdown.encode("utf-8"), "report",
                           f"{name}-{run.id}-iter{run.iteration}.md",
                           run_id=run.id, meta={"kind": kind, "iteration": run.iteration})
        run.report_artifacts[kind] = art.id
        run.report_artifacts[f"{kind}:iter:{run.iteration}"] = art.id
        bus.publish("report.stored", run.id, kind=kind, artifact_id=art.id,
                    iteration=run.iteration)
        return art.id

    def _persist_output_report(self, run: RunState, report: Any, markdown: str) -> str:
        """Store an Output Analysis Report from either a healthy or failed run."""
        run.output_report = report
        artifact_id = self._store_report(run, "output", markdown, "output-analysis")
        report.evidence.append({"kind": "artifact", "artifact_id": artifact_id,
                                "description": "Stored human-readable output report"})
        self.contexts[run.id].extras["output_report"] = report
        bus.publish("output.report_ready", run.id, report_id=report.id,
                    artifact_id=artifact_id, health=report.runtime.get("health"))
        return artifact_id

    def rollback_to(self, run: RunState, checkpoint_id: str,
                     reason: str = "manual rollback") -> RollbackResult:
        """Restore a workspace to an earlier checkpoint and record the outcome.

        The result is only ``ok`` when the restored tree was *verified* against
        the checkpoint manifest. A failed verification is reported as a failure,
        never as a successful rollback.
        """
        from ..store import get_project as _get_project

        ck = self.checkpoints.find(run.id, checkpoint_id)
        project = None
        ctx = self.contexts.get(run.id)
        if ctx is not None:
            project = ctx.project
        if project is None:
            # After a restart there is no in-memory context; the project record
            # and the durable checkpoint index are all a rollback needs.
            project = _get_project(run.project_id)

        if ck is None:
            result = RollbackResult(ok=False, verified=False, backend="none",
                                    checkpoint_id=checkpoint_id, run_id=run.id,
                                    reason="unknown checkpoint")
        elif project is None:
            result = RollbackResult(ok=False, verified=False, backend=ck.backend,
                                    checkpoint_id=checkpoint_id, run_id=run.id,
                                    reason="the project for this run no longer exists")
        elif mutation_freeze.is_frozen(run.id) and not self._is_terminal(run):
            result = RollbackResult(ok=False, verified=False, backend=ck.backend,
                                    checkpoint_id=checkpoint_id, run_id=run.id,
                                    reason="the run's workspace is frozen")
        else:
            created = [c.path for c in run.changes if c.action == "create"]
            result = self.checkpoints.rollback(
                Path(project.root), ck,
                helix_owned=self.checkpoints.is_helix_owned(run.project_id, project),
                run_id=run.id, removable=created)
            result.reason = f"{result.reason} ({reason})" if result.reason else reason
            if result.ok and self._is_terminal(run):
                # The stored verdict described the tree as it was when the run
                # finished. It no longer does, and must not read as proof.
                run.workspace_diverged = True
                run.notes.append(
                    f"Workspace rolled back to {checkpoint_id} after the run finished; "
                    "its verification evidence no longer describes the current files "
                    "(UNVERIFIED).")
        run.rollbacks.append({"checkpoint_id": checkpoint_id, "reason": reason,
                              "at": time.time(), **result.public()})
        # ``result.public()`` carries its own ``reason``; splatting it next to the
        # operator's reason raised ``TypeError`` on every rollback, so the
        # outcome is nested instead.
        bus.publish("run.rollback", run.id, result=result.public(), reason=reason,
                    user_id=run.owner_id, project_id=run.project_id)
        save_run(run)
        return result

    def project_busy(self, project_id: str) -> bool:
        """True while any run on this project is alive (queued, running, paused)."""
        for rid, t in self.tasks.items():
            run = self.runs.get(rid)
            if run is not None and run.project_id == project_id and not t.done() \
                    and not self._is_terminal(run):
                return True
        return any(r.project_id == project_id and not self._is_terminal(r)
                   and r.id in self.contexts for r in self.runs.values())

    async def _agent(self, run: RunState, capability: str, *,
                     max_attempts: int = 1, fallback_capability: str | None = None,
                     **extras: Any) -> AgentResult:
        """Dispatch one specialist through the central lifecycle ledger.

        Every invocation is recorded: which capability was selected, which agent
        performed it, prerequisites, attempts, retries, duration, failures and
        produced artifacts. An agent is only ever invoked inside this run's
        orchestration scope, so a specialist cannot start unrelated work.
        """
        self._check_cancelled(run, f"before:{capability}")
        ctx = self.contexts[run.id]
        ctx.extras.update(extras)
        lifecycle = AgentLifecycle(run)
        graph = TaskGraph(run.agent_tasks)
        allowed, reason = graph.prerequisite_status(
            capability, recovery=capability in RECOVERY_CAPABILITIES)
        if not allowed:
            # A blocked task is distinct from a task that ran and failed, and
            # from a task that legitimately had nothing to do.
            record = lifecycle.register(capability)
            record.status = "blocked"
            record.error = reason
            bus.publish("agent.blocked", run.id, capability=capability, reason=reason)
            save_run(run)
            return AgentResult(ok=False, error=reason,
                               summary=f"{capability} blocked: {reason}")
        record = lifecycle.register(capability, max_attempts=max_attempts)
        agent = registry.get(capability)
        # Hard execution-time ceiling (governance), enforced mid-iteration as
        # well as between iterations: autonomous mode does not exempt a run from
        # it. Raises LimitExceeded, which ends the run FAILED with the reason.
        elapsed = time.time() - self._started.get(run.id, time.time())
        governor.check_run_execution_time(elapsed, run.id)
        remaining = settings.governance.max_execution_seconds_per_run - elapsed
        agent_timeout = min(self.AGENT_TIMEOUT_S, max(5.0, remaining + 15.0))

        result: AgentResult | None = None
        started = time.time()
        attempt = 0
        while True:
            attempt += 1
            AgentLifecycle.start(record, agent.name)
            try:
                # The scope is copied into the worker thread by asyncio.to_thread.
                with orchestration_scope(run.id):
                    result = await asyncio.wait_for(
                        asyncio.to_thread(agent.run, ctx), timeout=agent_timeout)
                if result.ok:
                    break
                # Agent.run contains its own exception handling and returns a
                # failed result rather than raising. Such a result is a retry
                # candidate, not an automatic success.
            except RunCancelledError:
                raise
            except asyncio.TimeoutError:
                run.errors.append({"stage": run.phase.value, "agent": capability,
                                   "error": f"TimeoutError: agent exceeded "
                                            f"{int(agent_timeout)}s budget"})
                bus.publish("agent.timeout", run.id, agent=agent.name,
                            capability=capability, timeout_s=int(agent_timeout))
                mutation_freeze.freeze(run.id, f"agent '{capability}' timed out")
                cancellation_registry.token(run.id).cancel(
                    f"agent '{capability}' exceeded its time budget")
                save_run(run)
                raise AgentTimeoutError(
                    f"agent '{capability}' timed out after {int(agent_timeout)}s")
            except Exception as exc:
                result = AgentResult(ok=False, error=f"{type(exc).__name__}: {exc}")
                bus.publish("agent.error", run.id, agent=agent.name,
                            capability=capability, error=result.error)

            retry = AgentLifecycle.fail(record, result.error or "agent returned failure",
                                        duration_ms=int((time.time() - started) * 1000))
            if not retry or attempt >= record.max_attempts:
                break
            bus.publish("agent.retry", run.id, capability=capability, attempt=attempt + 1,
                        max_attempts=record.max_attempts)
            if fallback_capability and fallback_capability in registry.AGENTS:
                AgentLifecycle.reassign(record, fallback_capability)
                capability = fallback_capability
                agent = registry.get(capability)
                bus.publish("agent.reassigned", run.id, capability=capability,
                            previous=record.reassigned_from)

        assert result is not None
        duration = int((time.time() - started) * 1000)
        artifacts = [a.path for a in result.changes]
        if isinstance(result.data.get("report_id"), str):
            artifacts.append(result.data["report_id"])
        if result.ok:
            AgentLifecycle.succeed(record, result.summary, artifacts, duration)
            bus.publish("agent.lifecycle", run.id, capability=record.capability,
                        status="succeeded", task_id=record.id, attempts=record.attempts,
                        duration_ms=duration, artifacts=artifacts)
        else:
            bus.publish("agent.lifecycle", run.id, capability=record.capability,
                        status="failed", task_id=record.id, attempts=record.attempts,
                        error=result.error)
        self._check_cancelled(run, f"after:{capability}")
        if result.findings:
            self._merge_findings(run, result.findings)
        save_run(run)
        return result

    async def assign_capability(self, run: RunState, capability: str,
                                **extras: Any) -> AgentResult:
        """Select an agent by capability and dispatch it under lifecycle control."""
        if capability not in registry.AGENTS:
            return AgentResult(ok=False, error=f"unknown capability '{capability}'")
        graph = TaskGraph(run.agent_tasks)
        allowed, reason = graph.prerequisite_status(
            capability, recovery=capability in RECOVERY_CAPABILITIES)
        if not allowed:
            bus.publish("agent.blocked", run.id, capability=capability, reason=reason)
            return AgentResult(ok=False, error=reason)
        return await self._agent(run, capability, **extras)

    async def dispatch_ready(self, run: RunState, capabilities: list[str],
                             max_parallel: int = 1, **extras: Any) -> list[AgentResult]:
        """Run independent, workspace-safe capabilities with bounded concurrency.

        Mutating capabilities are always serialised; the default parallelism of
        one keeps ordering deterministic. Callers may raise it for read-only work.

        Status (BUG-038): not called by the production loop (``_drive`` runs a
        fixed phase sequence); it is an extension seam exercised by
        ``tests/test_codra_lifecycle.py``. Kept, not removed, on purpose.
        """
        results: list[AgentResult] = []
        mutations = [c for c in capabilities if c in
                     ("coding", "editing", "debugging")]
        reads = [c for c in capabilities if c not in mutations]
        for capability in mutations:
            results.append(await self.assign_capability(run, capability, **extras))
        if max_parallel <= 1:
            for capability in reads:
                results.append(await self.assign_capability(run, capability, **extras))
        else:
            semaphore = asyncio.Semaphore(max_parallel)

            async def one(cap: str) -> AgentResult:
                async with semaphore:
                    return await self.assign_capability(run, cap, **extras)

            results.extend(await asyncio.gather(*(one(c) for c in reads)))
        return results

    async def execute_task_graph(self, run: RunState) -> int:
        """Execute any remaining plan tasks in dependency order.

        Tasks already completed by the fixed phase sequence are not repeated.

        Status (BUG-038): not called by the production loop; plan tasks are
        informational there. Bounded: every round finishes at least one task,
        and the round count is additionally capped at the number of tasks.
        """
        graph = TaskGraph.from_plan(run)
        executed = 0
        rounds_left = len(graph.records) + 1
        while rounds_left > 0:
            rounds_left -= 1
            ready = [t for t in graph.ready() if t.capability not in
                     {r.capability for r in run.agent_tasks if r.status == "succeeded"}]
            if not ready:
                break
            for task in ready:
                self._check_cancelled(run, "task_graph")
                result = await self._agent(run, task.capability)
                task.status = "succeeded" if result.ok else "failed"
                task.error = result.error if not result.ok else None
                executed += 1
            if not graph.pending():
                break
        return executed

    def _merge_findings(self, run: RunState, findings: list[Any]) -> None:
        index = {(f.kind, f.component, f.title) for f in run.findings}
        for f in findings:
            if (f.kind, f.component, f.title) not in index:
                run.findings.append(f)
                index.add((f.kind, f.component, f.title))
                bus.publish("finding.raised", run.id, finding=f.model_dump(mode="json"))
            else:
                # Re-raised findings that were resolved are regressions, not
                # duplicates: flip them back so the policy cannot complete.
                for existing in run.findings:
                    if ((existing.kind, existing.component, existing.title) ==
                            (f.kind, f.component, f.title) and
                            existing.status == "resolved"):
                        existing.status = "regressed"
                        existing.iteration = f.iteration
                        bus.publish("finding.regressed", run.id,
                                    finding=existing.model_dump(mode="json"))
                        break

    async def _await_checkpoint(self, run: RunState, checkpoint: Checkpoint,
                                timeout: float = 900.0) -> str:
        run.checkpoints.append(checkpoint)
        run.status = RunStatus.PAUSED
        self._set_phase(run, Phase.AWAITING_APPROVAL, checkpoint.question)
        bus.publish("checkpoint.raised", run.id, checkpoint=checkpoint.model_dump(mode="json"))
        ev = asyncio.Event()
        self._approvals[run.id] = ev
        self._approval_loops[run.id] = asyncio.get_running_loop()
        try:
            # Polled in one-second slices rather than one long wait, so a
            # cancellation signal that is lost or arrives late still unblocks
            # the run promptly instead of parking it for the full timeout.
            waited = 0.0
            waiter = asyncio.ensure_future(ev.wait())
            try:
                # Polled in one-second slices rather than one long wait, so a
                # cancellation signal that is lost or arrives late still unblocks
                # the run promptly instead of parking it for the full timeout.
                while waited < timeout:
                    await asyncio.wait({waiter}, timeout=1.0,
                                       return_when=asyncio.FIRST_COMPLETED)
                    waited += 1.0
                    if self._is_cancelled(run):
                        checkpoint.answered = "cancelled"
                        break
                    if ev.is_set():
                        break
                else:
                    checkpoint.answered = "timeout"
            finally:
                # Never leave a pending wait behind: it would hold a reference to
                # the run's event object after the checkpoint is answered.
                waiter.cancel()
        finally:
            self._approvals.pop(run.id, None)
            self._approval_loops.pop(run.id, None)
        self._check_cancelled(run, "checkpoint")
        run.status = RunStatus.RUNNING
        return checkpoint.answered or "timeout"

    async def _run_and_observe(self, run: RunState, restart: bool) -> AgentResult:
        """Start the application, then observe, test and compare it.

        A failed runtime is still evidence: an Output Analysis Report is written
        from the execution result and process information, with every property
        that could not be observed listed explicitly. No browser artefacts are
        fabricated.
        """
        from ..analysis import build_output_report, render_output_markdown

        self._set_phase(run, Phase.RUN, "Starting the application")
        rt = await self._agent(run, "execution", restart=restart)
        if not rt.ok:
            failure = {
                "error": rt.error or "",
                "summary": rt.summary or "",
                "evidence": [rt.error or "execution agent returned failure",
                             *[str(line) for line in run.runtime.log_tail[-5:]]],
                "artifacts": [a.id for a in list_artifacts(run.id)][-10:],
            }
            out_report = build_output_report(run, failure=failure)
            self._persist_output_report(run, out_report, render_output_markdown(out_report))
            return rt

        self._set_phase(run, Phase.OBSERVE, "Observing the rendered application")
        obs = await self._agent(run, "browser_observation")
        if obs.ok:
            await self._agent(run, "visual_analysis")
        elif not run.observations:
            run.notes.append(
                "No browser observation available — verification will rely on "
                "structural and runtime evidence only.")
        self._set_phase(run, Phase.TEST, "Running tests against the live application")
        await self._agent(run, "testing")
        self._set_phase(run, Phase.COMPARE, "Comparing actual output with intent")
        if run.observations:
            await self._agent(run, "comparison")

        # Rebuilt from fresh evidence every iteration; never reused from a prior one.
        out_report = build_output_report(run)
        self._persist_output_report(run, out_report, render_output_markdown(out_report))
        return rt

    async def _run_missing_piece(self, run: RunState) -> MissingPieceReport | None:
        """Invoke the dedicated analyst and turn its verdict into actionable work."""
        result = await self.assign_capability(
            run, "missing_piece_analysis",
            reference_report=run.reference_report, output_report=run.output_report)
        if not result.ok:
            bus.publish("missing_piece.unavailable", run.id, error=result.error)
            return None
        report_obj = self.contexts[run.id].extras.get("missing_piece_report")
        report: MissingPieceReport | None
        if isinstance(report_obj, MissingPieceReport):
            report = report_obj
        elif isinstance(report_obj, dict):
            report = MissingPieceReport.model_validate(report_obj)
        else:
            report = None
        if report is None:
            return None

        run.missing_piece_reports.append(report)
        art_id = self._store_report(run, "missing_piece",
                                    result.data.get("markdown", ""), "missing-piece-analysis")
        report.evidence = [{"kind": "artifact", "artifact_id": art_id,
                            "description": "Stored human-readable missing-piece report"}]

        # Close the loop on earlier corrections using fresh evidence.
        resolved = {a.requirement_id for a in report.assessments if a.status == "SATISFIED"}
        for prior in run.corrections:
            if prior.requirement_id in resolved and not prior.accepted:
                prior.accepted = True
                prior.status = "verified"

        for assessment in report.assessments:
            if assessment.status == "SATISFIED":
                continue
            if assessment.status == "UNVERIFIABLE":
                # Recorded for transparency, but not dispatched as a repair: an
                # unmeasurable requirement cannot justify a blind file change.
                continue
            finding = Finding(
                kind="missing_piece", severity=assessment.severity,
                title=f"{assessment.requirement_id}: {assessment.description[:80]}",
                detail=(assessment.difference or assessment.status)[:600],
                component=None,
                expected=assessment.expected, actual=assessment.actual,
                evidence={"requirement_id": assessment.requirement_id,
                          "assessment_id": assessment.id, "status": assessment.status,
                          "reference_report_id": report.reference_report_id,
                          "output_report_id": report.output_report_id},
                fix_directive=assessment.recommended_correction,
                source="missing_piece", iteration=run.iteration)
            self._merge_findings(run, [finding])
            run.corrections.append(CorrectionAssignment(
                run_id=run.id, iteration=run.iteration,
                requirement_id=assessment.requirement_id,
                capability=assessment.recommended_capability or "editing",
                agent=registry.get(assessment.recommended_capability or "editing").name,
                reason=f"{assessment.status}: {assessment.difference[:200]}",
                status="assigned"))

        bus.publish("missing_piece.ready", run.id, report_id=report.id,
                    artifact_id=art_id, iteration=run.iteration,
                    summary=report.summary, unresolved=len(report.unresolved))
        save_run(run)
        return report

    async def _auto_rollback(self, run: RunState, pre: Any, spec_before: Any,
                             reasons: list[str]) -> bool:
        """Undo a repair that regressed the application. True only when verified.

        Helix's own state is restored together with the files: the in-memory spec
        returns to its pre-repair value, the repair is recorded against the
        findings it targeted (their attempt counts stay incremented, so the same
        fix is not retried forever), and the rollback itself is logged with the
        reasons. Nothing is reported as restored unless the content manifest
        matched afterwards.
        """
        self._check_cancelled(run, "before-rollback")
        if pre is None:
            return False
        why = "; ".join(reasons)
        self._set_phase(run, Phase.REPAIR, f"Rolling back a regressing repair: {why}")
        result = await asyncio.to_thread(
            self.rollback_to, run, pre.id, f"automatic: {why}")
        if not result.ok:
            bus.publish("run.rollback_failed", run.id, checkpoint_id=pre.id, reasons=reasons,
                        detail=result.reason, user_id=run.owner_id)
            return False
        if spec_before is not None:
            run.spec = spec_before
        run.auto_rollbacks += 1
        for f in run.findings:
            if f.status == "fixing":
                f.status = "open"
                f.detail = (f.detail.split(" | repair attempt")[0]
                            + f" | repair attempt {f.attempts} was rolled back ({why})")
        run.notes.append(f"Repair in iteration {run.iteration} regressed the application "
                         f"({why}); rolled back to the verified pre-repair state.")
        bus.publish("repair.rolled_back", run.id, iteration=run.iteration, reasons=reasons,
                    checkpoint_id=pre.id, user_id=run.owner_id)
        save_run(run)
        return True

    def _is_cancelled(self, run: RunState) -> bool:
        token = cancellation_registry.peek(run.id)
        return bool(run.cancel_requested or (token and token.cancelled))

    # ------------------------------------------------------------------ #
    # the main loop
    # ------------------------------------------------------------------ #
    # phase methods
    #
    # Extracted from _drive so each stage is independently readable and
    # testable. The completion gate in particular is a core invariant: it is now
    # a single method with a single decision, not one arm of a 300-line loop.
    # ------------------------------------------------------------------ #
    async def _plan(self, run: RunState) -> bool:
        """Understanding phase: read, analyse references, spec, plan.

        Returns False when a supervised run was stopped at the plan checkpoint.
        """
        self._set_phase(run, Phase.INTAKE, "Reading the request and workspace")
        await self._agent(run, "repo_intelligence")

        if run.reference_artifacts:
            self._set_phase(run, Phase.REFERENCE_ANALYSIS,
                            f"Analysing {len(run.reference_artifacts)} visual reference(s)")
            await self._agent(run, "reference_analysis")

        self._set_phase(run, Phase.REQUIREMENTS, "Extracting machine-actionable requirements")
        req = await self._agent(run, "requirements")
        if not req.ok:
            raise RuntimeError(f"requirement extraction failed: {req.error}")

        # A single evidence-backed Reference Analysis Report is produced in both
        # modes (in reference-free mode it is built from the text requirements).
        from ..analysis import build_reference_report, render_reference_markdown

        ref_report = build_reference_report(run)
        run.reference_report = ref_report
        ref_art = self._store_report(run, "reference",
                                     render_reference_markdown(ref_report), "reference-analysis")
        ref_report.evidence.append({"kind": "artifact", "artifact_id": ref_art,
                                    "description": "Stored human-readable reference report"})
        self.contexts[run.id].extras["reference_report"] = ref_report
        bus.publish("reference.report_ready", run.id, report_id=ref_report.id,
                    requirements=len(ref_report.requirements), artifact_id=ref_art)

        self._set_phase(run, Phase.ARCHITECTURE, "Composing the product specification")
        arch = await self._agent(run, "architecture")
        if not arch.ok:
            raise RuntimeError(f"architecture failed: {arch.error}")

        self._set_phase(run, Phase.PLANNING, "Planning the build")
        await self._agent(run, "planning")

        if run.mode == "supervised" and run.plan:
            answer = await self._await_checkpoint(run, Checkpoint(
                kind="plan_approval",
                question=(f"Approve the plan for “{run.plan.goal}”? "
                          f"{len(run.plan.tasks)} tasks, "
                          f"{len(run.spec.all_components()) if run.spec else 0} components."),
                options=["approve", "reject"],
                context={"plan": run.plan.model_dump(mode="json"),
                         "spec": run.spec.model_dump(mode="json") if run.spec else {}}))
            if answer == "reject":
                run.status = RunStatus.CANCELLED
                self._set_phase(run, Phase.CANCELLED, "Plan rejected by the user")
                return False
        return True

    async def _iterate(self, run: RunState, started: float) -> None:
        """The closed loop: build/repair, run, observe, test, compare, decide."""
        #: Evidence summary of the last evaluated state, for the regression
        #: guard. ``None`` until the first iteration has been evaluated.
        prev_snapshot: dict[str, Any] | None = None
        while True:
            run.iteration += 1
            self._check_cancelled(run)
            if time.time() - started > settings.budgets.max_wall_clock_s:
                run.notes.append("Wall-clock budget exhausted; stopping after this iteration.")
                bus.publish("budget.exhausted", run.id, kind="wall_clock")
                break

            bus.publish("iteration.started", run.id, iteration=run.iteration,
                        open_findings=len(run.open_findings()))

            # build or repair
            pre = None
            spec_before = None
            if run.iteration == 1:
                self._set_phase(run, Phase.IMPLEMENT, "Synthesising the application")
                code = await self._agent(run, "coding")
                if not code.ok:
                    raise RuntimeError(f"code synthesis failed: {code.error}")
            else:
                # Checkpoint before every repair so a repair that makes the
                # application worse can be undone to the last good state.
                open_before = len(run.open_findings())
                # Helix's own state must roll back together with the files:
                # the editor mutates the in-memory spec as well as the tree.
                spec_before = run.spec.model_copy(deep=True) if run.spec else None
                pre = self._checkpoint(
                    run, "pre-repair", phase=Phase.REPAIR.value,
                    agent="editing", reason=f"{open_before} open finding(s)")
                self._record_checkpoint(run, pre, "pre-repair")
                self._set_phase(run, Phase.REPAIR,
                                f"Repairing {open_before} finding(s)")
                await self._agent(run, "editing",
                                  max_attempts=settings.budgets.max_repair_attempts_per_finding)
                self._record_checkpoint(run, self._checkpoint(
                    run, "post-repair", phase=Phase.REPAIR.value, agent="editing",
                    model=(ctx_last_model(run) or ""),
                    reason=f"iteration {run.iteration} repair"),
                    "post-repair")

            # run it, observe it, test it, compare it
            rt = await self._run_and_observe(run, restart=(run.iteration == 1))

            # Regression guard: a repair that made the application worse is
            # undone, verified, and re-evaluated against fresh evidence.
            regression: list[str] = []
            if (pre is not None and prev_snapshot is not None
                    and settings.checkpoints.auto_rollback):
                if not rt.ok:
                    if prev_snapshot.get("healthy"):
                        regression = ["the application stopped serving after the repair"]
                else:
                    regression = policy.regression_between(
                        prev_snapshot, policy.quality_snapshot(run),
                        settings.checkpoints.regression_score_drop)
            if regression:
                restored = await self._auto_rollback(run, pre, spec_before, regression)
                if not restored:
                    run.last_policy_decision = "stop_rollback_failed"
                    run.last_policy_reason = ("A repair regressed the application and the "
                                              "rollback could not be verified; stopping.")
                    run.notes.append(run.last_policy_reason + " The workspace state is "
                                     "UNVERIFIED.")
                    bus.publish("policy.decision", run.id, decision="stop_rollback_failed",
                                reason=run.last_policy_reason, detail={},
                                iteration=run.iteration)
                    break
                # Re-verify the restored state rather than trusting that it
                # equals the old evidence.
                rt = await self._run_and_observe(run, restart=True)
                if run.auto_rollbacks >= settings.checkpoints.max_auto_rollbacks:
                    run.last_policy_decision = "stop_regression"
                    run.last_policy_reason = (
                        f"{run.auto_rollbacks} repair(s) in this run regressed the "
                        f"application and were rolled back; no further automated repair "
                        f"is permitted.")
                    run.notes.append(run.last_policy_reason)
                    bus.publish("policy.decision", run.id, decision="stop_regression",
                                reason=run.last_policy_reason, detail={},
                                iteration=run.iteration)
                    break
            elif not rt.ok:
                self._set_phase(run, Phase.FAILED if run.iteration >= run.max_iterations
                                else Phase.REPAIR, "Runtime failure — diagnosing")
                diagnostics = {
                    "stage": "runtime",
                    "evidence": " ".join([rt.error or "",
                                          *[str(x) for x in run.runtime.log_tail[-5:]]]).strip(),
                    "runtime_error": rt.error or "",
                    "runtime_status": run.runtime.model_dump(mode="json"),
                    "log_tail": [str(x) for x in run.runtime.log_tail[-10:]],
                    "artifacts": [a.id for a in list_artifacts(run.id)][-10:],
                }
                await self._agent(run, "debugging", **diagnostics)
                # Failure evidence must still flow through requirement analysis.
                await self._run_missing_piece(run)
                if run.iteration >= run.max_iterations:
                    run.status = RunStatus.FAILED
                    run.last_policy_decision = "fail"
                    run.last_policy_reason = (
                        f"Application never became healthy: {rt.error or 'unknown runtime failure'}")
                    bus.publish("policy.decision", run.id, decision="fail",
                                reason=run.last_policy_reason, detail={},
                                iteration=run.iteration)
                    self._set_phase(run, Phase.FAILED, "Application never became healthy")
                    break
                continue

            # requirement-by-requirement analysis before the completion decision
            await self._run_missing_piece(run)

            # decide
            self._set_phase(run, Phase.EVALUATE,
                            "Evaluating whether another iteration is needed")
            outcome = policy.evaluate(run)
            prev_snapshot = policy.quality_snapshot(run)
            run.last_policy_decision = outcome.decision
            run.last_policy_reason = outcome.reason
            bus.publish("policy.decision", run.id, decision=outcome.decision,
                        reason=outcome.reason, detail=outcome.detail,
                        iteration=run.iteration)
            run.timeline.append({"phase": "decision", "iteration": run.iteration,
                                 "at": time.time(),
                                 "note": f"{outcome.decision}: {outcome.reason}"})
            save_run(run)

            if outcome.decision == "complete":
                break
            if outcome.decision == "checkpoint":
                answer = await self._await_checkpoint(run, Checkpoint(
                    kind="iteration_limit",
                    question=(f"Iteration budget reached with {len(run.open_findings())} "
                              f"open finding(s). Grant 2 more iterations?"),
                    options=["approve", "reject"],
                    context={"policy": outcome.detail}))
                if answer == "approve":
                    run.max_iterations += 2
                    continue
                run.notes.append(f"Budget extension declined ({answer}); stopping.")
                break
            if outcome.decision.startswith("stop") or outcome.decision == "fail":
                run.notes.append(outcome.reason)
                break

    async def _verify_and_gate(self, run: RunState) -> None:
        """Verify, then decide the run's terminal status.

        The quality gate is the product's central promise, so it lives alone in
        one method with one decision:

        COMPLETED requires *all* of — policy said complete, verifier said
        verified/partial, zero failing tests, healthy runtime, no open
        blocker/major. Anything else is FAILED with the reason recorded. Never
        COMPLETED with red signals, never success-by-verifier-alone.
        """
        self._check_cancelled(run, "before-verify")
        self._set_phase(run, Phase.VERIFY,
                        "Verifying the result against the acceptance criteria")
        await self._agent(run, "verification")
        # Verified content is a checkpoint: it is the state a failed repair
        # should return to.
        self._record_checkpoint(run, self._checkpoint(
            run, "verified", phase=Phase.VERIFY.value, agent="verification",
            reason=f"iteration {run.iteration} verification"), "verified")

        self._set_phase(run, Phase.REPORT, "Publishing the evidence report")
        gate_reasons = self._gate_reasons(run)
        gate_ok = not gate_reasons
        if gate_reasons:
            run.notes.append("Quality gate refused COMPLETED (full verification): "
                             + ", ".join(gate_reasons))
        state, explanation = self._classify_verification(run, gate_ok)
        run.verification_state, run.verification_explanation = state, explanation
        run.notes.append(f"Verification state: {state} — {explanation}")
        # COMPLETED for full verification, and for PARTIALLY_VERIFIED runs whose
        # only gap is evidence that could not be gathered (no browser): every
        # check that *could* run passed. The state is always reported alongside,
        # so partial verification is never presented as full verification.
        proposed = "completed" if state in ("VERIFIED", "PARTIALLY_VERIFIED") else "failed"
        # One terminal transition per run, arbitrated deterministically. A
        # cancellation requested while this decision was being made wins, so a
        # cancelled run can never be reported as completed.
        with self._state_lock:
            verdict = terminal_guard.finalize(
                run.id, proposed, cancel_requested=bool(run.cancel_requested))
            run.status = RunStatus(verdict.status)
        if not verdict.applied and verdict.status != proposed:
            run.notes.append(f"Terminal state arbitration: {verdict.reason}")
        self._set_phase(run, Phase.DONE if run.status == RunStatus.COMPLETED
                        else (Phase.CANCELLED if run.status == RunStatus.CANCELLED
                              else Phase.FAILED),
                        run.verification.summary if run.verification else "")

    @staticmethod
    def _classify_verification(run: RunState, gate_ok: bool) -> tuple[str, str]:
        """Pure: map the run's evidence to VERIFIED / PARTIALLY_VERIFIED / FAILED / BLOCKED.

        * VERIFIED — the full completion gate passed with a rendered-DOM
          observation and a ``verified`` verdict.
        * PARTIALLY_VERIFIED — every check that could run passed, but some
          evidence was unavailable (no browser, or the verifier said
          ``partial``). A missing browser alone never yields FAILED (BUG-011).
        * FAILED — real negative evidence: failing tests, unhealthy runtime,
          open blocker/major findings, or requirements MISSING/INCORRECT.
        * BLOCKED — no verification evidence could be gathered at all.
        """
        obs = run.latest_observation()
        dom_observed = bool(obs is not None and not obs.error)
        tests = run.tests[-1] if run.tests else None
        verdict = run.verification.verdict if run.verification else None
        if gate_ok:
            if dom_observed and verdict == "verified":
                return "VERIFIED", "All completion conditions passed with rendered-page evidence."
            gaps = []
            if not dom_observed:
                gaps.append("no browser observation (rendering not verified)")
            if verdict != "verified":
                gaps.append(f"verifier verdict '{verdict}'")
            return "PARTIALLY_VERIFIED", "Completion gate passed; " + "; ".join(gaps) + "."
        if tests is None and not dom_observed:
            return "BLOCKED", "No tests ran and no browser observation was available."
        if run.runtime.health != "healthy":
            return "FAILED", f"The application runtime is '{run.runtime.health}'."
        if tests is None or tests.failed > 0:
            return "FAILED", f"{tests.failed if tests else 'no'} test(s) failed."
        open_f = run.open_findings()
        serious = [f for f in open_f if f.severity in ("blocker", "major")]
        if serious:
            return "FAILED", f"{len(serious)} open blocker/major finding(s)."
        if verdict not in ("verified", "partial"):
            return "FAILED", f"Verifier verdict is '{verdict or 'none'}'."
        if run.last_policy_decision in ("fail", "stop_unfixable"):
            return "FAILED", f"Policy decision '{run.last_policy_decision}'."
        report = run.missing_piece_reports[-1] if run.missing_piece_reports else None
        negative = [a for a in (report.assessments if report else [])
                    if a.status in ("MISSING", "INCORRECT", "PARTIALLY_SATISFIED")
                    and a.severity in ("blocker", "major")]
        if negative:
            return "FAILED", f"{len(negative)} critical requirement(s) missing or incorrect."
        if dom_observed:
            # With a real observation, an unmet gate is a real shortfall.
            return "FAILED", "Rendered-page evidence did not meet the completion gate."
        unverifiable = [a for a in (report.assessments if report else [])
                        if a.status == "UNVERIFIABLE"]
        return ("PARTIALLY_VERIFIED",
                f"Runtime healthy and {tests.passed} test(s) passed via static analysis; "
                f"{len(unverifiable)} requirement(s) could not be verified because no "
                "browser observation was available (install Chromium for Playwright to "
                "verify rendering).")

    @staticmethod
    def _quality_gate(run: RunState) -> bool:
        """The completion gate: a pure predicate over the run's evidence.

        Pure on purpose. It decides and it explains, but it does not mutate the
        run: a decision predicate that writes to its own input is one that can
        disagree with itself if it is ever consulted twice. The caller records
        the refusal reason.
        """
        return not Orchestrator._gate_reasons(run)

    @staticmethod
    def _gate_reasons(run: RunState) -> list[str]:
        """Every reason the gate refuses COMPLETED (empty when it allows it)."""
        tests = run.tests[-1] if run.tests else None
        open_f = run.open_findings()
        blockers = [f for f in open_f if f.severity == "blocker"]
        majors = [f for f in open_f if f.severity == "major"]
        critical_requirements = (run.missing_piece_reports[-1].critical_unresolved()
                                 if run.missing_piece_reports else [])
        if (run.last_policy_decision == "complete"
                and run.verification is not None
                and run.verification.verdict in ("verified", "partial")
                and tests is not None and tests.failed == 0
                and run.runtime.health == "healthy"
                and not blockers and not majors
                and not critical_requirements):
            return []
        reasons = []
        if run.last_policy_decision != "complete":
            reasons.append(f"policy={run.last_policy_decision or 'none'}")
        if not (run.verification and run.verification.verdict in ("verified", "partial")):
            reasons.append(f"verdict={run.verification.verdict if run.verification else 'none'}")
        if not (tests is not None and tests.failed == 0):
            reasons.append(f"tests_failed={tests.failed if tests else 'none'}")
        if run.runtime.health != "healthy":
            reasons.append(f"runtime={run.runtime.health}")
        if blockers or majors:
            reasons.append(f"open_blockers={len(blockers)}/majors={len(majors)}")
        if critical_requirements:
            reasons.append(f"unresolved_critical_requirements={len(critical_requirements)}")
        return reasons

    # ------------------------------------------------------------------ #
    async def _drive(self, run_id: str) -> None:
        run = self.runs[run_id]
        ctx = self.contexts[run_id]
        started = time.time()
        self._started[run_id] = started
        run.status = RunStatus.RUNNING
        bus.publish("run.started", run.id, project_id=run.project_id)

        try:
            # A run cancelled before it ever started must not even take its
            # baseline checkpoint.
            self._check_cancelled(run, "start")
            # Baseline: a restorable point before anything is touched, so a
            # rollback always has somewhere valid to go back to.
            self._record_checkpoint(run, self._checkpoint(run, "baseline",
                                                          phase=Phase.INTAKE.value,
                                                          reason="run start"),
                                    "baseline")

            if not await self._plan(run):
                return          # supervised run stopped at the plan checkpoint

            # ---------------- closed loop -------------------------------- #
            await self._iterate(run, started)

            # ---------------- verification ------------------------------- #
            await self._verify_and_gate(run)

        except RunCancelledError:
            # The one unambiguous outcome for a cancelled run. Never COMPLETED,
            # never FAILED — the failure that led here is already recorded on the
            # run as history.
            self._finalize_cancelled(run, run.cancel_reason or "cancelled")
        except RunCancelled:
            self._finalize_cancelled(run, "cancelled")
        except (asyncio.CancelledError, GeneratorExit) as exc:
            # The drive task was cancelled. Either the operator asked for it
            # (``request_cancel`` already recorded *their* reason and must keep
            # it) or the platform is shutting down / draining. Persist CANCELLED
            # in both cases, never a stale RUNNING (CancelledError is a
            # BaseException, so a plain ``except Exception`` misses it).
            operator_initiated = bool(run.cancel_requested)
            if not operator_initiated:
                run.cancel_requested = True
                run.cancel_reason = "cancelled by shutdown"
                run.cancelled_at = time.time()
            self._finalize_cancelled(run, run.cancel_reason or "cancelled by shutdown",
                                     swallow_errors=True)
            shutting_down = (not self.accepting
                             or "shutdown" in (run.cancel_reason or ""))
            if isinstance(exc, GeneratorExit) or shutting_down or not operator_initiated:
                raise
            # An operator cancellation that this very task was told about is
            # fully handled: the run is CANCELLED and persisted, so the task ends
            # normally instead of propagating a cancellation nobody is waiting on.
        except Exception as exc:
            run.errors.append({"stage": run.phase.value, "error": f"{type(exc).__name__}: {exc}"})
            bus.publish("run.error", run.id, phase=run.phase.value,
                        error=f"{type(exc).__name__}: {exc}")
            with self._state_lock:
                verdict = terminal_guard.finalize(
                    run.id, "failed", cancel_requested=bool(run.cancel_requested))
                run.status = RunStatus(verdict.status)
            try:
                self._set_phase(run, Phase.FAILED if run.status == RunStatus.FAILED
                                else Phase.CANCELLED,
                                f"{type(exc).__name__}: {exc}")
            except Exception:
                run.phase = Phase.FAILED if run.status == RunStatus.FAILED else Phase.CANCELLED
                save_run(run)
        finally:
            run.finished_at = time.time()
            run.updated_at = run.finished_at
            # The workspace stays frozen for this run id *permanently*: a worker
            # thread that could not be interrupted (a model call, a browser
            # call) may outlive the run, and "the run is over" must mean it can
            # never write again. Unfreezing here let such a thread land writes
            # into a finished run's workspace.
            mutation_freeze.freeze(run.id, "run finished")
            self._cancelled.discard(run.id)
            self._started.pop(run.id, None)
            save_run(run)
            self._touch_project(run)
            governor.release_run(self._owners.get(run.id, ""), run.id)
            cancellation_registry.release(run.id)
            terminal_guard.release(run.id)
            self._torn_down.discard(run.id)
            bus.publish("run.finished", run.id, status=run.status.value, phase=run.phase.value,
                        iterations=run.iteration,
                        verdict=run.verification.verdict if run.verification else None,
                        verification_state=run.verification_state,
                        user_id=run.owner_id,
                        cancel_reason=run.cancel_reason,
                        duration_s=round((run.finished_at - (run.created_at or run.finished_at)), 1))

    def _touch_project(self, run: RunState) -> None:
        """Record ``last_run_id`` on the *current* project row, if it still exists.

        Saving the stale in-memory project object back (as this used to) both
        clobbered concurrent edits and resurrected a project deleted while its
        run was still unwinding.
        """
        try:
            from ..store import get_project as _get_project

            current = _get_project(run.project_id)
            if current is None:
                return
            current.last_run_id = run.id
            current.updated_at = time.time()
            save_project(current)
        except Exception:
            pass

    def _finalize_cancelled(self, run: RunState, reason: str,
                            swallow_errors: bool = False) -> None:
        """Record CANCELLED through the same arbitration as every other outcome."""
        with self._state_lock:
            verdict = terminal_guard.finalize(run.id, "cancelled", cancel_requested=True)
            # The guard decides: a run that legitimately finished first keeps its
            # state, and this late request records nothing against it.
            run.status = RunStatus(verdict.status)
        if verdict.status != "cancelled":
            run.notes.append(f"Terminal state arbitration: {verdict.reason}")
            return
        run.cancel_requested = True
        run.cancel_reason = reason
        run.cancelled_at = time.time()
        if not verdict.applied:
            run.notes.append(f"Terminal state arbitration: {verdict.reason}")
        # Stamp the end of the run here as well as in _drive's finally block:
        # shutdown is a safety net for a run whose unwind may never reach that
        # block, and a finished run with no end time is not inspectable.
        if run.finished_at is None:
            run.finished_at = time.time()
            run.updated_at = run.finished_at
        try:
            self._set_phase(run, Phase.CANCELLED, f"Cancelled: {reason}")
        except Exception:
            if not swallow_errors:
                raise
            run.phase = Phase.CANCELLED
            save_run(run)

    # ------------------------------------------------------------------ #
    def snapshot(self, run_id: str) -> RunState | None:
        return self.runs.get(run_id)

    def shutdown(self) -> dict[str, Any]:
        """Graceful shutdown.

        Order matters and is deliberate:

        1. stop accepting new work (runs are cancelled, not started);
        2. signal every running run so it records ``CANCELLED`` rather than
           staying ``RUNNING`` across the restart;
        3. tear down subprocesses and close browser sessions;
        4. persist state and release locks, tokens and governance counters.

        A restart therefore never leaves a run permanently ``RUNNING``, and the
        existing startup reconciliation stays valid for the crash case.
        """
        report: dict[str, Any] = {"cancelled": [], "runtimes_stopped": 0,
                                  "browser_sessions": 0, "tasks_pending": 0}
        # 1. Stop accepting work *first*: readiness flips to not-ready and
        #    ``create_run`` refuses, so nothing new can slip in while draining.
        self.accepting = False
        cfg = settings.shutdown
        running = [(rid, t) for rid, t in self.tasks.items() if not t.done()]
        report["tasks_pending"] = len(running)
        if cfg.cancel_running_runs:
            for rid, _t in running:
                try:
                    if self.cancel(rid, "cancelled by shutdown"):
                        report["cancelled"].append(rid)
                except Exception:
                    pass
        for rid, _t in running:
            try:
                self._teardown(rid, "shutdown")
            except Exception:
                pass
        # Cancelling the drive task is what actually stops the run: cooperative
        # cancellation unwinds at the next checkpoint, and task cancellation
        # makes that prompt even if the run is between phases.
        for rid, t in running:
            if not t.done():
                try:
                    t.cancel()
                except Exception:
                    pass
        if cfg.stop_runtimes:
            try:
                report["runtimes_stopped"] = len(runtime_manager.apps)
                runtime_manager.stop_all()
            except Exception:
                pass
        try:
            sessions = browser.request_close_all("shutdown")
            report["browser_sessions"] = sessions
            browser.reset_close_requests()
        except Exception:
            pass
        for rid, t in running:
            try:
                run = self.runs.get(rid)
                if run is not None and run.status not in (
                        RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED):
                    # Belt and braces: if the task unwound in an unexpected way,
                    # never persist a non-terminal status.
                    self._finalize_cancelled(run, "cancelled by shutdown",
                                             swallow_errors=True)
                elif run is not None:
                    save_run(run)
            except Exception:
                pass
        mutation_freeze.clear()
        info("shutdown.complete", **report)
        bus.publish("platform.shutdown", None, **report)
        return report


def ctx_last_model(run: RunState) -> str | None:
    """The model behind the most recent agent activity, for attribution."""
    for act in reversed(run.activities):
        if act.model_id:
            return act.model_id
    return None


orchestrator = Orchestrator()
