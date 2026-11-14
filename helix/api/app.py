"""HTTP surface: REST + SSE + application preview proxy + static frontend.

Security posture
----------------
Every ``/api`` route requires an authenticated principal (see
:mod:`helix.identity`) and every object route re-checks resource ownership
(see :mod:`helix.ownership` / :mod:`helix.authz`) before returning a single
byte. Authorization failures are rendered as a plain 404 so an unauthenticated
caller cannot use the API as an existence oracle for other users' ids.

Rate limiting is tiered (:mod:`helix.ratelimit`) — cheap reads, cheap writes and
expensive operations (run creation, project creation, uploads, model calls,
browser sessions) each have their own budget.

Liveness, readiness and capability reporting are separate endpoints, and none of
them performs expensive work or returns configuration values.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles

from .. import store
from ..agents import registry
from ..authz import (NotAuthenticated, NotAuthorized, Permission, PermissionDenied,
                     ResourceKind, audit_decision, authorizer)
from ..bus import bus
from ..cancellation import registry as cancellation_registry
from ..checkpoints import checkpoints as checkpoint_manager
from ..config import FRONTEND_DIR, WORKSPACES_DIR, settings
from ..execution.runner import runtime_manager
from ..governance import LimitExceeded, governor
from ..health import capabilities, liveness, public_detail, readiness
from ..identity import Principal, authenticator, extract_credential, token_store
from ..jobs import dispatcher as job_dispatcher
from ..llm.catalog import catalog
from ..llm.router import router as model_router
from ..observability import Correlation, counters, new_id, scrub
from ..orchestrator.engine import ShuttingDown, orchestrator
from ..ownership import ownership
from ..ratelimit import limiter as rate_limiter
from ..schemas import CapabilityRequest, Capability, Project, RunState
from ..secrets import PRINCIPAL_SCOPE, SecretScopeError, secrets
from .. import tickets
from ..streaming import EventAccess
from .limits import BodyLimitMiddleware
from ..synthesis.blueprint import slugify
from ..workspace.fs import Workspace, WorkspaceError

def docs_enabled(cfg=settings) -> bool:
    """Interactive API docs describe the whole attack surface: development only."""
    return not cfg.production


_DOCS = docs_enabled()
app = FastAPI(title="Helix", version="1.1.0",
              description="Adaptive multi-agent AI software engineering platform",
              docs_url="/docs" if _DOCS else None,
              redoc_url="/redoc" if _DOCS else None,
              openapi_url="/openapi.json" if _DOCS else None)

_REQUEST_ID_OK = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")


def _safe_request_id(value: str | None) -> str:
    """Accept a caller's trace id only when it is short and plain.

    The id is echoed in a response header and written to every log line and
    event, so an arbitrary client string would be log injection by design.
    """
    if value and _REQUEST_ID_OK.match(value):
        return value
    return new_id("req")

MAX_UPLOAD_BYTES = settings.governance.max_upload_bytes_per_file
MAX_UPLOAD_FILES = settings.governance.max_upload_files_per_request
ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}

#: Endpoints reachable without credentials. Everything else needs a principal.
#: The static shell is included so a token-authenticated SPA can still load;
#: every API call it makes is still authenticated.
PUBLIC_PATHS = {"/api/live", "/api/health", "/api/ready", "/openapi.json", "/docs",
                "/docs/oauth2-redirect", "/redoc"}
PUBLIC_PREFIXES = ("/static/",)

bus.add_sink(store.record_event)


# --------------------------------------------------------------------------- #
# authentication & authorization dependencies
# --------------------------------------------------------------------------- #
_PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
                  "forwarded", "via")
_LOOPBACK_PEERS = ("127.", "::1", "localhost", "testclient")


def client_address(request: Request) -> str:
    """The throttling key for a caller: the peer, or the proxy's first hop if trusted."""
    if settings.trust_proxy_headers:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()[:64] or "unknown"
    return (request.client.host if request.client else "unknown")[:64]


def _looks_remote(request: Request) -> bool:
    """True when the request evidently did not originate at this machine."""
    if any(h in request.headers for h in _PROXY_HEADERS):
        return True
    peer = request.client.host if request.client else ""
    return bool(peer) and not peer.startswith(_LOOPBACK_PEERS)


_ARTIFACT_PATH = re.compile(r"^/api/artifacts/[^/]+$")


def _ticket_scope_for(request: Request) -> str | None:
    """The one ticket scope that may authenticate this request, if any.

    Tickets exist for reads a browser makes without scripting (the event stream
    and screenshots). They are never accepted for any other method or route.
    """
    if request.method not in ("GET", "HEAD"):
        return None
    path = request.url.path
    if path == "/api/stream":
        return tickets.STREAM
    if _ARTIFACT_PATH.match(path):
        return tickets.ARTIFACTS
    return None


def _authenticate_with_ticket(request: Request, client: str) -> Principal | None:
    scope = _ticket_scope_for(request)
    presented = request.query_params.get("ticket")
    if scope is None or not presented:
        return None
    gate = rate_limiter.peek("auth_failure", client)
    if not gate.allowed:
        raise RateLimitRejection(gate)
    try:
        ticket = tickets.signer.verify(presented, scope)
    except tickets.TicketError:
        counters.incr("auth.ticket_rejected")
        rate_limiter.charge("auth_failure", client, 1.0, str(request.url.path),
                            request.headers.get("x-request-id"))
        raise NotAuthenticated("ticket is not valid")
    principal = ticket.principal()
    request.state.principal = principal
    return principal


def authenticate(request: Request) -> Principal:
    """Resolve the caller. Raises 401 rather than guessing who they are.

    Two guards sit around the credential check itself:

    * a client that has already failed too often is refused *before* any
      verification work is done (guessing brake, and no CPU lever); and
    * anonymous "local operator" access is honoured only for a request that
      demonstrably came from this machine, never one relayed by a proxy.
    """
    presented = extract_credential(dict(request.headers))
    client = client_address(request)
    if not presented:
        ticketed = _authenticate_with_ticket(request, client)
        if ticketed is not None:
            return ticketed
    if presented:
        gate = rate_limiter.peek("auth_failure", client)
        if not gate.allowed:
            counters.incr("ratelimit.auth_failure")
            raise RateLimitRejection(gate)
    elif settings.auth.mode == "local" and _looks_remote(request):
        counters.incr("auth.rejected_remote_local")
        raise NotAuthenticated("anonymous access is limited to the local machine")
    principal = authenticator.authenticate(presented)
    if principal is None:
        counters.incr("auth.failed")
        if presented:
            decision = rate_limiter.charge("auth_failure", client, 1.0, str(request.url.path),
                                           request.headers.get("x-request-id"))
            if not decision.allowed:
                raise RateLimitRejection(decision)
        raise NotAuthenticated("no valid credential presented")
    request.state.principal = principal
    return principal


def principal_of(request: Request) -> Principal:
    p = getattr(request.state, "principal", None)
    if p is None:
        p = authenticate(request)
    return p


CurrentPrincipal = Depends(authenticate)


# --------------------------------------------------------------------------- #
# request pipeline
# --------------------------------------------------------------------------- #
@app.middleware("http")
async def _request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
    request_id = _safe_request_id(request.headers.get("x-request-id"))
    started = time.time()
    path = str(request.url.path)
    is_api = path.startswith("/api/")
    public = path in PUBLIC_PATHS or any(path.startswith(p) for p in PUBLIC_PREFIXES)

    response: Response | None = None
    status = 500
    principal: Principal | None = None
    try:
        if is_api and not public:
            principal = await asyncio.to_thread(authenticate, request)
        with Correlation(request_id, principal.id if principal else None):
            downstream = await call_next(request)
            response = downstream
            status = downstream.status_code
    except NotAuthenticated as exc:
        status = exc.http_status
        counters.incr("auth.rejected")
        response = JSONResponse(status_code=status,
                                content={"error": "unauthenticated",
                                         "message": exc.public_message},
                                headers={"WWW-Authenticate": "Bearer"})
    except NotAuthorized as exc:
        # 404, not 403: "forbidden" and "absent" must be indistinguishable.
        status = exc.http_status
        counters.incr("authz.hidden")
        response = JSONResponse(status_code=status,
                                content={"error": "not_found",
                                         "message": exc.public_message})
    except PermissionDenied as exc:
        status = exc.http_status
        counters.incr("authz.denied")
        response = JSONResponse(status_code=status,
                                content={"error": "forbidden",
                                         "message": exc.public_message})
    except LimitExceeded as exc:
        status = 429
        counters.incr("ratelimit.governance")
        response = JSONResponse(status_code=status, content=exc.body(),
                                headers={"Retry-After": "1"})
    except RateLimitRejection as exc:
        status = 429
        counters.incr("ratelimit.api")
        response = JSONResponse(status_code=status, content=exc.decision.body(),
                                headers=exc.decision.headers())
    finally:
        duration_ms = int((time.time() - started) * 1000)
        if response is None:
            # An unexpected error: let it propagate to the server error handler
            # rather than disguising it as a normal response.
            raise

    response.headers["X-Request-Id"] = request_id
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    # Generated-app content is framed by the UI: deny framing of the control
    # plane itself and restrict resource loading (the preview route sets its
    # own, more permissive-but-sandboxed policy below).
    if not is_api and not path.startswith("/preview/"):
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; "
            "script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'self'; object-src 'none'; base-uri 'self'")
    if is_api:
        # Rate-limit headers ride along on every API response so a client can
        # back off without a dedicated discovery call.
        tier = _read_tier(request)
        rule = settings.rate_limits.rule_for(tier)
        response.headers.setdefault("X-RateLimit-Tier", tier)
        response.headers.setdefault("X-RateLimit-Limit", str(rule.limit))
        bus.publish("http.request", None, path=path, method=request.method,
                    status=status, duration_ms=duration_ms, request_id=request_id,
                    user_id=principal.id if principal else None,
                    principal=principal.method if principal else None)
    return response


# Outermost: refuse an oversized body before anything else sees it. Registered
# after the request-context middleware because the last one added wraps the rest.
# Passed as a factory rather than the class so the ASGI contract is explicit.
app.add_middleware(lambda app: BodyLimitMiddleware(app))  # type: ignore[arg-type]


class RateLimitRejection(Exception):
    def __init__(self, decision) -> None:
        super().__init__("rate limited")
        self.decision = decision


_READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def _read_tier(request: Request) -> str:
    if request.method in _READ_METHODS:
        return "api_read"
    return "api_write"


def _charge(request: Request, tier: str | None = None, cost: float = 1.0) -> None:
    """Apply the tier appropriate to this request.

    Raises :class:`RateLimitRejection`, which the middleware renders as a
    structured 429. Nothing about the limiter's internals reaches the client.
    """
    p = getattr(request.state, "principal", None)
    subject = p.id if p else "anonymous"
    tier = tier or _read_tier(request)
    path = str(request.url.path)
    decision = rate_limiter.charge(tier, subject, cost, path,
                                   request.headers.get("x-request-id"))
    if not decision.allowed:
        counters.incr(f"ratelimit.{tier}")
        raise RateLimitRejection(decision)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _resource(kind: ResourceKind, resource_id: str):
    return ownership.resolve(kind, resource_id)


def _require_owned(request: Request, kind: ResourceKind, resource_id: str,
                   permission: Permission):
    """Ownership gate. Raises :class:`NotAuthorized` (rendered as 404)."""
    p = principal_of(request)
    chain = _resource(kind, resource_id)
    if chain is None or chain.owner_id is None:
        raise NotAuthorized(f"{kind.value} unavailable")
    if not p.owns(chain.owner_id):
        counters.incr("authz.denied")
        bus.publish("authz.denied", chain.run_id, **audit_decision(
            p, permission, chain.as_resource(), False, "not the owner"))
        raise NotAuthorized(f"{kind.value} unavailable")
    return chain


def _run_or_404(request: Request, run_id: str) -> RunState:
    _require_owned(request, ResourceKind.RUN, run_id, Permission.RUN_READ)
    run = orchestrator.snapshot(run_id) or store.get_run(run_id)
    if not run:
        raise NotAuthorized("run unavailable")
    return run


def _project_or_404(request: Request, project_id: str) -> Project:
    _require_owned(request, ResourceKind.PROJECT, project_id, Permission.PROJECT_READ)
    project = store.get_project(project_id)
    if not project:
        raise NotAuthorized("project unavailable")
    return project


def _run_summary(run: RunState) -> dict[str, Any]:
    comparison = run.latest_comparison()
    tests = run.tests[-1] if run.tests else None
    return {
        "id": run.id, "project_id": run.project_id, "status": run.status.value,
        "phase": run.phase.value, "iteration": run.iteration, "max_iterations": run.max_iterations,
        "request": run.request, "created_at": run.created_at, "updated_at": run.updated_at,
        "finished_at": run.finished_at, "mode": run.mode,
        "open_findings": len(run.open_findings()),
        "score": comparison.overall_score if comparison else None,
        "tests": {"passed": tests.passed, "failed": tests.failed} if tests else None,
        "verdict": run.verification.verdict if run.verification else None,
        "files_changed": len({c.path for c in run.changes}),
        "model_calls": run.model_calls,
        "owner_id": run.owner_id,
        "cancel_requested": run.cancel_requested,
        "checkpoints": len(run.workspace_checkpoints),
    }


# --------------------------------------------------------------------------- #
# operational endpoints
# --------------------------------------------------------------------------- #
@app.get("/api/live")
async def live() -> dict[str, Any]:
    """Liveness: is the process able to answer at all? Touches no dependency."""
    result = liveness()
    return {"ok": result.ok, "time": time.time(),
            "checks": [c.as_dict() for c in result.checks]}


@app.get("/api/ready")
async def ready() -> Response:
    """Readiness: can this instance serve work right now?

    Verifies only what is required to accept a job, reports the optional
    browser runtime separately, and never performs an expensive operation.
    ``db`` is retained as an explicit, non-sensitive summary of the persistence
    check because operators and probes already depend on it.
    """
    # Readiness touches SQLite and the filesystem; keep it off the event loop.
    result = await asyncio.to_thread(readiness)
    by_name = {c.name: c for c in result.checks}
    body = {"ok": result.ok, "time": time.time(),
            "checks": [c.as_dict() for c in result.checks]}
    db = by_name.get("persistence")
    body["db"] = {"ok": bool(db and db.ok), "detail": db.detail if db else "unknown"}
    browser = by_name.get("browser")
    body["browser"] = {"available": bool(browser and browser.ok),
                       "detail": browser.detail if browser else "unknown"}
    if not result.ok:
        body["failing"] = result.failing_required()
    # Orchestrators (load balancers, Kubernetes) act on the status code, not the
    # body: not-ready must be a 503 or it is not a readiness probe at all.
    return JSONResponse(body, status_code=200 if result.ok else 503)


@app.get("/api/health")
async def health(request: Request) -> dict[str, Any]:
    """Detailed capability report. Authenticated; reports no secret values."""
    p = principal_of(request)
    return {
        "ok": True, "time": time.time(), "user_id": p.id,
        "browser": {"available": capabilities()["browser_available"]},
        "routing_policy": model_router.policy,
        "budgets": settings.budgets.__dict__,
        "projects": len(store.list_projects(p.id if not p.is_admin else None)),
        "active_runs": [r for r, t in orchestrator.tasks.items() if not t.done()],
        "capabilities": capabilities(),
        "limits": public_detail(),
    }


@app.get("/api/me")
async def me(request: Request) -> dict[str, Any]:
    p = principal_of(request)
    return {"principal": p.describe(), "usage": governor.usage(p.id),
            "grants": sorted(x.value for x in _grants(p))}


def _grants(p: Principal):
    from ..authz import authorizer
    return authorizer.grants_for(p)


@app.get("/api/usage")
async def usage(request: Request) -> dict[str, Any]:
    p = principal_of(request)
    data = dict(governor.usage(p.id))
    # Model spend is per credential owner, so a bring-your-own-key caller can
    # see exactly what their key has cost today and against which cap.
    data["models"] = model_router.usage_of(p.id)
    data["daily_spend_cap_usd"] = settings.governance.max_cost_usd_per_user_per_day
    return data


# --------------------------------------------------------------------------- #
# platform metadata
# --------------------------------------------------------------------------- #
@app.get("/api/agents")
async def agents(request: Request) -> list[dict[str, Any]]:
    _charge(request)
    return registry.describe()


@app.get("/api/models")
async def models(request: Request) -> dict[str, Any]:
    _charge(request)
    # Availability is resolved for *this* principal: a caller who brought their
    # own key sees the providers they can actually use, not the installation's.
    p = principal_of(request)

    def snapshot() -> dict[str, Any]:
        # Availability probes real endpoints for keyless providers, so this runs
        # off the event loop: a slow local endpoint must not stall every request.
        return {
            "policy": model_router.policy,
            "models": [{**m.model_dump(mode="json"),
                        "available": model_router.provider_available(m.provider, user_id=p.id),
                        "health": model_router.health_of(m.id, p.id).model_dump()}
                       for m in catalog.all()],
            "providers": model_router.provider_status(p.id),
            "totals": {"calls": model_router.total_calls,
                       "cost_usd": round(model_router.total_cost, 4)},
            "your_usage": model_router.usage_of(p.id),
        }

    return await asyncio.to_thread(snapshot)


@app.post("/api/models/policy")
async def set_policy(request: Request, payload: dict[str, str]) -> dict[str, Any]:
    _charge(request)
    from ..authz import authorizer
    authorizer.check_platform(principal_of(request), Permission.MODEL_CONFIG_WRITE)
    policy = payload.get("policy", "balanced")
    if policy not in ("quality", "balanced", "economy"):
        raise HTTPException(400, "policy must be quality | balanced | economy")
    model_router.policy = policy
    bus.publish("routing.policy_changed", None, policy=policy)
    return {"policy": policy}


@app.post("/api/models/simulate")
async def simulate_routing(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """Explain which model would be chosen for a capability profile."""
    _charge(request)
    needs = {}
    for k, v in (payload.get("needs") or {}).items():
        try:
            needs[Capability(k)] = float(v)
        except ValueError:
            continue
    hard = []
    for k in payload.get("hard", []):
        try:
            hard.append(Capability(k))
        except ValueError:
            continue
    req = CapabilityRequest(needs=needs or {Capability.TEXT: 0.6}, hard=hard,
                            prefer=payload.get("prefer"), label=payload.get("label", "simulation"),
                            min_context_tokens=int(payload.get("min_context_tokens", 8000)))
    user_id = principal_of(request).id
    decision = await asyncio.to_thread(model_router.rank, req, None, user_id)
    return decision.model_dump(mode="json")


@app.get("/api/providers")
async def providers(request: Request) -> list[dict[str, Any]]:
    """Provider status with safe secret references — never a credential value."""
    _charge(request)
    p = principal_of(request)
    def snapshot() -> list[dict[str, Any]]:
        # Provider probes and secret-file reads are blocking: keep them off the
        # loop so opening the Providers panel cannot freeze the control plane.
        out = []
        for status in model_router.provider_status(p.id):
            ref = secrets.ref(status["provider"], p.id)
            out.append({**status, "credential": ref.fingerprint,
                        "credential_ref": ref.id, "credential_source": ref.source,
                        "configured": ref.configured})
        return out

    return await asyncio.to_thread(snapshot)


def _set_credentials(request: Request, provider: str, payload: dict[str, str],
                     scope_owner: str | None) -> dict[str, Any]:
    from ..authz import authorizer
    from ..config import set_credential

    p = principal_of(request)
    authorizer.check_platform(p, Permission.CREDENTIAL_MANAGE)
    if provider not in model_router.adapters:
        raise HTTPException(404, "unknown provider")
    api_key = payload.get("api_key")
    base_url = payload.get("base_url")
    # A write that does not change the key must not silently reuse it against a
    # new host: changing the base URL requires re-supplying the key, otherwise
    # the stored credential would be sent to an attacker-chosen endpoint.
    if base_url and not api_key and scope_owner is None:
        current = secrets.ref(provider, p.id)
        if current.configured:
            raise HTTPException(400,
                                "changing base_url requires re-supplying api_key in the "
                                "same request")
    try:
        if scope_owner:
            secrets.set_principal_credential(scope_owner, provider, api_key, base_url)
        else:
            set_credential(provider, api_key, base_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except SecretScopeError as exc:
        raise HTTPException(400, str(exc))
    model_router.invalidate_availability()
    ref = secrets.ref(provider, scope_owner or p.id)
    bus.publish("provider.configured", None, provider=provider, scope=ref.scope,
                owner_id=ref.owner_id, available=model_router.provider_available(provider))
    return {"provider": provider, "available": model_router.provider_available(provider),
            "credential": ref.fingerprint, "credential_ref": ref.id,
            "scope": ref.scope, "source": ref.source}


@app.post("/api/providers/{provider}/credentials")
async def set_provider_credentials(request: Request, provider: str,
                                   payload: dict[str, str]) -> dict[str, Any]:
    _charge(request)
    return _set_credentials(request, provider, payload, None)


# --------------------------------------------------------------------------- #
# bring your own key (self-service, principal scope)
#
# Any authenticated principal may store a key for *themselves*: it is used only
# for their runs (the router and every adapter resolve credentials per owner),
# it is never readable back, and it never affects another account. Managing the
# shared platform credential stays an admin action above.
# --------------------------------------------------------------------------- #
@app.post("/api/me/providers/{provider}/credentials")
async def set_my_provider_credentials(request: Request, provider: str,
                                      payload: dict[str, str]) -> dict[str, Any]:
    _charge(request)
    p = principal_of(request)
    if provider not in model_router.adapters:
        raise HTTPException(404, "unknown provider")
    api_key = payload.get("api_key")
    base_url = payload.get("base_url")
    # Same guard as the platform path: re-pointing an existing key at a new host
    # without re-supplying it would send the stored credential to that host.
    if base_url and not api_key:
        current = secrets.ref(provider, p.id)
        if current.configured and current.scope == PRINCIPAL_SCOPE:
            raise HTTPException(400, "changing base_url requires re-supplying api_key in "
                                     "the same request")
    try:
        ref = secrets.set_principal_credential(p.id, provider, api_key, base_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except SecretScopeError as exc:
        raise HTTPException(400, str(exc))
    model_router.invalidate_availability(p.id)
    available = model_router.provider_available(provider, user_id=p.id)
    bus.publish("provider.configured", None, provider=provider, scope=ref.scope,
                owner_id=p.id, available=available)
    return {"provider": provider, "scope": ref.scope, "configured": ref.configured,
            "credential": ref.fingerprint, "available": available, "source": ref.source}


@app.delete("/api/me/providers/{provider}/credentials")
async def clear_my_provider_credentials(request: Request, provider: str) -> dict[str, Any]:
    _charge(request)
    p = principal_of(request)
    if provider not in model_router.adapters:
        raise HTTPException(404, "unknown provider")
    ref = secrets.set_principal_credential(p.id, provider, "")
    model_router.invalidate_availability(p.id)
    bus.publish("provider.configured", None, provider=provider, scope=ref.scope,
                owner_id=p.id, available=ref.configured)
    # ``ref`` falls back to a platform key when one exists, which is why the
    # scope is reported alongside the state: removing your key is not the same
    # as having no credential at all.
    return {"provider": provider, "removed": True, "scope": ref.scope,
            "configured": ref.configured}


# --------------------------------------------------------------------------- #
# API credentials (tokens)
# --------------------------------------------------------------------------- #
@app.post("/api/credentials")
async def mint_credential(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """Mint an API token for a principal. The plaintext is returned exactly once."""
    from ..authz import authorizer
    _charge(request)
    p = principal_of(request)
    authorizer.check_platform(p, Permission.CREDENTIAL_MANAGE)
    target = str(payload.get("user_id") or p.id)
    if target != p.id and not p.is_admin:
        raise PermissionDenied("cannot mint a credential for another user")
    plaintext, rec = token_store.mint(target, label=str(payload.get("label", "")),
                                       roles=tuple(payload.get("roles") or ()))
    bus.publish("credential.minted", None, token_id=rec.id, user_id=target,
                roles=list(rec.roles))
    return {"token": plaintext, **rec.public()}


@app.get("/api/credentials")
async def list_credentials(request: Request) -> list[dict[str, Any]]:
    from ..authz import authorizer
    _charge(request)
    p = principal_of(request)
    authorizer.check_platform(p, Permission.CREDENTIAL_MANAGE)
    recs = token_store.list()
    if not p.is_admin:
        recs = [r for r in recs if r.user_id == p.id]
    return [r.public() for r in recs]


@app.delete("/api/credentials/{token_id}")
async def revoke_credential(request: Request, token_id: str) -> dict[str, Any]:
    from ..authz import authorizer
    _charge(request)
    p = principal_of(request)
    authorizer.check_platform(p, Permission.CREDENTIAL_MANAGE)
    rec = next((r for r in token_store.list() if r.id == token_id), None)
    if rec is None or (rec.user_id != p.id and not p.is_admin):
        raise HTTPException(404, "credential not found")
    token_store.revoke(token_id)
    bus.publish("credential.revoked", None, token_id=token_id, user_id=rec.user_id)
    return {"revoked": token_id}


# --------------------------------------------------------------------------- #
# projects
# --------------------------------------------------------------------------- #
@app.get("/api/projects")
async def list_projects(request: Request) -> list[dict[str, Any]]:
    _charge(request)
    p = principal_of(request)
    out = []
    for project in store.list_projects(None if p.is_admin else p.id):
        runs = store.list_runs(project.id, limit=5)
        app_proc = runtime_manager.get(project.id)
        out.append({**project.model_dump(mode="json"), "runs": runs,
                    "running": bool(app_proc and app_proc.alive())})
    return out


@app.post("/api/projects")
async def create_project(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    from ..authz import authorizer
    _charge(request, "project_create")
    p = principal_of(request)
    authorizer.check_platform(p, Permission.PROJECT_CREATE)
    name = (payload.get("name") or "Untitled project").strip()[:80]
    slug = slugify(name)
    root = WORKSPACES_DIR / slug
    suffix = 1
    while root.exists() and any(root.iterdir()) and not payload.get("adopt"):
        suffix += 1
        root = WORKSPACES_DIR / f"{slug}-{suffix}"
    root.mkdir(parents=True, exist_ok=True)
    adopted = bool(payload.get("adopt")) and any(root.iterdir())
    project = Project(name=name, slug=root.name, root=str(root),
                      description=payload.get("description", ""),
                      adopted=adopted, owner_id=p.id,
                      # An adopted workspace is the user's code: Helix may
                      # checkpoint it but must never hard-reset it.
                      helix_owned=not adopted)
    store.save_project(project)
    ownership.set_owner(ResourceKind.PROJECT, project.id, p.id)
    checkpoint_manager.mark_ownership(project.id, project.helix_owned)
    bus.publish("project.created", None, project=project.model_dump(mode="json"),
                user_id=p.id)
    return project.model_dump(mode="json")


@app.get("/api/projects/{project_id}")
async def get_project(request: Request, project_id: str) -> dict[str, Any]:
    _charge(request)
    project = _project_or_404(request, project_id)
    # Workspace construction shells out (git init); keep it off the loop.
    ws = await asyncio.to_thread(Workspace, project.root)
    tree, stats = await asyncio.to_thread(lambda: (ws.tree(), ws.stats()))
    app_proc = runtime_manager.get(project.id)
    return {**project.model_dump(mode="json"), "files": tree,
            "stats": stats, "runs": store.list_runs(project.id, limit=25),
            "running": bool(app_proc and app_proc.alive()),
            "checkpoints": checkpoint_manager.status(project.root),
            "preview": f"/preview/{project.id}/" if app_proc and app_proc.alive() else None}


@app.delete("/api/projects/{project_id}")
async def delete_project(request: Request, project_id: str,
                         purge_files: bool = False) -> dict[str, Any]:
    """Delete a project's records; delete its files only when asked, and only if Helix owns them.

    ``purge_files`` removes the workspace directory itself. It is refused for an
    adopted project (that is the user's own code) and for any path that is not
    strictly inside the workspace root, so no request can turn into a recursive
    delete of arbitrary files.
    """
    from ..authz import authorizer
    _charge(request)
    project = _project_or_404(request, project_id)
    chain = _resource(ResourceKind.PROJECT, project_id)
    authorizer.check_owned(principal_of(request), Permission.PROJECT_DELETE,
                           chain.as_resource() if chain else None, reveal=True)
    purge_root: Path | None = None
    if purge_files:
        candidate = Path(project.root).resolve()
        base = WORKSPACES_DIR.resolve()
        inside = candidate != base and base in candidate.parents
        if project.adopted or not project.helix_owned or not inside:
            raise HTTPException(409, "this workspace is not Helix-owned; its files are not "
                                     "deleted by Helix")
        purge_root = candidate
    run_rows = store.list_runs(project_id, limit=1000)
    tasks = []
    for row in run_rows:
        orchestrator.request_cancel(row["id"], "project deleted")
        task = orchestrator.tasks.get(row["id"])
        if task is not None and not task.done():
            tasks.append(task)
    if tasks:
        # Let the runs unwind before their rows vanish: a run that is still
        # writing would otherwise re-create state for a project that is gone.
        await asyncio.wait(tasks, timeout=15)
    await asyncio.to_thread(runtime_manager.stop, project_id)
    for row in run_rows:
        checkpoint_manager.drop_run(row["id"])
    store.delete_project(project_id)
    if purge_root is not None:
        import shutil
        await asyncio.to_thread(shutil.rmtree, purge_root, True)
    bus.publish("project.deleted", None, project_id=project_id, user_id=project.owner_id,
                files_purged=purge_root is not None)
    return {"deleted": project_id, "files_purged": purge_root is not None}


@app.get("/api/projects/{project_id}/file")
async def read_file(request: Request, project_id: str, path: str) -> dict[str, Any]:
    from ..authz import authorizer
    _charge(request)
    project = _project_or_404(request, project_id)
    chain = _resource(ResourceKind.PROJECT, project_id)
    authorizer.check_owned(principal_of(request), Permission.WORKSPACE_READ,
                           chain.as_resource() if chain else None)
    # Read-side guard: never serve secrets, keys, or helix backups through
    # the API even though they live inside the jail.
    _DENIED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".env")
    _DENIED_NAMES = (".env", "id_rsa", "id_ed25519", "secrets.json")
    _DENIED_PARTS = (".git", ".helix")
    low = path.replace("\\", "/").lower()
    if (any(low.endswith(s) for s in _DENIED_SUFFIXES)
            or low.split("/")[-1] in _DENIED_NAMES
            or any(part in _DENIED_PARTS for part in low.split("/"))):
        raise HTTPException(403, "file is not readable via the API")
    ws = Workspace(project.root)
    try:
        return {"path": path, "content": ws.read(path)}
    except WorkspaceError:
        # Uniform 404: an unreadable path and an absent one are the same answer.
        raise HTTPException(404, "file not found")
    except Exception:
        raise HTTPException(404, "file not found")


@app.post("/api/projects/{project_id}/runtime/{action}")
async def runtime_control(request: Request, project_id: str, action: str) -> dict[str, Any]:
    from ..authz import authorizer
    from ..execution.runner import runtime_manager
    _charge(request)
    project = _project_or_404(request, project_id)
    chain = _resource(ResourceKind.PROJECT, project_id)
    authorizer.check_owned(principal_of(request), Permission.EXECUTION_CONTROL,
                           chain.as_resource() if chain else None)
    if action == "stop":
        runtime_manager.stop(project_id)
        return {"running": False}
    if action in ("start", "restart"):
        # ensure() spawns a process and blocks up to ~25 s on health probes:
        # never hold the event loop while unrelated requests starve.
        def _ensure_blocking() -> tuple:
            ws = Workspace(project.root)
            from ..workspace.repo import profile as repo_profile
            prof = repo_profile(ws)
            return runtime_manager.ensure(
                project.id, ws.root, prof.run_command, restart=(action == "restart"))
        app_proc, healthy, detail = await asyncio.to_thread(_ensure_blocking)
        return {"running": app_proc.alive(), "healthy": healthy, "detail": detail,
                "preview": f"/preview/{project.id}/"}
    raise HTTPException(400, "action must be start | restart | stop")


@app.get("/api/projects/{project_id}/checkpoints")
async def project_checkpoints(request: Request, project_id: str) -> dict[str, Any]:
    from ..authz import authorizer
    _charge(request)
    project = _project_or_404(request, project_id)
    chain = _resource(ResourceKind.PROJECT, project_id)
    authorizer.check_owned(principal_of(request), Permission.CHECKPOINT_READ,
                           chain.as_resource() if chain else None)
    return {"status": checkpoint_manager.status(project.root),
            "history": checkpoint_manager.history(project.root, limit=20),
            "helix_owned": project.helix_owned}


# --------------------------------------------------------------------------- #
# runs
# --------------------------------------------------------------------------- #
@app.get("/api/runs")
async def list_runs(request: Request, project_id: str | None = None) -> list[dict[str, Any]]:
    _charge(request)
    p = principal_of(request)
    if project_id:
        _project_or_404(request, project_id)
    rows = store.list_runs(project_id, owner_id=None if p.is_admin else p.id)
    out = []
    for row in rows:
        run = orchestrator.snapshot(row["id"]) or store.get_run(row["id"])
        if run:
            out.append(_run_summary(run))
    return out


@app.post("/api/projects/{project_id}/runs")
async def create_run(http_request: Request, project_id: str, request: str = Form(...),
                     mode: str = Form("autonomous"),
                     max_iterations: int = Form(4),
                     references: list[UploadFile] = File(default=[])) -> dict[str, Any]:
    # Run creation is the expensive tier: it starts paid, long-lived work.
    _charge(http_request, "run_create")
    p = principal_of(http_request)
    project = _project_or_404(http_request, project_id)
    chain = _resource(ResourceKind.PROJECT, project_id)
    authorizer.check_owned(p, Permission.RUN_CREATE, chain.as_resource() if chain else None)
    if not request.strip():
        raise HTTPException(400, "request text is required")
    if mode not in ("autonomous", "supervised"):
        raise HTTPException(400, "mode must be autonomous | supervised")
    try:
        max_iterations = int(max_iterations)
    except (TypeError, ValueError):
        raise HTTPException(400, "max_iterations must be an integer")
    # Reject oversized bodies before buffering file contents into memory.
    if http_request.headers.get("content-length"):
        try:
            if int(http_request.headers["content-length"]) > MAX_UPLOAD_BYTES * 4:
                raise HTTPException(413, "request body too large")
        except ValueError:
            pass
    if len(references or []) > MAX_UPLOAD_FILES:
        raise HTTPException(400, f"at most {MAX_UPLOAD_FILES} reference images per run")
    refs: list[tuple[bytes, str]] = []
    for upload in references or []:
        # Enforce the size cap incrementally instead of buffering an
        # unbounded body and checking afterwards.
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_UPLOAD_BYTES:
                raise HTTPException(413, f"{_safe_name(upload.filename)} exceeds the "
                                         f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit")
            chunks.append(chunk)
        data = b"".join(chunks)
        if not data:
            continue
        ctype = (upload.content_type or "").split(";")[0].strip().lower()
        if ctype not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(415, f"unsupported reference type: {upload.content_type}")
        # Extension must agree with the declared media type (client filename
        # is attacker-controlled and previously drove artifact suffixes).
        fname = (upload.filename or "reference.png").lower()
        ok_ext = {"image/png": (".png",), "image/jpeg": (".jpg", ".jpeg"),
                  "image/webp": (".webp",), "image/gif": (".gif",)}[ctype]
        if not fname.endswith(ok_ext):
            raise HTTPException(415, f"filename does not match {ctype}")
        # Content must actually be the declared image type: a declared type with
        # arbitrary bytes is how a polyglot reaches an image decoder.
        if not _sniff_image(data):
            raise HTTPException(415, f"content does not look like {ctype}")
        # Metered by bytes, separately from the run-creation request tier.
        rate_limiter.consume_bytes(p.id, total, str(http_request.url.path),
                                   http_request.headers.get("x-request-id"))
        governor.check_upload(p.id, len(refs) + 1, total)
        refs.append((data, _safe_name(upload.filename) or "reference.png"))
    try:
        run = orchestrator.create_run(project, request, refs, mode=mode,
                                      max_iterations=max_iterations, user_id=p.id)
    except ShuttingDown:
        raise HTTPException(503, "the service is shutting down and is not accepting new runs")
    orchestrator.start(run)
    return _run_summary(run)


_RESERVED_NAMES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                   *(f"lpt{i}" for i in range(1, 10))}


def _safe_name(name: str | None) -> str:
    """Reduce a client-supplied filename to something safe to store and echo.

    The name ends up in a ``Content-Disposition`` header, an artifact record and
    the UI, so it is not merely stripped of directories: every character outside
    ``[A-Za-z0-9._ -]`` (quotes, semicolons, control and bidi characters) becomes
    ``_``, device names are defused, and the *extension survives truncation* so
    the stored media type stays correct.
    """
    if not name:
        return ""
    base = Path(str(name).replace("\\", "/")).name
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    clean = lambda s: re.sub(r"[^A-Za-z0-9._ -]", "_", s)  # noqa: E731
    stem, ext = clean(stem).lstrip("."), clean(ext)[:10]
    if stem.lower() in _RESERVED_NAMES:
        stem = f"_{stem}"
    stem = stem.strip(" .") or "file"
    max_stem = max(1, 120 - (len(ext) + 1 if ext else 0))
    return f"{stem[:max_stem]}.{ext}" if ext else stem[:120]


_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")


def _sniff_image(data: bytes) -> bool:
    if data[:8] == _IMAGE_MAGIC[0]:
        return True
    if data[:3] == _IMAGE_MAGIC[1]:
        return True
    if data[:6] in (_IMAGE_MAGIC[2], _IMAGE_MAGIC[3]):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


@app.get("/api/runs/{run_id}")
async def get_run(request: Request, run_id: str) -> dict[str, Any]:
    _charge(request)
    run = _run_or_404(request, run_id)
    project = store.get_project(run.project_id)
    app_proc = runtime_manager.get(run.project_id)
    data = run.model_dump(mode="json")
    data["summary"] = _run_summary(run)
    data["project"] = project.model_dump(mode="json") if project else None
    data["preview"] = (f"/preview/{run.project_id}/" if app_proc and app_proc.alive() else None)
    data["artifacts"] = [a.model_dump(mode="json") for a in store.list_artifacts(run_id)]
    data["checkpoints"] = [c for c in run.workspace_checkpoints]
    data["rollbacks"] = run.rollbacks
    token = cancellation_registry.peek(run_id)
    data["cancellation"] = token.snapshot() if token else {"cancelled": run.cancel_requested}
    return scrub(data)


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: str) -> dict[str, Any]:
    from ..authz import authorizer
    _charge(request)
    run = _run_or_404(request, run_id)
    chain = _resource(ResourceKind.RUN, run_id)
    authorizer.check_owned(principal_of(request), Permission.RUN_CANCEL,
                           chain.as_resource() if chain else None)
    reason = "cancelled by operator"
    # Cooperative cancellation is the primary mechanism; ``request_cancel`` also
    # cancels the drive task so the unwind is prompt when the run is parked in a
    # blocking call.
    accepted = orchestrator.request_cancel(run_id, reason)
    current = orchestrator.snapshot(run_id) or run
    return {"cancelled": accepted,
            "cancelling": bool(accepted and current.status.value in ("queued", "running", "paused")),
            "status": current.status.value,
            "reason": reason if accepted else "run already reached a terminal state"}


@app.post("/api/runs/{run_id}/checkpoints/{checkpoint_id}")
async def answer_checkpoint(request: Request, run_id: str, checkpoint_id: str,
                            payload: dict[str, str]) -> dict[str, Any]:
    from ..authz import authorizer
    _charge(request)
    _run_or_404(request, run_id)
    chain = _resource(ResourceKind.RUN, run_id)
    authorizer.check_owned(principal_of(request), Permission.RUN_ANSWER_CHECKPOINT,
                           chain.as_resource() if chain else None)
    ok = orchestrator.answer_checkpoint(run_id, checkpoint_id, payload.get("answer", "approve"),
                                        payload.get("note"))
    if not ok:
        raise HTTPException(404, "checkpoint not found or already answered")
    return {"ok": True}


@app.get("/api/runs/{run_id}/checkpoints")
async def run_checkpoints(request: Request, run_id: str) -> dict[str, Any]:
    _charge(request)
    _run_or_404(request, run_id)
    return {"checkpoints": checkpoint_manager.list_for_run(run_id)}


@app.post("/api/runs/{run_id}/rollback/{checkpoint_id}")
async def rollback_run(request: Request, run_id: str, checkpoint_id: str,
                       payload: dict[str, str] | None = None) -> dict[str, Any]:
    """Restore a workspace to a checkpoint and report the *verified* outcome."""
    from ..authz import authorizer
    _charge(request)
    run = _run_or_404(request, run_id)
    chain = _resource(ResourceKind.RUN, run_id)
    authorizer.check_owned(principal_of(request), Permission.ROLLBACK_PERFORM,
                           chain.as_resource() if chain else None)
    # A rollback writes into the workspace; a cancelled or finished run must not
    # be silently rewritten.
    if run.status.value == "cancelled":
        raise HTTPException(409, "run is cancelled; its workspace is frozen")
    # Never rewrite a workspace underneath a live run: its agents are writing to
    # it and its evidence would be gathered from a tree that changes mid-flight.
    if orchestrator.project_busy(run.project_id):
        raise HTTPException(409, "a run is active on this project; cancel it or wait "
                                 "for it to finish before rolling back")
    payload = payload or {}
    result = await asyncio.to_thread(
        orchestrator.rollback_to, run, checkpoint_id,
        str(payload.get("reason", "operator request")))
    # Never report a rollback that was not verified.
    if not result.ok:
        raise HTTPException(500, "rollback did not verify: " + (result.reason or "unknown"))
    return result.public()


@app.get("/api/runs/{run_id}/report")
async def run_report(request: Request, run_id: str) -> PlainTextResponse:
    _charge(request)
    run = _run_or_404(request, run_id)
    arts = [a for a in store.list_artifacts(run_id) if a.kind == "report"]
    if arts:
        path = store.artifact_path(arts[-1].id)
        if path and path.exists():
            return PlainTextResponse(path.read_text(), media_type="text/markdown")
    return PlainTextResponse(f"# Run {run.id}\n\nNo verification report was produced yet.",
                             media_type="text/markdown")


@app.get("/api/runs/{run_id}/events")
async def run_events(request: Request, run_id: str) -> JSONResponse:
    _charge(request)
    _run_or_404(request, run_id)
    return JSONResponse(scrub(store.run_events(run_id)))


# --------------------------------------------------------------------------- #
# live event stream
# --------------------------------------------------------------------------- #
@app.get("/api/stream")
async def stream(request: Request, run_id: str | None = None) -> StreamingResponse:
    p = principal_of(request)
    _charge(request, "api_read")
    if run_id:
        _run_or_404(request, run_id)
    # An open stream holds a queue and a connection for as long as the client
    # stays: cap them per principal so one caller cannot exhaust the server.
    queue = bus.subscribe(replay_run=run_id)
    try:
        governor.acquire_stream(p.id, queue, is_alive=bus.is_subscribed)
    except BaseException:
        bus.unsubscribe(queue)
        raise
    access = EventAccess(p, run_id)

    async def generator():
        try:
            yield f"data: {json.dumps({'type': 'stream.open', 'run_id': run_id})}\n\n"
            while True:
                if await _client_gone(request):
                    return
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                # Tenant isolation: ownership is resolved off the event loop
                # (it reads the database) and fails closed.
                try:
                    allowed = await asyncio.to_thread(access.visible, event)
                except Exception:
                    allowed = False
                if not allowed:
                    continue
                # Every event crossing the wire passes structural redaction and
                # a value-based leak assertion: a credential cannot reach SSE.
                payload = scrub(event.get("payload") or {})
                try:
                    from ..secrets import find_leaked_secrets
                    leaked = find_leaked_secrets(payload)
                except Exception:
                    leaked = []
                if leaked:
                    bus.publish("secret.leak_blocked", run_id, providers=leaked, sink="sse")
                    continue
                yield f"data: {json.dumps({**event, 'payload': payload}, default=str)}\n\n"
        finally:
            bus.unsubscribe(queue)
            governor.release_stream(p.id, queue)

    return StreamingResponse(generator(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"})


async def _client_gone(request: Request) -> bool:
    try:
        return await request.is_disconnected()
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# artifacts
# --------------------------------------------------------------------------- #
@app.get("/api/artifacts/{artifact_id}")
async def get_artifact(request: Request, artifact_id: str):
    _charge(request)
    # Ownership is resolved before existence is reported, so a missing artifact
    # and someone else's artifact are indistinguishable.
    _require_owned(request, ResourceKind.ARTIFACT, artifact_id, Permission.ARTIFACT_READ)
    art = store.get_artifact(artifact_id)
    path = store.artifact_path(artifact_id)
    if not art or not path or not path.exists():
        raise HTTPException(404, "artifact not found")
    return FileResponse(path, media_type=art.media_type, filename=art.filename)


# --------------------------------------------------------------------------- #
# application preview proxy
# --------------------------------------------------------------------------- #
@app.api_route("/preview/{project_id}", methods=["GET"])
async def preview_root(request: Request, project_id: str):
    _require_owned(request, ResourceKind.PROJECT, project_id, Permission.PROJECT_READ)
    return Response(status_code=307, headers={"Location": f"/preview/{project_id}/"})


@app.api_route("/preview/{project_id}/{path:path}", methods=["GET", "HEAD"])
async def preview(request: Request, project_id: str, path: str):
    _require_owned(request, ResourceKind.PROJECT, project_id, Permission.PROJECT_READ)
    _charge(request, "api_read")
    return await _serve_preview(request, project_id, path)


@app.api_route("/preview-t/{ticket}/{project_id}", methods=["GET"])
async def preview_ticketed_root(request: Request, ticket: str, project_id: str):
    return Response(status_code=307,
                    headers={"Location": f"/preview-t/{ticket}/{project_id}/"})


@app.api_route("/preview-t/{ticket}/{project_id}/{path:path}", methods=["GET", "HEAD"])
async def preview_ticketed(request: Request, ticket: str, project_id: str, path: str):
    """Preview for a browser frame that cannot send an auth header.

    The ticket sits in the *path* (not the query) so the iframe's relative
    sub-resource URLs inherit it. It is scoped to this one project's preview and
    is still checked against ownership on every request.
    """
    client = client_address(request)
    gate = rate_limiter.peek("auth_failure", client)
    if not gate.allowed:
        raise RateLimitRejection(gate)
    try:
        granted = tickets.signer.verify(ticket, tickets.PREVIEW + project_id)
    except tickets.TicketError:
        counters.incr("auth.ticket_rejected")
        rate_limiter.charge("auth_failure", client, 1.0, "/preview-t", None)
        raise NotAuthenticated("ticket is not valid")
    request.state.principal = granted.principal()
    _require_owned(request, ResourceKind.PROJECT, project_id, Permission.PROJECT_READ)
    _charge(request, "api_read")
    return await _serve_preview(request, project_id, path)


MAX_PREVIEW_BYTES = 8 * 1024 * 1024
#: ``sandbox`` makes even a top-level navigation to the preview an opaque origin,
#: so model-authored script can never act with the control centre's origin (no
#: ``window.opener`` reach-back, no same-origin calls to ``/api``).
PREVIEW_CSP = ("sandbox allow-scripts allow-forms allow-modals; "
               "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
               "frame-ancestors 'self'; object-src 'none'; base-uri 'none'")


async def _serve_preview(request: Request, project_id: str, path: str) -> Response:
    app_proc = runtime_manager.get(project_id)
    if not app_proc or not app_proc.alive():
        return HTMLResponse(
            "<body style='font:14px system-ui;background:#0d1117;color:#8b949e;padding:24px'>"
            "The application is not running. Start a run or press “Start app”.</body>",
            status_code=503)
    url = f"http://127.0.0.1:{app_proc.port}/{path}"
    chunks: list[bytes] = []
    total = 0
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            async with client.stream(request.method, url,
                                     params=dict(request.query_params)) as upstream:
                status_code = upstream.status_code
                upstream_headers = dict(upstream.headers)
                # Cap *while receiving*: a runaway generated app must not be able
                # to make the control plane buffer an unbounded body first.
                async for chunk in upstream.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_PREVIEW_BYTES:
                        return HTMLResponse("<body>Preview response too large.</body>",
                                            status_code=502)
                    chunks.append(chunk)
    except Exception:
        return HTMLResponse("<body style='font:14px system-ui;padding:24px'>"
                            "Preview error: the application did not respond.</body>",
                            status_code=502)
    body = b"".join(chunks)
    headers = {k: v for k, v in upstream_headers.items()
               if k.lower() in ("content-type", "cache-control", "etag", "last-modified")}
    # Generated (model-authored) content is untrusted: it may be framed only
    # into a sandboxed iframe (see frontend views.js) and must never inherit
    # control-origin privileges. Remove any upstream framing/cookie headers
    # and set a restrictive CSP.
    for risky in ("set-cookie", "x-frame-options"):
        headers.pop(risky, None)
        headers.pop(risky.title(), None)
    headers["Content-Security-Policy"] = PREVIEW_CSP
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Referrer-Policy"] = "no-referrer"
    return Response(content=body, status_code=status_code, headers=headers)


# --------------------------------------------------------------------------- #
# read tickets (for browser loads that cannot carry an auth header)
# --------------------------------------------------------------------------- #
@app.post("/api/tickets")
async def mint_ticket(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    """Mint a short-lived, single-purpose read ticket (see :mod:`helix.tickets`)."""
    _charge(request)
    p = principal_of(request)
    kind = str(payload.get("scope", ""))
    project_id = str(payload.get("project_id", ""))
    scope: str
    if kind == "stream":
        scope = tickets.STREAM
    elif kind == "artifacts":
        scope = tickets.ARTIFACTS
    elif kind == "preview":
        if not project_id:
            raise HTTPException(400, "preview tickets require project_id")
        _require_owned(request, ResourceKind.PROJECT, project_id, Permission.PROJECT_READ)
        scope = tickets.PREVIEW + project_id
    else:
        raise HTTPException(400, "scope must be stream | artifacts | preview")
    ticket, expires_at = tickets.signer.mint(p, scope)
    body: dict[str, Any] = {"ticket": ticket, "scope": scope, "expires_at": expires_at,
                            "expires_in": max(0, int(expires_at - time.time()))}
    if kind == "preview":
        body["url"] = f"/preview-t/{ticket}/{project_id}/"
    return body


# --------------------------------------------------------------------------- #
# frontend
# --------------------------------------------------------------------------- #
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(404, "frontend not built")
    return FileResponse(index_file)


# --------------------------------------------------------------------------- #
# lifecycle
# --------------------------------------------------------------------------- #
@app.on_event("startup")
async def _startup() -> None:
    from ..observability import configure_logging, info

    configure_logging(os.environ.get("HELIX_LOG_LEVEL", "INFO"))
    # A previous in-process shutdown (uvicorn reload, an embedding test client)
    # must not leave the browser latch set or the platform refusing work.
    from ..observe import browser as browser_module
    browser_module.reset_close_requests()
    orchestrator.accepting = True
    errors = settings.startup_errors()
    if errors:
        for e in errors:
            bus.publish("config.invalid", None, error=e)
        info("startup.config_invalid", errors=errors)
    try:
        fixed = await asyncio.to_thread(orchestrator.reconcile)
        if fixed:
            bus.publish("run.reconciled", None, fixed=fixed)
            info("startup.reconciled", runs=fixed)
    except Exception:
        pass
    info("startup.complete", host=settings.host, port=settings.port,
         environment=settings.environment, auth_mode=settings.auth.mode)


@app.on_event("shutdown")
async def _shutdown() -> None:
    """Graceful shutdown: stop work, flush state, release everything."""
    deadline = settings.shutdown.grace_s
    started = time.time()
    report: dict[str, Any] = {}
    try:
        # 1. Signal running jobs so they record CANCELLED instead of staying RUNNING.
        report.update(await asyncio.to_thread(orchestrator.shutdown))
    except Exception as exc:
        bus.publish("shutdown.error", None, stage="orchestrator",
                    error=f"{type(exc).__name__}")
    try:
        remaining = await asyncio.wait_for(job_dispatcher.drain(timeout=min(5.0, deadline)),
                                           timeout=min(6.0, deadline + 1))
        report["jobs_abandoned"] = remaining
    except Exception:
        report["jobs_abandoned"] = -1
    try:
        # 2. Browser sessions and any leftover runtimes.
        from ..observe import browser as browser_module
        report["browser_sessions"] = browser_module.request_close_all("shutdown")
    except Exception:
        pass
    try:
        # 3. Release locks and tokens, then flush and close the database.
        from ..cancellation import registry as cancel_registry, mutations
        mutations.clear()
        cancel_registry.release_all()
        store.close()
    except Exception:
        pass
    report["duration_s"] = round(time.time() - started, 2)
    bus.publish("platform.shutdown_complete", None, **report)