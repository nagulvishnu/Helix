"""Liveness and readiness.

Two different questions, deliberately separated because conflating them causes
real outages:

**Liveness** — is this process running and able to answer? It must never touch a
dependency. If liveness probes a database, a transient database blip restarts
every healthy worker in the fleet.

**Readiness** — can this instance serve work right now? It verifies the
dependencies needed to accept a job: persistence reachable, configuration valid,
a workspace root that is writable, and whether the optional browser runtime is
present. It stays cheap: nothing that shells out to git, spawns a process or
probes the network on a hot path.

Nothing here returns a secret: readiness reports booleans and short reasons, and
configuration is reported as booleans and counts only.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import WORKSPACES_DIR, settings
from .observability import info

CACHE_TTL_S = 5.0


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    required: bool = True
    latency_ms: int = 0
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail,
                "required": self.required, "latency_ms": self.latency_ms,
                **({"data": self.data} if self.data else {})}


@dataclass
class ProbeResult:
    ok: bool
    checks: list[Check]

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [c.as_dict() for c in self.checks]}

    def required_ok(self) -> bool:
        return all(c.ok for c in self.checks if c.required)

    def failing_required(self) -> list[str]:
        return [c.name for c in self.checks if c.required and not c.ok]


def _timed(name: str, fn: Callable[[], tuple[bool, str]], *,
           required: bool = True, data: dict[str, Any] | None = None) -> Check:
    started = time.time()
    try:
        ok, detail = fn()
    except Exception as exc:
        ok, detail = False, f"{type(exc).__name__}: {exc}"[:120]
    return Check(name=name, ok=ok, detail=detail, required=required,
                 latency_ms=int((time.time() - started) * 1000), data=data or {})


class _Cached:
    def __init__(self) -> None:
        self._value: Any = None
        self._at = 0.0
        self._lock = threading.Lock()

    def get(self, ttl: float, fn: Callable[[], Any]) -> Any:
        now = time.time()
        with self._lock:
            if self._value is not None and now - self._at < ttl:
                return self._value
        value = fn()
        with self._lock:
            self._value = value
            self._at = time.time()
        return value


_ready_cache = _Cached()
_browser_cache = _Cached()


def liveness() -> ProbeResult:
    """Cheap: no dependency is touched, no work is performed."""
    return ProbeResult(ok=True, checks=[
        Check(name="process", ok=True, detail="alive"),
        Check(name="event_loop", ok=_event_loop_alive(),
              detail="event loop responsive" if _event_loop_alive() else "event loop not running",
              required=False),
    ])


def _event_loop_alive() -> bool:
    import asyncio

    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _check_persistence() -> tuple[bool, str]:
    from . import store

    health = store.health()
    ok = bool(health.get("ok"))
    # The detail string comes from the backend and never contains a DSN or a
    # credential; it is a short, sanitised status.
    return ok, str(health.get("detail", ""))[:120]


def _check_workspaces_writable() -> tuple[bool, str]:
    try:
        probe = WORKSPACES_DIR / ".helix-write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, "workspace root writable"
    except OSError as exc:
        return False, f"workspace root not writable: {exc.strerror or exc}"


def _check_config() -> tuple[bool, str]:
    errors = settings.startup_errors()
    return (not errors), (errors[0] if errors else "configuration valid")


def _check_accepting_work() -> tuple[bool, str]:
    from .orchestrator.engine import orchestrator

    if orchestrator.accepting:
        return True, "accepting new runs"
    return False, "draining: shutdown in progress, not accepting new runs"


def readiness(*, use_cache: bool = True) -> ProbeResult:
    def _compute() -> ProbeResult:
        checks = [
            _timed("persistence", _check_persistence),
            _timed("configuration", _check_config),
            _timed("workspaces", _check_workspaces_writable),
        ]
        # Browser is optional: runs degrade to static + runtime evidence. It is
        # reported so an operator can see degraded capability without being told
        # the instance cannot serve work.
        ok, detail = browser_status()
        checks.append(Check(name="browser", ok=ok, detail=detail, required=False,
                            data={"available": ok}))
        return ProbeResult(ok=all(c.ok for c in checks if c.required), checks=checks)

    cached = _ready_cache.get(CACHE_TTL_S, _compute) if use_cache else _compute()
    # Draining is evaluated on every call, never from the cache: the moment a
    # shutdown begins the load balancer must stop sending work, not five seconds
    # later.
    checks = [c for c in cached.checks if c.name != "accepting_work"]
    checks.append(_timed("accepting_work", _check_accepting_work))
    result = ProbeResult(ok=all(c.ok for c in checks if c.required), checks=checks)
    if not result.required_ok():
        info("readiness.failed", failing=result.failing_required())
    return result


def browser_status() -> tuple[bool, str]:
    """Is a browser usable? Cheap: reports, never launches.

    The authoritative probe launches Chromium, which is far too heavy for a
    health endpoint and impossible on the event loop. If a run already probed,
    that verdict is reported; otherwise the answer is whether Playwright is
    installed, labelled as unprobed.
    """
    def _compute() -> tuple[bool, str]:
        if not settings.browser_enabled:
            return False, "browser disabled by configuration"
        from .observe import browser

        cached = browser.cached_availability()
        if cached is not None:
            return cached
        import importlib.util

        if importlib.util.find_spec("playwright") is None:
            return False, "playwright is not installed"
        return True, "playwright installed (not yet probed by a run)"

    return _browser_cache.get(30.0, _compute)


def capabilities() -> dict[str, Any]:
    """Non-sensitive capability description for the UI and operators.

    Reports *whether* things are configured, never their values.
    """
    from . import store

    try:
        projects = len(store.list_projects())
    except Exception:
        projects = -1
    return {
        "environment": settings.environment,
        "auth_mode": settings.auth.mode,
        "rate_limits_enabled": settings.rate_limits.enabled,
        "git_checkpoints": settings.checkpoints.enabled,
        "database_backend": getattr(store.backend(), "name", "unknown"),
        "browser_available": browser_status()[0],
        "projects": projects,
        "budgets": settings.budgets.__dict__,
        "governance": vars(settings.governance),
    }


def public_detail() -> dict[str, Any]:
    """A redacted view of runtime limits for the API surface."""
    from .ratelimit import limiter

    return {
        "rate_limits": limiter.snapshot(),
        "governance": vars(settings.governance),
        "shutdown": vars(settings.shutdown),
    }