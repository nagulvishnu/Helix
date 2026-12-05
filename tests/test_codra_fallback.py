"""Two-level fallback, modality constraints and credential isolation."""
from __future__ import annotations

import pytest

from helix.llm.base import (ErrorKind, LLMRequest, LLMResponse, Message, ProviderAdapter,
                            ProviderError)
from helix.llm.catalog import ModelCatalog
from helix.llm.router import ModelRouter
from helix.schemas import Capability as C
from helix.schemas import CapabilityRequest, ModelCard


def card(mid, provider, caps, *, ctx=128_000, cin=1.0, cout=3.0):
    return ModelCard(id=mid, provider=provider, display_name=mid, context_tokens=ctx,
                     capabilities={C(k): v for k, v in caps.items()},
                     cost_in_per_mtok=cin, cost_out_per_mtok=cout)


class Fake(ProviderAdapter):
    kind = "cloud"

    def __init__(self, name, outcomes=None, available=True):
        self.name = name
        self.outcomes = list(outcomes or [])
        self._available = available
        self.calls: list[str] = []
        self.users: list[str | None] = []

    def available(self, user_id=None):
        return self._available

    def complete(self, request, model, user_id=None):
        self.calls.append(model.id)
        self.users.append(user_id)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, ErrorKind):
            raise ProviderError(outcome, f"simulated {outcome.value}", self.name, model.id)
        return LLMResponse(text='{"ok": true}', model_id=model.id, provider=self.name,
                           latency_s=0.01, input_tokens=4, output_tokens=2)


@pytest.fixture
def router():
    cat = ModelCatalog.__new__(ModelCatalog)
    cat._models = {}
    for c in [
        card("alpha:strong", "alpha", {"coding": 0.97, "text": 0.95, "tool_use": 0.9}),
        card("alpha:small", "alpha", {"coding": 0.8, "text": 0.88}),
        card("beta:vision", "beta", {"coding": 0.85, "vision": 0.95, "text": 0.9}),
        card("gamma:tiny", "gamma", {"coding": 0.6, "text": 0.6}, ctx=8_000),
    ]:
        cat.register(c)
    r = ModelRouter(catalog=cat)
    r.adapters = {"alpha": Fake("alpha"), "beta": Fake("beta"), "gamma": Fake("gamma")}
    r.policy = "quality"
    return r


def test_same_provider_fallback_is_explicit(router):
    router.adapters["alpha"].outcomes = [ErrorKind.RATE_LIMIT, "ok"]
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="code.synthesize")
    response, decision = router.invoke(req, LLMRequest(task="code.synthesize"),
                                       retries_per_model=0)
    assert response.model_id == "alpha:small"
    assert decision.fallbacks and decision.fallbacks[0]["level"] == "same_provider"
    assert decision.fallbacks[0]["failure_category"] == "rate_limit"
    assert decision.fallbacks[0]["result"] == "ok"


def test_cross_provider_fallback_after_provider_exhausted(router):
    router.adapters["alpha"].outcomes = [ErrorKind.AUTH, ErrorKind.QUOTA]
    router.adapters["beta"].outcomes = ["ok"]
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="code.synthesize")
    response, decision = router.invoke(req, LLMRequest(task="code.synthesize"),
                                       retries_per_model=0)
    assert response.provider == "beta"
    levels = [f["level"] for f in decision.fallbacks]
    assert "same_provider" in levels and "cross_provider" in levels
    assert any(f["failure_category"] in ("auth", "quota") for f in decision.fallbacks)


def test_fallback_preserves_full_task_context(router):
    router.adapters["alpha"].outcomes = [ErrorKind.SERVER, "ok"]
    request = LLMRequest(task="repair.plan", messages=[Message("user", "keep this")],
                         payload={"findings": [{"id": "find_1"}]},
                         json_schema={"type": "object"})
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="repair.plan")
    response, decision = router.invoke(req, request, retries_per_model=0)
    assert response.model_id == "alpha:small"
    assert request.payload == {"findings": [{"id": "find_1"}]}
    assert request.messages[0].content == "keep this"
    assert decision.fallbacks[0]["from_model"] == "alpha:strong"


def test_ineligible_models_are_never_selected_as_fallback(router):
    # Vision input excludes every non-vision model, including same-provider ones.
    req = CapabilityRequest(needs={C.VISION: 0.9}, hard=[C.VISION], label="reference.interpret")
    decision = router.rank(req, needs_vision=True)
    assert decision.chosen == "beta:vision"
    assert "alpha:strong" in decision.excluded
    assert "vision" in decision.excluded["alpha:strong"]

    tool_req = CapabilityRequest(needs={C.CODING: 0.9}, hard=[C.TOOL_USE], label="tools")
    tool_decision = router.rank(tool_req, tool_use=True)
    assert tool_decision.chosen == "alpha:strong"
    assert "beta:vision" in tool_decision.excluded

    long_req = CapabilityRequest(needs={C.TEXT: 0.5}, min_context_tokens=100_000, label="long")
    assert "gamma:tiny" in router.rank(long_req).excluded


def test_no_eligible_fallback_is_reported_not_guessed(router):
    for adapter in router.adapters.values():
        adapter.outcomes = [ErrorKind.AUTH] * 6
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="t")
    with pytest.raises(ProviderError) as exc:
        router.invoke(req, LLMRequest(task="t"), retries_per_model=0)
    assert exc.value.kind == ErrorKind.AUTH
    assert "auth" in exc.value.message


def test_malformed_response_is_a_fallback_reason_not_a_success(router):
    class BadJSON(Fake):
        def complete(self, request, model, user_id=None):
            self.calls.append(model.id)
            return LLMResponse(text="not json at all", model_id=model.id,
                               provider=self.name, latency_s=0.01)

    router.adapters["alpha"] = BadJSON("alpha")
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="structured")
    request = LLMRequest(task="structured", json_schema={"type": "object"})
    response, decision = router.invoke(req, request, retries_per_model=0)
    assert response.provider == "beta"
    assert decision.fallbacks[0]["failure_category"] == "bad_response"
    assert {f["level"] for f in decision.fallbacks} >= {"same_provider", "cross_provider"}


def test_context_overflow_has_no_eligible_model_and_is_reported(router):
    req = CapabilityRequest(needs={C.TEXT: 0.5}, min_context_tokens=10_000_000, label="huge")
    decision = router.rank(req)
    assert decision.chosen is None
    assert all("context" in reason for reason in decision.excluded.values())
    with pytest.raises(ProviderError) as exc:
        router.invoke(req, LLMRequest(task="huge"))
    assert exc.value.kind == ErrorKind.EXHAUSTED


def test_credentials_are_resolved_per_owning_principal(router):
    router.adapters["alpha"].outcomes = ["ok", "ok"]
    req = CapabilityRequest(needs={C.CODING: 0.9}, label="t")
    router.invoke(req, LLMRequest(task="t"), user_id="user_a", retries_per_model=0)
    router.invoke(req, LLMRequest(task="t"), user_id="user_b", retries_per_model=0)
    assert router.adapters["alpha"].users == ["user_a", "user_b"]
    assert router.usage_of("user_a")["calls"] == 1
    assert router.usage_of("user_b")["calls"] == 1
