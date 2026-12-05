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
import threading
import time
import uuid
import difflib
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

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
from ..schemas import (Capability, CapabilityRequest, Conversation, ConversationMessage,
                       Project, RunState)
from ..secrets import PRINCIPAL_SCOPE, SecretScopeError, secrets
from .. import tickets
from ..secretbox import SecretStoreError
from ..streaming import EventAccess
from .limits import BodyLimitMiddleware
from ..synthesis.blueprint import slugify
from ..workspace.fs import (MAX_TREE_ENTRIES, FileTooLarge, SensitivePath, Workspace,
                            WorkspaceError, sha256_bytes)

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
def host_guard_active(cfg=None) -> bool:
    """Host validation is mandatory in local mode and whenever hosts are configured.

    Local mode turns any request that reaches the loopback socket into the
    operator, so a DNS-rebinding page (Host: attacker.example) must be refused.
    Token/OIDC deployments are not exposed that way (a rebinding page has no
    bearer token) but get the same check once HELIX_ALLOWED_HOSTS is set.
    """
    cfg = cfg or settings
    return cfg.auth.mode == "local" or bool(cfg.allowed_hosts)


_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def origin_permitted(request: Request, cfg=None) -> bool:
    """CSRF guard for state-changing API calls (BUG-022).

    Browsers attach ``Origin`` (and ``Sec-Fetch-Site``) to cross-site writes,
    including the "simple" multipart form posts that CORS does not preflight.
    A write is accepted when it carries no browser cross-site signal, or when
    its Origin is this very host (or an explicitly configured origin). The
    opaque ``null`` origin — used by the sandboxed preview iframe — is refused.
    """
    cfg = cfg or settings
    if request.method not in _UNSAFE_METHODS:
        return True
    origin = (request.headers.get("origin") or "").strip().lower().rstrip("/")
    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if not origin:
        return fetch_site not in ("cross-site", "same-site")
    if origin == "null":
        return False
    if origin in cfg.allowed_origins:
        return True
    from urllib.parse import urlparse
    try:
        netloc = urlparse(origin).netloc
    except ValueError:
        return False
    return bool(netloc) and netloc == (request.headers.get("host") or "").strip().lower()


@app.middleware("http")
async def _request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
    # Anti DNS-rebinding and CSRF run before authentication, on every route
    # (API, SSE, preview and static), so a foreign site can neither read nor
    # change anything even though local mode needs no credential.
    if host_guard_active() and not settings.host_allowed(request.headers.get("host", "")):
        counters.incr("http.host_rejected")
        return JSONResponse(status_code=421, content={
            "error": "misdirected_request",
            "message": "this server does not answer for that Host name"})
    if request.url.path.startswith("/api/") and not origin_permitted(request):
        counters.incr("http.origin_rejected")
        return JSONResponse(status_code=403, content={
            "error": "cross_origin_rejected",
            "message": "cross-origin state-changing requests are not accepted"})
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
    except SecretStoreError as exc:
        # The credential store exists but cannot be decrypted. It is left
        # untouched; the message names the file, never any secret material.
        status = 503
        response = JSONResponse(status_code=status,
                                content={"error": "credential_store_unavailable",
                                         "message": str(exc)})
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
            "worker-src 'self'; font-src 'self'; connect-src 'self'; "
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
    # Cache store-loaded runs in the in-memory index so subsequent in-memory
    # lookups (e.g. answer_checkpoint, rollback) find them after a restart
    # or when the run was not active in this process.
    orchestrator.runs[run_id] = run
    _bound_run_cache(keep=run_id)
    return run


#: Finished runs loaded on demand are cached, but not forever (BUG-032).
_RUN_CACHE_MAX = 256


def _bound_run_cache(keep: str) -> None:
    """Evict the oldest *finished* runs beyond the cap; active runs are never evicted.

    Evicted runs remain in the database and are reloaded by the next lookup.
    """
    runs = orchestrator.runs
    if len(runs) <= _RUN_CACHE_MAX:
        return
    finished = [rid for rid, r in list(runs.items())
                if rid != keep and rid not in orchestrator.contexts
                and orchestrator._is_terminal(r)]
    for rid in finished[:len(runs) - _RUN_CACHE_MAX]:
        runs.pop(rid, None)


def _project_or_404(request: Request, project_id: str) -> Project:
    _require_owned(request, ResourceKind.PROJECT, project_id, Permission.PROJECT_READ)
    project = store.get_project(project_id)
    if not project:
        raise NotAuthorized("project unavailable")
    return project


def _conversation_or_404(request: Request, conversation_id: str) -> Conversation:
    """Resolve a conversation, then re-check ownership through its project."""
    conv = store.get_conversation(conversation_id)
    if conv is None:
        raise NotAuthorized("conversation unavailable")
    _project_or_404(request, conv.project_id)
    return conv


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
        "conversation_id": run.conversation_id,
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
        # Only the caller's own runs: run ids of other tenants are not public (BUG-034).
        "active_runs": [r for r, t in orchestrator.tasks.items() if not t.done()
                        and (p.is_admin or ownership.owner_of(ResourceKind.RUN, r) == p.id)],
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
    raw_roles = payload.get("roles") or []
    if not isinstance(raw_roles, list) or not all(isinstance(r, str) for r in raw_roles):
        raise HTTPException(422, "roles must be a list of role names")
    roles = tuple(dict.fromkeys(r.strip().lower() for r in raw_roles if r.strip()))
    # Roles must be known, and nobody may mint more than they hold: only an
    # administrator can issue an administrator credential (BUG-006).
    from ..authz import ROLE_GRANTS
    unknown = [r for r in roles if r not in ROLE_GRANTS]
    if unknown:
        raise HTTPException(422, f"unknown role(s): {', '.join(unknown)}")
    if not p.is_admin and not set(roles) <= set(p.roles):
        raise PermissionDenied("cannot mint a credential with roles you do not hold")
    if "admin" in roles and not p.is_admin:
        raise PermissionDenied("only an administrator can mint an administrator credential")
    plaintext, rec = token_store.mint(target, label=str(payload.get("label", ""))[:120],
                                       roles=roles)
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
    name = str(payload.get("name") or "Untitled project").strip()[:80] or "Untitled project"
    slug = slugify(name)
    root = WORKSPACES_DIR / slug
    want_adopt = bool(payload.get("adopt"))

    def claimed_by_project(path: Path) -> Project | None:
        resolved = path.resolve()
        for existing in store.list_projects(None):
            try:
                if Path(existing.root).resolve() == resolved:
                    return existing
            except OSError:
                continue
        return None

    if want_adopt:
        # Adoption maps a project onto an *existing, unclaimed* directory. A
        # directory already registered to any project is never adopted — not
        # even by its own owner (that would alias two projects onto one tree),
        # so one tenant can never take over another's workspace (BUG-005).
        owner_project = claimed_by_project(root) if root.exists() else None
        if owner_project is not None:
            raise HTTPException(409, "that workspace already belongs to a project and "
                                     "cannot be adopted")
    else:
        suffix = 1
        while (root.exists() and any(root.iterdir())) or claimed_by_project(root) is not None:
            suffix += 1
            root = WORKSPACES_DIR / f"{slug}-{suffix}"
    root.mkdir(parents=True, exist_ok=True)
    adopted = want_adopt and any(root.iterdir())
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
                user_id=p.id, adopted=adopted)
    if adopted:
        # Ownership transitions are explicit and auditable.
        bus.publish("project.adopted", None, project_id=project.id, user_id=p.id,
                    slug=project.slug)
    return project.model_dump(mode="json")


@app.get("/api/projects/{project_id}")
async def get_project(request: Request, project_id: str) -> dict[str, Any]:
    _charge(request)
    project = _project_or_404(request, project_id)
    # Reading a project has no side effects (no git init, no folders: BUG-020)
    # and its filesystem/git work runs off the event loop (BUG-014).
    def _read() -> tuple:
        try:
            ws = _ws_reader(project)
            tree, stats = ws.tree(), ws.stats()
        except (WorkspaceError, OSError):
            tree, stats = [], {}
        return tree, stats, checkpoint_manager.status(project.root)
    tree, stats, ckpt_status = await asyncio.to_thread(_read)
    app_proc = runtime_manager.get(project.id)
    return {**project.model_dump(mode="json"), "files": tree,
            "stats": stats, "runs": store.list_runs(project.id, limit=25),
            "running": bool(app_proc and app_proc.alive()),
            "checkpoints": ckpt_status,
            "preview": f"/preview/{project.id}/" if app_proc and app_proc.alive() else None}


@app.patch("/api/projects/{project_id}")
async def rename_project(request: Request, project_id: str,
                         payload: dict[str, str]) -> dict[str, Any]:
    _charge(request)
    project = _project_access(request, project_id, Permission.PROJECT_UPDATE)
    name = str(payload.get("name") or "").strip()[:80]
    if not name:
        raise HTTPException(400, "name is required")
    project.name = name
    project.updated_at = time.time()
    store.save_project(project)
    _publish_project_event("project.renamed", project.id, name=name,
                           user_id=principal_of(request).id)
    return project.model_dump(mode="json")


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


# ── IDE helpers ─────────────────────────────────────────────────────────── #
# Every IDE endpoint below follows the same rules:
#   * ownership AND role are checked on the backend (never trust the client);
#   * reads use a side-effect-free Workspace (no mkdir, no ``git init``);
#   * filesystem and model work runs off the event loop (``to_thread``);
#   * request bodies are validated by Pydantic (422, never a 500);
#   * error bodies carry no exception text from the server internals.

class _FileWrite(BaseModel):
    path: str = Field("", max_length=1024)
    content: str = Field("", max_length=8_000_000)
    by: str = Field("editor", max_length=40)
    iteration: int = Field(0, ge=0, le=100_000)
    #: Optimistic concurrency: the sha256 the editor loaded. When present and
    #: the file changed since (agent edit, other tab), the save is refused (409).
    expected_sha256: str | None = Field(None, max_length=64)


class _PathOp(BaseModel):
    path: str = Field("", max_length=1024)
    by: str = Field("editor", max_length=40)
    iteration: int = Field(0, ge=0, le=100_000)
    recursive: bool = False


class _MoveOp(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    src: str = Field("", alias="from", max_length=1024)
    to: str = Field("", max_length=1024)
    by: str = Field("editor", max_length=40)
    iteration: int = Field(0, ge=0, le=100_000)
    overwrite: bool = False


def _project_access(request: Request, project_id: str, permission: Permission) -> Project:
    """Ownership + role gate for project-scoped IDE operations (404 when denied)."""
    project = _project_or_404(request, project_id)
    chain = _resource(ResourceKind.PROJECT, project_id)
    authorizer.check_owned(principal_of(request), permission,
                           chain.as_resource() if chain else None)
    return project


def _ws_reader(project: Project) -> Workspace:
    return Workspace(project.root, init_git=False, create=False)


def _ws_writer(project: Project) -> Workspace:
    # Git is initialised only for Helix-owned workspaces: an adopted user repo
    # is never silently turned into (or re-configured as) a git repository.
    return Workspace(project.root, init_git=bool(project.helix_owned))


def _ws_http_error(exc: Exception) -> HTTPException:
    """Map workspace failures to precise status codes without leaking internals."""
    if isinstance(exc, SensitivePath):
        return HTTPException(403, "file is not readable or writable via the API")
    if isinstance(exc, FileTooLarge):
        return HTTPException(413, str(exc))
    if isinstance(exc, FileExistsError):
        return HTTPException(409, str(exc))
    if isinstance(exc, (FileNotFoundError,)):
        return HTTPException(404, "file not found")
    if isinstance(exc, WorkspaceError):
        msg = str(exc)
        low = msg.lower()
        if "not found" in low or "missing" in low or "not a file" in low:
            return HTTPException(404, msg)
        return HTTPException(400, msg)
    if isinstance(exc, PermissionError):
        return HTTPException(403, "the operating system refused access to that file")
    if isinstance(exc, IsADirectoryError):
        return HTTPException(400, "path is a directory")
    return HTTPException(500, "file operation failed")


def _publish_project_event(kind: str, project_id: str, **payload: Any) -> None:
    # run_id=None + project_id in the payload: visible to the project's owner.
    bus.publish(kind, None, project_id=project_id, **payload)


def _clean_rel(path: str) -> str:
    """Normalise an API path to project-relative form; refuse absolute paths.

    An absolute path (``/etc/passwd``, ``C:/x``, ``//host/share``) is never
    re-rooted into the project silently: the caller meant something outside
    it, so the request is refused (canonical containment is then enforced by
    ``Workspace.resolve`` on the resolved path).
    """
    rel = str(path or "").strip().replace("\\", "/")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise HTTPException(400, "path must be relative to the project root")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


@app.get("/api/projects/{project_id}/file")
async def read_file(request: Request, project_id: str, path: str) -> dict[str, Any]:
    """Authoritative read for the editor.

    Returns the *complete* text with its sha256, or — for binary and oversized
    files — a description with ``editable: false`` and no content. A file is
    never silently truncated (BUG-007/008). Secret-bearing files are refused on
    the resolved path, so a symlink cannot reach them (BUG-018).
    """
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_READ)
    rel = _clean_rel(path)

    def work() -> dict[str, Any]:
        return _ws_reader(project).read_document(rel)
    try:
        return await asyncio.to_thread(work)
    except SensitivePath:
        raise HTTPException(403, "file is not readable via the API")
    except (WorkspaceError, OSError):
        # Uniform 404: an unreadable path and an absent one are the same answer.
        raise HTTPException(404, "file not found")


# ── IDE workspace file tree ────────────────────────────────────────────── #

@app.get("/api/projects/{project_id}/files")
async def list_files(request: Request, project_id: str) -> dict[str, Any]:
    """List the project's file tree (jail-enforced, bounded, no side effects)."""
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_READ)

    def work() -> dict[str, Any]:
        ws = _ws_reader(project)
        files = ws.tree()
        return {"project_id": project_id, "root": project.slug, "files": files,
                "dirs": ws.dirs(), "truncated": len(files) >= MAX_TREE_ENTRIES,
                "limit": MAX_TREE_ENTRIES}
    try:
        return await asyncio.to_thread(work)
    except WorkspaceError:
        return {"project_id": project_id, "root": project.slug, "files": [], "dirs": [],
                "truncated": False, "limit": MAX_TREE_ENTRIES}


# ── IDE workspace file write / create / update ─────────────────────────── #

@app.post("/api/projects/{project_id}/file")
async def write_file(request: Request, project_id: str, payload: _FileWrite) -> dict[str, Any]:
    """Create or update a text file. Body: { path, content, by?, iteration?, expected_sha256? }"""
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    rel = _clean_rel(payload.path)
    if not rel:
        raise HTTPException(400, "path is required")

    def work() -> dict[str, Any]:
        ws = _ws_writer(project)
        with _project_file_lock(project_id):
            if payload.expected_sha256 is not None:
                current = None
                if ws.exists(rel):
                    current = sha256_bytes(ws.resolve(rel).read_bytes())
                if current != (payload.expected_sha256 or None):
                    raise FileExistsError(
                        f"{rel} changed since it was opened; reload it before saving")
            change = ws.write(rel, payload.content, by=payload.by, iteration=payload.iteration)
            digest = sha256_bytes(payload.content.encode("utf-8"))
        return {"ok": True, "change": change.model_dump(mode="json"), "sha256": digest}
    try:
        result = await asyncio.to_thread(work)
    except (WorkspaceError, OSError) as exc:
        raise _ws_http_error(exc)
    _publish_project_event("file.changed", project_id, path=rel,
                           action=result["change"]["action"], by=payload.by,
                           iteration=payload.iteration)
    return result


# ── IDE workspace file delete ──────────────────────────────────────────── #

@app.delete("/api/projects/{project_id}/file")
async def delete_file(request: Request, project_id: str, payload: _PathOp) -> dict[str, Any]:
    """Delete a file (or, with ``recursive``, a folder). A backup is kept for files."""
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    rel = _clean_rel(payload.path)
    if not rel:
        raise HTTPException(400, "path is required")

    def work():
        with _project_file_lock(project_id):
            return _ws_writer(project).delete(rel, by=payload.by, iteration=payload.iteration,
                                              recursive=payload.recursive)
    try:
        change = await asyncio.to_thread(work)
    except (WorkspaceError, OSError) as exc:
        raise _ws_http_error(exc)
    _publish_project_event("file.changed", project_id, path=rel, action="delete",
                           by=payload.by, iteration=payload.iteration)
    return {"ok": True, "change": change.model_dump(mode="json")}


# ── IDE workspace file rename / move ───────────────────────────────────── #

@app.post("/api/projects/{project_id}/file/rename")
async def rename_file(request: Request, project_id: str, payload: _MoveOp) -> dict[str, Any]:
    """Rename or move a file/folder with ``os.replace`` (byte-exact, BUG-007/008/009).

    Renaming to the same path is a no-op; an existing destination is refused
    with 409 unless ``overwrite`` is set.
    """
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    src, dst = _clean_rel(payload.src), _clean_rel(payload.to)
    if not src or not dst:
        raise HTTPException(400, "from and to are required")

    def work() -> dict[str, Any]:
        with _project_file_lock(project_id):
            return _ws_writer(project).move(src, dst, by=payload.by,
                                            iteration=payload.iteration,
                                            overwrite=payload.overwrite)
    try:
        result = await asyncio.to_thread(work)
    except (WorkspaceError, OSError) as exc:
        raise _ws_http_error(exc)
    if not result.get("noop"):
        _publish_project_event("file.changed", project_id, path=dst, action="rename",
                               by=payload.by, iteration=payload.iteration, from_path=src)
    return {"ok": True, **result}


# ── IDE workspace file copy ────────────────────────────────────────────── #

@app.post("/api/projects/{project_id}/file/copy")
async def copy_file(request: Request, project_id: str, payload: _MoveOp) -> dict[str, Any]:
    """Copy a file/folder byte-for-byte (``shutil.copy2``)."""
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    src, dst = _clean_rel(payload.src), _clean_rel(payload.to)
    if not src or not dst:
        raise HTTPException(400, "from and to are required")

    def work() -> dict[str, Any]:
        with _project_file_lock(project_id):
            return _ws_writer(project).copy(src, dst, by=payload.by,
                                            iteration=payload.iteration,
                                            overwrite=payload.overwrite)
    try:
        result = await asyncio.to_thread(work)
    except (WorkspaceError, OSError) as exc:
        raise _ws_http_error(exc)
    _publish_project_event("file.changed", project_id, path=dst, action="copy",
                           by=payload.by, iteration=payload.iteration, from_path=src)
    return {"ok": True, **result}


# ── IDE workspace folder create ────────────────────────────────────────── #

@app.post("/api/projects/{project_id}/file/mkdir")
async def mkdir_folder(request: Request, project_id: str, payload: _PathOp) -> dict[str, Any]:
    """Create a project folder. Body: { path, by?, iteration? }"""
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    rel = _clean_rel(payload.path)
    if not rel:
        raise HTTPException(400, "path is required")

    def work() -> None:
        ws = _ws_writer(project)
        p = ws.resolve(rel, for_write=True, screen_type=False)
        p.mkdir(parents=True, exist_ok=True)
    try:
        await asyncio.to_thread(work)
    except (WorkspaceError, OSError) as exc:
        raise _ws_http_error(exc)
    _publish_project_event("file.changed", project_id, path=rel, action="mkdir",
                           by=payload.by, iteration=payload.iteration)
    return {"ok": True, "path": rel}


# ── IDE: AI coding assistant (Manual Mode) ─────────────────────────────── #

#: Supported deterministic features, offered when no external model exists.
#: These are real capabilities of the deterministic engine, not chat answers.
_DETERMINISTIC_ALTERNATIVES = [
    "Start an autonomous run from the Runs panel: the deterministic engine plans, "
    "generates, executes and verifies a web app without any API key.",
    "Edit files directly in the editor, review changes with diffs and restore checkpoints.",
]

_CHANGE_BLOCK = re.compile(
    r"```(?:[\w+.-]+[ \t]+)?(file|delete):[ \t]*([^\s`]+)[^\n]*\n(.*?)```", re.DOTALL)


def parse_proposed_changes(text: str) -> list[dict[str, Any]]:
    """Extract file proposals from a model answer.

    The assistant is asked to put the complete new content of each changed file
    in a fenced block whose info string is ``file:<path>`` (or ``delete:<path>``
    with an empty body). Anything else in the answer is explanation only.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for kind, path, body in _CHANGE_BLOCK.findall(text or ""):
        rel = _clean_rel(path)
        if not rel or rel in seen:
            continue
        seen.add(rel)
        if kind == "delete":
            out.append({"path": rel, "action": "delete", "new_content": ""})
        else:
            out.append({"path": rel, "action": "update", "new_content": body})
    return out[:20]


def _classify_chat_failure(exc: Exception) -> tuple[int, str, str]:
    """(http status, error code, user message) for a failed assistant call.

    The deterministic engine has no chat handler, so its "unsupported" error is
    skipped: the meaningful cause is the remote provider's own failure.
    """
    from ..llm.base import ErrorKind, ProviderError
    decision = getattr(exc, "decision", None)
    kinds: list[str] = []
    if decision is not None:
        for attempt in getattr(decision, "attempts", []):
            model = catalog.get(attempt.get("model", ""))
            if model is not None and model.provider == "helix_local":
                continue
            if not attempt.get("ok") and attempt.get("error"):
                kinds.append(attempt["error"])
    if not kinds and isinstance(exc, ProviderError):
        kinds.append(exc.kind.value)
    kind = kinds[-1] if kinds else "unknown"
    table = {
        ErrorKind.AUTH.value: (502, "provider_auth_failed",
                               "The AI provider rejected the API key. Check the key in "
                               "Settings → Providers and try again."),
        ErrorKind.RATE_LIMIT.value: (429, "provider_rate_limited",
                                     "The AI provider is rate-limiting requests. Wait a "
                                     "moment and retry."),
        ErrorKind.QUOTA.value: (429, "provider_quota_exhausted",
                                "The AI provider reports that the account quota is used up."),
        ErrorKind.TIMEOUT.value: (504, "provider_timeout",
                                  "The AI provider did not answer in time. Retry, or pick a "
                                  "faster model."),
        ErrorKind.NETWORK.value: (502, "provider_unreachable",
                                  "The AI provider could not be reached (network error or "
                                  "wrong base URL)."),
        ErrorKind.UNSUPPORTED.value: (502, "model_unavailable",
                                      "The selected model cannot serve this request."),
        ErrorKind.NOT_CONFIGURED.value: (503, "no_model_available",
                                         "No AI provider is configured for this account."),
        ErrorKind.EXHAUSTED.value: (503, "no_model_available",
                                    "No configured AI model could serve this request."),
        ErrorKind.SERVER.value: (502, "provider_error",
                                 "The AI provider returned a server error. Retry later."),
        ErrorKind.BAD_RESPONSE.value: (502, "provider_bad_response",
                                       "The AI provider returned an unusable response."),
    }
    if isinstance(exc, ProviderError) and "spend cap" in exc.message:
        return 429, "spend_cap_reached", "Your daily model spend cap has been reached."
    return table.get(kind, (502, "provider_error", "The AI request failed."))


@app.post("/api/projects/{project_id}/ai/chat")
async def ai_chat(request: Request, project_id: str,
                  payload: dict[str, Any]) -> Response:
    """AI coding assistant: explain, fix, generate, refactor.

    Body: { action, message, file_path?, selection?, context_files?, mode? }

    Truthful by construction (BUG-012): ``ok`` is true only when an external
    model actually answered. With no model configured the response is a 503
    ``no_model_available`` that says so and lists what *does* work offline.
    Proposed file changes are parsed from the answer into a review-before-apply
    diff set; nothing is written until the user accepts it.
    """
    from ..llm.base import LLMRequest, Message, ProviderError
    # Model calls have their own budget tier, shared with the agents (BUG-021).
    _charge(request, "model_call")
    p = principal_of(request)
    # Proposing changes and spending model budget is a write-level action (BUG-016).
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    action = str(payload.get("action", "explain"))[:40]
    message = str(payload.get("message", ""))[:20_000]
    file_path = payload.get("file_path")
    selection = payload.get("selection")
    context_files = payload.get("context_files") or []
    if isinstance(context_files, str):
        context_files = [context_files]
    if not isinstance(context_files, list):
        raise HTTPException(422, "context_files must be a list of paths")
    if not message.strip():
        raise HTTPException(400, "message is required")

    cap_req = CapabilityRequest(needs={Capability.CODING: 0.8, Capability.TEXT: 0.6},
                                hard=[Capability.CODING], label="ai.coding.assist")
    decision = model_router.rank(cap_req, user_id=p.id)
    remote = [m for m in decision.chain
              if (catalog.get(m) is not None and catalog.get(m).provider != "helix_local")]
    if not remote:
        return JSONResponse(status_code=503, content={
            "ok": False, "error": "no_model_available",
            "message": ("No external AI model is available. Add an API key for OpenAI, "
                        "Anthropic, Google or an OpenAI-compatible provider, or start a "
                        "local Ollama server, then retry. The built-in deterministic engine "
                        "is not a chat model and cannot answer free-form questions."),
            "deterministic_alternatives": _DETERMINISTIC_ALTERNATIVES,
            "model": None, "proposed_changes": []})

    def build_context() -> tuple[str, list[dict[str, str]]]:
        ws = _ws_reader(project)
        parts: list[str] = []
        skipped: list[dict[str, str]] = []
        names = ([str(file_path)] if file_path else []) + [str(c) for c in context_files[:5]]
        for i, name in enumerate(dict.fromkeys(_clean_rel(n) for n in names if n)):
            try:
                text, truncated = ws.read_preview(name, 60_000)
            except SensitivePath:
                skipped.append({"path": name, "reason": "secret-bearing file never sent to a model"})
                continue
            except (WorkspaceError, OSError):
                skipped.append({"path": name, "reason": "not readable"})
                continue
            label = "Current File" if (i == 0 and file_path) else "File"
            note = " (truncated preview)" if truncated else ""
            parts.append(f"### {label}: {name}{note}\n```\n{text}\n```\n")
        return ("\n".join(parts) or "(no project files in context)"), skipped

    context, skipped = await asyncio.to_thread(build_context)
    prompt = (
        "You are a senior software engineer helping with manual coding in an IDE.\n"
        f"Project: {project.name}\nAction: {action}\nUser request: {message}\n\n"
        f"Project context (bounded, relevant files only):\n{context}\n\n"
        f"Current selection: {json.dumps(selection)[:4000] if selection else 'none'}\n\n"
        "Answer with an explanation. If you propose changes, give the COMPLETE new "
        "content of each changed file in a fenced code block whose info string is "
        "`file:<relative/path>` (for example ```file:src/app.js). To delete a file use "
        "an empty block with info string `delete:<relative/path>`. Never claim a change "
        "was applied: the user reviews every change before it is written.")
    req = LLMRequest(task="ai.coding.assist", messages=[Message(role="user", content=prompt)])
    try:
        # The router blocks (network I/O, retry backoff): keep it off the loop (BUG-014).
        result, decision = await asyncio.to_thread(model_router.invoke, cap_req, req,
                                                   None, 4, 1, p.id)
    except Exception as exc:
        status, code, msg = _classify_chat_failure(exc)
        _publish_project_event("ai.response", project_id, action=action, ok=False,
                               error=code, user_id=p.id)
        return JSONResponse(status_code=status, content={
            "ok": False, "error": code, "message": msg, "model": None,
            "proposed_changes": [], "retryable": status in (429, 502, 503, 504)})
    if getattr(result, "deterministic", False):
        # Defensive: the deterministic engine must never be presented as a chat model.
        return JSONResponse(status_code=503, content={
            "ok": False, "error": "no_model_available",
            "message": "Only the deterministic engine answered; it is not a chat model.",
            "deterministic_alternatives": _DETERMINISTIC_ALTERNATIVES,
            "model": None, "proposed_changes": []})
    response_text = result.text or ""
    proposals = parse_proposed_changes(response_text)
    diff_payload: dict[str, Any] | None = None
    if proposals:
        try:
            diff_payload = await asyncio.to_thread(
                _create_diff_set, project, proposals, p.id, "ai")
        except HTTPException:
            diff_payload = None
    _publish_project_event("ai.response", project_id, action=action, ok=True,
                           model=result.model_id, user_id=p.id,
                           proposed=len(proposals))
    return JSONResponse({
        "ok": True, "action": action, "response": response_text,
        "model": result.model_id or decision.chosen,
        "provider": getattr(decision, "provider", None),
        "fell_back": bool(getattr(decision, "fell_back", False)),
        "context_files": context_files, "skipped_context": skipped,
        "proposed_changes": diff_payload["changes"] if diff_payload else [],
        "diff_id": diff_payload["diff_id"] if diff_payload else None,
    })


# ── IDE: Diff review and apply ─────────────────────────────────────────── #
#
# Review-before-apply. Each change records the sha256 of the file it was
# computed against (``base_sha256``); accepting re-checks that hash under a
# per-project lock, so a user edit made after the proposal is never silently
# overwritten (409 instead). Accepted changes are consumed (no replay), a
# ``delete`` deletes, and a checkpoint is taken before anything is written
# (BUG-010). Diff sets expire and the store is bounded (BUG-032).

_DIFF_TTL_S = 3600.0
_DIFF_MAX_SETS = 64
_pending_diffs: dict[str, dict[str, Any]] = {}
_project_locks: dict[str, threading.Lock] = {}
_project_locks_guard = threading.Lock()


def _project_file_lock(project_id: str) -> threading.Lock:
    with _project_locks_guard:
        lock = _project_locks.get(project_id)
        if lock is None:
            if len(_project_locks) > 512:
                for key in [k for k, v in _project_locks.items() if not v.locked()][:256]:
                    _project_locks.pop(key, None)
            lock = _project_locks[project_id] = threading.Lock()
        return lock


def _prune_diffs(now: float | None = None) -> None:
    now = now or time.time()
    for key in [k for k, v in _pending_diffs.items() if now - v["created_at"] > _DIFF_TTL_S]:
        _pending_diffs.pop(key, None)
    while len(_pending_diffs) > _DIFF_MAX_SETS:
        oldest = min(_pending_diffs, key=lambda k: _pending_diffs[k]["created_at"])
        _pending_diffs.pop(oldest, None)


def _current_state(ws: Workspace, path: str) -> tuple[str | None, str]:
    """(sha256 or None if absent, text) of a file; refuses binary/oversized files."""
    if not ws.exists(path):
        return None, ""
    doc = ws.read_document(path)
    if not doc.get("editable"):
        raise HTTPException(409, f"{path} is not an editable text file")
    return doc["sha256"], doc["content"]


def _create_diff_set(project: Project, changes: list[dict[str, Any]], created_by: str,
                     source: str = "client") -> dict[str, Any]:
    ws = _ws_reader(project)
    diff_id = f"diff_{uuid.uuid4().hex[:16]}"
    out: list[dict[str, Any]] = []
    for ch in changes[:50]:
        if not isinstance(ch, dict):
            continue
        path = _clean_rel(ch.get("path", ""))
        if not path:
            continue
        action = str(ch.get("action", "update")).lower()
        if action not in ("create", "update", "delete"):
            raise HTTPException(422, f"unsupported action {action!r} for {path}")
        try:
            ws.resolve(path, for_write=True)
        except (WorkspaceError, OSError) as exc:
            raise _ws_http_error(exc)
        try:
            base_sha, current = _current_state(ws, path)
        except (WorkspaceError, OSError) as exc:
            raise _ws_http_error(exc)
        new_content = "" if action == "delete" else str(ch.get("new_content", ""))
        if action == "delete" and base_sha is None:
            raise HTTPException(404, f"cannot delete {path}: file does not exist")
        if action != "delete":
            action = "update" if base_sha is not None else "create"
        # The client's view of the original (if supplied) must match the file
        # now; otherwise the proposal was computed against stale content.
        claimed_old = ch.get("old_content")
        conflict = claimed_old is not None and base_sha is not None and str(claimed_old) != current
        diff_lines = list(difflib.unified_diff(
            current.splitlines(), new_content.splitlines(),
            fromfile=f"a/{path}", tofile=f"b/{path}" if action != "delete" else "/dev/null",
            n=3, lineterm=""))
        out.append({
            "path": path, "action": action, "new_content": new_content,
            "old_content": current, "base_sha256": base_sha,
            "diff": "\n".join(diff_lines)[:200_000],
            "added_lines": sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")),
            "removed_lines": sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")),
            "conflict": conflict,
            "current_content": current if conflict else "",
        })
    if not out:
        raise HTTPException(400, "changes list is required")
    _prune_diffs()
    _pending_diffs[diff_id] = {"id": diff_id, "project_id": project.id,
                               "created_at": time.time(), "created_by": created_by,
                               "source": source, "changes": out}
    _publish_project_event("diff.created", project.id, diff_id=diff_id,
                           paths=[c["path"] for c in out], source=source)
    return {"ok": True, "diff_id": diff_id, "changes": out}


def _diff_set_or_404(project_id: str, diff_id: str) -> dict[str, Any]:
    _prune_diffs()
    diff_set = _pending_diffs.get(diff_id)
    if not diff_set or diff_set["project_id"] != project_id:
        raise HTTPException(404, "diff set not found, already applied, or expired")
    return diff_set


@app.post("/api/projects/{project_id}/ai/diff")
async def ai_diff(request: Request, project_id: str,
                  payload: dict[str, Any]) -> dict[str, Any]:
    """Create a reviewable diff set. Body: { changes: [{ path, new_content, action, old_content? }] }"""
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    changes = payload.get("changes", [])
    if not isinstance(changes, list) or not changes:
        raise HTTPException(400, "changes list is required")
    return await asyncio.to_thread(_create_diff_set, project, changes,
                                   principal_of(request).id, "client")


@app.get("/api/projects/{project_id}/ai/diff")
async def list_diffs(request: Request, project_id: str) -> dict[str, Any]:
    """Pending diff sets for this project (newest first)."""
    _charge(request)
    _project_access(request, project_id, Permission.WORKSPACE_READ)
    _prune_diffs()
    sets = sorted((d for d in _pending_diffs.values() if d["project_id"] == project_id),
                  key=lambda d: d["created_at"], reverse=True)
    return {"diffs": [{"diff_id": d["id"], "created_at": d["created_at"], "source": d["source"],
                       "changes": d["changes"]} for d in sets]}


@app.post("/api/projects/{project_id}/ai/diff/accept")
async def accept_diff(request: Request, project_id: str,
                      payload: dict[str, Any]) -> dict[str, Any]:
    """Apply accepted changes. Body: { diff_id, accept_all?: bool, accept_paths?: [str] }"""
    _charge(request)
    project = _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    diff_id = str(payload.get("diff_id", ""))
    accept_all = bool(payload.get("accept_all", False))
    accept_paths = payload.get("accept_paths") or []
    if not isinstance(accept_paths, list):
        raise HTTPException(422, "accept_paths must be a list")
    wanted = {_clean_rel(x) for x in accept_paths}

    def work() -> dict[str, Any]:
        with _project_file_lock(project_id):
            diff_set = _diff_set_or_404(project_id, diff_id)
            selected = [c for c in diff_set["changes"] if accept_all or c["path"] in wanted]
            if not selected:
                raise HTTPException(400, "no matching changes to accept")
            ws = _ws_writer(project)
            # Validate everything first: either the whole selection applies or nothing does.
            conflicts = []
            for ch in selected:
                current_sha = (sha256_bytes(ws.resolve(ch["path"]).read_bytes())
                               if ws.exists(ch["path"]) else None)
                if ch.get("conflict") or current_sha != ch["base_sha256"]:
                    conflicts.append(ch["path"])
            if conflicts:
                raise HTTPException(409, "conflict: changed since the diff was created: "
                                         + ", ".join(conflicts))
            ckpt = checkpoint_manager.checkpoint(
                project.root, label="before-ai-diff", reason=f"before applying {diff_id}",
                project_id=project.id, helix_owned=project.helix_owned)
            applied = []
            for ch in selected:
                if ch["action"] == "delete":
                    ws.delete(ch["path"], by="ai")
                else:
                    ws.write(ch["path"], ch["new_content"], by="ai")
                applied.append({"path": ch["path"], "action": ch["action"]})
            remaining = [c for c in diff_set["changes"] if c not in selected]
            if remaining:
                diff_set["changes"] = remaining
            else:
                _pending_diffs.pop(diff_id, None)
            return {"applied": applied, "checkpoint": ckpt.id, "remaining": len(remaining)}
    try:
        result = await asyncio.to_thread(work)
    except (WorkspaceError, OSError) as exc:
        raise _ws_http_error(exc)
    for item in result["applied"]:
        _publish_project_event("file.changed", project_id, path=item["path"],
                               action=item["action"], by="ai", iteration=0)
    _publish_project_event("diff.applied", project_id, diff_id=diff_id,
                           paths=[i["path"] for i in result["applied"]])
    return {"ok": True, "accepted": [i["path"] for i in result["applied"]],
            "diff_id": diff_id, "checkpoint_id": result["checkpoint"],
            "remaining": result["remaining"]}


@app.post("/api/projects/{project_id}/ai/diff/reject")
async def reject_diff(request: Request, project_id: str,
                      payload: dict[str, Any]) -> dict[str, Any]:
    """Discard proposed changes. Body: { diff_id, reject_all?: bool, reject_paths?: [str] }"""
    _charge(request)
    _project_access(request, project_id, Permission.WORKSPACE_WRITE)
    diff_id = str(payload.get("diff_id", ""))
    reject_all = bool(payload.get("reject_all", False))
    reject_paths = payload.get("reject_paths") or []
    if not isinstance(reject_paths, list):
        raise HTTPException(422, "reject_paths must be a list")
    wanted = {_clean_rel(x) for x in reject_paths}
    with _project_file_lock(project_id):
        diff_set = _diff_set_or_404(project_id, diff_id)
        rejected = [c["path"] for c in diff_set["changes"] if reject_all or c["path"] in wanted]
        remaining = [c for c in diff_set["changes"] if c["path"] not in rejected]
        if remaining:
            diff_set["changes"] = remaining
        else:
            _pending_diffs.pop(diff_id, None)
    _publish_project_event("diff.rejected", project_id, diff_id=diff_id, paths=rejected)
    return {"ok": True, "rejected": rejected, "diff_id": diff_id, "remaining": len(remaining)}


# ── IDE: Integrated terminal ───────────────────────────────────────────── #
#
# Fail-closed (BUG-003). CODRA has no verified OS-level sandbox for commands
# typed into a browser, so execution is disabled unless the operator opts into
# an *unsandboxed host shell* in single-user local mode (``settings.terminal_policy``).
# The allowlist, project-root cwd, scrubbed environment and timeout below are
# accident-prevention measures, not isolation.

_terminal_sessions: dict[str, dict[str, Any]] = {}


@app.get("/api/terminal/status")
async def terminal_status(request: Request) -> dict[str, Any]:
    """Whether the terminal can run commands here, and an honest explanation."""
    _charge(request)
    enabled, reason = settings.terminal_policy()
    return {"enabled": enabled, "isolation": "none" if enabled else "n/a",
            "sandboxed": False, "message": reason}


@app.post("/api/projects/{project_id}/terminal/exec")
async def terminal_exec(request: Request, project_id: str,
                        payload: dict[str, Any]) -> Response:
    """Run one allowlisted command in the project directory (operator opt-in only).

    Body: { command, cwd? }  — ``cwd`` is relative to the project root and must
    resolve inside it (BUG-004).
    """
    from ..execution.commands import run as run_command, validate
    _charge(request)
    project = _project_access(request, project_id, Permission.EXECUTION_CONTROL)
    enabled, reason = settings.terminal_policy()
    if not enabled:
        return JSONResponse(status_code=503, content={
            "ok": False, "error": "terminal_disabled", "message": reason})
    command = str(payload.get("command", "")).strip()[:4000]
    if not command:
        raise HTTPException(400, "command is required")
    root = Path(project.root).resolve()
    requested = str(payload.get("cwd") or "").strip()
    target = (root / requested.lstrip("/\\")).resolve() if requested else root
    if Path(requested).is_absolute():
        target = Path(requested).resolve()
    if not target.is_relative_to(root) or not target.is_dir():
        raise HTTPException(400, "working directory must be a folder inside the project")
    refusal = validate(command, target, root=root)
    if refusal:
        raise HTTPException(400, refusal)
    try:
        # A blocking subprocess must never stall the event loop (BUG-014).
        result = await asyncio.to_thread(run_command, command, target, 30)
    except Exception:
        raise HTTPException(500, "terminal execution failed")
    rel_cwd = str(target.relative_to(root)).replace("\\", "/")
    _terminal_sessions[project_id] = {"command": command, "cwd": rel_cwd,
                                      "finished": True, "code": result.exit_code}
    stdout = (result.stdout or "")[-200_000:]
    stderr = (result.stderr or "")[-50_000:]
    _publish_project_event("terminal.output", project_id, command=command[:500],
                           code=result.exit_code)
    return JSONResponse({"ok": result.exit_code == 0, "output": stdout, "error": stderr,
                         "code": result.exit_code, "cwd": rel_cwd})


@app.post("/api/projects/{project_id}/terminal/stop")
async def terminal_stop(request: Request, project_id: str,
                        payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Stop the project's running app process (and forget the terminal session)."""
    _charge(request)
    _project_access(request, project_id, Permission.EXECUTION_CONTROL)
    await asyncio.to_thread(runtime_manager.stop, project_id)
    _terminal_sessions.pop(project_id, None)
    _publish_project_event("terminal.stopped", project_id)
    return {"ok": True, "stopped": True}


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
        # stop() waits for the process group to exit: keep it off the loop (BUG-014).
        await asyncio.to_thread(runtime_manager.stop, project_id)
        return {"running": False}
    if action in ("start", "restart"):
        # ensure() spawns a process and blocks up to ~25 s on health probes:
        # never hold the event loop while unrelated requests starve.
        def _ensure_blocking() -> tuple:
            # Side-effect-free handle: starting the app must not git-init or
            # create folders in an adopted repository (BUG-020).
            ws = _ws_reader(project)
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
    # Both shell out to git: run them off the event loop (BUG-014).
    status, history = await asyncio.to_thread(
        lambda: (checkpoint_manager.status(project.root),
                 checkpoint_manager.history(project.root, limit=20)))
    return {"status": status, "history": history, "helix_owned": project.helix_owned}


# --------------------------------------------------------------------------- #
# Conversations — project-scoped, ownership-checked chat history
# --------------------------------------------------------------------------- #
@app.get("/api/projects/{project_id}/conversations")
async def list_conversations(request: Request, project_id: str) -> list[dict[str, Any]]:
    _charge(request)
    project = _project_or_404(request, project_id)
    owner = None if principal_of(request).is_admin else principal_of(request).id
    return [c.model_dump(mode="json") for c in store.list_conversations(project.id, owner)]


@app.post("/api/projects/{project_id}/conversations")
async def create_conversation(request: Request, project_id: str,
                              payload: dict[str, Any] | None = None) -> dict[str, Any]:
    _charge(request)
    project = _project_or_404(request, project_id)
    p = principal_of(request)
    title = str((payload or {}).get("title") or "New conversation").strip()[:120] \
        or "New conversation"
    conv = Conversation(project_id=project.id, owner_id=p.id, title=title)
    store.save_conversation(conv)
    bus.publish("conversation.created", None, conversation=conv.model_dump(mode="json"),
                user_id=p.id, project_id=project.id)
    return conv.model_dump(mode="json")


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(request: Request, conversation_id: str) -> dict[str, Any]:
    _charge(request)
    return _conversation_or_404(request, conversation_id).model_dump(mode="json")


@app.patch("/api/conversations/{conversation_id}")
async def rename_conversation(request: Request, conversation_id: str,
                              payload: dict[str, str]) -> dict[str, Any]:
    _charge(request)
    conv = _conversation_or_404(request, conversation_id)
    title = str(payload.get("title") or "").strip()[:120]
    if not title:
        raise HTTPException(400, "title is required")
    conv.title = title
    conv.updated_at = time.time()
    store.save_conversation(conv)
    return conv.model_dump(mode="json")


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(request: Request, conversation_id: str) -> dict[str, Any]:
    _charge(request)
    conv = _conversation_or_404(request, conversation_id)
    store.delete_conversation(conv.id)
    bus.publish("conversation.deleted", None, conversation_id=conv.id,
                user_id=principal_of(request).id, project_id=conv.project_id)
    return {"deleted": conv.id}


@app.post("/api/conversations/{conversation_id}/messages")
async def add_message(request: Request, conversation_id: str,
                      payload: dict[str, Any]) -> dict[str, Any]:
    _charge(request)
    conv = _conversation_or_404(request, conversation_id)
    role = str(payload.get("role") or "")
    content = str(payload.get("content") or "")
    if role not in ("user", "assistant"):
        raise HTTPException(400, "role must be user or assistant")
    if not content.strip() or len(content) > 20_000:
        raise HTTPException(400, "message content must be 1..20000 characters")
    meta = ({k: v for k, v in payload["meta"].items() if isinstance(k, str)}
            if isinstance(payload.get("meta"), dict) else {})
    # Provenance is set by the server, never by the client (BUG-035): anything
    # posted here was written by a browser, so an "assistant" message is a
    # client-authored progress note, not a model answer (``source="client"``).
    run_id = str(payload["run_id"]) if payload.get("run_id") else (
        str(meta["run_id"]) if meta.get("run_id") else None)
    # Event notes are idempotent: several open tabs observing the same run
    # event must not each append a copy.
    if meta.get("event"):
        for existing in conv.messages:
            if (existing.role == role and existing.content == content[:20_000]
                    and existing.run_id == run_id
                    and existing.meta.get("event") == meta.get("event")):
                return existing.model_dump(mode="json")
    message = ConversationMessage(role=role, content=content[:20_000], run_id=run_id, meta=meta,
                                  source="client")
    conv.messages.append(message)
    conv.updated_at = time.time()
    store.save_conversation(conv)
    return message.model_dump(mode="json")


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
                     conversation_id: str | None = Form(None),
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
    context: list[str] = []
    if conversation_id:
        conv = _conversation_or_404(http_request, conversation_id)
        if conv.project_id != project_id:
            raise HTTPException(400, "conversation belongs to another project")
        context = [m.content for m in conv.messages if m.role == "user"][-3:]
    try:
        run = orchestrator.create_run(project, request, refs, mode=mode,
                                      max_iterations=max_iterations, user_id=p.id,
                                      conversation_id=conversation_id,
                                      conversation_context=context)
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


class _ReportDecodeError(Exception):
    """A stored report cannot be decoded without losing characters."""


def _read_report_markdown(path: Path) -> str:
    """Decode a stored Markdown report without silently dropping characters.

    Reports are written as UTF-8. A legacy CP1252 report is decoded explicitly
    and strictly; bytes invalid in both encodings raise instead of becoming
    replacement characters or a server traceback.
    """
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return path.read_text(encoding="cp1252")
    except UnicodeDecodeError as exc:
        raise _ReportDecodeError("report content is not valid UTF-8 or CP1252") from exc


@app.get("/api/runs/{run_id}/report")
async def run_report(request: Request, run_id: str) -> PlainTextResponse:
    _charge(request)
    run = _run_or_404(request, run_id)
    arts = [a for a in store.list_artifacts(run_id) if a.kind == "report"]
    if not arts:
        raise HTTPException(404, "report not found")
    path = store.artifact_path(arts[-1].id)
    if path is None or not path.is_file():
        raise HTTPException(404, "report not found")
    try:
        markdown = _read_report_markdown(path)
    except _ReportDecodeError:
        raise HTTPException(422, "report content cannot be decoded")
    except OSError:
        raise HTTPException(404, "report not found")
    if run.verification_state:
        # The verifier writes its report before the completion gate classifies
        # the run, so the final state is stated up front here: a partially
        # verified run is never presented as fully verified (BUG-024/011).
        markdown = (f"> **Verification state: {run.verification_state}** — "
                    f"{run.verification_explanation or ''}\n\n" + markdown)
    return PlainTextResponse(markdown, media_type="text/markdown")


@app.get("/api/runs/{run_id}/events")
async def run_events(request: Request, run_id: str) -> JSONResponse:
    _charge(request)
    _run_or_404(request, run_id)
    return JSONResponse(scrub(store.run_events(run_id)))


# --------------------------------------------------------------------------- #
# CODRA evidence reports, agent lifecycle and corrections
# --------------------------------------------------------------------------- #
def _evidence_report(kind: str, run: RunState) -> tuple[str, str]:
    """Return (markdown, artifact_id) for one report kind."""
    from ..analysis import (render_missing_markdown, render_output_markdown,
                            render_reference_markdown)

    artifact_id = run.report_artifacts.get(kind)
    if artifact_id:
        path = store.artifact_path(artifact_id)
        if path and path.exists():
            return _read_report_markdown(path), artifact_id
    if kind == "reference" and run.reference_report is not None:
        return render_reference_markdown(run.reference_report), artifact_id or ""
    if kind == "output" and run.output_report is not None:
        return render_output_markdown(run.output_report), artifact_id or ""
    if kind == "missing_piece" and run.missing_piece_reports:
        return render_missing_markdown(run.missing_piece_reports[-1]), artifact_id or ""
    return f"# No {kind} report is available for this run.\n", ""


@app.get("/api/runs/{run_id}/reports")
async def list_reports(request: Request, run_id: str) -> dict[str, Any]:
    _charge(request)
    run = _run_or_404(request, run_id)
    return {
        "artifacts": dict(run.report_artifacts),
        "reference_report_id": run.reference_report.id if run.reference_report else None,
        "output_report_id": run.output_report.id if run.output_report else None,
        "missing_piece_report_ids": [r.id for r in run.missing_piece_reports],
        "kinds": ["reference", "output", "missing_piece"],
    }


@app.get("/api/runs/{run_id}/reports/{kind}")
async def get_evidence_report(request: Request, run_id: str, kind: str) -> PlainTextResponse:
    _charge(request)
    run = _run_or_404(request, run_id)
    kind = "missing_piece" if kind in ("missing-piece", "missing_piece_report") else kind
    if kind not in ("reference", "output", "missing_piece"):
        raise HTTPException(404, "unknown report kind")
    try:
        markdown, artifact_id = _evidence_report(kind, run)
    except _ReportDecodeError:
        raise HTTPException(422, "report content cannot be decoded")
    except OSError:
        raise HTTPException(404, "report not found")
    return PlainTextResponse(markdown, media_type="text/markdown",
                             headers={"X-Report-Artifact": artifact_id} if artifact_id else None)


@app.get("/api/runs/{run_id}/agents")
async def run_agents(request: Request, run_id: str) -> dict[str, Any]:
    _charge(request)
    run = _run_or_404(request, run_id)
    return {"registry": registry.describe(),
            "tasks": [t.model_dump(mode="json") for t in run.agent_tasks]}


@app.get("/api/runs/{run_id}/corrections")
async def run_corrections(request: Request, run_id: str) -> dict[str, Any]:
    _charge(request)
    run = _run_or_404(request, run_id)
    return {"corrections": [c.model_dump(mode="json") for c in run.corrections]}


@app.get("/api/runs/{run_id}/routing")
async def run_routing(request: Request, run_id: str) -> dict[str, Any]:
    _charge(request)
    run = _run_or_404(request, run_id)
    decisions = [d.model_dump(mode="json") for d in run.routing_log]
    return {"decisions": decisions,
            "fallbacks": [f for d in decisions for f in d.get("fallbacks", [])]}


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
class _PublicAssets(StaticFiles):
    """Serve only the browser assets the UI loads (BUG-037).

    The frontend directory also holds ``package.json``, lock files, tests and
    stray files; mounting it wholesale published all of them. Only the paths
    below are served; everything else is a 404.
    """

    _ALLOWED_PREFIXES = ("js/", "monaco/")
    _ALLOWED_FILES = {"styles.css", "favicon.ico", "favicon.svg"}

    async def get_response(self, path: str, scope: Any) -> Response:
        rel = path.replace("\\", "/").lstrip("/")
        if not (rel in self._ALLOWED_FILES or rel.startswith(self._ALLOWED_PREFIXES)):
            raise HTTPException(404, "not found")
        return await super().get_response(path, scope)


if FRONTEND_DIR.exists():
    app.mount("/static", _PublicAssets(directory=str(FRONTEND_DIR)), name="static")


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