"""Per-run cancellation: guarantees, races and regressions.

The invariants under test:

* a cancelled run's final status is exactly ``CANCELLED`` â€” never RUNNING,
  COMPLETED or FAILED;
* a cancelled run stops mutating its workspace, even from a thread that could
  not be interrupted;
* a completion arriving after a cancellation cannot resurrect the run;
* a cancellation arriving after a legitimate completion cannot corrupt it;
* cancellation propagates into subprocesses and browser sessions.
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from helix import store
from helix.agents.base import Agent, AgentContext, AgentResult
from helix.cancellation import (CancellationToken, MutationFreeze, RunCancelledError,
                                TerminalStateGuard, registry as cancel_registry,
                                mutations as mutation_freeze, terminal_guard)
from helix.execution import commands
from helix.orchestrator.engine import Orchestrator
from helix.schemas import Phase, Project, RunState, RunStatus
from helix.workspace.fs import Workspace


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _clean_cancellation():
    """Every test starts from clean cancellation, governance and rate-limit state."""
    from helix.governance import governor
    from helix.ratelimit import limiter

    cancel_registry.release_all()
    terminal_guard.reset()
    mutation_freeze.clear()
    governor.reset()
    limiter.reset()
    yield
    cancel_registry.release_all()
    terminal_guard.reset()
    mutation_freeze.clear()
    governor.reset()
    limiter.reset()


def _project(tmp_path) -> Project:
    p = Project(name="Cancel Project", slug="cancel-project",
                root=str(tmp_path / "cancel-project"), owner_id="usr_tester")
    (tmp_path / "cancel-project").mkdir(parents=True, exist_ok=True)
    store.save_project(p)
    return p


class _SlowAgent(Agent):
    """Blocks until cancelled, then raises. Models a long inference."""

    name = "Slow"
    capability = "slow"

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.finished = threading.Event()
        self.mutations = 0

    def execute(self, ctx: AgentContext) -> AgentResult:
        self.entered.set()
        deadline = time.time() + 30
        while time.time() < deadline:
            ctx.check_cancelled("slow-agent")
            if ctx.sleep(0.02):
                break
            # A real agent writes files; prove a cancelled run cannot.
            try:
                ctx.ws.write(f"tick-{self.mutations}.html", "<p>x</p>")
                self.mutations += 1
            except RunCancelledError:
                break
        self.finished.set()
        ctx.check_cancelled("slow-agent-end")
        return AgentResult(ok=True, summary="done")


class _UncancellableAgent(Agent):
    """Ignores cancellation entirely: the hostile case a thread-safety hole needs."""

    name = "Stubborn"
    capability = "stubborn"

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.write_attempts = 0
        self.write_refusals = 0

    def execute(self, ctx: AgentContext) -> AgentResult:
        self.entered.set()
        self.release.wait(timeout=20)
        try:
            ctx.ws.write("stubborn.html", "<p>should not land</p>")
            self.write_attempts += 1
        except RunCancelledError:
            self.write_refusals += 1
        return AgentResult(ok=True, summary="stubborn done")


# --------------------------------------------------------------------------- #
# token semantics
# --------------------------------------------------------------------------- #
def test_token_cancel_is_idempotent_and_records_a_reason():
    tok = CancellationToken(run_id="run_x")
    assert not tok.cancelled
    assert tok.cancel("operator stopped it") is True
    assert tok.cancelled
    assert tok.reason == "operator stopped it"
    # A second cancel changes nothing and reports that it was not the first.
    assert tok.cancel("something else") is False
    assert tok.reason == "operator stopped it"


def test_cancel_hooks_run_once_outside_the_lock():
    calls: list[str] = []
    tok = CancellationToken(run_id="run_y")
    tok.on_cancel(lambda reason: calls.append(reason))
    tok.cancel("stop")
    tok.cancel("stop again")
    assert calls == ["stop"]


def test_hook_registered_after_cancellation_fires_immediately():
    """A teardown registered late must still happen."""
    calls: list[str] = []
    tok = CancellationToken(run_id="run_z")
    tok.cancel("already stopped")
    tok.on_cancel(lambda reason: calls.append(reason))
    assert calls == ["already stopped"]


def test_sleep_is_interrupted_by_cancellation():
    tok = CancellationToken(run_id="run_s")
    threading.Timer(0.05, tok.cancel, args=("stop",)).start()
    started = time.time()
    assert tok.sleep(5.0) is True
    assert time.time() - started < 2.0


def test_raise_if_cancelled_counts_observations():
    tok = CancellationToken(run_id="run_c")
    for _ in range(3):
        tok.raise_if_cancelled("x")
    assert tok.checks == 3
    tok.cancel("stop")
    with pytest.raises(RunCancelledError):
        tok.raise_if_cancelled("y")


# --------------------------------------------------------------------------- #
# mutation freeze â€” the "cancelled means stopped" guarantee
# --------------------------------------------------------------------------- #
def test_frozen_workspace_refuses_every_mutation(tmp_path):
    ws = Workspace(tmp_path / "p", run_id="run_frozen")
    ws.write("index.html", "<p>before</p>")
    mutation_freeze.freeze("run_frozen", "cancelled")
    with pytest.raises(RunCancelledError):
        ws.write("index.html", "<p>after</p>")
    with pytest.raises(RunCancelledError):
        ws.delete("index.html")
    with pytest.raises(RunCancelledError):
        ws.write_bytes("x.txt", b"data")
    # The file on disk is untouched.
    assert (tmp_path / "p" / "index.html").read_text() == "<p>before</p>"


def test_unfrozen_workspace_writes_again(tmp_path):
    ws = Workspace(tmp_path / "p2", run_id="run_free")
    mutation_freeze.freeze("run_free", "cancelled")
    with pytest.raises(RunCancelledError):
        ws.write("a.html", "x")
    mutation_freeze.unfreeze("run_free")
    ws.write("a.html", "y")
    assert (tmp_path / "p2" / "a.html").read_text() == "y"


def test_freeze_is_scoped_to_one_run(tmp_path):
    """Cancelling one run must not freeze an unrelated run's workspace."""
    frozen = Workspace(tmp_path / "a", run_id="run_a")
    other = Workspace(tmp_path / "b", run_id="run_b")
    mutation_freeze.freeze("run_a", "cancelled")
    other.write("index.html", "ok")
    with pytest.raises(RunCancelledError):
        frozen.write("index.html", "no")


# --------------------------------------------------------------------------- #
# terminal state arbitration
# --------------------------------------------------------------------------- #
def test_first_terminal_transition_wins():
    guard = TerminalStateGuard()
    assert guard.finalize("r", "completed").applied is True
    second = guard.finalize("r", "completed")
    assert second.applied is False
    assert guard.final_status("r") == "completed"


def test_cancellation_wins_over_an_in_flight_completion():
    """A completion arriving after cancellation must not resurrect the run."""
    guard = TerminalStateGuard()
    decision = guard.finalize("r", "completed", cancel_requested=True)
    assert decision.applied is True
    assert decision.status == "cancelled"
    assert guard.final_status("r") == "cancelled"


def test_late_cancellation_cannot_corrupt_a_completed_run():
    guard = TerminalStateGuard()
    assert guard.finalize("r", "completed").status == "completed"
    late = guard.finalize("r", "cancelled", cancel_requested=True)
    assert late.applied is False
    assert late.status == "completed"
    assert "already finished" in late.reason


def test_cancelled_state_is_final():
    guard = TerminalStateGuard()
    assert guard.finalize("r", "cancelled").status == "cancelled"
    for status in ("completed", "failed", "cancelled"):
        decision = guard.finalize("r", status)
        assert decision.applied is False
        assert guard.final_status("r") == "cancelled"


def test_guard_admits_exactly_one_terminal_transition_under_contention():
    """Racing completions, failures and cancellations must converge on one winner.

    Which state wins depends on who arrives first â€” that is the honest outcome â€”
    but there is never a second winner, and the recorded state always matches the
    decision that was applied.
    """
    for _attempt in range(25):
        guard = TerminalStateGuard()
        results: list[tuple[bool, str]] = []
        lock = threading.Lock()

        def attempt(status: str, cancel: bool) -> None:
            d = guard.finalize("race", status, cancel_requested=cancel)
            with lock:
                results.append((d.applied, d.status))

        threads = [threading.Thread(target=attempt, args=pair) for pair in [
            ("completed", False), ("completed", False), ("cancelled", True),
            ("failed", False), ("cancelled", True)]]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        applied = [r for r in results if r[0]]
        assert len(applied) == 1, results
        final = guard.final_status("race")
        assert final in ("completed", "failed", "cancelled")
        assert final == applied[0][1]
        # Every later caller was told the truth about why it was refused.
        for was_applied, reported in results:
            if not was_applied:
                assert reported == final


def test_cancellation_requested_before_completion_always_wins_the_race():
    """Ordering-independent form of the precedence rule: whoever asks second
    loses, as long as cancellation was requested first."""
    guard = TerminalStateGuard()
    # Cancellation is signalled (token set) before the completion attempt.
    decision = guard.finalize("r2", "completed", cancel_requested=True)
    assert decision.status == "cancelled"
    assert guard.final_status("r2") == "cancelled"
    # And a completion that had already been recorded is never rewritten.
    guard2 = TerminalStateGuard()
    guard2.finalize("r3", "completed")
    assert guard2.finalize("r3", "cancelled", cancel_requested=True).status == "completed"


# --------------------------------------------------------------------------- #
# subprocess termination
# --------------------------------------------------------------------------- #
def _exec_dir(name: str):
    """A working directory the command allowlist will accept.

    ``commands.validate`` requires the cwd to live inside WORKSPACES_DIR, which
    is a deliberate rule â€” the test must obey it rather than bypass it.
    """
    from helix.config import WORKSPACES_DIR

    d = WORKSPACES_DIR / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_cancelled_subprocess_is_actually_killed():
    """The child must be gone, not merely reported as cancelled."""
    workdir = _exec_dir("cancel-proc")
    pidfile = workdir / "child.pid"
    if pidfile.exists():
        pidfile.unlink()
    script = ("import os,time,pathlib\n"
              "pathlib.Path('child.pid').write_text(str(os.getpid()))\n"
              "time.sleep(120)\n")
    cancel = threading.Event()
    threading.Timer(0.8, cancel.set).start()
    started = time.time()
    res = commands.run(f'python -c "{script}"', workdir, timeout=60, cancel=cancel)
    elapsed = time.time() - started
    assert res.refused is None, res.refused
    assert res.cancelled is True
    assert res.exit_code == 130
    assert not res.ok
    # It returned promptly rather than waiting out the 120 s sleep.
    assert elapsed < 30, f"cancellation did not terminate the child ({elapsed:.1f}s)"
    # And the child really is dead: its pid no longer exists.
    pid = int(pidfile.read_text().strip())
    assert not _pid_alive(pid), f"child process {pid} survived cancellation"


def _pid_alive(pid: int) -> bool:
    """Platform-independent liveness probe for a pid we spawned ourselves."""
    import os
    import subprocess
    if os.name == "nt":
        res = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"],
                             capture_output=True, text=True, timeout=15)
        return str(pid) in res.stdout and "no tasks" not in res.stdout.lower()
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_uncancelled_subprocess_still_reports_stdout_and_stderr():
    workdir = _exec_dir("ok-proc")
    res = commands.run("python -c \"import sys;print('out');sys.stderr.write('err')\"",
                       workdir, timeout=30)
    assert res.refused is None, res.refused
    assert res.ok
    assert "out" in res.stdout
    assert "err" in res.stderr
    assert res.cancelled is False


def test_subprocess_timeout_is_reported_as_a_timeout_not_a_cancellation():
    workdir = _exec_dir("timeout-proc")
    res = commands.run("python -c \"import time;time.sleep(30)\"", workdir, timeout=2)
    assert res.timed_out is True
    assert res.cancelled is False
    assert res.exit_code == 124


# --------------------------------------------------------------------------- #
# orchestrator integration
# --------------------------------------------------------------------------- #
def _orchestrator_with(tmp_path, agent: Agent) -> tuple[Orchestrator, RunState, Project]:
    """An orchestrator whose *first* agent blocks, so cancellation can land mid-flight."""
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "build a thing", [], mode="autonomous",
                          max_iterations=2, user_id="usr_tester")
    from helix.agents import registry
    # Replace the real repo_intelligence agent with the blocking one, restoring
    # the registry afterwards so no other test sees it.
    registry.AGENTS["repo_intelligence"] = agent
    orch.contexts[run.id].cancel_token = cancel_registry.token(run.id)
    orch._restore_registry = {k: registry.AGENTS[k] for k in registry.AGENTS}
    return orch, run, project


def _restore_registry() -> None:
    from helix.agents import registry
    from helix.agents.engineering import RepoAnalyst

    registry.AGENTS["repo_intelligence"] = RepoAnalyst()


def test_cancel_mid_agent_finishes_as_cancelled(tmp_path):
    agent = _SlowAgent()
    orch, run, _project = _orchestrator_with(tmp_path, agent)

    async def scenario() -> None:
        task = asyncio.create_task(orch._drive(run.id))
        # Wait on the event *without blocking the loop*: the agent runs on a
        # worker thread and can only be scheduled if the loop keeps turning.
        started = await asyncio.to_thread(agent.entered.wait, 10)
        assert started, "the blocking agent never started"
        assert orch.cancel(run.id, "operator cancelled") is True
        await asyncio.wait_for(task, timeout=30)

    try:
        asyncio.run(scenario())
    finally:
        _restore_registry()
    assert run.status == RunStatus.CANCELLED
    assert run.phase == Phase.CANCELLED
    assert run.finished_at is not None
    assert agent.finished.is_set(), "the worker must actually have unwound"


def test_cancellation_prevents_further_workspace_mutation(tmp_path):
    """The core no-false-cancellation guarantee."""
    agent = _SlowAgent()
    orch, run, _project = _orchestrator_with(tmp_path, agent)

    async def scenario() -> None:
        task = asyncio.create_task(orch._drive(run.id))
        assert await asyncio.to_thread(agent.entered.wait, 10)
        await asyncio.sleep(0.15)
        orch.cancel(run.id, "stop")
        await asyncio.wait_for(task, timeout=30)
        # Snapshot the tree the instant cancellation completed.
        root = tmp_path / "cancel-project"
        after_cancel = {p.name for p in root.glob("*.html")}
        # Let any surviving worker keep trying for a while.
        await asyncio.sleep(0.8)
        after_wait = {p.name for p in root.glob("*.html")}
        assert after_cancel == after_wait, "workspace changed after cancellation"

    try:
        asyncio.run(scenario())
    finally:
        _restore_registry()
    assert run.status == RunStatus.CANCELLED


def test_uninterruptible_thread_cannot_mutate_after_cancellation(tmp_path):
    """A thread that ignores cancellation is still stopped by the freeze."""
    agent = _UncancellableAgent()
    orch, run, _project = _orchestrator_with(tmp_path, agent)

    async def scenario() -> None:
        task = asyncio.create_task(orch._drive(run.id))
        assert await asyncio.to_thread(agent.entered.wait, 10)
        orch.cancel(run.id, "stop")
        agent.release.set()   # let the hostile agent run to completion
        await asyncio.wait_for(task, timeout=30)

    try:
        asyncio.run(scenario())
    finally:
        _restore_registry()
    assert agent.write_attempts == 0
    assert agent.write_refusals == 1
    assert run.status == RunStatus.CANCELLED
    assert not (tmp_path / "cancel-project" / "stubborn.html").exists()


def test_cancel_after_completion_is_rejected_and_does_not_change_status(tmp_path):
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "quick", [], max_iterations=1, user_id="usr_tester")
    run.status = RunStatus.COMPLETED
    assert orch.cancel(run.id, "too late") is False
    assert run.status == RunStatus.COMPLETED


def test_cancel_is_refused_for_an_unknown_run():
    orch = Orchestrator()
    assert orch.cancel("run_does_not_exist") is False


def test_cancel_twice_reports_only_the_first(tmp_path):
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "twice", [], max_iterations=1, user_id="usr_tester")
    assert orch.cancel(run.id, "first") is True
    assert orch.cancel(run.id, "second") is False


def test_cancel_persists_the_intent_for_restart_recovery(tmp_path):
    """A crash between the cancel request and the terminal write must not
    reconcile to FAILED."""
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "recover", [], max_iterations=1, user_id="usr_tester")
    run.status = RunStatus.RUNNING
    store.save_run(run)
    orch.cancel(run.id, "operator cancelled")
    store.save_run(run)

    # A fresh orchestrator sees a non-terminal run with a persisted cancel intent.
    fresh = Orchestrator()
    fixed = fresh.reconcile()
    recovered = store.get_run(run.id)
    # Reconciliation also finalises any ghost QUEUED run left by other tests in
    # the shared database, so assert on *this* run's outcome, not on the count.
    assert fixed >= 1
    assert recovered.status == RunStatus.CANCELLED
    assert "cancellation was in progress" in " ".join(recovered.notes)


def test_reconcile_marks_a_plain_interrupted_run_failed(tmp_path):
    """Without a cancel intent, an interrupted run is FAILED â€” not stuck."""
    orch = Orchestrator()
    project = _project(tmp_path)
    run = orch.create_run(project, "interrupted", [], max_iterations=1,
                          user_id="usr_tester")
    run.status = RunStatus.RUNNING
    store.save_run(run)
    fixed = Orchestrator().reconcile()
    assert fixed >= 1
    assert store.get_run(run.id).status == RunStatus.FAILED


# --------------------------------------------------------------------------- #
# browser sessions
# --------------------------------------------------------------------------- #
def test_browser_close_request_is_recorded_and_cleared():
    from helix.observe import browser

    browser.reset_close_requests()
    assert browser.request_close_all("cancelled") == 0
    assert browser.live_session_count() == 0
    # Registering then requesting signals every live session.
    from contextlib import contextmanager

    @contextmanager
    def fake_session():
        key = browser._register_session(object())
        try:
            yield None
        finally:
            browser._unregister_session(key)

    with fake_session():
        assert browser.live_session_count() == 1
        assert browser.request_close_all("cancelled") == 1
    assert browser.live_session_count() == 0
    browser.reset_close_requests()


def test_browser_checkpoint_raises_when_close_requested():
    from helix.observe import browser

    browser.reset_close_requests()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(browser.BrowserCancelled):
        browser._checkpoint(cancel)
    browser._checkpoint(None)
    browser.request_close_all("shutdown")
    with pytest.raises(browser.BrowserCancelled):
        browser._checkpoint(None)
    browser.reset_close_requests()