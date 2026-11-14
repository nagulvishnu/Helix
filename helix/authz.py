"""RESOURCE OWNERSHIP and AUTHORIZATION.

Three independent questions, deliberately not collapsed into one:

* **Ownership** (:mod:`helix.ownership`) — *whose* resource is this?
* **Authorization** (this module) — is this principal *allowed* to perform this
  action on that resource, given its role?
* **Authentication** (:mod:`helix.identity`) — is the caller who they claim?

Concentrating the decision here keeps it testable and keeps the API layer free
of scattered ``if owner == user`` checks.

Information disclosure is treated as a first-class concern: a caller who is not
authorized to see a resource receives exactly the same error, with the same
body, as a caller asking for something that does not exist. Distinguishing
"forbidden" from "absent" turns every endpoint into an existence oracle.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterable

from .identity import Principal


class Permission(str, Enum):
    # projects
    PROJECT_CREATE = "project:create"
    PROJECT_READ = "project:read"
    PROJECT_UPDATE = "project:update"
    PROJECT_DELETE = "project:delete"
    # runs
    RUN_CREATE = "run:create"
    RUN_READ = "run:read"
    RUN_CANCEL = "run:cancel"
    RUN_ANSWER_CHECKPOINT = "run:answer_checkpoint"
    # workspaces (files + runtime)
    WORKSPACE_READ = "workspace:read"
    WORKSPACE_WRITE = "workspace:write"
    EXECUTION_CONTROL = "execution:control"
    # artifacts
    ARTIFACT_READ = "artifact:read"
    # platform configuration
    MODEL_CONFIG_READ = "model_config:read"
    MODEL_CONFIG_WRITE = "model_config:write"
    CREDENTIAL_MANAGE = "credential:manage"
    ROLLBACK_PERFORM = "rollback:perform"
    CHECKPOINT_READ = "checkpoint:read"
    # operations
    RATE_LIMIT_READ = "rate_limit:read"
    ADMIN = "admin"


class ResourceKind(str, Enum):
    PROJECT = "project"
    RUN = "run"
    WORKSPACE = "workspace"
    ARTIFACT = "artifact"
    CHECKPOINT = "checkpoint"
    PLATFORM = "platform"


@dataclass(frozen=True)
class Resource:
    kind: ResourceKind
    id: str
    owner_id: str | None = None
    project_id: str | None = None
    run_id: str | None = None


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class AuthorizationError(Exception):
    """Base for access-control failures. Never rendered verbatim to clients."""

    http_status = 404
    public_message = "resource not found"


class NotAuthorized(AuthorizationError):
    """Principal may not perform the action; the resource is hidden from them."""


class NotAuthenticated(AuthorizationError):
    http_status = 401
    public_message = "authentication required"


class PermissionDenied(AuthorizationError):
    """Authenticated, but the action is not part of the principal's role at all.

    Used for platform-wide operations where hiding existence is pointless (there
    is no per-caller object to leak), e.g. managing provider credentials.
    """

    http_status = 403
    public_message = "insufficient permissions"


# --------------------------------------------------------------------------- #
# Role model
# --------------------------------------------------------------------------- #
#: Permission grants per role. Roles are additive; ``admin`` implies everything
#: via :meth:`Authorizer.grants`.
ROLE_GRANTS: dict[str, frozenset[Permission]] = {
    "viewer": frozenset({
        Permission.PROJECT_READ, Permission.RUN_READ, Permission.ARTIFACT_READ,
        Permission.CHECKPOINT_READ, Permission.MODEL_CONFIG_READ,
        Permission.WORKSPACE_READ,
    }),
    "developer": frozenset({
        Permission.PROJECT_CREATE, Permission.PROJECT_READ, Permission.PROJECT_UPDATE,
        Permission.PROJECT_DELETE, Permission.RUN_CREATE, Permission.RUN_READ,
        Permission.RUN_CANCEL, Permission.RUN_ANSWER_CHECKPOINT, Permission.WORKSPACE_READ,
        Permission.WORKSPACE_WRITE, Permission.EXECUTION_CONTROL, Permission.ARTIFACT_READ,
        Permission.CHECKPOINT_READ, Permission.ROLLBACK_PERFORM,
    }),
    "operator": frozenset({
        Permission.PROJECT_CREATE, Permission.PROJECT_READ, Permission.PROJECT_UPDATE,
        Permission.PROJECT_DELETE, Permission.RUN_CREATE, Permission.RUN_READ,
        Permission.RUN_CANCEL, Permission.RUN_ANSWER_CHECKPOINT, Permission.WORKSPACE_READ,
        Permission.WORKSPACE_WRITE, Permission.EXECUTION_CONTROL, Permission.ARTIFACT_READ,
        Permission.CHECKPOINT_READ, Permission.ROLLBACK_PERFORM,
        Permission.MODEL_CONFIG_READ, Permission.MODEL_CONFIG_WRITE,
    }),
    "admin": frozenset(set(Permission)),
    "owner": frozenset(set(Permission)),
}


class Authorizer:
    """The single place a permission decision is made.

    A decision is ``(permitted, reason)``. ``reason`` is for logs and events;
    callers must surface :attr:`AuthorizationError.public_message` instead.
    """

    def __init__(self, grants: dict[str, frozenset[Permission]] | None = None) -> None:
        self.grants = grants or ROLE_GRANTS

    def grants_for(self, principal: Principal) -> frozenset[Permission]:
        out: set[Permission] = set()
        for role in principal.roles:
            out |= self.grants.get(role, frozenset())
        if Permission.ADMIN in out:
            return frozenset(set(Permission))
        return frozenset(out)

    def role_allows(self, principal: Principal, permission: Permission) -> bool:
        return permission in self.grants_for(principal)

    # -- decisions -------------------------------------------------------- #
    def check_platform(self, principal: Principal, permission: Permission) -> None:
        """Platform-scoped actions (no owning object to hide)."""
        if not self.role_allows(principal, permission):
            raise PermissionDenied(
                f"principal {principal.id} lacks platform permission {permission.value}")

    def check_owned(self, principal: Principal, permission: Permission,
                    resource: Resource | None, *, reveal: bool = False) -> None:
        """Object-scoped action.

        Ownership and role must both hold. A failure raises :class:`NotAuthorized`
        (404) so the caller cannot learn whether the id exists.
        """
        if resource is None:
            raise NotAuthorized(f"{permission.value}: no such resource")
        if self.role_allows(principal, permission):
            # Fail closed: a resource with no recorded owner is reachable only by
            # an administrator (``owns`` is true for admins), never by "anyone".
            if principal.owns(resource.owner_id):
                return
            if reveal and principal.is_admin:
                return
            raise NotAuthorized(
                f"principal {principal.id} does not own {resource.kind.value} "
                f"{resource.id} (required {permission.value})")
        raise NotAuthorized(
            f"principal {principal.id} lacks {permission.value} for "
            f"{resource.kind.value} {resource.id}")

    def require_owned(self, principal: Principal, permission: Permission,
                      resource: Resource | None, kind: ResourceKind,
                      resolve: Callable[[], Resource | None]) -> Resource:
        """Load-and-authorize in one step.

        ``resolve`` returns ``None`` when the resource does not exist. Both
        "does not exist" and "not yours" surface as the same 404, so existence
        is never disclosed.
        """
        resource = resource if resource is not None else resolve()
        if resource is None:
            raise NotAuthorized(f"{kind.value} not available")
        self.check_owned(principal, permission, resource)
        return resource

    def filter_owned(self, principal: Principal, items: Iterable[Resource]) -> list[Resource]:
        return [r for r in items if principal.owns(r.owner_id)]


authorizer = Authorizer()


def resource_visible(principal: Principal, owner_id: str | None) -> bool:
    return principal.owns(owner_id)


def audit_decision(principal: Principal, permission: Permission, resource: Resource | None,
                   allowed: bool, reason: str) -> dict[str, Any]:
    """Structured record for observability. Contains no secrets.

    Keys are deliberately suffixed so the record can be published straight onto
    the event bus (whose second positional parameter is ``run_id``) without a
    name collision.
    """
    return {
        "subject_user_id": principal.id,
        "auth_method": principal.method,
        "permission": permission.value,
        "allowed": allowed,
        "reason": reason,
        "resource_kind": resource.kind.value if resource else None,
        "resource_id": resource.id if resource else None,
        "resource_project_id": resource.project_id if resource else None,
        "resource_run_id": resource.run_id if resource else None,
    }