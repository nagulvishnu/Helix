"""Asynchronous event bus powering live observability.

Every meaningful state transition inside the platform is published here; the
API layer fans events out over SSE, and the store persists them so a run can be
replayed after a reload.  Agents never talk to the frontend directly.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque
from typing import Any

from .config import redact

MAX_BUFFER = 4000


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._buffer: deque[dict[str, Any]] = deque(maxlen=MAX_BUFFER)
        self._seq = 0
        self._lock = threading.Lock()
        self._sinks: list[Any] = []

    # -- publication ------------------------------------------------------ #
    def publish(self, type_: str, run_id: str | None = None, **payload: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            seq = self._seq
        event = {
            "seq": seq,
            "type": type_,
            "run_id": run_id,
            "ts": time.time(),
            "payload": _sanitise(payload),
        }
        with self._lock:
            self._buffer.append(event)
            subscribers = list(self._subscribers)
        for sink in list(self._sinks):
            try:
                sink(event)
            except Exception:  # pragma: no cover - sinks must never break the bus
                pass
        # Agent threads publish from outside the event loop. asyncio.Queue is
        # NOT thread-safe for put_nowait from foreign threads: schedule the
        # put on the owning loop instead, falling back to a direct put only
        # when no running loop can be reached.
        dead = []
        for q in subscribers:
            try:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                target_loop = getattr(q, "_loop", None) or loop
                if target_loop is not None and target_loop.is_running():
                    try:
                        target_loop.call_soon_threadsafe(q.put_nowait, event)
                    except RuntimeError:
                        q.put_nowait(event)
                else:
                    q.put_nowait(event)
            except asyncio.QueueFull:
                dead.append(q)
            except RuntimeError:
                # Loop closed between check and schedule — treat as full.
                dead.append(q)
        if dead:
            with self._lock:
                for q in dead:
                    self._subscribers.discard(q)
        return event

    def add_sink(self, fn: Any) -> None:
        with self._lock:
            self._sinks.append(fn)

    # -- subscription ----------------------------------------------------- #
    def subscribe(self, replay_run: str | None = None) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        if replay_run:
            with self._lock:
                buffered = list(self._buffer)
            for ev in buffered:
                if ev.get("run_id") == replay_run:
                    try:
                        q.put_nowait(ev)
                    except asyncio.QueueFull:
                        break
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def is_subscribed(self, q: Any) -> bool:
        with self._lock:
            return q in self._subscribers

    def history(self, run_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            buffered = list(self._buffer)
        items = [e for e in buffered if run_id is None or e.get("run_id") == run_id]
        return items[-limit:]


def _sanitise(payload: dict[str, Any]) -> dict[str, Any]:
    """Serialise pydantic models and scrub credentials from event payloads."""
    def conv(v: Any) -> Any:
        if hasattr(v, "model_dump"):
            return conv(v.model_dump(mode="json"))
        if isinstance(v, dict):
            return {k: conv(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [conv(x) for x in v]
        if isinstance(v, str):
            return redact(v)
        return v

    try:
        out = {k: conv(v) for k, v in payload.items()}
        json.dumps(out, default=str)
        return out
    except Exception:
        return {"_unserialisable": True}


bus = EventBus()
