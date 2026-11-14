"""Observability: correlation ids and structured, secret-free logging.

Everything an operator needs to answer "what happened to run X" must be joinable
by id, and nothing that identifies a *secret* may ever reach a log line, an SSE
event or a persisted event row.

Correlation ids in play:

``request_id``  one HTTP request (also returned as ``X-Request-Id``)
``user_id``     the authenticated principal
``project_id``  a project
``run_id``      an autonomous run
``task_id``     a planned task
``agent_id``    one agent activity

The event bus already redacts known credential values. This module adds the
*structural* guarantee: keys whose name implies a secret are dropped outright
regardless of value, so a new credential field cannot leak by being forgotten in
a redaction list.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from typing import Any

from .config import redact

#: Ambient correlation for the current request/task, propagated implicitly.
request_id_var: ContextVar[str | None] = ContextVar("helix_request_id", default=None)
user_id_var: ContextVar[str | None] = ContextVar("helix_user_id", default=None)

#: Any payload key matching one of these never reaches a log, an event or a
#: persisted row — regardless of its value.
SECRET_KEY_PATTERN = (
    "api_key", "apikey", "authorization", "auth_header", "password", "passwd",
    "secret", "token", "credential", "private_key", "client_secret", "session_key",
    "cookie", "x-helix-token", "bearer", "refresh_token", "access_key",
)

_SENSITIVE_FIELDS = ("api_key", "base_url", "authorization", "password", "secret",
                     "token", "credential", "private_key", "client_secret")

logger = logging.getLogger("helix")
_configured = False


def configure_logging(level: str = "INFO", stream: Any = None) -> None:
    global _configured
    if _configured:
        return
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(logging.Formatter(
        fmt="%(asctime)s %(levelname)-7s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S"))
    logger.handlers[:] = [handler]
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    _configured = True


def new_id(prefix: str = "req") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def scrub(value: Any, _depth: int = 0) -> Any:
    """Recursively drop anything that looks like a credential.

    This is *structural* redaction: it keys off field names, so it does not
    depend on knowing every credential value that exists.
    """
    if _depth > 12:
        return "<truncated>"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            name = str(k).lower()
            if any(pat in name for pat in SECRET_KEY_PATTERN):
                out[k] = "<redacted>"
            else:
                out[k] = scrub(v, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub(v, _depth + 1) for v in value]
    if isinstance(value, str):
        return redact(value)
    if hasattr(value, "model_dump"):
        try:
            return scrub(value.model_dump(mode="json"), _depth + 1)
        except Exception:
            return "<unserialisable>"
    return value


def log(level: str, message: str, **fields: Any) -> dict[str, Any]:
    """Emit one structured, scrubbed record and return what was emitted."""
    record = {
        "ts": time.time(),
        "level": level,
        "message": message,
        "request_id": request_id_var.get(),
        "user_id": user_id_var.get(),
    }
    record.update(scrub(fields))
    try:
        logger.log(getattr(logging, level.upper(), logging.INFO),
                   "%s %s", message,
                   " ".join(f"{k}={v!r}" for k, v in record.items() if k != "message"))
    except Exception:
        pass
    return record


def info(message: str, **fields: Any) -> dict[str, Any]:
    return log("info", message, **fields)


def warn(message: str, **fields: Any) -> dict[str, Any]:
    return log("warning", message, **fields)


def error(message: str, **fields: Any) -> dict[str, Any]:
    return log("error", message, **fields)


class Correlation:
    """Bind correlation ids for the duration of a block or a request."""

    def __init__(self, request_id: str | None = None, user_id: str | None = None) -> None:
        self.request_id = request_id
        self.user_id = user_id
        self._tokens: list[tuple[Any, Any]] = []

    def __enter__(self) -> "Correlation":
        if self.request_id:
            self._tokens.append((request_id_var, request_id_var.set(self.request_id)))
        if self.user_id:
            self._tokens.append((user_id_var, user_id_var.set(self.user_id)))
        return self

    def __exit__(self, *exc: Any) -> None:
        for var, token in reversed(self._tokens):
            var.reset(token)
        self._tokens.clear()


class Timing:
    """Minimal duration capture so every slow path reports its cost."""

    def __init__(self, name: str, **fields: Any) -> None:
        self.name = name
        self.fields = fields
        self.started = 0.0
        self.duration_ms = 0

    def __enter__(self) -> "Timing":
        self.started = time.time()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.duration_ms = int((time.time() - self.started) * 1000)
        info(f"timing.{self.name}", duration_ms=self.duration_ms, **self.fields)


class Counters:
    """Process-wide monotonic counters for cheap operational metrics."""

    def __init__(self) -> None:
        self._values: dict[str, int] = {}
        self._lock = threading.Lock()

    def incr(self, name: str, n: int = 1) -> int:
        with self._lock:
            self._values[name] = self._values.get(name, 0) + n
            return self._values[name]

    def get(self, name: str) -> int:
        with self._lock:
            return self._values.get(name, 0)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._values)

    def reset(self) -> None:
        with self._lock:
            self._values.clear()


counters = Counters()