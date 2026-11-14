"""Authentication and authorization regression tests.

Covers the separation the architecture claims:
identity (who) / authentication (proof) / authorization (what) / ownership (whose).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.authz import (NotAuthorized, NotAuthenticated, Permission, PermissionDenied,
                          Resource, ResourceKind, authorizer)
from helix.identity import (ApiTokenStrategy, AuthnError, Identity, LocalDevStrategy,
                            OidcBearerStrategy, extract_credential, token_store)
from helix.ownership import ownership
from helix.schemas import Project


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _isolate_auth():
    """Every test starts from a clean token store and ownership overrides."""
    token_store.reset()
    ownership.clear()
    yield
    token_store.reset()
    ownership.clear()


def _token(user_id: str, roles=("developer",)) -> str:
    plaintext, _rec = token_store.mint(user_id, label=user_id, roles=tuple(roles))
    return plaintext


# --------------------------------------------------------------------------- #
# identity vs authentication
# --------------------------------------------------------------------------- #
def test_token_authenticates_and_carries_roles():
    tok = _token("usr_alice", ("developer",))
    from helix.identity import Authenticator
    from helix.config import AuthSettings

    principal = Authenticator(AuthSettings(mode="token")).authenticate(tok)
    assert principal is not None
    assert principal.id == "usr_alice"
    assert principal.method == "api_token"
    assert principal.identity.kind == "api_token"
    # Authentication establishes identity; it grants nothing by itself.
    assert not authorizer.role_allows(principal, Permission.CREDENTIAL_MANAGE)


def test_bad_token_is_rejected_not_downgraded():
    from helix.config import AuthSettings
    from helix.identity import Authenticator

    auth = Authenticator(AuthSettings(mode="token"))
    assert auth.authenticate("hlx_totally-made-up") is None
    assert auth.authenticate("") is None
    assert auth.authenticate(None) is None
    assert auth.authenticate("Bearer hlx_x") is None  # wrong scheme prefix


def test_token_hashing_is_salted_and_not_reversible():
    plaintext, rec = token_store.mint("usr_bob")
    stored = token_store.path
    raw = stored.read_text(encoding="utf-8")
    assert plaintext not in raw, "the plaintext token must never be persisted"
    assert rec.hash != plaintext
    assert len(rec.salt) >= 16


def test_revoked_token_stops_working():
    from helix.config import AuthSettings
    from helix.identity import Authenticator

    tok = _token("usr_carol")
    auth = Authenticator(AuthSettings(mode="token"))
    assert auth.authenticate(tok) is not None
    rec = next(r for r in token_store.list() if r.user_id == "usr_carol")
    token_store.revoke(rec.id)
    assert auth.authenticate(tok) is None


def test_local_mode_refuses_to_authenticate_on_a_public_bind(monkeypatch):
    """The anonymous-as-operator shortcut is only legal on a loopback bind."""
    from helix.config import settings

    monkeypatch.setattr(settings, "host", "0.0.0.0")
    assert LocalDevStrategy().authenticate(None, settings.auth) is None
    monkeypatch.setattr(settings, "host", "127.0.0.1")
    assert LocalDevStrategy().authenticate(None, settings.auth) is not None


def test_startup_refuses_anonymous_public_bind(monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings, "host", "0.0.0.0")
    monkeypatch.setattr(settings.auth, "mode", "local")
    errors = settings.startup_errors()
    assert any("loopback" in e for e in errors), errors


def test_production_refuses_public_bind_with_local_auth(monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings, "host", "0.0.0.0")
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings.auth, "mode", "local")
    assert settings.startup_errors()


def test_oidc_mode_without_a_key_source_is_refused(monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "oidc")
    monkeypatch.setattr(settings.auth, "oidc_shared_secret", "")
    monkeypatch.setattr(settings.auth, "oidc_jwks_url", "")
    assert any("OIDC" in e or "oidc" in e for e in settings.startup_errors())


# --------------------------------------------------------------------------- #
# OIDC (provider-neutral)
# --------------------------------------------------------------------------- #
def _hs256_claims(secret: str, claims: dict) -> str:
    def seg(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    head, body = seg({"alg": "HS256", "typ": "JWT"}), seg(claims)
    sig = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    ).decode().rstrip("=")
    return f"{head}.{body}.{sig}"


def test_oidc_bearer_verifies_a_signed_token():
    from helix.config import AuthSettings

    secret = "shared-secret-for-tests"
    cfg = AuthSettings(mode="oidc", oidc_issuer="https://idp.example",
                       oidc_audience="helix", oidc_shared_secret=secret,
                       oidc_role_claim="roles")
    token = _hs256_claims(secret, {"sub": "usr_ext", "iss": "https://idp.example",
                                   "aud": "helix", "exp": time.time() + 300,
                                   "roles": ["operator"]})
    principal = OidcBearerStrategy().authenticate(token, cfg)
    assert principal is not None
    assert principal.id == "usr_ext"
    assert "operator" in principal.roles


def test_oidc_rejects_tampered_expired_and_misissued_tokens():
    from helix.config import AuthSettings

    secret = "shared-secret-for-tests"
    cfg = AuthSettings(mode="oidc", oidc_issuer="https://idp.example",
                       oidc_audience="helix", oidc_shared_secret=secret)

    # Wrong signature.
    bad = _hs256_claims("other-secret", {"sub": "usr_ext", "exp": time.time() + 300})
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(bad, cfg)

    # Expired.
    expired = _hs256_claims(secret, {"sub": "usr_ext", "exp": time.time() - 10})
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(expired, cfg)

    # Wrong issuer.
    wrong_iss = _hs256_claims(secret, {"sub": "usr_ext", "iss": "https://evil.example",
                                       "exp": time.time() + 300})
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate(wrong_iss, cfg)

    # Structurally malformed: three segments of undecodable garbage is an
    # authentication *failure*, never a silent fall-through to another strategy.
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate("not.a.jwt", cfg)
    # Not a JWT at all: still a refusal, not an anonymous pass.
    with pytest.raises(AuthnError):
        OidcBearerStrategy().authenticate("opaque", cfg)
    # Nothing presented: no attempt, no principal.
    assert OidcBearerStrategy().authenticate(None, cfg) is None


def test_authenticator_treats_a_malformed_bearer_as_unauthenticated_not_a_pass():
    """A broken strategy must fail closed, never open."""
    from helix.config import AuthSettings
    from helix.identity import Authenticator

    auth = Authenticator(AuthSettings(mode="oidc", oidc_shared_secret="s",
                                      oidc_issuer="https://idp.example"))
    assert auth.authenticate("not.a.jwt") is None
    assert auth.authenticate("opaque") is None


# --------------------------------------------------------------------------- #
# credential extraction
# --------------------------------------------------------------------------- #
def test_credential_extraction_prefers_the_bearer_header():
    assert extract_credential({"authorization": "Bearer abc"}) == "abc"
    assert extract_credential({"Authorization": "bearer abc"}) == "abc"
    assert extract_credential({"x-helix-token": "abc"}) == "abc"
    assert extract_credential({"authorization": "Basic abc"}) is None
    assert extract_credential({}) is None


# --------------------------------------------------------------------------- #
# authorization model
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


def test_owner_can_act_and_stranger_cannot():
    owner = _P("usr_alice")
    stranger = _P("usr_mallory")
    res = Resource(ResourceKind.PROJECT, "prj_1", owner_id="usr_alice")
    authorizer.check_owned(owner, Permission.PROJECT_DELETE, res)
    with pytest.raises(NotAuthorized):
        authorizer.check_owned(stranger, Permission.PROJECT_DELETE, res)


def test_missing_permission_is_hidden_not_disclosed():
    """A viewer with the right ownership still cannot act: still a 404-class error."""
    viewer = _P("usr_alice", roles=("viewer",))
    res = Resource(ResourceKind.PROJECT, "prj_1", owner_id="usr_alice")
    with pytest.raises(NotAuthorized) as exc:
        authorizer.check_owned(viewer, Permission.PROJECT_DELETE, res)
    assert exc.value.http_status == 404


def test_admin_crosses_ownership_but_still_needs_the_permission():
    admin = _P("usr_root", roles=("admin",))
    other = Resource(ResourceKind.PROJECT, "prj_9", owner_id="usr_someone_else")
    authorizer.check_owned(admin, Permission.PROJECT_DELETE, other)
    nobody = _P("usr_nobody", roles=("viewer",))
    with pytest.raises(NotAuthorized):
        authorizer.check_owned(nobody, Permission.PROJECT_DELETE, other)


def test_platform_permission_denied_is_403_not_404():
    """Platform-wide actions have no per-caller object to hide."""
    with pytest.raises(PermissionDenied) as exc:
        authorizer.check_platform(_P("usr_alice"), Permission.CREDENTIAL_MANAGE)
    assert exc.value.http_status == 403


def test_require_owned_reports_absent_and_forbidden_identically():
    """Both "does not exist" and "not yours" raise the same 404-class error."""
    p = _P("usr_alice")
    with pytest.raises(NotAuthorized) as absent:
        authorizer.require_owned(p, Permission.RUN_READ, None, ResourceKind.RUN,
                                 lambda: None)
    with pytest.raises(NotAuthorized) as forbidden:
        authorizer.require_owned(_P("usr_mallory"), Permission.RUN_READ, None,
                                 ResourceKind.RUN,
                                 lambda: Resource(ResourceKind.RUN, "run_x",
                                                  owner_id="usr_alice"))
    assert absent.value.http_status == forbidden.value.http_status == 404
    assert absent.value.public_message == forbidden.value.public_message


def test_authorize_filter_only_returns_owned_resources():
    p = _P("usr_alice")
    items = [Resource(ResourceKind.PROJECT, "a", owner_id="usr_alice"),
             Resource(ResourceKind.PROJECT, "b", owner_id="usr_bob")]
    assert [r.id for r in authorizer.filter_owned(p, items)] == ["a"]


# --------------------------------------------------------------------------- #
# ownership resolution
# --------------------------------------------------------------------------- #
def test_ownership_follows_project_to_run_to_artifact():
    project = Project(name="P", slug="p", root=".", owner_id="usr_alice")
    store.save_project(project)
    from helix.schemas import RunState
    run = RunState(project_id=project.id, request="x")
    store.save_run(run)
    art = store.put_artifact(b"png", "screenshot", "s.png", run_id=run.id)

    assert ownership.owner_of(ResourceKind.PROJECT, project.id) == "usr_alice"
    assert ownership.owner_of(ResourceKind.RUN, run.id) == "usr_alice"
    assert ownership.owner_of(ResourceKind.ARTIFACT, art.id) == "usr_alice"


def test_unscoped_artifact_belongs_to_the_platform_not_to_the_caller():
    art = store.put_artifact(b"png", "screenshot", "orphan.png")
    assert ownership.owner_of(ResourceKind.ARTIFACT, art.id) == "system"


def test_unknown_resource_resolves_to_nothing_not_to_permissive():
    assert ownership.resolve(ResourceKind.PROJECT, "prj_does_not_exist") is None
    assert ownership.owner_of(ResourceKind.RUN, "run_nope") is None


# --------------------------------------------------------------------------- #
# HTTP surface
# --------------------------------------------------------------------------- #
@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _auth(token: str) -> dict:
    return {"x-helix-token": token}


def test_unauthenticated_requests_are_rejected(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    res = client.get("/api/projects")
    assert res.status_code == 401
    assert "projects" not in res.text.lower() or res.json()["error"] == "unauthenticated"


def test_cross_user_project_access_is_hidden(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    alice, mallory = _token("usr_alice"), _token("usr_mallory")
    project = client.post("/api/projects", json={"name": "Alice App"},
                          headers=_auth(alice)).json()
    pid = project["id"]
    assert client.get(f"/api/projects/{pid}", headers=_auth(alice)).status_code == 200
    # Someone else's project must be indistinguishable from one that never existed.
    hidden = client.get(f"/api/projects/{pid}", headers=_auth(mallory))
    assert hidden.status_code == 404
    absent = client.get("/api/projects/prj_nonexistent", headers=_auth(mallory))
    assert absent.status_code == 404
    assert hidden.json() == absent.json(), "forbidden and absent must look identical"


def test_cross_user_run_and_artifact_access_is_hidden(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    alice, mallory = _token("usr_alice"), _token("usr_mallory")
    project = client.post("/api/projects", json={"name": "Runs App"},
                          headers=_auth(alice)).json()
    art = store.put_artifact(b"data", "report", "r.md", run_id=None)
    art.run_id = None
    run = store.get_run(next(iter([r["id"] for r in store.list_runs(project["id"], limit=1)]), "")) \
        if store.list_runs(project["id"], limit=1) else None
    if run is None:
        from helix.schemas import RunState
        run = RunState(project_id=project["id"], request="x", owner_id="usr_alice")
        store.save_run(run)
    own_artifact = store.put_artifact(b"data", "report", "own.md", run_id=run.id)

    assert client.get(f"/api/runs/{run.id}", headers=_auth(alice)).status_code == 200
    assert client.get(f"/api/runs/{run.id}", headers=_auth(mallory)).status_code == 404
    assert client.get(f"/api/artifacts/{own_artifact.id}",
                      headers=_auth(alice)).status_code == 200
    assert client.get(f"/api/artifacts/{own_artifact.id}",
                      headers=_auth(mallory)).status_code == 404


def test_listing_projects_only_shows_your_own(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    alice, bob = _token("usr_alice"), _token("usr_bob")
    a = client.post("/api/projects", json={"name": "Alice Only"}, headers=_auth(alice)).json()
    b = client.post("/api/projects", json={"name": "Bob Only"}, headers=_auth(bob)).json()
    alice_sees = {p["id"] for p in client.get("/api/projects", headers=_auth(alice)).json()}
    bob_sees = {p["id"] for p in client.get("/api/projects", headers=_auth(bob)).json()}
    assert a["id"] in alice_sees and a["id"] not in bob_sees
    assert b["id"] in bob_sees and b["id"] not in alice_sees


def test_cannot_create_a_run_in_another_users_project(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    alice, mallory = _token("usr_alice"), _token("usr_mallory")
    project = client.post("/api/projects", json={"name": "Guarded"},
                          headers=_auth(alice)).json()
    res = client.post(f"/api/projects/{project['id']}/runs", data={"request": "build"},
                      headers=_auth(mallory))
    assert res.status_code == 404


def test_credential_management_is_an_admin_action(client, monkeypatch):
    """Managing shared provider credentials affects every user, so it is admin-only."""
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    viewer = _token("usr_viewer", ("viewer",))
    operator = _token("usr_operator", ("operator",))
    admin = _token("usr_root", ("admin",))
    assert client.post("/api/providers/openai/credentials",
                       json={"api_key": "sk-nope"}, headers=_auth(viewer)).status_code == 403
    assert client.post("/api/providers/openai/credentials",
                       json={"api_key": "sk-nope"}, headers=_auth(operator)).status_code == 403
    ok = client.post("/api/providers/openai/credentials",
                     json={"api_key": "sk-allowed-value"}, headers=_auth(admin))
    assert ok.status_code == 200


def test_me_reports_identity_not_credentials(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    tok = _token("usr_alice", ("developer",))
    body = client.get("/api/me", headers=_auth(tok)).json()
    assert body["principal"]["user_id"] == "usr_alice"
    assert body["principal"]["auth_method"] == "api_token"
    assert "sk-" not in json.dumps(body)


def test_preview_requires_ownership(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    alice, mallory = _token("usr_alice"), _token("usr_mallory")
    project = client.post("/api/projects", json={"name": "Preview Guard"},
                          headers=_auth(alice)).json()
    res = client.get(f"/preview/{project['id']}/", headers=_auth(mallory))
    assert res.status_code == 404
    assert "not running" not in res.text.lower()


def test_admin_can_mint_and_revoke_tokens(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    admin = _token("usr_root", ("admin",))
    minted = client.post("/api/credentials", json={"label": "ci"},
                         headers=_auth(admin)).json()
    assert minted["token"].startswith("hlx_")
    # The minted token actually authenticates.
    assert client.get("/api/me", headers=_auth(minted["token"])).status_code == 200
    # And can be revoked.
    assert client.delete(f"/api/credentials/{minted['id']}",
                         headers=_auth(admin)).status_code == 200
    assert client.get("/api/me", headers=_auth(minted["token"])).status_code == 401


def test_non_admin_cannot_mint_tokens_for_others(client, monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    dev = _token("usr_dev", ("developer",))
    res = client.post("/api/credentials", json={"user_id": "usr_root"},
                      headers=_auth(dev))
    assert res.status_code == 403