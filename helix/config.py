"""Central configuration + secret handling for the Helix platform.

Security posture
----------------
*  Provider credentials live either in process environment or in a 0600 JSON
   file under ``data/secrets.json``.  They are **never** serialised to the API
   layer; only ``configured: bool`` and a masked fingerprint are exposed.
*  All filesystem work performed on behalf of agents is jailed under
   ``WORKSPACES_DIR`` (see ``helix.workspace.fs``).
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("HELIX_DATA_DIR", ROOT / "data"))
WORKSPACES_DIR = Path(os.environ.get("HELIX_WORKSPACES_DIR", ROOT / "workspaces"))
ARTIFACTS_DIR = DATA_DIR / "artifacts"
FRONTEND_DIR = ROOT / "frontend"
DB_PATH = DATA_DIR / "helix.db"
SECRETS_PATH = DATA_DIR / "secrets.json"

for _d in (DATA_DIR, WORKSPACES_DIR, ARTIFACTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


@dataclass
class Budgets:
    """Hard safety rails for an autonomous run."""

    max_iterations: int = 6
    max_wall_clock_s: int = 900
    max_model_calls: int = 160
    max_files_touched: int = 400
    max_file_bytes: int = 2_000_000
    max_repair_attempts_per_finding: int = 3
    command_timeout_s: int = 120


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass
class AuthSettings:
    """Authentication posture.

    ``mode`` selects *how a caller proves who they are*; it never selects what
    a caller may do (that is :mod:`helix.authz`).

    * ``local``  – development default. Credentials are optional, but only
      while the control plane is bound to a loopback address; an anonymous
      caller is then the operator. Widening the bind address without
      switching modes fails startup rather than silently exposing the API.
    * ``token``  – long-lived API tokens, stored hashed, constant-time verified.
    * ``oidc``   – bearer JWTs from an external identity provider. The
      repository has no product decision for a specific SaaS provider, so the
      implementation is provider-neutral: signed JWT verification with an
      injectable key resolver (HS256 shared secret or fetched JWKS).
    """

    mode: str = os.environ.get("HELIX_AUTH_MODE", "local")
    dev_user_id: str = os.environ.get("HELIX_DEV_USER_ID", "usr_local")
    dev_user_name: str = os.environ.get("HELIX_DEV_USER_NAME", "Local developer")
    dev_user_roles: tuple[str, ...] = ("owner", "admin")
    tokens_path: Path = DATA_DIR / "api_tokens.json"
    # oidc
    oidc_issuer: str = os.environ.get("HELIX_OIDC_ISSUER", "")
    oidc_audience: str = os.environ.get("HELIX_OIDC_AUDIENCE", "")
    oidc_jwks_url: str = os.environ.get("HELIX_OIDC_JWKS_URL", "")
    oidc_shared_secret: str = os.environ.get("HELIX_OIDC_SHARED_SECRET", "")
    oidc_role_claim: str = os.environ.get("HELIX_OIDC_ROLE_CLAIM", "roles")
    # Allow the static control-centre shell to load without credentials while
    # still refusing every API call. Convenient for token-authenticated SPAs.
    allow_anonymous_frontend: bool = _env_bool("HELIX_AUTH_ANON_FRONTEND", True)

    def mode_is(self, *modes: str) -> bool:
        return self.mode in modes


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}  # 0.0.0.0 handled by caller


def is_loopback_bind(host: str) -> bool:
    """True when binding ``host`` cannot be reached from another machine."""
    h = (host or "").strip().lower()
    if h in ("localhost", "127.0.0.1", "::1", "[::1]"):
        return True
    if h.startswith("127."):
        return True
    return False


@dataclass
class RateLimitRule:
    """One tiered rate-limit rule. ``burst`` is the token-bucket depth."""

    limit: int
    window_s: float
    burst: int | None = None

    @property
    def rate(self) -> float:
        return self.limit / self.window_s if self.window_s > 0 else 0.0


@dataclass
class RateLimitSettings:
    """Rate limits are configuration, never hardcoded policy.

    Cheap reads are generous; expensive autonomous work is scarce. Each tier is
    enforced independently so a caller cannot spend one budget to bypass
    another.
    """

    enabled: bool = _env_bool("HELIX_RATE_LIMIT", True)
    # Inexpensive control-plane reads.
    api_read: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_API_READ", 600), window_s=60))
    # Ordinary writes that are still cheap.
    api_write: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_API_WRITE", 120), window_s=60))
    # Expensive: creates a paid, long-lived autonomous run.
    run_create: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_RUN_CREATE", 10), window_s=300))
    # Expensive: allocates a workspace on disk.
    project_create: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_PROJECT_CREATE", 20), window_s=3600))
    # Expensive: spawns a real browser.
    browser_session: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_BROWSER", 20), window_s=60))
    # Expensive: model inference.
    model_call: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_MODEL_CALL", 120), window_s=60))
    # Bandwidth: summed across uploads.
    upload_bytes: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_UPLOAD_BYTES", 64 * 1024 * 1024), window_s=300))
    # Failed credential checks, per client address: credential-guessing brake.
    auth_failure: RateLimitRule = field(default_factory=lambda: RateLimitRule(
        limit=_env_int("HELIX_RL_AUTH_FAILURE", 20), window_s=60))

    def rule_for(self, tier: str) -> RateLimitRule:
        return getattr(self, tier, self.api_read)


@dataclass
class GovernanceSettings:
    """Per-principal hard limits. These are safety rails, not soft quotas:
    they hold even in autonomous mode."""

    max_concurrent_runs: int = _env_int("HELIX_GOV_CONCURRENT_RUNS", 3)
    max_concurrent_runs_per_project: int = _env_int("HELIX_GOV_CONCURRENT_RUNS_PROJECT", 1)
    max_browser_sessions: int = _env_int("HELIX_GOV_BROWSER_SESSIONS", 2)
    max_model_calls_per_run: int = _env_int("HELIX_GOV_MODEL_CALLS_RUN", 160)
    max_execution_seconds_per_run: int = _env_int("HELIX_GOV_EXEC_SECONDS_RUN", 900)
    max_iterations_per_run: int = _env_int("HELIX_GOV_ITERATIONS", 10)
    max_upload_bytes_per_file: int = _env_int("HELIX_GOV_UPLOAD_BYTES", 12 * 1024 * 1024)
    max_upload_files_per_request: int = _env_int("HELIX_GOV_UPLOAD_FILES", 8)
    # Cap on any non-upload request body (JSON). Enforced while streaming.
    max_json_body_bytes: int = _env_int("HELIX_GOV_JSON_BODY_BYTES", 1_048_576)
    # Maximum concurrent SSE connections per principal.
    max_streams_per_principal: int = _env_int("HELIX_GOV_STREAMS", 8)
    max_artifact_bytes_total: int = _env_int("HELIX_GOV_ARTIFACT_BYTES", 2_000_000_000)
    #: Per-account model spend ceiling, per UTC day. 0 disables the cap. This is
    #: the only limit that is about *money* rather than calls, and it is what a
    #: bring-your-own-key user most needs to control.
    max_cost_usd_per_user_per_day: float = _env_float("HELIX_GOV_DAILY_SPEND_USD", 5.0)


@dataclass
class CheckpointSettings:
    """Git checkpointing is additive: the filesystem backup system stays the
    fallback, so a missing or broken git can never stop a run."""

    enabled: bool = _env_bool("HELIX_GIT_CHECKPOINTS", True)
    branch: str = os.environ.get("HELIX_GIT_BRANCH", "main")
    max_checkpoints: int = _env_int("HELIX_GIT_MAX_CHECKPOINTS", 200)
    # Only Helix-owned workspaces may be hard-reset. An adopted user repository
    # is checkpointed but never rewritten.
    allow_hard_reset_adopted: bool = _env_bool("HELIX_GIT_RESET_ADOPTED", False)
    # Automatic rollback of a repair that made the application worse.
    auto_rollback: bool = _env_bool("HELIX_AUTO_ROLLBACK", True)
    # After this many automatic rollbacks in one run the loop stops repairing.
    max_auto_rollbacks: int = _env_int("HELIX_MAX_AUTO_ROLLBACKS", 2)
    # A fall in overall similarity larger than this counts as a regression.
    regression_score_drop: float = float(os.environ.get("HELIX_REGRESSION_SCORE_DROP", "0.05") or 0.05)


@dataclass
class ShutdownSettings:
    grace_s: float = float(os.environ.get("HELIX_SHUTDOWN_GRACE_S", "20") or 20)
    cancel_running_runs: bool = _env_bool("HELIX_SHUTDOWN_CANCEL_RUNS", True)
    stop_runtimes: bool = _env_bool("HELIX_SHUTDOWN_STOP_RUNTIMES", True)


@dataclass
class Settings:
    # Default to loopback only: the control plane (file read, process control,
    # credential store, preview proxy) must never be exposed to the LAN by
    # default. Operators opt into wider binding explicitly via HELIX_HOST.
    host: str = os.environ.get("HELIX_HOST", "127.0.0.1")
    port: int = _env_int("HELIX_PORT", 8080)
    preview_port_range: tuple[int, int] = (8600, 8699)
    budgets: Budgets = field(default_factory=Budgets)
    # routing policy: quality | balanced | economy
    routing_policy: str = os.environ.get("HELIX_ROUTING_POLICY", "balanced")
    # Shell execution is privileged: sh/bash/powershell/cmd and `*-c` style
    # invocations are refused unless explicitly enabled.
    allow_shell: bool = os.environ.get("HELIX_ALLOW_SHELL", "0") == "1"
    browser_enabled: bool = os.environ.get("HELIX_BROWSER", "1") == "1"
    # Integrated terminal. CODRA has no verified OS-level sandbox for browser-
    # issued commands, so the terminal is OFF unless the operator explicitly
    # opts into an *unsandboxed host shell* (HELIX_TERMINAL=host). Even then it
    # is honoured only for single-user local mode on a loopback bind; it is
    # never offered to token/oidc (multi-user) deployments. See BUG-003.
    terminal_mode: str = (os.environ.get("HELIX_TERMINAL", "disabled") or "disabled").strip().lower()
    # Extra Host header values accepted besides the loopback names, e.g. a
    # reverse-proxy hostname. Requests with any other Host are refused, which
    # defeats DNS rebinding against the local control plane (BUG-002).
    allowed_hosts: tuple[str, ...] = tuple(
        h.strip().lower() for h in os.environ.get("HELIX_ALLOWED_HOSTS", "").split(",") if h.strip())
    # Extra browser origins allowed to make state-changing API requests
    # (scheme://host[:port]). Same-origin requests are always allowed.
    allowed_origins: tuple[str, ...] = tuple(
        o.strip().rstrip("/").lower() for o in os.environ.get("HELIX_ALLOWED_ORIGINS", "").split(",")
        if o.strip())
    environment: str = os.environ.get("HELIX_ENV", "development")
    # Honour X-Forwarded-For for per-client throttling. Off by default: a client
    # can forge the header unless a trusted proxy overwrites it.
    trust_proxy_headers: bool = _env_bool("HELIX_TRUST_PROXY_HEADERS", False)
    # Persistence: sqlite (default, zero-setup) or a postgres:// URL.
    database_url: str = os.environ.get("HELIX_DATABASE_URL", f"sqlite:///{DB_PATH}")
    auth: AuthSettings = field(default_factory=AuthSettings)
    rate_limits: RateLimitSettings = field(default_factory=RateLimitSettings)
    governance: GovernanceSettings = field(default_factory=GovernanceSettings)
    checkpoints: CheckpointSettings = field(default_factory=CheckpointSettings)
    shutdown: ShutdownSettings = field(default_factory=ShutdownSettings)

    @property
    def production(self) -> bool:
        return self.environment.lower() in ("production", "prod")

    def terminal_policy(self) -> tuple[bool, str]:
        """Whether the integrated terminal may run commands, and why (not).

        Fail-closed: anything other than an explicit ``HELIX_TERMINAL=host`` in
        single-user local mode on a loopback bind disables execution.
        """
        if self.terminal_mode in ("", "disabled", "off", "0", "false", "no"):
            return False, ("The integrated terminal is disabled. CODRA has no verified "
                           "OS-level sandbox for browser-issued commands on this host, so it "
                           "does not run them. The rest of the IDE works normally. A single "
                           "local operator may opt in to an unsandboxed host shell with "
                           "HELIX_TERMINAL=host (see README, 'Terminal security').")
        if self.terminal_mode != "host":
            return False, (f"HELIX_TERMINAL={self.terminal_mode!r} is not a supported mode; the "
                           "terminal stays disabled (supported: disabled, host).")
        if self.auth.mode != "local":
            return False, ("The host-shell terminal is never available in multi-user "
                           "(token/oidc) deployments: commands would run with the server's "
                           "privileges and could read other users' data.")
        if not is_loopback_bind(self.host):
            return False, "The host-shell terminal requires a loopback bind (HELIX_HOST=127.0.0.1)."
        return True, ("Unsandboxed host shell (operator opt-in, HELIX_TERMINAL=host): commands "
                      "run as your user account with an allowlist, project-root working "
                      "directory, scrubbed environment and a timeout. This is NOT a sandbox.")

    def host_allowed(self, host_header: str) -> bool:
        """True when a request's Host header names this server (anti DNS-rebinding)."""
        raw = (host_header or "").strip().lower()
        if not raw:
            return False
        if raw.startswith("["):
            name = raw[1:raw.index("]")] if "]" in raw else raw
        else:
            name = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
        loopback = {"127.0.0.1", "localhost", "::1"}
        if name in loopback or raw in self.allowed_hosts or name in self.allowed_hosts:
            return True
        bind = (self.host or "").strip().lower()
        return bool(bind) and bind not in ("0.0.0.0", "::") and name == bind

    def startup_errors(self) -> list[str]:
        """Configuration mistakes that must stop a production boot."""
        errors: list[str] = []
        from .persistence import backend_error
        db_error = backend_error(self.database_url)
        if db_error:
            errors.append(db_error)
        if self.auth.mode not in ("local", "token", "oidc"):
            errors.append(f"HELIX_AUTH_MODE must be local|token|oidc, got {self.auth.mode!r}")
        if self.auth.mode == "local" and not is_loopback_bind(self.host):
            errors.append(
                "HELIX_AUTH_MODE=local serves unauthenticated callers and is only safe on a "
                "loopback bind. Set HELIX_HOST to a loopback address or choose "
                "HELIX_AUTH_MODE=token|oidc before binding wider.")
        if self.auth.mode == "oidc" and not (self.auth.oidc_shared_secret or self.auth.oidc_jwks_url):
            errors.append("HELIX_AUTH_MODE=oidc requires HELIX_OIDC_SHARED_SECRET or HELIX_OIDC_JWKS_URL")
        if self.production and self.host in ("", "0.0.0.0", "::") and self.auth.mode == "local":
            errors.append("production must not bind all interfaces with local authentication")
        if self.production and self.auth.mode == "local":
            # A loopback bind is not a safe harbour in production: it is exactly
            # what sits behind a reverse proxy, where every remote caller would
            # arrive as the local operator.
            errors.append("production requires HELIX_AUTH_MODE=token|oidc; anonymous 'local' "
                          "authentication is development-only")
        return errors


settings = Settings()

# --------------------------------------------------------------------------- #
# Secret store
# --------------------------------------------------------------------------- #
_ENV_KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
    "openai_compat": "OPENAI_COMPAT_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}
_BASE_URL_ENV = {
    "openai": "OPENAI_BASE_URL",
    "openai_compat": "OPENAI_COMPAT_BASE_URL",
    "ollama": "OLLAMA_BASE_URL",
}

_lock = threading.RLock()


_secret_store_warned: set[str] = set()


def _read_secret_file(strict: bool = False) -> dict[str, Any]:
    """Decrypt and return the operator credential store (``{}`` when absent).

    Encrypted at rest (:mod:`helix.secretbox`). A legacy plaintext store is
    re-written encrypted in place, keeping every key. An unreadable store reads
    as empty for lookups (``strict=False``) but raises for writers, so it is
    never overwritten.
    """
    from . import secretbox
    with _lock:
        try:
            payload, legacy = secretbox.load(SECRETS_PATH, DATA_DIR)
        except secretbox.SecretStoreError as exc:
            if strict:
                raise
            if str(exc) not in _secret_store_warned:
                _secret_store_warned.add(str(exc))
                import logging
                logging.getLogger("helix.secretbox").error("%s", exc)
            return {}
        if legacy and payload and secretbox.encryption_available():
            try:
                secretbox.save(SECRETS_PATH, DATA_DIR, payload, prefix=".secrets-")
            except (OSError, secretbox.SecretStoreError):
                pass  # still readable as plaintext; retried on the next read
        return payload


def _write_secret_file(payload: dict[str, Any]) -> None:
    # Atomic (temp + os.replace), 0600 where supported, encrypted at rest.
    from . import secretbox
    secretbox.save(SECRETS_PATH, DATA_DIR, payload, prefix=".secrets-")


_ALLOWED_BASE_URL_SCHEMES = ("https", "http")
_BLOCKED_BASE_URL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254")
#: Suffixes reserved for private/internal name resolution (RFC 6762) plus the
#: cloud metadata namespaces. A credential must never be pointed at one of these.
_BLOCKED_BASE_URL_SUFFIXES = (".localhost", ".local", ".internal", ".intranet",
                              "metadata.google.internal")


def validate_base_url(base_url: str) -> str | None:
    """Return an error string if a provider base_url is unsafe, else None.

    Guards the credential-overwrite → key-exfiltration/SSRF chain: only
    http(s) URLs with a non-empty host are accepted, and loopback/link-local
    hosts (including the cloud metadata IP) are refused. Callers must reject
    the credential write when this returns non-None.
    """
    from urllib.parse import urlparse
    try:
        parsed = urlparse(base_url.strip())
    except Exception:
        return f"invalid base_url: {base_url!r}"
    if parsed.scheme not in _ALLOWED_BASE_URL_SCHEMES:
        return f"base_url must use http(s), got {parsed.scheme!r}"
    host = (parsed.hostname or "").lower()
    if not host:
        return "base_url must include a host"
    if host in _BLOCKED_BASE_URL_HOSTS or host.endswith(_BLOCKED_BASE_URL_SUFFIXES):
        return f"base_url host {host!r} is not allowed"
    # Every spelling of a non-public IP literal (decimal, hex, octal, short
    # forms such as 2130706433, 0x7f.1, 0177.0.0.1, 127.1, [::ffff:127.0.0.1])
    # and every name that currently resolves to a non-public address is
    # refused (BUG-015). Requests to a user-supplied URL are additionally
    # pinned and re-checked at connect time.
    from .llm.netguard import check_host
    return check_host(host)


def get_credential(provider: str) -> str | None:
    """Resolve an API credential: secret file first, then environment."""
    with _lock:
        stored = _read_secret_file().get(provider, {})
        if isinstance(stored, dict) and stored.get("api_key"):
            return str(stored["api_key"])
    env_name = _ENV_KEYS.get(provider)
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    return None


def get_base_url(provider: str, default: str | None = None) -> str | None:
    with _lock:
        stored = _read_secret_file().get(provider, {})
        if isinstance(stored, dict) and stored.get("base_url"):
            return str(stored["base_url"])
    env_name = _BASE_URL_ENV.get(provider)
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    return default


def set_credential(provider: str, api_key: str | None, base_url: str | None = None) -> None:
    if base_url not in (None, ""):
        err = validate_base_url(base_url)
        if err:
            raise ValueError(err)
    with _lock:
        # strict: an undecryptable store raises instead of being replaced by {}.
        payload = _read_secret_file(strict=True)
        entry = payload.get(provider, {}) if isinstance(payload.get(provider), dict) else {}
        if api_key is not None:
            if api_key == "":
                entry.pop("api_key", None)
            else:
                entry["api_key"] = api_key
        if base_url is not None:
            if base_url == "":
                entry.pop("base_url", None)
            else:
                entry["base_url"] = base_url.strip()
        if entry:
            payload[provider] = entry
        else:
            payload.pop(provider, None)
        _write_secret_file(payload)


def credential_fingerprint(provider: str) -> str | None:
    """Masked, non-reversible hint so the UI can confirm *which* key is set."""
    key = get_credential(provider)
    if not key:
        return None
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:3]}…{key[-4:]}"


def redact(text: str) -> str:
    """Strip anything that looks like a credential out of logs/telemetry."""
    out = text
    for provider in list_known_providers():
        key = get_credential(provider)
        if key and len(key) > 6:
            out = out.replace(key, f"<redacted:{provider}>")
    return out


def list_known_providers() -> list[str]:
    """Every provider Helix knows how to hold a credential for.

    Kept in one place so redaction, containment checks and the secret registry
    all enumerate the same set — a provider missing from this list would be a
    provider whose credentials are not redacted.
    """
    return sorted(set(_ENV_KEYS) | {"ollama"})
