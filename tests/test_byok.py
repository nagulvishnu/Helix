"""Bring your own key: owner-scoped credentials and per-user routing.

The platform's promise is that a caller can run on *their* provider keys. That
means four separable things, each asserted here:

* a principal-scoped credential is used for that principal's requests and
  nobody else's, and is never readable back;
* it survives a restart (it is written to disk, 0600, outside any served tree);
* the router's availability is per credential owner, so a model is a candidate
  only if the *caller* (or the installation) can pay for it;
* when a provider hits a limit the chain moves to the next provider, and when
  nothing is left the caller gets an explanation and an action, not a crash.
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from helix.api.app import app
from helix.llm.base import (ErrorKind, LLMRequest, LLMResponse, ProviderAdapter,
                            ProviderError)
from helix.llm.catalog import ModelCatalog
from helix.llm.router import ModelRouter
from helix.schemas import Capability as C
from helix.schemas import CapabilityRequest, ModelCard
from helix.secrets import PRINCIPAL_SCOPE, SecretRegistry, secrets


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def card(mid: str, provider: str, caps: dict, *, ctx: int = 128_000,
         cin: float = 1.0, cout: float = 3.0, lat: float = 2.0) -> ModelCard:
    return ModelCard(id=mid, provider=provider, display_name=mid, context_tokens=ctx,
                     capabilities={C(k): v for k, v in caps.items()},
                     cost_in_per_mtok=cin, cost_out_per_mtok=cout, median_latency_s=lat)


class PerUserAdapter(ProviderAdapter):
    """An adapter whose availability and key both depend on the caller."""

    kind = "cloud"

    def __init__(self, name: str, outcomes: list | None = None):
        self.name = name
        self.outcomes = list(outcomes or [])
        self.seen: list[tuple[str | None, str | None]] = []

    def available(self, user_id: str | None = None) -> bool:
        return bool(secrets.resolve(self.name, user_id))

    def complete(self, request: LLMRequest, model: ModelCard,
                 user_id: str | None = None) -> LLMResponse:
        self.seen.append((user_id, secrets.resolve(self.name, user_id)))
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, ErrorKind):
            raise ProviderError(outcome, f"simulated {outcome.value}", self.name, model.id)
        return LLMResponse(text='{"ok": true}', model_id=model.id, provider=self.name,
                           latency_s=0.01, input_tokens=10, output_tokens=5)


def _router() -> ModelRouter:
    cat = ModelCatalog.__new__(ModelCatalog)      # bypass disk load
    cat._models = {}
    cat.register(card("alpha:big", "alpha", {"coding": 0.95, "text": 0.9}))
    cat.register(card("beta:mid", "beta", {"coding": 0.9, "text": 0.9}))
    r = ModelRouter(catalog=cat)
    r.adapters = {"alpha": PerUserAdapter("alpha"), "beta": PerUserAdapter("beta")}
    r.policy = "quality"
    return r


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------- credential scoping
def test_a_principal_key_is_used_and_stays_private():
    user = "usr_byok_scope"
    secrets.clear_principal(user)
    try:
        ref = secrets.set_principal_credential(user, "openai", "sk-user-scope-123456789")
        assert ref.scope == PRINCIPAL_SCOPE
        assert ref.configured is True
        assert ref.fingerprint and ref.fingerprint.startswith("sk-")
        # the reference is the only representation that may leave the process
        assert "sk-user-scope-123456789" not in json.dumps(ref.public())
        assert secrets.resolve("openai", user) == "sk-user-scope-123456789"
        # a different principal does not inherit it
        assert secrets.resolve("openai", "usr_byok_other") != "sk-user-scope-123456789"
    finally:
        secrets.clear_principal(user)


def test_credentials_survive_a_restart():
    """A key typed once must still be there after the process restarts."""
    user = "usr_byok_persist"
    secrets.clear_principal(user)
    try:
        secrets.set_principal_credential(user, "anthropic", "sk-ant-persist-0001")
        reloaded = SecretRegistry()                # fresh process view, same data dir
        assert reloaded.resolve("anthropic", user) == "sk-ant-persist-0001"
    finally:
        secrets.clear_principal(user)


# ----------------------------------------------------------- routing by owner
def test_routing_only_considers_providers_the_caller_can_use():
    r = _router()
    user = "usr_byok_alpha"
    secrets.clear_principal(user)
    try:
        secrets.set_principal_credential(user, "alpha", "sk-alpha-owned")
        decision = r.rank(CapabilityRequest(needs={C.CODING: 0.8}, label="t"),
                          user_id=user)
        assert decision.chosen == "alpha:big"
        assert "no credential" in decision.excluded["beta:mid"]
    finally:
        secrets.clear_principal(user)


def test_another_principals_key_never_leaks_into_the_call():
    r = _router()
    owner, other = "usr_byok_owner", "usr_byok_bystander"
    secrets.clear_principal(owner)
    secrets.clear_principal(other)
    try:
        secrets.set_principal_credential(owner, "alpha", "sk-owner-only-0001")
        with pytest.raises(ProviderError):
            r.invoke(CapabilityRequest(needs={C.CODING: 0.8}, label="t"),
                     LLMRequest(task="t"), user_id=other, retries_per_model=0)
        keys_seen = [k for _u, k in r.adapters["alpha"].seen]
        assert "sk-owner-only-0001" not in keys_seen
    finally:
        secrets.clear_principal(owner)
        secrets.clear_principal(other)


# ------------------------------------------------------------------ failover
def test_quota_on_one_provider_switches_to_the_next_with_the_users_keys():
    r = _router()
    user = "usr_byok_failover"
    secrets.clear_principal(user)
    try:
        secrets.set_principal_credential(user, "alpha", "sk-alpha-fail")
        secrets.set_principal_credential(user, "beta", "sk-beta-fail")
        r.adapters["alpha"].outcomes = [ErrorKind.QUOTA]

        response, decision = r.invoke(
            CapabilityRequest(needs={C.CODING: 0.8}, label="t"),
            LLMRequest(task="t"), user_id=user, retries_per_model=0)

        assert response.provider == "beta"
        assert decision.fell_back is True
        assert decision.attempts[0]["error"] == "quota"
        assert decision.attempts[-1]["ok"] is True
        # each provider was called with that principal's own credential
        assert r.adapters["alpha"].seen == [(user, "sk-alpha-fail")]
        assert r.adapters["beta"].seen == [(user, "sk-beta-fail")]
    finally:
        secrets.clear_principal(user)


def test_exhaustion_explains_the_gap_and_the_fix():
    r = _router()
    user = "usr_byok_exhausted"
    secrets.clear_principal(user)
    try:
        secrets.set_principal_credential(user, "alpha", "sk-alpha-exhausted")
        r.adapters["alpha"].outcomes = [ErrorKind.QUOTA] * 4

        with pytest.raises(ProviderError) as exc:
            r.invoke(CapabilityRequest(needs={C.CODING: 0.8}, label="t"),
                     LLMRequest(task="t"), user_id=user, retries_per_model=0)

        message = str(exc.value)
        assert exc.value.kind == ErrorKind.QUOTA          # the provider's own kind survives
        assert "no credential for beta" in message
        assert "Add your own API key" in message
        report = getattr(exc.value, "exhaustion")
        assert report["unconfigured"] == ["beta"]
    finally:
        secrets.clear_principal(user)


def test_no_credential_at_all_is_reported_not_raised_blindly():
    r = _router()
    with pytest.raises(ProviderError) as exc:
        r.invoke(CapabilityRequest(needs={C.CODING: 0.8}, label="t"),
                 LLMRequest(task="t"), user_id="usr_byok_nobody")
    assert exc.value.kind == ErrorKind.EXHAUSTED
    assert "Add your own API key" in str(exc.value)


# ----------------------------------------------------------------------- API
def test_a_user_can_store_their_own_key_without_admin(client):
    res = client.post("/api/me/providers/openai/credentials",
                      json={"api_key": "sk-byok-selfservice-123456"})
    assert res.status_code == 200
    body = res.json()
    assert body["scope"] == PRINCIPAL_SCOPE
    assert body["configured"] is True
    assert "sk-byok-selfservice-123456" not in str(body)

    listed = client.get("/api/providers").json()
    openai = next(p for p in listed if p["provider"] == "openai")
    assert openai["credential"]
    assert "sk-byok-selfservice-123456" not in str(listed)
    assert openai["credential_ref"].startswith("principal:openai")

    assert client.delete("/api/me/providers/openai/credentials").status_code == 200


def test_repointing_a_stored_key_is_refused(client):
    """Changing the host without re-supplying the key would send it elsewhere."""
    client.post("/api/me/providers/openai/credentials",
                json={"api_key": "sk-byok-guard-1234567890"})
    try:
        res = client.post("/api/me/providers/openai/credentials",
                          json={"base_url": "https://attacker.example/v1"})
        assert res.status_code == 400
        assert "re-supplying api_key" in res.json()["detail"]
    finally:
        client.delete("/api/me/providers/openai/credentials")


def test_base_url_without_an_own_key_cannot_redirect_the_platform_credential(client, monkeypatch):
    """A user without a key must not choose where the shared platform key is sent."""
    from helix import config

    monkeypatch.setattr(config, "get_credential", lambda provider: "sk-platform-secret")
    monkeypatch.setattr(config, "get_base_url",
                        lambda provider, default=None: "https://api.openai.com/v1")
    try:
        res = client.post("/api/me/providers/openai/credentials",
                          json={"base_url": "https://attacker.example/v1"})
        assert res.status_code == 400
        assert secrets.base_url("openai", user_id="usr_local") == "https://api.openai.com/v1"

        client.post("/api/me/providers/openai/credentials",
                    json={"api_key": "sk-user-base-url-123456",
                          "base_url": "https://user.example/v1"})
        assert secrets.base_url("openai", user_id="usr_local") == "https://user.example/v1"

        client.delete("/api/me/providers/openai/credentials")
        assert secrets.base_url("openai", user_id="usr_local") == "https://api.openai.com/v1"
    finally:
        client.delete("/api/me/providers/openai/credentials")


def test_unknown_provider_is_rejected_on_the_self_service_route(client):
    assert client.post("/api/me/providers/nope/credentials",
                       json={"api_key": "x"}).status_code == 404


# ------------------------------------------------------- tenant isolation
#: A user's own key failing must not evict a model for everyone else. Before
#: this, health was keyed by model id alone, so one tenant's quota exhaustion
#: opened the circuit for the whole installation.
def test_one_accounts_failure_does_not_open_the_circuit_for_another():
    r = _router()
    owner, other = "usr_cb_owner", "usr_cb_other"
    for uid in (owner, other):
        secrets.clear_principal(uid)
    try:
        secrets.set_principal_credential(owner, "alpha", "sk-cb-owner")
        secrets.set_principal_credential(other, "alpha", "sk-cb-other")
        err = ProviderError(ErrorKind.QUOTA, "quota exhausted", "alpha", "alpha:big")
        for _ in range(3):
            r._record_failure("alpha:big", err, owner)

        assert r.health_of("alpha:big", owner).circuit_open is True
        assert r.health_of("alpha:big", other).circuit_open is False
        assert r.health_of("alpha:big").circuit_open is False      # platform bucket spared

        decision = r.rank(CapabilityRequest(needs={C.CODING: 0.8}, label="t"),
                          user_id=other)
        assert decision.chosen == "alpha:big"
    finally:
        secrets.clear_principal(owner)
        secrets.clear_principal(other)


# ------------------------------------------------------------- spend caps
def test_usage_is_counted_per_account_and_reported():
    r = _router()
    user = "usr_usage_owner"
    secrets.clear_principal(user)
    try:
        secrets.set_principal_credential(user, "alpha", "sk-usage")
        req = CapabilityRequest(needs={C.CODING: 0.8}, label="t")
        for _ in range(2):
            r.invoke(req, LLMRequest(task="t"), user_id=user, retries_per_model=0)

        used = r.usage_of(user)
        assert used["calls"] == 2
        assert used["cost_usd"] == 0.0        # the deterministic engine is free
        assert used["day"] == time.strftime("%Y-%m-%d", time.gmtime())
        assert r.usage_of("usr_usage_other")["calls"] == 0
    finally:
        secrets.clear_principal(user)


def test_daily_spend_cap_refuses_further_model_calls():
    r = _router()
    user = "usr_cap_owner"
    secrets.clear_principal(user)
    try:
        secrets.set_principal_credential(user, "alpha", "sk-cap")
        r.usage[user] = {"day": time.strftime("%Y-%m-%d", time.gmtime()),
                         "calls": 4, "cost_usd": 250.0, "tokens_in": 0, "tokens_out": 0}
        with pytest.raises(ProviderError) as exc:
            r.invoke(CapabilityRequest(needs={C.CODING: 0.8}, label="t"),
                     LLMRequest(task="t"), user_id=user)
        assert exc.value.kind == ErrorKind.EXHAUSTED
        assert "spend cap" in str(exc.value)
    finally:
        secrets.clear_principal(user)
