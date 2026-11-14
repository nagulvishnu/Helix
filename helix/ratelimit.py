"""Rate limiting.

One coarse global limit is the wrong tool: reading a project list and starting a
paid autonomous run cost wildly different amounts of the operator's budget, and
a single bucket lets a caller burn the cheap budget or starve the expensive one.

This is a **token bucket per tier per subject**, where the tiers are declared in
:mod:`helix.config` and the subject is the authenticated principal (falling back
to client address for unauthenticated traffic). Each tier is independent: run
creation has its own budget, model inference has its own, browser sessions have
their own.

Responses are structured and observable (``Retry-After``, ``X-RateLimit-*``,
a bus event) and deliberately reveal nothing about the limiter's internals —
subjects, bucket sizes and remaining counts are enough to build a client
back-off without disclosing other callers' usage.

The algorithm is a textbook token bucket: O(1) per check, lock-guarded, with
lazy refill. It is intentionally not a sliding-window log, which would grow
without bound and cost memory per subject.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .bus import bus
from .config import RateLimitRule, RateLimitSettings, settings


@dataclass
class RateLimitDecision:
    allowed: bool
    tier: str
    limit: int
    remaining: int
    retry_after_s: float = 0.0
    reset_s: float = 0.0
    scope: str = ""

    @property
    def exhausted(self) -> bool:
        return not self.allowed

    def headers(self) -> dict[str, str]:
        h = {"X-RateLimit-Limit": str(self.limit),
             "X-RateLimit-Remaining": str(max(0, self.remaining)),
             "X-RateLimit-Tier": self.tier}
        if self.retry_after_s:
            h["Retry-After"] = str(max(1, int(round(self.retry_after_s))))
        if self.reset_s:
            h["X-RateLimit-Reset"] = str(int(self.reset_s))
        return h

    def body(self) -> dict[str, Any]:
        """Client-visible payload. No subject, no internal counters."""
        return {"error": "rate_limited", "tier": self.tier,
                "retry_after_s": round(self.retry_after_s, 2) if self.retry_after_s else None}

    def audit(self, subject: str, path: str, request_id: str | None = None) -> dict[str, Any]:
        """Structured record for events and metrics. Subject included on purpose:
        this is operator-side observability, never a client response."""
        return {"tier": self.tier, "subject": subject, "path": path,
                "allowed": self.allowed, "limit": self.limit,
                "remaining": max(0, self.remaining),
                "retry_after_s": round(self.retry_after_s, 2),
                "request_id": request_id}


@dataclass
class _Bucket:
    tokens: float
    updated_at: float


class RateLimiter:
    """Tiered token-bucket limiter."""

    def __init__(self, cfg: RateLimitSettings | None = None) -> None:
        self.cfg = cfg or settings.rate_limits
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._lock = threading.RLock()
        self._last_sweep = time.time()

    # -- core ------------------------------------------------------------- #
    def check(self, tier: str, subject: str, cost: float = 1.0) -> RateLimitDecision:
        if not self.cfg.enabled:
            return RateLimitDecision(allowed=True, tier=tier, limit=0, remaining=0)
        rule = self.cfg.rule_for(tier)
        now = time.time()
        capacity = float(rule.burst if rule.burst is not None else max(1, rule.limit))
        with self._lock:
            self._maybe_sweep(now)
            key = (tier, subject)
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _Bucket(tokens=capacity, updated_at=now)
                self._buckets[key] = bucket
            elapsed = max(0.0, now - bucket.updated_at)
            bucket.tokens = min(capacity, bucket.tokens + elapsed * rule.rate)
            bucket.updated_at = now
            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return RateLimitDecision(allowed=True, tier=tier, limit=rule.limit,
                                         remaining=int(bucket.tokens), scope=subject,
                                         reset_s=now + max(0.0, (capacity - bucket.tokens) / max(rule.rate, 1e-9)))
            deficit = cost - bucket.tokens
            retry = deficit / rule.rate if rule.rate > 0 else 3600.0
            return RateLimitDecision(allowed=False, tier=tier, limit=rule.limit,
                                     remaining=0, retry_after_s=retry, scope=subject,
                                     reset_s=now + retry)

    def peek(self, tier: str, subject: str, cost: float = 1.0) -> RateLimitDecision:
        """Would ``cost`` be allowed right now? Consumes nothing.

        Used to refuse work *before* paying for it (for example before verifying
        a credential from a client that has already failed too often).
        """
        if not self.cfg.enabled:
            return RateLimitDecision(allowed=True, tier=tier, limit=0, remaining=0)
        rule = self.cfg.rule_for(tier)
        now = time.time()
        capacity = float(rule.burst if rule.burst is not None else max(1, rule.limit))
        with self._lock:
            bucket = self._buckets.get((tier, subject))
            tokens = capacity if bucket is None else min(
                capacity, bucket.tokens + max(0.0, now - bucket.updated_at) * rule.rate)
        if tokens >= cost:
            return RateLimitDecision(allowed=True, tier=tier, limit=rule.limit,
                                     remaining=int(tokens - cost), scope=subject)
        retry = (cost - tokens) / rule.rate if rule.rate > 0 else 3600.0
        return RateLimitDecision(allowed=False, tier=tier, limit=rule.limit, remaining=0,
                                 retry_after_s=retry, scope=subject, reset_s=now + retry)

    def consume_bytes(self, subject: str, nbytes: int, path: str = "",
                      request_id: str | None = None) -> RateLimitDecision:
        """Bandwidth tier: uploads are metered by bytes, not by count."""
        d = self.check("upload_bytes", subject, cost=float(max(0, nbytes)))
        self._emit(d, subject, path, request_id)
        return d

    def charge(self, tier: str, subject: str, cost: float = 1.0, path: str = "",
               request_id: str | None = None) -> RateLimitDecision:
        d = self.check(tier, subject, cost)
        self._emit(d, subject, path, request_id)
        return d

    # -- housekeeping ----------------------------------------------------- #
    def _maybe_sweep(self, now: float) -> None:
        """Drop full buckets so memory stays bounded by active subjects."""
        if now - self._last_sweep < 300:
            return
        self._last_sweep = now
        stale = [k for k, b in self._buckets.items()
                 if now - b.updated_at > 3600 and b.tokens >= 1.0]
        for k in stale:
            self._buckets.pop(k, None)

    def _emit(self, d: RateLimitDecision, subject: str, path: str,
              request_id: str | None) -> None:
        if d.allowed and d.remaining > d.limit * 0.5:
            return  # do not spam the event stream for ordinary traffic
        bus.publish("ratelimit.decision", None, **d.audit(subject, path, request_id))

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            tiers: dict[str, Any] = {}
            for (tier, _subject), b in self._buckets.items():
                tiers.setdefault(tier, 0)
                tiers[tier] += 1
            return {"enabled": self.cfg.enabled, "tracked_subjects": len(self._buckets),
                    "tiers": tiers, "rules": {
                        name: {"limit": r.limit, "window_s": r.window_s,
                               "burst": r.burst if r.burst is not None else r.limit}
                        for name, r in _rule_map(self.cfg).items()}}


def _rule_map(cfg: RateLimitSettings) -> dict[str, RateLimitRule]:
    return {
        "api_read": cfg.api_read, "api_write": cfg.api_write,
        "run_create": cfg.run_create, "project_create": cfg.project_create,
        "browser_session": cfg.browser_session, "model_call": cfg.model_call,
        "upload_bytes": cfg.upload_bytes, "auth_failure": cfg.auth_failure,
    }


limiter = RateLimiter()


def enforce(tier: str, subject: str, cost: float = 1.0, path: str = "",
            request_id: str | None = None) -> RateLimitDecision:
    """Module-level entry point used by the API and the internal tiers."""
    return limiter.charge(tier, subject, cost, path, request_id)