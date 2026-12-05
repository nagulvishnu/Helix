"""IDENTITY and AUTHENTICATION — proving who is calling.

Deliberately separated from authorization (:mod:`helix.authz`) and from
resource ownership (:mod:`helix.ownership`).  Nothing in this module decides
what a caller may do; it only decides who they are and whether the evidence
they supplied is sufficient.

The design goal is that the application is *not* coupled to one identity
provider.  A caller is authenticated by running the presented credentials past
an ordered list of :class:`AuthnStrategy` implementations; the first one that
returns a principal wins.  Adding an enterprise provider means adding one class
— not editing the API, the orchestrator, or the store.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .config import AuthSettings, is_loopback_bind, settings
from .schemas import now

TOKEN_PREFIX = "hlx_"
TOKEN_ENTROPY_BYTES = 32
PBKDF2_ROUNDS = 240_000


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Identity:
    """Who a principal is. Immutable: it describes a subject, not a session."""

    id: str
    kind: str                       # "local" | "api_token" | "oidc" | "system"
    display_name: str = ""
    roles: tuple[str, ...] = ()
    tenant: str | None = None
    disabled: bool = False
    attributes: dict[str, Any] = field(default_factory=dict)

    def has_role(self, *roles: str) -> bool:
        return any(r in self.roles for r in roles)


@dataclass(frozen=True)
class Principal:
    """An authenticated caller: an identity plus how it was proven."""

    identity: Identity
    method: str                     # "local" | "api_token" | "oidc"
    credential_id: str | None = None
    issued_at: float = field(default_factory=now)

    @property
    def id(self) -> str:
        return self.identity.id

    @property
    def roles(self) -> tuple[str, ...]:
        return self.identity.roles

    @property
    def is_admin(self) -> bool:
        return self.identity.has_role("admin")

    def owns(self, owner_id: str | None) -> bool:
        """Admins act across ownership boundaries; everyone else does not."""
        if self.is_admin:
            return True
        return bool(owner_id) and owner_id == self.identity.id

    def describe(self) -> dict[str, Any]:
        return {
            "user_id": self.identity.id,
            "kind": self.identity.kind,
            "display_name": self.identity.display_name,
            "roles": list(self.identity.roles),
            "tenant": self.identity.tenant,
            "auth_method": self.method,
            "credential_id": self.credential_id,
        }


class AuthnError(Exception):
    """Credentials were presented but could not be verified."""


# --------------------------------------------------------------------------- #
# Token store
# --------------------------------------------------------------------------- #
@dataclass
class StoredToken:
    id: str
    user_id: str
    label: str
    hash: str
    salt: str
    roles: tuple[str, ...]
    created_at: float
    last_used_at: float | None = None
    disabled: bool = False
    #: ``"sha256"`` (keyed hash, O(1) lookup by embedded id) for tokens minted by
    #: this release; ``"pbkdf2"`` for tokens stored by older releases, which keep
    #: working so an upgrade does not lock operators out.
    algo: str = "pbkdf2"

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "user_id": self.user_id, "label": self.label,
                "roles": list(self.roles), "created_at": self.created_at,
                "last_used_at": self.last_used_at, "disabled": self.disabled}


class TokenStore:
    """Hashed API tokens on disk.

    Only the salted hash is persisted; the plaintext exists exactly once, in
    the response to the mint call. Verification is constant-time.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or settings.auth.tokens_path
        self._tokens: dict[str, StoredToken] = {}
        self._lock = threading.RLock()
        self._loaded = False

    # -- persistence ------------------------------------------------------ #
    def _load(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._tokens = {t["id"]: StoredToken(
                    id=t["id"], user_id=t["user_id"], label=t.get("label", ""),
                    hash=t["hash"], salt=t["salt"], roles=tuple(t.get("roles", ())),
                    created_at=float(t.get("created_at", 0.0)),
                    last_used_at=t.get("last_used_at"), disabled=bool(t.get("disabled")),
                    algo=str(t.get("algo", "pbkdf2")))
                    for t in raw.get("tokens", [])}
            except Exception:
                self._tokens = {}
            self._loaded = True

    def _persist(self) -> None:
        payload = {"tokens": [vars(t) for t in self._tokens.values()]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except OSError:
            pass

    # -- operations ------------------------------------------------------- #
    @staticmethod
    def hash_token(token: str, salt: str, algo: str = "sha256") -> str:
        if algo == "pbkdf2":
            dk = hashlib.pbkdf2_hmac("sha256", token.encode("utf-8"),
                                     salt.encode("utf-8"), PBKDF2_ROUNDS)
            return base64.b16encode(dk).decode("ascii").lower()
        # The secret half of a token is 256 random bits, so a slow KDF adds
        # nothing against guessing. It does make verification cost proportional
        # to the number of stored tokens, which was a CPU lever for any caller.
        return hmac.new(salt.encode("utf-8"), token.encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def mint(self, user_id: str, label: str = "", roles: tuple[str, ...] = ()) -> tuple[str, StoredToken]:
        """Mint ``hlx_<id>.<secret>``. The id selects the record in O(1)."""
        self._load()
        ident = secrets.token_hex(8)
        plaintext = f"{TOKEN_PREFIX}{ident}.{secrets.token_urlsafe(TOKEN_ENTROPY_BYTES)}"
        salt = secrets.token_hex(16)
        rec = StoredToken(id="tok_" + ident, user_id=user_id, label=label,
                          hash=self.hash_token(plaintext, salt, "sha256"), salt=salt,
                          roles=roles, created_at=time.time(), algo="sha256")
        with self._lock:
            self._tokens[rec.id] = rec
            self._persist()
        return plaintext, rec

    #: Bound on what is hashed at all: an anonymous caller cannot make us hash a
    #: megabyte header.
    MAX_TOKEN_CHARS = 256

    def verify(self, token: str) -> StoredToken | None:
        self._load()
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > self.MAX_TOKEN_CHARS:
            return None
        found: StoredToken | None = None
        if "." in token:
            ident = token[len(TOKEN_PREFIX):].split(".", 1)[0]
            with self._lock:
                rec = self._tokens.get("tok_" + ident)
            if rec is not None:
                if hmac.compare_digest(self.hash_token(token, rec.salt, rec.algo), rec.hash):
                    found = rec
            else:
                # Burn comparable time for an unknown id so the response does not
                # reveal which ids exist.
                hmac.compare_digest(self.hash_token(token, "0" * 32, "sha256"), "0" * 64)
        else:
            # Tokens minted by older releases carry no id, so the only way to
            # find the record is to try each legacy one. Bounded to those records
            # (usually none) and further protected by failed-auth throttling.
            with self._lock:
                legacy = [r for r in self._tokens.values() if r.algo == "pbkdf2"]
            for rec in legacy:
                if hmac.compare_digest(self.hash_token(token, rec.salt, "pbkdf2"), rec.hash):
                    found = rec
        if found is None or found.disabled:
            return None
        found.last_used_at = time.time()
        return found

    def list(self) -> list[StoredToken]:
        self._load()
        return sorted(self._tokens.values(), key=lambda t: t.created_at)

    def get(self, token_id: str) -> StoredToken | None:
        """The stored record for ``token_id`` (no secret involved), or None."""
        self._load()
        with self._lock:
            return self._tokens.get(token_id)

    def revoke(self, token_id: str) -> bool:
        self._load()
        with self._lock:
            if token_id not in self._tokens:
                return False
            del self._tokens[token_id]
            self._persist()
        return True

    def reset(self) -> None:
        """Test/ops helper: drop the in-memory view so the file is re-read."""
        with self._lock:
            self._tokens = {}
            self._loaded = False


token_store = TokenStore()


# --------------------------------------------------------------------------- #
# Strategies
# --------------------------------------------------------------------------- #
class AuthnStrategy(Protocol):
    name: str

    def authenticate(self, presented: str | None, cfg: AuthSettings) -> Principal | None:
        ...


class LocalDevStrategy:
    """Development convenience identity.

    Only legal while the control plane is bound to loopback: in that posture
    the anonymous caller *is* the operator sitting at the machine. Startup
    validation refuses the unsafe combination rather than trusting it at
    runtime.
    """

    name = "local"

    def authenticate(self, presented: str | None, cfg: AuthSettings) -> Principal | None:
        if cfg.mode != "local":
            return None
        if not is_loopback_bind(settings.host):
            return None
        ident = Identity(id=cfg.dev_user_id, kind="local",
                         display_name=cfg.dev_user_name,
                         roles=tuple(cfg.dev_user_roles))
        return Principal(identity=ident, method="local")


class ApiTokenStrategy:
    """Long-lived bearer tokens minted by an operator."""

    name = "api_token"

    def authenticate(self, presented: str | None, cfg: AuthSettings) -> Principal | None:
        if not presented or not presented.startswith(TOKEN_PREFIX):
            return None
        rec = token_store.verify(presented)
        if rec is None:
            return None
        roles = rec.roles or ("developer",)
        ident = Identity(id=rec.user_id, kind="api_token", display_name=rec.label,
                         roles=roles)
        return Principal(identity=ident, method="api_token", credential_id=rec.id)


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


class OidcBearerStrategy:
    """Provider-neutral OIDC / OAuth2 access tokens.

    The repository has no product decision for a specific SaaS identity
    provider, so nothing here names one. Signature verification is delegated to
    an injected :class:`KeyResolver`:

    * ``SharedSecretKeyResolver`` – HS256 with a shared secret (internal IdP);
    * ``JwksKeyResolver`` – RS256 against a JWKS endpoint.

    Both are usable today; swapping in a new enterprise provider means
    implementing ``KeyResolver``, nothing else.
    """

    name = "oidc"

    def __init__(self, resolver: "KeyResolver | None" = None) -> None:
        self._resolver = resolver

    # -- key resolution --------------------------------------------------- #
    def resolver(self, cfg: AuthSettings) -> "KeyResolver":
        if self._resolver is not None:
            return self._resolver
        if cfg.oidc_shared_secret:
            self._resolver = SharedSecretKeyResolver(cfg.oidc_shared_secret)
        else:
            self._resolver = JwksKeyResolver(cfg.oidc_jwks_url)
        return self._resolver

    def authenticate(self, presented: str | None, cfg: AuthSettings) -> Principal | None:
        if cfg.mode != "oidc" or not presented:
            return None
        parts = presented.split(".")
        if len(parts) != 3:
            raise AuthnError("malformed bearer token")
        header_b64, claims_b64, sig_b64 = parts
        try:
            header = json.loads(_b64url_decode(header_b64))
            claims = json.loads(_b64url_decode(claims_b64))
            signature = _b64url_decode(sig_b64)
        except Exception as exc:
            raise AuthnError(f"undecodable bearer token: {type(exc).__name__}")

        alg = header.get("alg", "RS256")
        key = self.resolver(cfg).key_for(header.get("kid", ""), claims)
        if key is None:
            raise AuthnError("no verification key for this token")
        if not verify_signature(alg, f"{header_b64}.{claims_b64}".encode("ascii"),
                                signature, key):
            raise AuthnError("token signature is invalid")

        now_ts = time.time()
        # A token that never expires is a credential that can never be revoked
        # by waiting: it is refused rather than treated as "valid forever".
        exp = claims.get("exp")
        try:
            if exp is None or float(exp) < now_ts:
                raise AuthnError("token has expired" if exp is not None
                                 else "token carries no expiry")
            nbf = claims.get("nbf")
            if nbf is not None and float(nbf) > now_ts + 60:
                raise AuthnError("token is not yet valid")
        except (TypeError, ValueError):
            raise AuthnError("token has a malformed time claim")
        if cfg.oidc_audience:
            aud = claims.get("aud")
            audiences = aud if isinstance(aud, list) else [aud]
            if cfg.oidc_audience not in audiences:
                raise AuthnError("token audience mismatch")
        if cfg.oidc_issuer and claims.get("iss") != cfg.oidc_issuer:
            raise AuthnError("token issuer mismatch")

        roles = claims.get(cfg.oidc_role_claim) or claims.get("roles") or ["developer"]
        if isinstance(roles, str):
            roles = [roles]
        ident = Identity(id=str(claims.get("sub") or claims.get("user_id") or ""),
                         kind="oidc",
                         display_name=str(claims.get("name") or claims.get("email") or ""),
                         roles=tuple(str(r) for r in roles),
                         tenant=claims.get("tenant") or claims.get("tid"))
        if not ident.id:
            raise AuthnError("token carries no subject")
        return Principal(identity=ident, method="oidc")


class KeyResolver(Protocol):
    def key_for(self, kid: str, claims: dict[str, Any]) -> Any | None:
        ...


class SharedSecretKeyResolver:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    def key_for(self, kid: str, claims: dict[str, Any]) -> Any | None:
        return self.secret.encode("utf-8")


class JwksKeyResolver:
    """Fetch signing keys from a JWKS endpoint and cache them briefly.

    Implemented against the standard JWKS shape so any OIDC provider works
    without naming one. Network and parse failures degrade to "no key", which
    the caller turns into an authentication failure rather than a bypass.
    """

    def __init__(self, jwks_url: str, ttl_s: float = 300.0) -> None:
        self.jwks_url = jwks_url
        self.ttl_s = ttl_s
        self._cache: dict[str, Any] = {}
        self._fetched_at = 0.0
        self._lock = threading.RLock()

    def key_for(self, kid: str, claims: dict[str, Any]) -> Any | None:
        with self._lock:
            stale = (time.time() - self._fetched_at) > self.ttl_s
            if stale or not self._cache:
                self._refresh()
            if kid and kid in self._cache:
                return self._cache[kid]
            return next(iter(self._cache.values()), None)

    def _refresh(self) -> None:
        self._fetched_at = time.time()
        if not self.jwks_url:
            return
        try:
            import httpx
            r = httpx.get(self.jwks_url, timeout=5.0)
            if r.status_code >= 400:
                return
            keys: dict[str, Any] = {}
            for jwk in r.json().get("keys", []):
                if jwk.get("kty") != "RSA":
                    continue
                try:
                    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
                    n = int.from_bytes(_b64url_decode(jwk["n"]), "big")
                    e = int.from_bytes(_b64url_decode(jwk["e"]), "big")
                    keys[str(jwk.get("kid", ""))] = RSAPublicNumbers(e, n).public_key()
                except Exception:
                    continue
            if keys:
                self._cache = keys
        except Exception:
            pass


def verify_signature(alg: str, signing_input: bytes, signature: bytes, key: Any) -> bool:
    if alg == "HS256":
        expected = hmac.new(key, signing_input, hashlib.sha256).digest()
        return hmac.compare_digest(expected, signature)
    if alg in ("RS256", "RS384", "RS512"):
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding
            hashfn = {"RS256": hashes.SHA256, "RS384": hashes.SHA384,
                      "RS512": hashes.SHA512}[alg]
            key.verify(signature, signing_input, padding.PKCS1v15(), hashfn())
            return True
        except Exception:
            return False
    return False


# --------------------------------------------------------------------------- #
# Authenticator
# --------------------------------------------------------------------------- #
class Authenticator:
    """Ordered strategy chain. Provider-agnostic by construction."""

    def __init__(self, cfg: AuthSettings | None = None,
                 strategies: list[AuthnStrategy] | None = None) -> None:
        self.cfg = cfg or settings.auth
        self.strategies: list[AuthnStrategy] = strategies or [
            LocalDevStrategy(), ApiTokenStrategy(), OidcBearerStrategy(),
        ]

    def authenticate(self, presented: str | None) -> Principal | None:
        errors: list[str] = []
        for strategy in self.strategies:
            try:
                principal = strategy.authenticate(presented, self.cfg)
            except AuthnError as exc:
                errors.append(f"{getattr(strategy, 'name', '?')}: {exc}")
                continue
            except Exception as exc:  # a broken strategy must not deny everything
                errors.append(f"{getattr(strategy, 'name', '?')}: {type(exc).__name__}")
                continue
            if principal is not None:
                return principal
        self.last_errors = errors
        return None


authenticator = Authenticator()


# --------------------------------------------------------------------------- #
# Credential extraction
# --------------------------------------------------------------------------- #
def extract_credential(headers: dict[str, str]) -> str | None:
    """Pull a bearer credential out of request headers.

    Accepts ``Authorization: Bearer <t>`` and ``X-Helix-Token: <t>`` so browser
    clients can use the header form without a cookie (the control plane sets no
    cookies and relies on no ambient browser authority).
    """
    auth = headers.get("authorization") or headers.get("Authorization")
    if auth:
        parts = auth.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
            return parts[1].strip()
        return None
    token = headers.get("x-helix-token") or headers.get("X-Helix-Token")
    return token.strip() if token else None