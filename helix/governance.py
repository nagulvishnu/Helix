"""Resource governance — the limits that hold even in autonomous mode.

Two different things are called "limits" in this codebase and conflating them
is how autonomous systems overrun hosts:

* **Budgets** (:class:`helix.config.Budgets`) bound one run's own effort.
* **Governance limits** (this module) bound what one principal or one project
  may consume *across* runs and *concurrently*.

Governance is deliberately not advisory. Concurrency limits are checked by the
orchestrator before a run is dispatched, model-call ceilings are checked inside
the agent helper, and they are enforced regardless of run mode — a supervised
run is not more trustworthy than an autonomous one.

Counters live in memory and are process-scoped, which is correct for a
single-process deployment and is explicitly *not* correct for a multi-worker
one; the interface is designed so a shared backend can replace the store without
changing the callers (see the production report).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .bus import bus
from .config import GovernanceSettings, settings


class LimitExceeded(Exception):
    """A governance limit refused the operation. Carries no secret material."""

    def __init__(self, limit: str, message: str, retry_after_s: float = 0.0) -> None:
        super().__init__(message)
        self.limit = limit
        self.message = message
        self.retry_after_s = retry_after_s

    def body(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": "limit_exceeded", "limit": self.limit,
                               "message": self.message}
        if self.retry_after_s:
            out["retry_after_s"] = round(self.retry_after_s, 1)
        return out


@dataclass
class PrincipalUsage:
    """Live usage for one principal."""

    active_runs: set[str] = field(default_factory=set)
    active_runs_by_project: dict[str, set[str]] = field(default_factory=dict)
    browser_sessions: int = 0
    stream_handles: set = field(default_factory=set)
    upload_bytes_window: float = 0.0
    upload_window_started: float = 0.0
    artifact_bytes: int = 0


UPLOAD_WINDOW_S = 300.0


class Governor:
    def __init__(self, cfg: GovernanceSettings | None = None) -> None:
        self.cfg = cfg or settings.governance
        self._usage: dict[str, PrincipalUsage] = {}
        self._lock = threading.RLock()

    # -- helpers ---------------------------------------------------------- #
    def _for(self, user_id: str) -> PrincipalUsage:
        with self._lock:
            u = self._usage.get(user_id)
            if u is None:
                u = PrincipalUsage()
                self._usage[user_id] = u
            return u

    def _roll_upload(self, u: PrincipalUsage, now: float) -> None:
        if now - u.upload_window_started > UPLOAD_WINDOW_S:
            u.upload_window_started = now
            u.upload_bytes_window = 0.0

    # -- run admission ---------------------------------------------------- #
    def admit_run(self, user_id: str, run_id: str, project_id: str,
                  mode: str = "autonomous", max_iterations: int = 6) -> None:
        """Refuse to start a run that would breach a concurrency ceiling."""
        now = time.time()
        with self._lock:
            u = self._for(user_id)
            self._roll_upload(u, now)
            per_project = u.active_runs_by_project.setdefault(project_id, set())
            if len(u.active_runs) >= self.cfg.max_concurrent_runs:
                self._deny("concurrent_runs",
                           f"principal already has {len(u.active_runs)} run(s) in flight "
                           f"(limit {self.cfg.max_concurrent_runs})", user_id, run_id)
            if len(per_project) >= self.cfg.max_concurrent_runs_per_project:
                self._deny("concurrent_runs_per_project",
                           f"project already has {len(per_project)} run(s) in flight "
                           f"(limit {self.cfg.max_concurrent_runs_per_project}); "
                           f"two runs must never share one workspace", user_id, run_id)
            if max_iterations > self.cfg.max_iterations_per_run:
                bus.publish("governance.iteration_clamped", run_id,
                            requested=max_iterations,
                            allowed=self.cfg.max_iterations_per_run)
                max_iterations = self.cfg.max_iterations_per_run
            u.active_runs.add(run_id)
            per_project.add(run_id)

    def clamp_iterations(self, requested: int) -> int:
        return max(1, min(int(requested), self.cfg.max_iterations_per_run))

    def release_run(self, user_id: str, run_id: str) -> None:
        with self._lock:
            u = self._usage.get(user_id)
            if u is None:
                return
            u.active_runs.discard(run_id)
            for runs in u.active_runs_by_project.values():
                runs.discard(run_id)

    # -- browser sessions ------------------------------------------------- #
    def acquire_browser(self, user_id: str, run_id: str) -> None:
        with self._lock:
            u = self._for(user_id)
            if u.browser_sessions >= self.cfg.max_browser_sessions:
                self._deny("browser_sessions",
                           f"browser session limit reached "
                           f"({self.cfg.max_browser_sessions})", user_id, run_id)
            u.browser_sessions += 1

    def release_browser(self, user_id: str) -> None:
        with self._lock:
            u = self._usage.get(user_id)
            if u and u.browser_sessions > 0:
                u.browser_sessions -= 1

    # -- uploads ---------------------------------------------------------- #
    def check_upload(self, user_id: str, files: int, total_bytes: int,
                     run_id: str | None = None,
                     max_file_bytes: int | None = None) -> None:
        """Refuse an upload that breaches the file-count, per-file or bandwidth cap.

        The API also caps bytes incrementally while streaming, so this is the
        second line of defence rather than the only one — an internal caller that
        bypasses the HTTP layer is still governed.
        """
        now = time.time()
        cap = max_file_bytes or self.cfg.max_upload_bytes_per_file
        if files > self.cfg.max_upload_files_per_request:
            self._deny("upload_files",
                       f"at most {self.cfg.max_upload_files_per_request} file(s) "
                       f"per request", user_id, run_id)
        if total_bytes > cap:
            self._deny("upload_bytes",
                       f"upload exceeds the {cap} byte per-request limit", user_id, run_id)
        with self._lock:
            u = self._for(user_id)
            self._roll_upload(u, now)
            u.upload_bytes_window += float(max(0, total_bytes))

    def check_artifact_budget(self, user_id: str, new_bytes: int,
                              used_bytes: int | None = None) -> None:
        """Refuse an artifact that would take a principal past their storage budget.

        ``used_bytes`` is the durable truth read from the artifact table; the
        in-memory counter is only a fallback, because it resets on restart and a
        budget that forgets itself is not a budget.
        """
        with self._lock:
            used = self._for(user_id).artifact_bytes if used_bytes is None else used_bytes
            if used + new_bytes > self.cfg.max_artifact_bytes_total:
                self._deny("artifact_storage",
                           f"artifact storage budget exhausted "
                           f"({self.cfg.max_artifact_bytes_total} bytes)", user_id)

    # -- live event streams ------------------------------------------------ #
    def acquire_stream(self, user_id: str, handle: Any,
                       is_alive: Any = None) -> None:
        """Register an open event stream, identified by ``handle`` (its queue).

        A generator that never started never runs its ``finally`` (the client
        vanished before the first byte), so a plain counter would leak a slot per
        such connection. Handles whose stream is no longer alive are therefore
        pruned on every acquisition.
        """
        with self._lock:
            u = self._for(user_id)
            if is_alive is not None:
                u.stream_handles = {h for h in u.stream_handles if is_alive(h)}
            if len(u.stream_handles) >= self.cfg.max_streams_per_principal:
                self._deny("event_streams",
                           f"too many open event streams "
                           f"({self.cfg.max_streams_per_principal})", user_id)
            u.stream_handles.add(handle)

    def release_stream(self, user_id: str, handle: Any) -> None:
        with self._lock:
            u = self._usage.get(user_id)
            if u:
                u.stream_handles.discard(handle)

    def note_artifact(self, user_id: str, nbytes: int) -> None:
        with self._lock:
            self._for(user_id).artifact_bytes += max(0, nbytes)

    # -- per-run ceilings ------------------------------------------------- #
    def check_run_model_calls(self, used: int, run_id: str | None = None) -> None:
        if used >= self.cfg.max_model_calls_per_run:
            self._deny("model_calls_per_run",
                       f"model call ceiling reached "
                       f"({self.cfg.max_model_calls_per_run})", None, run_id)

    def check_run_execution_time(self, elapsed_s: float, run_id: str | None = None) -> None:
        if elapsed_s > self.cfg.max_execution_seconds_per_run:
            self._deny("execution_seconds_per_run",
                       f"execution time ceiling reached "
                       f"({self.cfg.max_execution_seconds_per_run}s)", None, run_id)

    # -- reporting -------------------------------------------------------- #
    def _deny(self, limit: str, message: str, user_id: str | None = None,
              run_id: str | None = None) -> None:
        bus.publish("governance.denied", run_id, limit=limit, user_id=user_id,
                    reason=message)
        raise LimitExceeded(limit, message)

    def usage(self, user_id: str) -> dict[str, Any]:
        with self._lock:
            u = self._usage.get(user_id) or PrincipalUsage()
            return {
                "user_id": user_id,
                "active_runs": sorted(u.active_runs),
                "browser_sessions": u.browser_sessions,
                "streams": len(u.stream_handles),
                "upload_bytes_window": int(u.upload_bytes_window),
                "artifact_bytes": u.artifact_bytes,
                "limits": vars(self.cfg),
            }

    def reset(self, user_id: str | None = None) -> None:
        with self._lock:
            if user_id is None:
                self._usage.clear()
            else:
                self._usage.pop(user_id, None)


governor = Governor()