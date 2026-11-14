"""Model selection, provider abstraction and failover.

These tests build an isolated catalogue + fake adapters, so they assert the
*algorithm* (capability fit, policy weights, exclusions, circuit breaking,
failover chain traversal) rather than the shipped model list.
"""
from __future__ import annotations

import time

import pytest

from helix.llm.base import (ErrorKind, LLMRequest, LLMResponse, Message, ProviderAdapter,
                            ProviderError, extract_json)
from helix.llm.catalog import ModelCatalog
from helix.llm.router import ModelRouter
from helix.schemas import Capability as C
from helix.schemas import CapabilityRequest, ModelCard


def card(mid, provider, caps, *, ctx=128_000, cin=1.0, cout=3.0, lat=3.0, local=False):
    return ModelCard(id=mid, provider=provider, display_name=mid, context_tokens=ctx,
                     capabilities={C(k): v for k, v in caps.items()},
                     cost_in_per_mtok=cin, cost_out_per_mtok=cout, median_latency_s=lat,
                     local=local)


class FakeAdapter(ProviderAdapter):
    """Scriptable adapter: a queue of outcomes per call."""

    kind = "cloud"

    def __init__(self, name, outcomes=None, available=True):
        self.name = name
        self.outcomes = list(outcomes or [])
        self._available = available
        self.calls: list[str] = []

    def available(self, user_id: str | None = None) -> bool:
        return self._available

    def complete(self, request: LLMRequest, model: ModelCard,
                 user_id: str | None = None) -> LLMResponse:
        self.calls.append(model.id)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, ErrorKind):
            raise ProviderError(outcome, f"simulated {outcome.value}", self.name, model.id)
        return LLMResponse(text='{"ok": true}', model_id=model.id, provider=self.name,
                           latency_s=0.01, input_tokens=10, output_tokens=5)


@pytest.fixture
def router():
    cat = ModelCatalog.__new__(ModelCatalog)      # bypass disk load
    cat._models = {}
    for c in [
        card("cloudy:big", "cloudy", {"coding": 0.97, "reasoning": 0.9, "text": 0.95},
             cin=3.0, cout=15.0, lat=6.0),
        card("cloudy:small", "cloudy", {"coding": 0.8, "reasoning": 0.7, "text": 0.88},
             cin=0.2, cout=0.6, lat=1.0),
        card("visionco:eye", "visionco", {"vision": 0.95, "analysis": 0.9, "text": 0.9}),
        card("tiny:local", "tiny", {"text": 0.6, "coding": 0.5}, ctx=8_000, cin=0.0, cout=0.0,
             local=True),
    ]:
        cat.register(c)
    r = ModelRouter(catalog=cat)
    r.adapters = {"cloudy": FakeAdapter("cloudy"), "visionco": FakeAdapter("visionco"),
                  "tiny": FakeAdapter("tiny")}
    r.policy = "balanced"
    return r


# ----------------------------------------------------------------- selection
def test_capability_fit_drives_selection(router):
    router.policy = "quality"       # weight fit over price
    req = CapabilityRequest(needs={C.CODING: 0.9, C.REASONING: 0.85}, label="code.synthesize")
    d = router.rank(req)
    assert d.chosen == "cloudy:big"
    assert d.chain[0] == "cloudy:big"
    assert "cloudy:small" in d.chain                 # a real fallback exists
    assert d.rationale                                # the decision is explainable
    assert d.scores["cloudy:big"] > d.scores["tiny:local"]


def test_policy_changes_the_winner_for_a_demanding_task(router):
    """Price sensitivity must actually move the decision, not just the explanation."""
    demanding = CapabilityRequest(needs={C.CODING: 0.95, C.REASONING: 0.9}, label="hard.task")
    router.policy = "quality"
    assert router.rank(demanding).chosen == "cloudy:big"
    router.policy = "economy"
    assert router.rank(demanding).chosen in ("cloudy:small", "tiny:local")


def test_modest_needs_never_over_provision(router):
    """A capability request is a floor, not a wish: the cheapest sufficient model wins."""
    modest = CapabilityRequest(needs={C.CODING: 0.75, C.TEXT: 0.8}, label="cheap.task")
    for policy in ("quality", "balanced", "economy"):
        router.policy = policy
        assert router.rank(modest).chosen == "cloudy:small", policy


def test_hard_capability_excludes_incapable_models(router):
    req = CapabilityRequest(needs={C.VISION: 0.9}, hard=[C.VISION], label="reference.interpret")
    d = router.rank(req)
    assert d.chosen == "visionco:eye"
    assert "cloudy:big" in d.excluded
    assert "capability" in d.excluded["cloudy:big"]


def test_context_requirement_excludes_small_window(router):
    req = CapabilityRequest(needs={C.TEXT: 0.5}, min_context_tokens=100_000, label="long")
    d = router.rank(req)
    assert "tiny:local" in d.excluded
    assert "context" in d.excluded["tiny:local"]


def test_unavailable_provider_is_excluded(router):
    router.adapters["cloudy"]._available = False
    router.invalidate_availability()
    d = router.rank(CapabilityRequest(needs={C.CODING: 0.9}, label="x"))
    assert d.chosen != "cloudy:big"
    assert "not configured" in d.excluded["cloudy:big"] or "reachable" in d.excluded["cloudy:big"]


# ------------------------------------------------------------------ failover
def test_failover_moves_to_next_model_and_preserves_context(router):
    router.policy = "quality"
    router.adapters["cloudy"].outcomes = [ErrorKind.RATE_LIMIT, "ok"]
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="code.synthesize")
    request = LLMRequest(task="code.synthesize", messages=[Message("user", "build it")],
                         payload={"spec": {"name": "demo"}})
    response, decision = router.invoke(req, request, retries_per_model=0)
    assert response.model_id == "cloudy:small"        # same task, next model
    assert decision.fell_back is True
    assert decision.attempts[0]["ok"] is False
    assert decision.attempts[0]["error"] == "rate_limit"
    assert decision.attempts[-1]["ok"] is True
    # the request object is untouched: context survives the provider switch
    assert request.payload == {"spec": {"name": "demo"}}
    assert request.messages[0].content == "build it"


def test_retryable_error_retries_same_model_first(router):
    router.policy = "quality"
    router.adapters["cloudy"].outcomes = [ErrorKind.TIMEOUT, "ok"]
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="t")
    response, decision = router.invoke(req, LLMRequest(task="t"), retries_per_model=1)
    assert response.model_id == "cloudy:big"
    assert router.adapters["cloudy"].calls[:2] == ["cloudy:big", "cloudy:big"]
    assert decision.fell_back is False


def test_auth_failure_does_not_retry_the_same_model(router):
    router.policy = "quality"
    router.adapters["cloudy"].outcomes = [ErrorKind.AUTH, "ok"]
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="t")
    response, _ = router.invoke(req, LLMRequest(task="t"), retries_per_model=2)
    assert router.adapters["cloudy"].calls.count("cloudy:big") == 1
    assert response.model_id == "cloudy:small"


def test_all_models_failing_raises_provider_error(router):
    for a in router.adapters.values():
        a.outcomes = [ErrorKind.SERVER] * 8
    with pytest.raises(ProviderError) as exc:
        router.invoke(CapabilityRequest(needs={C.TEXT: 0.5}, label="t"),
                      LLMRequest(task="t"), retries_per_model=0)
    assert exc.value.kind in (ErrorKind.SERVER, ErrorKind.UNKNOWN)


def test_repeated_failures_open_the_circuit(router):
    router.policy = "quality"
    for _ in range(3):
        router._record_failure("cloudy:big",
                               ProviderError(ErrorKind.SERVER, "boom", "cloudy", "cloudy:big"))
    health = router.health_of("cloudy:big")
    assert health.consecutive_failures >= 3
    assert health.circuit_open_until > time.time()
    d = router.rank(CapabilityRequest(needs={C.CODING: 0.9}, label="t"))
    assert d.chosen != "cloudy:big"
    assert "circuit open" in d.excluded["cloudy:big"]


def test_success_restores_reliability(router):
    router._record_failure("cloudy:small",
                           ProviderError(ErrorKind.SERVER, "boom", "cloudy", "cloudy:small"))
    degraded = router.health_of("cloudy:small").reliability
    for _ in range(6):
        router._record_success("cloudy:small", 0.4)
    assert router.health_of("cloudy:small").reliability > degraded


def test_no_eligible_model_is_reported_not_guessed(router):
    req = CapabilityRequest(needs={C.VISION: 0.9}, hard=[C.AGENTIC], label="impossible")
    d = router.rank(req)
    assert d.chosen is None
    assert d.excluded                                  # every exclusion is explained
    with pytest.raises(ProviderError):
        router.invoke(req, LLMRequest(task="impossible"))


# -------------------------------------------------------------- json parsing
@pytest.mark.parametrize("raw", [
    '{"a": 1}',
    'prose before {"a": 1} prose after',
    '```json\n{"a": 1}\n```',
    '{"a": 1,}',
])
def test_tolerant_json_extraction(raw):
    assert extract_json(raw)["a"] == 1


def test_malformed_response_is_a_typed_error():
    with pytest.raises(ProviderError) as exc:
        extract_json("not json at all")
    assert exc.value.kind == ErrorKind.BAD_RESPONSE
