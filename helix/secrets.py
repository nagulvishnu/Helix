"""Secret ownership and safe secret references.

The rule Helix follows: **raw credentials are resolved at the last possible
moment, by the component that actually needs them, and never travel anywhere
else.** Concretely, no raw credential is ever:

* returned from the API or included in an SSE event,
* written to the log (structurally — see :mod:`helix.observability`),
* stored in ``RunState`` — and therefore never in a run artifact, a report, an
  event row or a replayed event stream,
* placed in the environment of a generated application process,
* placed in an agent prompt.

What travels instead is a :class:`SecretRef`: an opaque handle carrying only
which provider it is, whether it is configured, and a masked fingerprint that
lets an operator confirm *which* key is in use without revealing it.

Scopes
------
``platform``  one shared credential per provider, managed by an operator
              (admin permission). This is the existing behaviour, preserved.
``principal`` a credential belonging to one user. Resolution prefers the
              principal's own credential for that provider. This is what makes
              multi-tenant credential use possible without the rest of the system
              knowing that credentials have owners at all.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import config
from .bus import bus

PLATFORM_SCOPE = "platform"
PRINCIPAL_SCOPE = "principal"


class SecretScopeError(Exception):
    """A secret was accessed from outside its security boundary."""


@dataclass(frozen=True)
class SecretRef:
    """An opaque handle to a credential. Contains no secret material."""

    provider: str
    scope: str = PLATFORM_SCOPE
    owner_id: str | None = None
    configured: bool = False
    fingerprint: str | None = None
    source: str = "none"           # "secret_file" | "environment" | "none"
    base_url_set: bool = False

    @property
    def id(self) -> str:
        return f"{self.scope}:{self.provider}" + (f":{self.owner_id}" if self.owner_id else "")

    def public(self) -> dict[str, Any]:
        """The only representation permitted to leave the process."""
        return {"ref": self.id, "provider": self.provider, "scope": self.scope,
                "owner_id": self.owner_id, "configured": self.configured,
                "fingerprint": self.fingerprint, "source": self.source,
                "base_url_set": self.base_url_set}

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f"SecretRef({self.provider!r}, scope={self.scope!r}, "
                f"configured={self.configured!r}, fingerprint={self.fingerprint!r})")


class SecretRegistry:
    """Resolves credentials and mints references."""

    #: Owner-scoped credentials are durable: a user who brings their own key
    #: must not have to re-enter it after a restart. The file is 0600 and lives
    #: under the data dir, never in a workspace or a served directory.
    STORE_NAME = "user_secrets.json"

    def __init__(self) -> None:
        # principal_id -> provider -> {"api_key": ..., "base_url": ...}
        self._principal: dict[str, dict[str, dict[str, str]]] = {}
        self._lock = threading.RLock()
        self._path = config.DATA_DIR / self.STORE_NAME
        self._unreadable: str | None = None
        self._load()

    # -- durability ------------------------------------------------------- #
    def _load(self) -> None:
        """Read (decrypt) the owner-scoped store, discarding malformed entries.

        An unreadable store (missing key, tampering) is remembered so that no
        later save can overwrite it (see :mod:`helix.secretbox`).
        """
        from . import secretbox
        self._unreadable = None
        try:
            data, legacy = secretbox.load(self._path, config.DATA_DIR)
        except secretbox.SecretStoreError as exc:
            self._unreadable = str(exc)
            import logging
            logging.getLogger("helix.secretbox").error("%s", exc)
            return
        clean: dict[str, dict[str, dict[str, str]]] = {}
        for user_id, entries in data.items():
            if not isinstance(user_id, str) or not isinstance(entries, dict):
                continue
            providers: dict[str, dict[str, str]] = {}
            for provider, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                fields = {k: str(v) for k, v in entry.items()
                          if k in ("api_key", "base_url") and v}
                if fields:
                    providers[str(provider)] = fields
            if providers:
                clean[user_id] = providers
        self._principal = clean
        if legacy and clean and secretbox.encryption_available():
            try:  # migrate a plaintext store from an earlier release, keeping every key
                secretbox.save(self._path, config.DATA_DIR, self._principal,
                               prefix=".user-secrets-")
            except (OSError, secretbox.SecretStoreError):
                pass

    def _persist_locked(self) -> None:
        """Write the store atomically, encrypted, with restrictive permissions.

        Called with the lock held. Refuses (raises) when the existing store
        could not be read, rather than replacing it.
        """
        from . import secretbox
        if self._unreadable:
            raise secretbox.SecretStoreError(self._unreadable)
        try:
            secretbox.save(self._path, config.DATA_DIR, self._principal,
                           prefix=".user-secrets-")
        except OSError:
            pass  # keep the credential for the running process

    # -- platform scope --------------------------------------------------- #
    def ref(self, provider: str, user_id: str | None = None) -> SecretRef:
        """Mint a safe reference. This is what every non-adapter caller uses."""
        owned = self._lookup_principal(user_id, provider)
        if owned is not None:
            key = owned.get("api_key", "")
            return SecretRef(provider=provider, scope=PRINCIPAL_SCOPE, owner_id=user_id,
                             configured=bool(key), fingerprint=_mask(key),
                             source="principal_store" if key else "none",
                             base_url_set=bool(owned.get("base_url")))
        key = config.get_credential(provider)
        source = "none"
        if key:
            source = "environment" if not config._read_secret_file().get(provider) else "secret_file"
        return SecretRef(provider=provider, scope=PLATFORM_SCOPE,
                         owner_id=user_id if owned is not None else None,
                         configured=bool(key), fingerprint=_mask(key or ""),
                         source=source,
                         base_url_set=bool(config.get_base_url(provider)))

    def resolve(self, provider: str, user_id: str | None = None) -> str | None:
        """Return the raw credential. Adapters only; never for API payloads."""
        owned = self._lookup_principal(user_id, provider)
        if owned is not None and owned.get("api_key"):
            return owned["api_key"]
        return config.get_credential(provider)

    def base_url_is_user_supplied(self, provider: str, user_id: str | None = None) -> bool:
        """True when the effective base URL came from this user's BYOK entry.

        User-supplied endpoints are reached only through the SSRF guard
        (:mod:`helix.llm.netguard`); operator-configured ones are trusted.
        """
        owned = self._lookup_principal(user_id, provider)
        return bool(owned and owned.get("api_key") and owned.get("base_url"))

    def base_url(self, provider: str, default: str | None = None,
                 user_id: str | None = None) -> str | None:
        owned = self._lookup_principal(user_id, provider)
        # A principal-scoped endpoint is only legitimate together with that
        # principal's own key. Otherwise the adapter would send the *platform*
        # key to a URL the caller chose.
        if owned is not None and owned.get("api_key") and owned.get("base_url"):
            return owned["base_url"]
        return config.get_base_url(provider, default)

    # -- principal scope -------------------------------------------------- #
    def _lookup_principal(self, user_id: str | None, provider: str) -> dict[str, str] | None:
        if not user_id:
            return None
        with self._lock:
            return self._principal.get(user_id, {}).get(provider)

    def set_principal_credential(self, user_id: str, provider: str, api_key: str | None,
                                 base_url: str | None = None) -> SecretRef:
        if not user_id:
            raise SecretScopeError("a principal-scoped credential requires an owner")
        if base_url:
            err = config.validate_base_url(base_url)
            if err:
                raise ValueError(err)
            current = self._lookup_principal(user_id, provider) or {}
            if not current.get("api_key") and api_key in (None, ""):
                raise ValueError("a base_url requires your own api_key")
        with self._lock:
            if self._unreadable:  # never change (or overwrite) an unreadable store
                from .secretbox import SecretStoreError
                raise SecretStoreError(self._unreadable)
            entry = self._principal.setdefault(user_id, {}).setdefault(provider, {})
            if api_key is not None:
                if api_key == "":
                    entry.pop("api_key", None)
                    entry.pop("base_url", None)
                else:
                    entry["api_key"] = api_key
            if base_url is not None:
                if base_url == "":
                    entry.pop("base_url", None)
                else:
                    entry["base_url"] = base_url.strip()
            if not entry:
                self._principal[user_id].pop(provider, None)
                if not self._principal[user_id]:
                    self._principal.pop(user_id, None)
            self._persist_locked()
        bus.publish("secret.configured", None, ref=self.ref(provider, user_id).public())
        return self.ref(provider, user_id)

    def clear_principal(self, user_id: str) -> None:
        with self._lock:
            if self._principal.pop(user_id, None) is not None:
                self._persist_locked()

    def has_own_credential(self, user_id: str | None, provider: str) -> bool:
        """True when the principal supplied their own key for ``provider``.

        Callers use this to decide *whose* budget a failure belongs to: a run on
        a user's own key must not degrade a shared model for everyone else.
        """
        entry = self._lookup_principal(user_id, provider)
        return bool(entry and entry.get("api_key"))

    def refs_for(self, providers: Iterable[str], user_id: str | None = None) -> list[dict[str, Any]]:
        return [self.ref(p, user_id).public() for p in providers]

    def configured_providers(self, user_id: str | None = None) -> list[str]:
        return [p for p in config.list_known_providers()
                if self.ref(p, user_id).configured]


def _mask(key: str) -> str | None:
    if not key:
        return None
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:3]}…{key[-4:]}"


secrets = SecretRegistry()


# --------------------------------------------------------------------------- #
# Containment guards
# --------------------------------------------------------------------------- #
def known_credential_values() -> list[tuple[str, str]]:
    """``(provider, value)`` for every credential this process can see."""
    out: list[tuple[str, str]] = []
    for provider in config.list_known_providers():
        try:
            value = config.get_credential(provider)
        except Exception:
            value = None
        if value and len(value) > 6:
            out.append((provider, value))
    with secrets._lock:
        for entries in secrets._principal.values():
            for provider, entry in entries.items():
                value = entry.get("api_key")
                if value and len(value) > 6:
                    out.append((provider, value))
    return out


def find_leaked_secrets(blob: Any) -> list[str]:
    """Return the providers whose raw credential appears in ``blob``.

    This is a *value*-based containment check, complementary to the
    name-based scrubbing in :mod:`helix.observability`. It is used as an
    assertion on the way out to SSE, the event log and artifacts, so a new code
    path cannot accidentally ship a key that was never added to a redaction list.
    """
    try:
        text = blob if isinstance(blob, str) else repr(blob)
    except Exception:
        return []
    return [provider for provider, value in known_credential_values() if value in text]


def assert_no_secrets(blob: Any, where: str) -> None:
    """Refuse to emit ``blob`` if it contains a raw credential."""
    leaked = find_leaked_secrets(blob)
    if leaked:
        # The provider *name* is safe to log; the value is not in this string.
        bus.publish("secret.leak_blocked", None, providers=leaked, sink=where)
        raise SecretScopeError(
            f"refusing to publish content containing a raw credential for {leaked} to {where}")


SAFE_ENV_FOR_CHILDREN = (
    "PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "LANG", "LC_ALL", "TZ",
    "NODE_ENV", "CI", "PORT", "NO_COLOR",
    # Windows needs these to locate executables and per-user tool caches; none of
    # them carries a credential.
    "PATHEXT", "COMSPEC", "WINDIR", "SYSTEMDRIVE", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA",
    "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
    "PYTHONIOENCODING", "PYTHONUTF8",
)


def scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a generated application: an allowlist, never a scrub.

    A scrub list has to be updated every time Helix learns about a new secret.
    An allowlist cannot leak a secret it was never told about.
    """
    import os

    env = {k: os.environ[k] for k in SAFE_ENV_FOR_CHILDREN if k in os.environ}
    env.update(extra or {})
    return env