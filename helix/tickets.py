"""Short-lived, narrowly scoped read tickets.

Why they exist
--------------
Helix authenticates with an ``Authorization``/``X-Helix-Token`` header and sets no
cookies, so no ambient browser authority can be abused by another site. The cost
is that things a browser loads *without* running script cannot carry that
header: ``EventSource`` (the live event stream), ``<img>`` (screenshots) and
``<iframe>`` (the application preview, whose sub-resources then resolve against
the iframe's own URL). With real authentication switched on, all three would
simply 401.

A ticket is the narrow answer: a signed, expiring statement "this principal may
perform *this one kind of read*", minted through the authenticated API and
embedded in the URL of exactly that read.

Properties
----------
* **Scoped.** ``stream`` only opens ``GET /api/stream``; ``artifacts`` only reads
  ``GET /api/artifacts/{id}``; ``preview:<project>`` only serves that project's
  preview. A ticket can never call a mutating endpoint.
* **Authorization is not delegated.** The ticket only establishes *who*. Every
  request still goes through the ownership checks, so a ticket for user A never
  reads user B's artifact, and a project later deleted or reassigned stops
  working at once.
* **Short-lived.** Minutes, not days. The UI refreshes them.
* **Unforgeable and not reusable across processes by accident.** HMAC-SHA256
  over the payload with ``HELIX_TICKET_SECRET``. When that is unset a random
  per-process key is generated, which is correct for one process and means
  tickets do not survive a restart — a multi-process deployment must set it.
* **Revocation is immediate (BUG-042).** A ticket minted with an API token
  records that token's id; every verification re-checks it, so revoking or
  disabling the token kills its tickets at once, and the roles granted are those
  the token holds *now*, never more than at mint time.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets as _secrets
import time
from dataclasses import dataclass

from .identity import Identity, Principal, token_store

PREFIX = "tk1"
STREAM = "stream"
ARTIFACTS = "artifacts"
PREVIEW = "preview:"

DEFAULT_TTL_S = {STREAM: 90, ARTIFACTS: 300, PREVIEW: 900}
MAX_TTL_S = 3600


class TicketError(Exception):
    """A ticket was presented and is not acceptable. Never rendered verbatim."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


@dataclass(frozen=True)
class Ticket:
    user_id: str
    roles: tuple[str, ...]
    scope: str
    expires_at: float
    credential_id: str | None = None

    def principal(self) -> Principal:
        identity = Identity(id=self.user_id, kind="ticket", roles=self.roles)
        return Principal(identity=identity, method="ticket", credential_id=self.credential_id)


class TicketSigner:
    def __init__(self, secret: str | None = None) -> None:
        configured = secret if secret is not None else os.environ.get("HELIX_TICKET_SECRET", "")
        self._ephemeral = not configured
        key = configured or _secrets.token_urlsafe(48)
        self._key = key.encode("utf-8")

    @property
    def ephemeral(self) -> bool:
        """True when the key was generated for this process only."""
        return self._ephemeral

    def _sign(self, body: str) -> str:
        return _b64(hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest())

    def mint(self, principal: Principal, scope: str, ttl_s: float | None = None) -> tuple[str, float]:
        base = scope.split(":", 1)[0] + (":" if ":" in scope else "")
        ttl = float(ttl_s if ttl_s is not None else DEFAULT_TTL_S.get(base, 120))
        ttl = max(1.0, min(ttl, MAX_TTL_S))
        expires = time.time() + ttl
        payload = {"sub": principal.id, "rol": list(principal.roles), "scp": scope,
                   "exp": round(expires, 3), "jti": _secrets.token_hex(6)}
        if principal.method in ("api_token", "ticket") and principal.credential_id:
            payload["cid"] = principal.credential_id
        body = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        return f"{PREFIX}.{body}.{self._sign(body)}", expires

    def verify(self, ticket: str, scope: str) -> Ticket:
        """Return the ticket if it is genuine, unexpired and for exactly ``scope``."""
        if not ticket or len(ticket) > 2048:
            raise TicketError("malformed ticket")
        parts = ticket.split(".")
        if len(parts) != 3 or parts[0] != PREFIX:
            raise TicketError("malformed ticket")
        _prefix, body, sig = parts
        if not hmac.compare_digest(self._sign(body), sig):
            raise TicketError("bad signature")
        try:
            payload = json.loads(_unb64(body))
            expires = float(payload["exp"])
            granted = str(payload["scp"])
            user_id = str(payload["sub"])
            roles = tuple(str(r) for r in payload.get("rol", ()))
            credential_id = str(payload["cid"]) if payload.get("cid") else None
        except (ValueError, KeyError, TypeError):
            raise TicketError("malformed ticket")
        if expires < time.time():
            raise TicketError("expired")
        if granted != scope:
            raise TicketError("wrong scope")
        if not user_id:
            raise TicketError("no subject")
        if credential_id is not None:
            # Re-check the minting credential on every use: a revoked/disabled
            # token, or one now belonging to someone else, invalidates the ticket.
            rec = token_store.get(credential_id)
            if rec is None or rec.disabled or rec.user_id != user_id:
                raise TicketError("credential revoked")
            current = set(rec.roles or ("developer",))
            roles = tuple(r for r in roles if r in current)
        return Ticket(user_id=user_id, roles=roles, scope=granted, expires_at=expires,
                      credential_id=credential_id)


signer = TicketSigner()
