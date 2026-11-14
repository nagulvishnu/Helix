"""Who may see which event on the live stream.

The event bus is a process-wide firehose: every run's progress, every request's
path and caller, rate-limit subjects, credential lifecycle, project payloads.
That is the right shape for an operator and exactly the wrong shape for a
tenant. Subscribers therefore never read the bus directly; every event passes
through a per-connection :class:`EventAccess` first.

Rules, in order:

* Administrators see everything.
* An event tied to a run is visible only to the principal that owns the run.
  Ownership is resolved through :mod:`helix.ownership` (never from the event
  payload, which an agent could influence) and cached per connection — run
  ownership does not change during a run's life.
* A run-less event is *platform* telemetry and is hidden from non-admins unless
  it is explicitly allow-listed as a personal notification that names the
  caller as its subject.
* Anything unresolvable is hidden. The filter fails closed.
"""
from __future__ import annotations

from typing import Any

from .authz import ResourceKind
from .identity import Principal
from .ownership import ownership

#: Run-less event types that describe a single principal's own action and carry
#: that principal's id in the payload. They are the only run-less events a
#: non-admin may receive, and only when ``user_id`` matches.
PERSONAL_EVENT_TYPES = frozenset({"project.created"})

_CACHE_LIMIT = 2048


class EventAccess:
    """Per-connection visibility filter."""

    def __init__(self, principal: Principal, run_id: str | None = None) -> None:
        self.principal = principal
        self.run_id = run_id
        self._run_owned: dict[str, bool] = {}

    def _owns_run(self, run_id: str) -> bool:
        cached = self._run_owned.get(run_id)
        if cached is not None:
            return cached
        chain = ownership.resolve(ResourceKind.RUN, run_id)
        allowed = bool(chain and chain.owner_id and self.principal.owns(chain.owner_id))
        if len(self._run_owned) >= _CACHE_LIMIT:
            self._run_owned.clear()
        self._run_owned[run_id] = allowed
        return allowed

    def visible(self, event: dict[str, Any]) -> bool:
        event_run = event.get("run_id")
        if self.run_id and event_run not in (None, self.run_id):
            return False
        if self.principal.is_admin:
            return True
        if event_run:
            return self._owns_run(str(event_run))
        if event.get("type") in PERSONAL_EVENT_TYPES:
            payload = event.get("payload") or {}
            return payload.get("user_id") == self.principal.id
        return False
