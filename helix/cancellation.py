"""Per-run CANCELLATION.

Iteration 1 persisted the *intent* to cancel. This module makes cancellation
actually stop work, and — more importantly — makes the run's terminal state
unambiguous.

Why a dedicated module
----------------------
``orchestrator._drive`` executes agents on worker threads. A Python thread
cannot be safely killed, so "cancellation" cannot mean "the thread dies". It
has to mean something narrower and stronger:

1. A **signal** the worker polls (:class:`CancellationToken`). Cooperative.
2. A **freeze** on further mutation. Once cancelled, the workspace jail refuses
   writes and the orchestrator stops applying agent output. This is what makes
   it true that a cancelled run is not still changing the workspace.
3. **Teardown** of the things that *can* be stopped deterministically: managed
   subprocesses and browser sessions, by calling the registered cleanup hooks.
4. A **terminal-state guard** so the outcome is deterministic under races.

Terminal state rules (the invariant)
------------------------------------
* The first transition into a terminal state wins and is final.
* ``CANCELLED`` has precedence over ``COMPLETED``/``FAILED`` when cancellation
  was requested *before* the terminal transition was recorded. A completion
  arriving after a cancellation can never resurrect the run.
* A cancellation arriving *after* a legitimate terminal state is a no-op: it
  returns ``False``, records nothing, and leaves the completed run untouched.
* A cancelled run never reports ``COMPLETED`` and never reports ``FAILED``; the
  failure that led to the cancel is recorded on the run as history, not as its
  status.

Known limitation, stated rather than hidden
------------------------------------------
An agent blocked inside a C extension (a long ``httpx`` socket read, a
synchronous Playwright call) cannot be interrupted mid-call. The design makes
that safe instead of pretending otherwise: the run is already ``CANCELLED``,
mutations are frozen, the subprocess is killed and the browser closed, and the
orphaned thread — which can only touch memory it no longer owns — is reaped by
the executor's timeout. It is not reported as "cancelled and stopped"; it is
reported as cancelled with its in-flight thread abandoned, and the workspace is
byte-frozen from the moment of cancellation.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

TERMINAL_RUN_STATUS = ("completed", "failed", "cancelled")


class RunCancelledError(Exception):
    """Raised at any cooperative checkpoint once a run has been cancelled."""

    def __init__(self, reason: str = "cancelled by request") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class CancellationToken:
    """A cooperative cancellation signal shared across threads and tasks."""

    run_id: str
    _event: threading.Event = field(default_factory=threading.Event)
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _reason: str = ""
    _requested_at: float | None = None
    _hooks: list[Callable[[str], None]] = field(default_factory=list)
    _checks: int = 0

    # -- state ------------------------------------------------------------ #
    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def requested_at(self) -> float | None:
        with self._lock:
            return self._requested_at

    @property
    def checks(self) -> int:
        """How many times a worker observed the signal (observability)."""
        return self._checks

    # -- transitions ------------------------------------------------------ #
    def cancel(self, reason: str = "cancelled by request") -> bool:
        """Request cancellation. Idempotent; returns False if already set."""
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = reason
            self._requested_at = time.time()
            hooks = list(self._hooks)
            self._event.set()
        # Teardown hooks run outside the lock: they stop processes and close
        # browsers, which can block, and must not block a concurrent waiter.
        for hook in hooks:
            try:
                hook(reason)
            except Exception:
                pass
        return True

    def on_cancel(self, hook: Callable[[str], None]) -> None:
        """Register a teardown hook, firing immediately if already cancelled."""
        with self._lock:
            if not self._event.is_set():
                self._hooks.append(hook)
                return
            reason = self._reason
        try:
            hook(reason)
        except Exception:
            pass

    def clear(self) -> None:
        with self._lock:
            self._hooks.clear()
            self._event.clear()
            self._reason = ""
            self._requested_at = None
            self._checks = 0

    # -- cooperative checkpoints ------------------------------------------ #
    def raise_if_cancelled(self, where: str = "") -> None:
        """The check every long-running worker calls. Raises, never returns."""
        with self._lock:
            self._checks += 1
        if self._event.is_set():
            raise RunCancelledError(self.reason or f"cancelled at {where or 'checkpoint'}")

    def sleep(self, seconds: float) -> bool:
        """Interruptible sleep. Returns ``True`` when cancellation interrupted it."""
        if self._event.wait(seconds):
            return True
        return False

    def snapshot(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "cancelled": self.cancelled,
            "reason": self.reason,
            "requested_at": self.requested_at,
            "checks": self._checks,
        }


class CancellationRegistry:
    """One token per run, created on demand, released when the run is done."""

    def __init__(self) -> None:
        self._tokens: dict[str, CancellationToken] = {}
        self._lock = threading.RLock()

    def token(self, run_id: str) -> CancellationToken:
        with self._lock:
            tok = self._tokens.get(run_id)
            if tok is None:
                tok = CancellationToken(run_id=run_id)
                self._tokens[run_id] = tok
            return tok

    def peek(self, run_id: str) -> CancellationToken | None:
        with self._lock:
            return self._tokens.get(run_id)

    def cancel(self, run_id: str, reason: str = "cancelled by request") -> bool:
        """Returns True when this call is what requested the cancellation."""
        with self._lock:
            tok = self._tokens.get(run_id)
        if tok is None:
            # No token means the run is not executing here (not started, or
            # already finished and released). Report honestly.
            return False
        return tok.cancel(reason)

    def is_cancelled(self, run_id: str) -> bool:
        tok = self.peek(run_id)
        return bool(tok and tok.cancelled)

    def release(self, run_id: str) -> None:
        with self._lock:
            self._tokens.pop(run_id, None)

    def release_all(self) -> None:
        """Drop every token. Called on shutdown once runs have been signalled."""
        with self._lock:
            self._tokens.clear()

    def active(self) -> list[str]:
        with self._lock:
            return [rid for rid, t in self._tokens.items() if t.cancelled]


registry = CancellationRegistry()


# --------------------------------------------------------------------------- #
# Terminal state guard
# --------------------------------------------------------------------------- #
@dataclass
class TerminalDecision:
    """Outcome of attempting to move a run into a terminal state."""

    applied: bool
    status: str
    reason: str

    @property
    def changed(self) -> bool:
        return self.applied


class TerminalStateGuard:
    """Deterministic final-state arbitration for one run.

    All status writes for a run go through :meth:`finalize`, which serialises on
    a per-run lock and applies the precedence rules. There is exactly one
    terminal transition per run; every later attempt is refused with a reason.
    """

    def __init__(self) -> None:
        self._locks: dict[str, threading.RLock] = {}
        self._final: dict[str, str] = {}
        self._at: dict[str, float] = {}
        self._guard = threading.RLock()

    def _lock_for(self, run_id: str) -> threading.RLock:
        with self._guard:
            lock = self._locks.get(run_id)
            if lock is None:
                lock = threading.RLock()
                self._locks[run_id] = lock
            return lock

    def final_status(self, run_id: str) -> str | None:
        with self._guard:
            return self._final.get(run_id)

    def is_final(self, run_id: str) -> bool:
        return self.final_status(run_id) is not None

    def finalize(self, run_id: str, status: str, *,
                 cancel_requested: bool = False) -> TerminalDecision:
        """Attempt to record ``status`` as the run's terminal state.

        ``cancel_requested`` is the cancellation token's state at the moment of
        the attempt. When both a completion and a cancellation are in flight the
        cancellation wins, because the alternative — reporting success for work
        the operator explicitly stopped — is the failure mode that matters.
        """
        status = status.lower()
        with self._lock_for(run_id):
            with self._guard:
                current = self._final.get(run_id)
            if current is not None:
                if current == status:
                    return TerminalDecision(False, current, "already final with this status")
                if cancel_requested and current in ("completed", "failed"):
                    # A cancellation that arrives after a legitimate terminal
                    # state must not corrupt it.
                    return TerminalDecision(False, current,
                                            f"refused to overwrite final state {current!r} "
                                            f"with {status!r}: run already finished")
                if current == "cancelled":
                    return TerminalDecision(False, "cancelled",
                                            "refused to overwrite cancelled terminal state")
                return TerminalDecision(False, current,
                                        f"refused to overwrite final state {current!r} "
                                        f"with {status!r}")
            applied_status = status
            reason = "applied"
            if cancel_requested and status in ("completed", "failed"):
                applied_status = "cancelled"
                reason = ("cancellation requested before the terminal transition; "
                          f"refused to report {status!r}")
            with self._guard:
                self._final[run_id] = applied_status
                self._at[run_id] = time.time()
            return TerminalDecision(True, applied_status, reason)

    def release(self, run_id: str) -> None:
        with self._guard:
            self._final.pop(run_id, None)
            self._at.pop(run_id, None)

    def reset(self) -> None:
        with self._guard:
            self._final.clear()
            self._at.clear()


terminal_guard = TerminalStateGuard()


# --------------------------------------------------------------------------- #
# Mutation freeze
# --------------------------------------------------------------------------- #
class MutationFreeze:
    """A per-run latch that makes "cancelled means stopped mutating" real.

    The workspace jail consults this before every write/delete, so even a
    thread that could not be interrupted physically cannot change the user's
    files after cancellation. This is the mechanism that makes the
    no-false-cancellation guarantee enforceable rather than aspirational.
    """

    #: Finished runs stay frozen for good (an abandoned thread may outlive its
    #: run), so the table is bounded: the oldest entries are evicted long after
    #: any such thread could still be alive.
    MAX_ENTRIES = 50_000

    def __init__(self) -> None:
        from collections import OrderedDict

        self._frozen: "OrderedDict[str, str]" = OrderedDict()
        self._lock = threading.RLock()

    def freeze(self, run_id: str, reason: str = "cancelled") -> None:
        with self._lock:
            # Keep the *first* reason: it is the cause; later ones are echoes.
            if run_id not in self._frozen:
                self._frozen[run_id] = reason
            while len(self._frozen) > self.MAX_ENTRIES:
                self._frozen.popitem(last=False)

    def unfreeze(self, run_id: str) -> None:
        with self._lock:
            self._frozen.pop(run_id, None)

    def is_frozen(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._frozen

    def reason(self, run_id: str) -> str | None:
        with self._lock:
            return self._frozen.get(run_id)

    def assert_writable(self, run_id: str | None) -> None:
        if not run_id:
            return
        reason = self.reason(run_id)
        if reason is not None:
            raise RunCancelledError(f"workspace frozen for run {run_id}: {reason}")

    def writing(self, run_id: str):
        """Hold the freeze lock across the final filesystem step of a write.

        ``freeze`` takes the same lock, so it cannot complete while a write is
        mid-rename and no write can begin after it has. That ordering is the
        difference between "writes are normally refused" and "once cancel
        returns, the workspace is provably quiet".
        """
        from contextlib import contextmanager

        @contextmanager
        def _guard():
            with self._lock:
                self.assert_writable(run_id)
                yield

        return _guard()

    def clear(self) -> None:
        with self._lock:
            self._frozen.clear()


mutations = MutationFreeze()