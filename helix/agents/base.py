"""Agent contract.

An agent is a *capability*, not a chatbot: it declares what model capabilities
its work requires, receives the shared run context, performs real work, and
returns a structured result.  The orchestrator — not the agent — decides when
it runs and what happens to its output.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from ..bus import bus
from ..cancellation import RunCancelledError
from ..config import settings
from ..governance import governor
from ..llm.base import ErrorKind, ImageRef, LLMRequest, Message, ProviderError
from ..llm.router import router
from ..ratelimit import limiter as rate_limiter
from ..schemas import (AgentActivity, Capability, CapabilityRequest, Finding, FileChange,
                       Project, RoutingDecision, RunState)
from ..workspace.fs import Workspace


#: The Orchestrator marks the run whose agent invocation is authorised. An
#: agent may not be invoked inside another run's scope: this is what prevents a
#: specialist from starting or joining unrelated development work on its own.
_orchestration_scope: ContextVar[str | None] = ContextVar("helix_orchestration_scope", default=None)


@contextmanager
def orchestration_scope(run_id: str) -> Iterator[None]:
    token = _orchestration_scope.set(run_id)
    try:
        yield
    finally:
        _orchestration_scope.reset(token)


@dataclass
class AgentContext:
    run: RunState
    project: Project
    ws: Workspace
    extras: dict[str, Any] = field(default_factory=dict)
    #: Cooperative cancellation for this run. ``None`` only for contexts built
    #: outside a live run (unit tests, synthetic fixtures).
    cancel_token: Any = None
    #: The principal on whose behalf the run is executing, when known.
    user_id: str | None = None

    @property
    def iteration(self) -> int:
        return self.run.iteration

    # -- cancellation ------------------------------------------------------ #
    def cancelled(self) -> bool:
        return bool(self.cancel_token and self.cancel_token.cancelled)

    def cancel_event(self) -> Any:
        """A ``threading.Event`` view of the token, for APIs that poll."""
        return getattr(self.cancel_token, "_event", None)

    def check_cancelled(self, where: str = "") -> None:
        """Cooperative checkpoint. Raises ``RunCancelledError`` when cancelled."""
        if self.cancel_token is not None:
            self.cancel_token.raise_if_cancelled(where or self.__class__.__name__)

    def sleep(self, seconds: float) -> bool:
        """Interruptible sleep; returns True when cancellation cut it short."""
        if self.cancel_token is not None:
            return self.cancel_token.sleep(seconds)
        import time as _t
        _t.sleep(seconds)
        return False

    def sleep_ms(self, ms: int) -> None:
        self.sleep(ms / 1000.0)


@dataclass
class AgentResult:
    ok: bool
    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    changes: list[FileChange] = field(default_factory=list)
    error: str | None = None
    model_id: str | None = None
    provider: str | None = None
    routing: RoutingDecision | None = None
    deterministic: bool = False


class Agent:
    """Base class. Subclasses implement :meth:`execute`."""

    name: str = "agent"
    capability: str = "generic"
    description: str = ""
    uses_model: bool = False
    #: Structured contracts and orchestration metadata. Subclasses may narrow
    #: these; the registry exposes them so the Orchestrator can select and
    #: schedule work without knowing concrete agent classes.
    input_contract: str = "AgentContext with a RunState and task extras"
    output_contract: str = "AgentResult"
    dependencies: tuple[str, ...] = ()
    mutates_workspace: bool = False

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(needs={Capability.TEXT: 0.5}, label=self.capability)

    def execute(self, ctx: AgentContext) -> AgentResult:  # pragma: no cover - abstract
        raise NotImplementedError

    # -- instrumentation -------------------------------------------------- #
    def run(self, ctx: AgentContext) -> AgentResult:
        started = time.time()
        # An agent invoked inside a different run's orchestration scope is
        # refused: all specialist work must return to the Orchestrator that owns
        # the run. Contexts built outside a live run (tests, tools) are allowed.
        scope = _orchestration_scope.get()
        if scope is not None and scope != getattr(getattr(ctx, "run", None), "id", None):
            raise RuntimeError(
                f"agent '{self.name}' may not be invoked outside run {scope}'s orchestration")
        # Cancellation is checked before any work begins, so an agent that
        # starts after a cancel never touches the workspace at all.
        ctx.check_cancelled("agent-start")
        activity = AgentActivity(agent=self.name, capability=self.capability,
                                 phase=ctx.run.phase.value, status="started",
                                 iteration=ctx.iteration)
        ctx.run.activities.append(activity)
        bus.publish("agent.started", ctx.run.id, agent=self.name, capability=self.capability,
                    phase=ctx.run.phase.value, iteration=ctx.iteration, activity_id=activity.id)
        try:
            result = self.execute(ctx)
        except RunCancelledError:
            # Cancellation is not an agent failure. It must propagate so the
            # orchestrator can record CANCELLED rather than FAILED.
            activity.status = "cancelled"
            activity.duration_ms = int((time.time() - started) * 1000)
            bus.publish("agent.cancelled", ctx.run.id, agent=self.name,
                        capability=self.capability, iteration=ctx.iteration,
                        activity_id=activity.id,
                        duration_ms=activity.duration_ms)
            raise
        except ProviderError as exc:
            result = AgentResult(ok=False, error=f"{exc.kind.value}: {exc.message}",
                                 summary=f"{self.name} failed: {exc.kind.value}")
        except Exception as exc:  # agents must never kill the orchestrator
            result = AgentResult(ok=False, error=f"{type(exc).__name__}: {exc}",
                                 summary=f"{self.name} raised {type(exc).__name__}")
        duration = int((time.time() - started) * 1000)
        activity.status = "succeeded" if result.ok else "failed"
        activity.summary = result.summary or (result.error or "")
        activity.duration_ms = duration
        activity.model_id = result.model_id
        activity.provider = result.provider
        activity.routing = result.routing
        activity.detail = {k: v for k, v in result.data.items()
                           if k in ("files", "components", "counts", "scores", "verdict")}
        bus.publish("agent.finished", ctx.run.id, agent=self.name, capability=self.capability,
                    status=activity.status, summary=activity.summary, duration_ms=duration,
                    model=result.model_id, provider=result.provider,
                    deterministic=result.deterministic, iteration=ctx.iteration,
                    error=result.error, activity_id=activity.id)
        return result


# --------------------------------------------------------------------------- #
# Model invocation helper shared by every model-backed agent
# --------------------------------------------------------------------------- #
def invoke_model(ctx: AgentContext, *, task: str, payload: dict[str, Any],
                 cap: CapabilityRequest, system: str, user_prompt: str,
                 images: list[tuple[bytes, str]] | None = None,
                 max_tokens: int = 4096, temperature: float = 0.2,
                 schema_hint: dict[str, Any] | None = None,
                 validate: Callable[[dict[str, Any]], bool] | None = None,
                 ) -> tuple[dict[str, Any], AgentResult]:
    """Run one structured inference with routing, failover and validation.

    ``payload`` serves the deterministic engine; ``user_prompt`` serves hosted
    models.  Both describe the same intent, so the router can pick either.
    """
    msg_images = [ImageRef(data=d, media_type=m) for d, m in (images or [])]
    # Cooperative check before spending money on an inference.
    ctx.check_cancelled("model-call")
    # Governance ceiling first: it is a hard limit that holds in autonomous mode.
    governor.check_run_model_calls(ctx.run.model_calls, ctx.run.id)
    # Then the model-call rate tier, so one noisy run cannot consume a
    # principal's whole inference budget in a second.
    decision = rate_limiter.check("model_call", ctx.user_id or ctx.run.project_id)
    if not decision.allowed:
        bus.publish("ratelimit.model_call", ctx.run.id, **decision.audit(
            ctx.user_id or ctx.run.project_id, "model_call"))
        raise ProviderError(ErrorKind.RATE_LIMIT,
                            f"model call rate limit reached for this principal "
                            f"(retry in {decision.retry_after_s:.0f}s)",
                            "helix", "-")
    request = LLMRequest(
        task=task, system=system,
        messages=[Message(role="user", content=user_prompt, images=msg_images)],
        payload=payload, json_schema=schema_hint or {"type": "object"},
        max_tokens=max_tokens, temperature=temperature,
        needs_vision=bool(msg_images),
    )
    budget = settings.budgets
    if ctx.run.model_calls >= budget.max_model_calls:
        raise RuntimeError(f"model call budget exhausted ({budget.max_model_calls})")
    response, decision_out = router.invoke(cap, request, run_id=ctx.run.id,
                                                user_id=ctx.user_id)
    # Post-inference cancellation check: a run cancelled while the request was
    # in flight must not absorb the result into its state.
    ctx.check_cancelled("model-return")
    ctx.run.model_calls += 1
    ctx.run.routing_log.append(decision_out)
    data = response.json()
    if validate and not validate(data):
        raise ValueError(f"model output failed validation for task '{task}'")
    meta = AgentResult(ok=True, model_id=response.model_id, provider=response.provider,
                       routing=decision_out, deterministic=response.deterministic)
    return data, meta
