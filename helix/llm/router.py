"""Capability-aware model router with health tracking and failover.

Selection is a transparent, auditable scoring function — never a coin flip.
Every decision records the full ranking, the exclusions with reasons, and each
attempt, so the UI can show *why* a model was chosen and *what* happened when
one failed.
"""
from __future__ import annotations

import random
import threading
import time
from typing import Any

from ..bus import bus
from ..config import settings
from ..schemas import Capability, CapabilityRequest, ModelCard, ModelHealth, RoutingDecision
from ..secrets import secrets
from .adapters import (AnthropicAdapter, GenericCompatibleAdapter, GoogleAdapter,
                       HelixLocalAdapter, OllamaAdapter)
from .adapters.openai_family import OpenAIAdapter
from .base import ErrorKind, LLMRequest, LLMResponse, ProviderAdapter, ProviderError, extract_json
from .catalog import ModelCatalog, catalog as default_catalog

POLICY_WEIGHTS = {
    "quality":  {"fit": 0.70, "reliability": 0.16, "cost": 0.04, "latency": 0.04, "context": 0.06},
    "balanced": {"fit": 0.55, "reliability": 0.17, "cost": 0.14, "latency": 0.09, "context": 0.05},
    "economy":  {"fit": 0.38, "reliability": 0.14, "cost": 0.36, "latency": 0.08, "context": 0.04},
}

CIRCUIT_STEPS = {2: 45.0, 3: 120.0, 5: 600.0}


class ModelRouter:
    def __init__(self, catalog: ModelCatalog | None = None) -> None:
        self.catalog = catalog or default_catalog
        self.adapters: dict[str, ProviderAdapter] = {
            "openai": OpenAIAdapter(),
            "anthropic": AnthropicAdapter(),
            "google": GoogleAdapter(),
            "openai_compat": GenericCompatibleAdapter(),
            "ollama": OllamaAdapter(),
            "helix_local": HelixLocalAdapter(),
        }
        self.health: dict[str, ModelHealth] = {}
        self._lock = threading.RLock()
        self._availability_cache: dict[str, tuple[float, bool]] = {}
        self.policy = settings.routing_policy
        self.total_calls = 0
        self.total_cost = 0.0
        #: subject -> {day, calls, cost_usd, tokens_in, tokens_out}
        self.usage: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ #
    # availability & health
    # ------------------------------------------------------------------ #
    def provider_available(self, provider: str, ttl: float = 20.0,
                           user_id: str | None = None) -> bool:
        """Whether ``provider`` can serve ``user_id``.

        Availability is *per credential owner*: a provider is usable by a caller
        who brought their own key even when the installation has none, and a
        platform key is not exposed as "your provider is configured" to a user
        who never supplied one.
        """
        adapter = self.adapters.get(provider)
        if not adapter:
            return False
        key = f"{provider}:{user_id or ''}"
        cached = self._availability_cache.get(key)
        if cached and time.time() - cached[0] < ttl:
            return cached[1]
        try:
            ok = adapter.available(user_id)
        except Exception:
            ok = False
        self._availability_cache[key] = (time.time(), ok)
        return ok

    def invalidate_availability(self, user_id: str | None = None) -> None:
        if user_id is None:
            self._availability_cache.clear()
            return
        suffix = f":{user_id}"
        for key in [k for k in self._availability_cache if k.endswith(suffix)]:
            self._availability_cache.pop(key, None)

    def _health_key(self, model_id: str, user_id: str | None) -> str:
        """Whose circuit this failure counts against.

        A run on a caller's *own* key gets its own health bucket, so one
        account's quota or bad key cannot evict a model for everyone else. A run
        on the installation's shared key deliberately shares the platform
        bucket: that key running out of quota really does affect every tenant.
        """
        if not user_id:
            return model_id
        model = self.catalog.get(model_id)
        provider = model.provider if model is not None else model_id.split(":", 1)[0]
        if secrets.has_own_credential(user_id, provider):
            return f"{model_id}@{user_id}"
        return model_id

    def health_of(self, model_id: str, user_id: str | None = None) -> ModelHealth:
        key = self._health_key(model_id, user_id)
        with self._lock:
            if key not in self.health:
                self.health[key] = ModelHealth(model_id=model_id)
            return self.health[key]

    def _record_success(self, model_id: str, latency: float,
                        user_id: str | None = None) -> None:
        key = self._health_key(model_id, user_id)
        with self._lock:
            h = self.health[key] if key in self.health else ModelHealth(model_id=model_id)
            h.calls += 1
            h.consecutive_failures = 0
            h.circuit_open_until = 0.0
            h.reliability = 0.75 * h.reliability + 0.25 * 1.0
            h.avg_latency_s = latency if h.avg_latency_s == 0 else 0.7 * h.avg_latency_s + 0.3 * latency
            self.health[key] = h

    def _record_failure(self, model_id: str, err: ProviderError,
                        user_id: str | None = None) -> None:
        key = self._health_key(model_id, user_id)
        with self._lock:
            h = self.health[key] if key in self.health else ModelHealth(model_id=model_id)
            h.calls += 1
            h.failures += 1
            h.consecutive_failures += 1
            h.reliability = 0.75 * h.reliability + 0.25 * 0.0
            h.last_error = err.message[:300]
            h.last_error_kind = err.kind.value
            for n in sorted(CIRCUIT_STEPS, reverse=True):
                if h.consecutive_failures >= n:
                    h.circuit_open_until = time.time() + CIRCUIT_STEPS[n]
                    break
            self.health[key] = h

    # -- spend accounting ------------------------------------------------- #
    def _record_usage(self, user_id: str | None, response: LLMResponse) -> None:
        subject = user_id or "platform"
        today = _today()
        with self._lock:
            entry = self.usage.get(subject)
            if entry is None or entry.get("day") != today:
                entry = {"day": today, "calls": 0, "cost_usd": 0.0,
                         "tokens_in": 0, "tokens_out": 0}
                self.usage[subject] = entry
            entry["calls"] += 1
            entry["cost_usd"] = round(entry["cost_usd"] + response.cost_usd, 6)
            entry["tokens_in"] += response.input_tokens
            entry["tokens_out"] += response.output_tokens

    def usage_of(self, user_id: str | None) -> dict[str, Any]:
        subject = user_id or "platform"
        with self._lock:
            entry = self.usage.get(subject)
            if entry is None or entry.get("day") != _today():
                return {"day": _today(), "calls": 0, "cost_usd": 0.0,
                        "tokens_in": 0, "tokens_out": 0}
            return dict(entry)

    # ------------------------------------------------------------------ #
    # scoring
    # ------------------------------------------------------------------ #
    def _fit(self, model: ModelCard, req: CapabilityRequest) -> float:
        needs = req.needs or {Capability.TEXT: 0.5}
        total_w = sum(max(v, 0.0) for v in needs.values()) or 1.0
        acc = 0.0
        for cap, need in needs.items():
            if need <= 0:
                continue
            have = model.capabilities.get(cap, 0.0)
            sat = min(have / need, 1.0) if need > 0 else 1.0
            # quadratic penalty for shortfall so a weak model does not sneak in
            acc += need * (sat ** 1.5)
        return acc / total_w

    def rank(self, req: CapabilityRequest, exclude: set[str] | None = None,
             user_id: str | None = None, *, needs_vision: bool = False,
             tool_use: bool = False) -> RoutingDecision:
        exclude = exclude or set()
        policy = req.prefer or self.policy
        weights = POLICY_WEIGHTS.get(policy, POLICY_WEIGHTS["balanced"])
        candidates: list[ModelCard] = []
        excluded: dict[str, str] = {}

        for m in self.catalog.all():
            if m.id in exclude:
                excluded[m.id] = "excluded by caller"
                continue
            if not self.provider_available(m.provider, user_id=user_id):
                excluded[m.id] = (f"no credential for '{m.provider}' on this account"
                                  if user_id else
                                  f"provider '{m.provider}' not configured/reachable")
                continue
            h = self.health_of(m.id, user_id)
            if h.circuit_open:
                excluded[m.id] = f"circuit open ({h.last_error_kind}) for {int(h.circuit_open_until - time.time())}s"
                continue
            missing = [c.value for c in req.hard if m.capabilities.get(c, 0.0) < 0.4]
            if missing:
                excluded[m.id] = f"lacks required capability: {', '.join(missing)}"
                continue
            if m.context_tokens < req.min_context_tokens:
                excluded[m.id] = f"context {m.context_tokens} < required {req.min_context_tokens}"
                continue
            if needs_vision and m.capabilities.get(Capability.VISION, 0.0) < 0.4:
                excluded[m.id] = "cannot process image input (no usable vision capability)"
                continue
            if tool_use and m.capabilities.get(Capability.TOOL_USE, 0.0) < 0.4:
                excluded[m.id] = "cannot perform tool/function calling"
                continue
            candidates.append(m)

        if not candidates:
            return RoutingDecision(task_label=req.label, chosen=None, provider=None,
                                   excluded=excluded, rationale="no eligible model")

        costs = [0.3 * m.cost_in_per_mtok + 0.7 * m.cost_out_per_mtok for m in candidates]
        lats = [m.median_latency_s for m in candidates]
        cmin, cmax = min(costs), max(costs)
        lmin, lmax = min(lats), max(lats)

        scores: dict[str, float] = {}
        breakdown: dict[str, dict[str, float]] = {}
        for m, cost, lat in zip(candidates, costs, lats):
            fit = self._fit(m, req)
            h = self.health_of(m.id)
            cost_score = 1.0 if cmax == cmin else 1.0 - (cost - cmin) / (cmax - cmin)
            lat_score = 1.0 if lmax == lmin else 1.0 - (lat - lmin) / (lmax - lmin)
            ctx_score = min(m.context_tokens / max(req.min_context_tokens * 4, 1), 1.0)
            score = (weights["fit"] * fit + weights["reliability"] * h.reliability
                     + weights["cost"] * cost_score + weights["latency"] * lat_score
                     + weights["context"] * ctx_score)
            scores[m.id] = round(score, 4)
            breakdown[m.id] = {"fit": round(fit, 3), "reliability": round(h.reliability, 3),
                               "cost": round(cost_score, 3), "latency": round(lat_score, 3),
                               "context": round(ctx_score, 3)}

        # Fallback order is explicit: exhaust eligible models from the winning
        # provider first (Level 1), then move to other configured providers
        # (Level 2). Ranking within a tier is still by score.
        ranked = sorted(scores, key=lambda k: scores[k], reverse=True)
        primary_provider = self.catalog.get(ranked[0]).provider if ranked else None
        chain = [m for m in ranked if self.catalog.get(m)
                 and self.catalog.get(m).provider == primary_provider]
        chain += [m for m in ranked if m not in chain]
        top = self.catalog.get(chain[0])
        if top is None:
            # The catalogue changed between scoring and lookup: refuse to guess.
            return RoutingDecision(task_label=req.label, chosen=None, provider=None,
                                   chain=chain, scores=scores, excluded=excluded,
                                   rationale="selected model is no longer in the catalogue")
        need_desc = ", ".join(f"{c.value}≥{v:.2f}" for c, v in sorted(
            (req.needs or {}).items(), key=lambda kv: -kv[1])[:4])
        rationale = (f"policy={policy}; needs[{need_desc}]; "
                     f"{top.display_name} scored {scores[chain[0]]:.3f} "
                     f"(fit {breakdown[chain[0]]['fit']:.2f}, reliability "
                     f"{breakdown[chain[0]]['reliability']:.2f}) over {len(chain) - 1} alternative(s)")
        return RoutingDecision(
            task_label=req.label, chosen=chain[0], provider=top.provider, chain=chain,
            scores=scores, rationale=rationale, excluded=excluded,
        )

    # ------------------------------------------------------------------ #
    # invocation with failover
    # ------------------------------------------------------------------ #
    def invoke(self, cap_req: CapabilityRequest, request: LLMRequest,
               run_id: str | None = None, max_models: int = 4,
               retries_per_model: int = 1,
               user_id: str | None = None) -> tuple[LLMResponse, RoutingDecision]:
        cap = settings.governance.max_cost_usd_per_user_per_day
        if cap > 0:
            spent = self.usage_of(user_id)["cost_usd"]
            if spent >= cap:
                message = (f"Daily model spend cap reached for this account "
                           f"(${spent:.2f} of ${cap:.2f}). Raise "
                           f"HELIX_GOV_DAILY_SPEND_USD or wait until tomorrow.")
                bus.publish("model.exhausted", run_id, task=cap_req.label, message=message,
                            tried=[], unconfigured=[])
                raise ProviderError(ErrorKind.EXHAUSTED, message, "router", "-")
        decision = self.rank(cap_req, user_id=user_id, needs_vision=request.needs_vision,
                             tool_use=Capability.TOOL_USE in cap_req.hard)
        if not decision.chosen:
            report = self.exhaustion_report(user_id)
            bus.publish("routing.failed", run_id, task=cap_req.label,
                        excluded=decision.excluded, **report)
            raise ProviderError(ErrorKind.EXHAUSTED, report["message"], "router", "-")

        chain = self.bounded_chain(decision.chain, max_models)
        bus.publish("routing.decided", run_id, task=cap_req.label, chosen=decision.chosen,
                    provider=decision.provider, chain=chain,
                    scores=decision.scores, rationale=decision.rationale,
                    excluded=decision.excluded)

        last_error: ProviderError | None = None
        for idx, model_id in enumerate(chain):
            model = self.catalog.get(model_id)
            if not model:
                continue
            adapter = self.adapters.get(model.provider)
            if not adapter:
                continue
            # Explicit two-level fallback record. Level 1 stays within the
            # winning provider; Level 2 moves to a different configured provider.
            fallback_record: dict[str, Any] | None = None
            if idx > 0 and last_error is not None:
                previous_id = chain[idx - 1]
                previous = self.catalog.get(previous_id)
                level = ("same_provider" if previous is not None
                         and previous.provider == model.provider else "cross_provider")
                fallback_record = {
                    "level": level,
                    "from_provider": previous.provider if previous else "unknown",
                    "from_model": previous_id,
                    "failure_category": last_error.kind.value,
                    "to_provider": model.provider,
                    "to_model": model_id,
                    "result": "pending",
                }
                decision.fallbacks.append(fallback_record)
                bus.publish("model.fallback_selected", run_id, task=cap_req.label,
                            **fallback_record)
            attempt_no = 0
            while attempt_no <= retries_per_model:
                attempt_no += 1
                started = time.time()
                try:
                    bus.publish("model.call.started", run_id, task=cap_req.label, model=model_id,
                                provider=model.provider, attempt=attempt_no,
                                failover=idx > 0)
                    response = adapter.complete(request, model, user_id=user_id)
                    if request.json_schema is not None and response.structured is None:
                        response.structured = extract_json(response.text)  # raises BAD_RESPONSE
                    self._record_success(model_id, response.latency_s, user_id)
                    self._record_usage(user_id, response)
                    self.total_calls += 1
                    self.total_cost += response.cost_usd
                    decision.attempts.append({
                        "model": model_id, "provider": model.provider, "ok": True,
                        "attempt": attempt_no, "latency_s": round(response.latency_s, 3),
                        "cost_usd": round(response.cost_usd, 6),
                    })
                    if idx > 0:
                        decision.fell_back = True
                        decision.chosen = model_id
                        decision.provider = model.provider
                        if fallback_record is not None:
                            fallback_record["result"] = "ok"
                        bus.publish("model.failover.recovered", run_id, task=cap_req.label,
                                    model=model_id, provider=model.provider,
                                    previous=chain[idx - 1])
                    bus.publish("model.call.succeeded", run_id, task=cap_req.label, model=model_id,
                                provider=model.provider, latency_s=round(response.latency_s, 3),
                                tokens_in=response.input_tokens, tokens_out=response.output_tokens,
                                cost_usd=round(response.cost_usd, 6),
                                deterministic=response.deterministic)
                    return response, decision
                except ProviderError as err:
                    self._record_failure(model_id, err, user_id)
                    decision.attempts.append({
                        "model": model_id, "provider": model.provider, "ok": False,
                        "attempt": attempt_no, "error": err.kind.value, "message": err.message[:240],
                        "latency_s": round(time.time() - started, 3),
                    })
                    bus.publish("model.call.failed", run_id, task=cap_req.label, model=model_id,
                                provider=model.provider, error_kind=err.kind.value,
                                message=err.message[:240], retryable=err.retryable)
                    last_error = err
                    if fallback_record is not None:
                        fallback_record["result"] = "failed"
                    if err.retryable and attempt_no <= retries_per_model:
                        # Exponential backoff with jitter: avoids retry storms
                        # when many failovers fire against the same provider.
                        delay = min(1.5 * (2 ** (attempt_no - 1)), 8.0)
                        time.sleep(delay + random.uniform(0, 0.5 * attempt_no))
                        continue
                    break
                except Exception as exc:  # defensive: adapters must raise ProviderError
                    err = ProviderError(ErrorKind.UNKNOWN, str(exc), model.provider, model_id)
                    self._record_failure(model_id, err, user_id)
                    last_error = err
                    bus.publish("model.call.failed", run_id, task=cap_req.label, model=model_id,
                                provider=model.provider, error_kind="unknown", message=str(exc)[:240])
                    break
            if idx + 1 < len(chain):
                nxt = chain[idx + 1]
                bus.publish("model.failover", run_id, task=cap_req.label, failed=model_id,
                            next=nxt, reason=last_error.kind.value if last_error else "unknown")
        decision.fell_back = True
        report = self.exhaustion_report(
            user_id, tried=[a["model"] for a in decision.attempts if not a["ok"]],
            last=last_error)
        bus.publish("model.exhausted", run_id, task=cap_req.label,
                    fallbacks=decision.fallbacks, **report)
        if last_error is not None:
            # Callers branch on the provider's own error kind, so keep it and
            # carry the accumulated explanation alongside the message.
            last_error.message = f"{last_error.message} — {report['message']}"
            # str(exc) reads args, so keep both in step: callers log the string
            # and branch on the kind.
            last_error.args = (last_error.message,)
            setattr(last_error, "exhaustion", report)
            # Callers (the IDE chat) classify the failure from the attempts —
            # the deterministic engine's "unsupported" must not mask a remote
            # provider's auth or rate-limit error.
            setattr(last_error, "decision", decision)
            raise last_error
        exhausted = ProviderError(ErrorKind.EXHAUSTED, report["message"], "router",
                                  decision.chosen or "-")
        setattr(exhausted, "decision", decision)
        raise exhausted

    def bounded_chain(self, chain: list[str], max_models: int) -> list[str]:
        """The first ``max_models`` candidates, always ending with the local engine.

        Truncating the ranked chain used to drop the deterministic fallback when
        five or more remote models were eligible, so one bad key turned
        "degrade gracefully" into "fail" (BUG-028).
        """
        head = list(chain[:max_models])
        for model_id in chain[max_models:]:
            model = self.catalog.get(model_id)
            if model is not None and model.provider == "helix_local":
                head.append(model_id)
                break
        return head

    def exhaustion_report(self, user_id: str | None = None,
                          tried: list[str] | None = None,
                          last: ProviderError | None = None) -> dict[str, Any]:
        """What to tell the caller when nothing could serve the request.

        Built for a person, not a log: which providers were attempted, which
        have no credential for *this* account, and the one action that fixes it.
        Published on the bus as ``model.exhausted`` so the run UI can show it.
        """
        tried = list(dict.fromkeys(tried or []))
        remote = [p for p in self.adapters if p != "helix_local"]
        unconfigured = [p for p in remote if not self.provider_available(p, user_id=user_id)]
        bits: list[str] = []
        if tried:
            bits.append("tried " + ", ".join(tried))
        if last is not None:
            bits.append(f"last error: {last.kind.value}")
        if unconfigured:
            bits.append("no credential for " + ", ".join(unconfigured))
        detail = (" — " + "; ".join(bits)) if bits else ""
        return {
            "message": (f"No provider could serve this request{detail}. "
                        f"Add your own API key for openai, anthropic, google or "
                        f"openai_compat to continue."),
            "tried": tried,
            "unconfigured": unconfigured,
        }

    # ------------------------------------------------------------------ #
    def provider_status(self, user_id: str | None = None) -> list[dict[str, Any]]:
        out = []
        for name, adapter in self.adapters.items():
            models = self.catalog.by_provider(name)
            out.append({
                "provider": name,
                "kind": adapter.kind,
                "available": self.provider_available(name, user_id=user_id),
                "models": [m.id for m in models],
                "health": [self.health_of(m.id).model_dump() for m in models],
            })
        return out


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


router = ModelRouter()
