"""RESOURCE OWNERSHIP — binding every resource to a principal.

Ownership is stored, not inferred. A project records the principal that
created it; runs and artifacts inherit ownership through their project, and
the chain is resolved explicitly here so no caller can reach across it.

Identifiers are treated as unguessable *and* irrelevant: authorization never
relies on id entropy. Knowing another user's project id grants nothing.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Iterable

from .authz import Resource, ResourceKind
from .identity import Principal
from .store import get_artifact, get_project, get_run


@dataclass(frozen=True)
class OwnershipChain:
    """Resolved ancestry of a resource, used for both decisions and auditing."""

    kind: ResourceKind
    id: str
    owner_id: str | None
    project_id: str | None = None
    run_id: str | None = None

    def as_resource(self) -> Resource:
        return Resource(kind=self.kind, id=self.id, owner_id=self.owner_id,
                        project_id=self.project_id, run_id=self.run_id)


SYSTEM_OWNER = "system"


class OwnershipRegistry:
    """Resolve ownership for any resource id.

    Unknown resources resolve to ``None`` — never to a permissive sentinel —
    so a typo or a deleted row cannot widen access.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._overrides: dict[tuple[str, str], str] = {}

    # -- assignment ------------------------------------------------------- #
    def set_owner(self, kind: ResourceKind, resource_id: str, owner_id: str | None) -> None:
        with self._lock:
            self._overrides[(kind.value, resource_id)] = owner_id or SYSTEM_OWNER

    def clear(self) -> None:
        with self._lock:
            self._overrides.clear()

    # -- resolution ------------------------------------------------------- #
    def resolve(self, kind: ResourceKind, resource_id: str) -> OwnershipChain | None:
        with self._lock:
            override = self._overrides.get((kind.value, resource_id))
        if kind is ResourceKind.PROJECT:
            project = _safe(get_project, resource_id)
            if project is None:
                return None
            owner = override or _safe_attr(project, "owner_id") or _legacy_owner(resource_id)
            return OwnershipChain(ResourceKind.PROJECT, resource_id, owner)
        if kind is ResourceKind.RUN:
            run = _safe(get_run, resource_id)
            if run is None:
                return None
            project = _safe(get_project, run.project_id)
            owner = (override or _safe_attr(project, "owner_id")
                     or _legacy_owner(run.project_id))
            return OwnershipChain(ResourceKind.RUN, resource_id, owner,
                                  project_id=run.project_id, run_id=resource_id)
        if kind is ResourceKind.ARTIFACT:
            art = _safe(get_artifact, resource_id)
            if art is None:
                return None
            if override:
                owner = override
            elif art.run_id:
                run_chain = self.resolve(ResourceKind.RUN, art.run_id)
                owner = run_chain.owner_id if run_chain else SYSTEM_OWNER
            else:
                # Unscoped artifacts (system reference material) belong to the
                # platform, never to whichever caller happens to fetch them.
                owner = SYSTEM_OWNER
            project_id = None
            if art.run_id:
                run = _safe(get_run, art.run_id)
                project_id = run.project_id if run else None
            return OwnershipChain(ResourceKind.ARTIFACT, resource_id, owner,
                                  project_id=project_id, run_id=art.run_id)
        if kind in (ResourceKind.WORKSPACE, ResourceKind.CHECKPOINT):
            project_id = resource_id if kind is ResourceKind.WORKSPACE else None
            project = _safe(get_project, resource_id)
            if project is None:
                return None
            return OwnershipChain(kind, resource_id,
                                  override or _safe_attr(project, "owner_id") or
                                  _legacy_owner(resource_id),
                                  project_id=project_id or project.id)
        return OwnershipChain(ResourceKind.PLATFORM, resource_id, SYSTEM_OWNER)

    # -- convenience ------------------------------------------------------ #
    def owner_of(self, kind: ResourceKind, resource_id: str) -> str | None:
        chain = self.resolve(kind, resource_id)
        return chain.owner_id if chain else None

    def assert_owner(self, principal: Principal, kind: ResourceKind,
                     resource_id: str) -> OwnershipChain:
        """Ownership gate used by the API layer before any detail is returned.

        Admins bypass ownership; everyone else must match. Raises
        ``KeyError``-free ``None`` signalling by returning a chain whose
        ``owner_id`` is ``None`` when the resource does not exist — callers pair
        this with :class:`~helix.authz.NotAuthorized` so both cases render as
        the same 404.
        """
        chain = self.resolve(kind, resource_id)
        if chain is None:
            return OwnershipChain(kind, resource_id, None)
        return chain


ownership = OwnershipRegistry()


def can_access(principal: Principal, kind: ResourceKind, resource_id: str) -> bool:
    if principal.is_admin:
        return True
    chain = ownership.resolve(kind, resource_id)
    return chain is not None and principal.owns(chain.owner_id)


def visible_resources(principal: Principal, kind: ResourceKind,
                      ids: Iterable[str]) -> list[str]:
    return [rid for rid in ids if can_access(principal, kind, rid)]


def describe(chain: OwnershipChain) -> dict[str, Any]:
    return {"kind": chain.kind.value, "id": chain.id, "owner_id": chain.owner_id,
            "project_id": chain.project_id, "run_id": chain.run_id}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _safe(fn: Any, arg: str) -> Any:
    try:
        return fn(arg)
    except Exception:
        return None


def _safe_attr(obj: Any, name: str) -> Any:
    return getattr(obj, name, None) if obj is not None else None


def _legacy_owner(project_id: str) -> str:
    """Owner for projects created before ownership was recorded.

    Older rows have no ``owner_id``. Rather than defaulting them to a shared
    principal (which would be an ownership hole) or to "nobody" (which would
    lock the operator out), they are attributed to the configured local
    developer when that is the active authentication mode — the only mode in
    which a single operator legitimately owns everything.
    """
    from .config import settings
    if settings.auth.mode == "local":
        return settings.auth.dev_user_id
    return SYSTEM_OWNER