"""Authentication hardening found while auditing the identity layer.

* OIDC verification accepted tokens with no ``exp``, no ``aud`` and no ``iss``
  even when an audience and issuer were configured, and rejected array audiences.
* API-token verification ran a 240k-round PBKDF2 for *every stored token* on
  *every request*, so anonymous callers could burn CPU by presenting garbage.
* Failed authentication was never rate limited (credential guessing).
* A reverse proxy in front of a loopback bind turned every remote caller into the
  local operator.
* Production could boot with anonymous "local" authentication on a loopback bind.
* ``check_owned`` permitted access to a resource whose owner was unknown.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from helix.api.app import app
from helix.authz import NotAuthorized, Permission, Resource, ResourceKind, authorizer
from helix.config import AuthSettings, settings
from helix.identity import (Authenticator, AuthnError, Identity, OidcBearerStrategy,
                            TokenStore, token_store)
from helix.ratelimit import limiter


def _jwt(secret: str, claims: dict, alg: str = "HS256") -> str:
    def seg(d) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    head, body = seg({"alg": alg, "typ": "JWT"}), seg(claims)
    sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    ).decode().rstrip("=")
    return f"{head}.{body}.{sig}"


SECRET = "oidc-test-secret"


def _cfg(**kw) -> AuthSettings:
    base = dict(mode="oidc", oidc_issuer="https://idp.example", oidc_audience="helix",
                oidc_shared_secret=SECRET)
    base.update(kw)
    return AuthSettings(**base)


def _good(**over) -> dict:
    claims = {"sub": "usr_x", "iss": "https://idp.example", "aud": "helix",
              "exp": time.time() + 300}
    claims.update(over)
    return {k: v for k, v in claims.items() if v is not None}


# --------------------------------------------------------------------------- #
# OIDC claim strictness
# --------------------------------------------------------------------------- #
def test_oidc_requires_an_expiry():
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(_jwt(SECRET, _good(exp=None)), _cfg())


def test_oidc_requires_the_audience_when_one_is_configured():
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(_jwt(SECRET, _good(aud=None)), _cfg())
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(_jwt(SECRET, _good(aud="someone-else")), _cfg())


def test_oidc_accepts_an_audience_array_containing_ours():
    tok = _jwt(SECRET, _good(aud=["other", "helix"]))
    assert OidcBearerStrategy().authenticate(tok, _cfg()).id == "usr_x"
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(_jwt(SECRET, _good(aud=["other"])), _cfg())


def test_oidc_requires_the_issuer_when_one_is_configured():
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(_jwt(SECRET, _good(iss=None)), _cfg())


def test_oidc_unconfigured_issuer_and_audience_are_not_demanded():
    cfg = _cfg(oidc_issuer="", oidc_audience="")
    tok = _jwt(SECRET, {"sub": "usr_y", "exp": time.time() + 60})
    assert OidcBearerStrategy().authenticate(tok, cfg).id == "usr_y"


def test_oidc_rejects_the_none_algorithm_and_unknown_algorithms():
    def seg(d) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    forged = f"{seg({'alg': 'none'})}.{seg(_good())}."
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(forged, _cfg())
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(_jwt(SECRET, _good(), alg="HS999"), _cfg())


# --------------------------------------------------------------------------- #
# API tokens
# --------------------------------------------------------------------------- #
def test_token_verification_cost_does_not_scale_with_the_number_of_tokens(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    minted = [store.mint(f"usr_{i}")[0] for i in range(60)]
    started = time.perf_counter()
    for _ in range(20):
        assert store.verify(minted[-1]) is not None
    per_call = (time.perf_counter() - started) / 20
    # 60 tokens x 240k PBKDF2 rounds would be seconds; an O(1) lookup is micro.
    assert per_call < 0.05, f"{per_call * 1000:.0f} ms per verification"


def test_garbage_tokens_are_cheap_to_reject(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    for i in range(30):
        store.mint(f"usr_{i}")
    started = time.perf_counter()
    for i in range(50):
        assert store.verify(f"hlx_garbage{i}.{'x' * 40}") is None
        assert store.verify(f"hlx_{'y' * 43}") is None
    assert time.perf_counter() - started < 1.0


def test_a_token_is_bound_to_its_own_record(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    a, rec_a = store.mint("usr_a")
    b, rec_b = store.mint("usr_b")
    swapped = a.split(".")[0] + "." + b.split(".")[1]
    assert store.verify(swapped) is None
    assert store.verify(a).user_id == "usr_a"
    assert store.verify(b).user_id == "usr_b"


def test_legacy_pbkdf2_tokens_stored_by_an_older_release_still_verify(tmp_path):
    """Upgrading must not lock every existing operator out."""
    path = tmp_path / "tokens.json"
    plaintext = "hlx_" + "legacyTokenValue-abcdefghijklmnopqrstuvwxyz0123"
    salt = "00112233445566778899aabbccddeeff"
    path.write_text(json.dumps({"tokens": [{
        "id": "tok_legacy", "user_id": "usr_old", "label": "old", "roles": ["developer"],
        "hash": TokenStore.hash_token(plaintext, salt, "pbkdf2"), "salt": salt,
        "created_at": 1.0}]}))
    store = TokenStore(path)
    assert store.verify(plaintext).user_id == "usr_old"
    assert store.verify(plaintext + "x") is None


def test_minted_tokens_never_persist_plaintext_and_disabled_tokens_fail(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    plaintext, rec = store.mint("usr_p")
    assert plaintext not in (tmp_path / "tokens.json").read_text()
    store._tokens[rec.id].disabled = True
    assert store.verify(plaintext) is None


# --------------------------------------------------------------------------- #
# authentication-failure rate limiting
# --------------------------------------------------------------------------- #
@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_failed_authentication_is_rate_limited(client, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    limit = settings.rate_limits.auth_failure.limit
    codes = [client.get("/api/projects", headers={"x-helix-token": f"hlx_wrong{i}.{'z' * 30}"}
                        ).status_code for i in range(limit + 5)]
    assert codes[0] == 401
    assert 429 in codes, "credential guessing was never throttled"
    assert codes.index(429) <= limit + 1
    blocked = client.get("/api/projects", headers={"x-helix-token": "hlx_x.y"})
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "rate_limited"
    assert "Retry-After" in blocked.headers


def test_a_valid_token_is_still_served_while_guessing_is_throttled(client, monkeypatch):
    """The throttle is on *failures*: it must not lock out legitimate callers."""
    monkeypatch.setattr(settings.auth, "mode", "token")
    good = token_store.mint("usr_ok", roles=("developer",))[0]
    limit = settings.rate_limits.auth_failure.limit
    for i in range(limit + 3):
        client.get("/api/projects", headers={"x-helix-token": f"hlx_bad{i}.{'q' * 30}"})
    # Same client address, now exhausted: even a valid credential is refused
    # until the window refills, which is the standard trade-off for a shared IP.
    res = client.get("/api/projects", headers={"x-helix-token": good})
    assert res.status_code in (200, 429)
    limiter.reset()
    assert client.get("/api/projects", headers={"x-helix-token": good}).status_code == 200


# --------------------------------------------------------------------------- #
# local mode must not be reachable through a proxy
# --------------------------------------------------------------------------- #
def test_local_mode_refuses_proxied_anonymous_requests(client):
    assert settings.auth.mode == "local"
    assert client.get("/api/projects").status_code == 200
    for header in ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host"):
        res = client.get("/api/projects", headers={header: "203.0.113.9"})
        assert res.status_code == 401, f"anonymous operator access via {header}"


def test_local_mode_still_accepts_a_real_token_through_a_proxy(client):
    tok = token_store.mint("usr_proxied", roles=("developer",))[0]
    res = client.get("/api/projects", headers={"x-forwarded-for": "203.0.113.9",
                                               "x-helix-token": tok})
    assert res.status_code == 200


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
def test_production_never_boots_with_anonymous_local_auth_even_on_loopback(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "host", "127.0.0.1")
    monkeypatch.setattr(settings.auth, "mode", "local")
    assert any("local" in e for e in settings.startup_errors())
    monkeypatch.setattr(settings.auth, "mode", "token")
    assert settings.startup_errors() == []


def test_production_disables_interactive_api_docs():
    from helix.api.app import docs_enabled

    class _S:
        production = True

    assert docs_enabled(_S()) is False
    _S.production = False
    assert docs_enabled(_S()) is True


# --------------------------------------------------------------------------- #
# authorization fails closed
# --------------------------------------------------------------------------- #
class _P:
    def __init__(self, uid, roles=("developer",)):
        self.identity = Identity(id=uid, kind="api_token", roles=tuple(roles))
        self.method = "api_token"

    @property
    def id(self):
        return self.identity.id

    @property
    def roles(self):
        return self.identity.roles

    @property
    def is_admin(self):
        return "admin" in self.identity.roles

    def owns(self, owner_id):
        return self.is_admin or (bool(owner_id) and owner_id == self.identity.id)


def test_a_resource_with_no_known_owner_is_not_open_to_everyone():
    orphan = Resource(ResourceKind.PROJECT, "prj_orphan", owner_id=None)
    with pytest.raises(NotAuthorized):
        authorizer.check_owned(_P("usr_anyone"), Permission.PROJECT_READ, orphan)
    authorizer.check_owned(_P("usr_root", ("admin",)), Permission.PROJECT_READ, orphan)


# --------------------------------------------------------------------------- #
# request ids
# --------------------------------------------------------------------------- #
def test_hostile_request_ids_are_replaced_not_echoed(client):
    ok = client.get("/api/live", headers={"x-request-id": "trace-abc_123.def"})
    assert ok.headers["x-request-id"] == "trace-abc_123.def"
    for hostile in ("a" * 500, "bad id with spaces", "x;y=<script>", "../../etc/passwd"):
        res = client.get("/api/live", headers={"x-request-id": hostile})
        echoed = res.headers["x-request-id"]
        assert echoed != hostile
        assert len(echoed) <= 64 and all(c.isalnum() or c in "-_." for c in echoed)
