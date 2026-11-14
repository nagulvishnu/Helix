"""Rate limiting and resource governance.

Two distinct things are tested here and the distinction matters:

* **rate limits** — how fast a principal may spend the operator's budget;
* **governance limits** — how much a principal or run may hold concurrently.

Both are enforced as configuration, at different tiers, and both must hold in
autonomous mode.
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from helix.api.app import app
from helix.config import RateLimitRule, RateLimitSettings
from helix.governance import Governor, LimitExceeded
from helix.identity import token_store
from helix.ratelimit import RateLimiter


@pytest.fixture(autouse=True)
def _clean():
    from helix.governance import governor
    from helix.ratelimit import limiter

    limiter.reset()
    governor.reset()
    token_store.reset()
    yield
    limiter.reset()
    governor.reset()
    token_store.reset()


# --------------------------------------------------------------------------- #
# token bucket mechanics
# --------------------------------------------------------------------------- #
def _limiter(**overrides) -> RateLimiter:
    cfg = RateLimitSettings(enabled=True)
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return RateLimiter(cfg)


def test_bucket_allows_up_to_the_limit_then_refuses():
    lim = _limiter(api_read=RateLimitRule(limit=3, window_s=60))
    decisions = [lim.check("api_read", "u1") for _ in range(5)]
    assert [d.allowed for d in decisions] == [True, True, True, False, False]
    assert decisions[3].retry_after_s > 0
    assert decisions[3].remaining == 0


def test_bucket_refills_over_time():
    lim = _limiter(api_read=RateLimitRule(limit=1, window_s=0.2))
    assert lim.check("api_read", "u1").allowed is True
    assert lim.check("api_read", "u1").allowed is False
    time.sleep(0.3)
    assert lim.check("api_read", "u1").allowed is True


def test_subjects_are_independent():
    """One caller exhausting their budget must not affect another."""
    lim = _limiter(api_read=RateLimitRule(limit=1, window_s=60))
    assert lim.check("api_read", "alice").allowed is True
    assert lim.check("api_read", "alice").allowed is False
    assert lim.check("api_read", "bob").allowed is True


def test_tiers_are_independent():
    """Expensive work has its own budget that cheap reads cannot drain."""
    lim = _limiter(api_read=RateLimitRule(limit=1, window_s=60),
                   run_create=RateLimitRule(limit=5, window_s=60))
    lim.check("api_read", "u1")
    assert lim.check("api_read", "u1").allowed is False
    for _ in range(5):
        assert lim.check("run_create", "u1").allowed is True
    assert lim.check("run_create", "u1").allowed is False


def test_bandwidth_tier_is_metered_in_bytes():
    lim = _limiter(upload_bytes=RateLimitRule(limit=1000, window_s=60))
    assert lim.check("upload_bytes", "u1", cost=600).allowed is True
    assert lim.check("upload_bytes", "u1", cost=600).allowed is False
    assert lim.check("upload_bytes", "u1", cost=400).allowed is True


def test_disabled_limiter_allows_everything():
    lim = RateLimiter(RateLimitSettings(enabled=False))
    lim.cfg.rule_for("api_read").limit = 1
    assert all(lim.check("api_read", "u1").allowed for _ in range(100))


def test_burst_is_the_initial_bucket_depth():
    lim = _limiter(api_read=RateLimitRule(limit=2, window_s=60, burst=5))
    assert all(lim.check("api_read", "u1").allowed for _ in range(5))
    assert lim.check("api_read", "u1").allowed is False


def test_decision_headers_and_body_are_structured_and_opaque():
    lim = _limiter(api_read=RateLimitRule(limit=1, window_s=60))
    lim.check("api_read", "u1")
    d = lim.check("api_read", "u1")
    headers = d.headers()
    assert headers["X-RateLimit-Limit"] == "1"
    assert headers["X-RateLimit-Remaining"] == "0"
    assert headers["Retry-After"].isdigit()
    body = d.body()
    assert body["error"] == "rate_limited"
    assert set(body) == {"error", "tier", "retry_after_s"}
    # The client-visible body must not describe the limiter's internals.
    assert "u1" not in str(body)
    assert "bucket" not in str(body).lower()


def test_audit_record_is_for_operators_not_clients():
    lim = _limiter(api_read=RateLimitRule(limit=1, window_s=60))
    lim.check("api_read", "usr_alice")
    d = lim.check("api_read", "usr_alice")
    audit = d.audit("usr_alice", "/api/projects", "req_1")
    assert audit["subject"] == "usr_alice"
    assert audit["allowed"] is False
    assert audit["request_id"] == "req_1"
    assert d.body() != audit, "the client body must differ from the audit record"


def test_snapshot_reports_configuration_not_usage():
    lim = _limiter()
    lim.check("api_read", "u1")
    snap = lim.snapshot()
    assert snap["enabled"] is True
    assert snap["rules"]["run_create"]["limit"] > 0
    assert "u1" not in str(snap), "subjects must not leak into the snapshot"


def test_limits_are_configuration_not_constants():
    cfg = RateLimitSettings()
    assert cfg.run_create.limit == 10
    assert cfg.api_read.limit == 600
    assert cfg.api_read.limit > cfg.run_create.limit, "reads must be cheaper than runs"
    assert cfg.upload_bytes.limit >= 12 * 1024 * 1024


# --------------------------------------------------------------------------- #
# governance
# --------------------------------------------------------------------------- #
def test_concurrent_run_ceiling_is_enforced():
    from helix.config import GovernanceSettings
    cfg = GovernanceSettings(max_concurrent_runs=2)
    g = Governor(cfg)
    g.admit_run("u1", "run_1", "prj_1")
    g.admit_run("u1", "run_2", "prj_2")
    with pytest.raises(LimitExceeded) as exc:
        g.admit_run("u1", "run_3", "prj_3")
    assert exc.value.limit == "concurrent_runs"
    assert "limit 2" in exc.value.message


def test_concurrent_runs_are_scoped_per_principal():
    from helix.config import GovernanceSettings
    g = Governor(GovernanceSettings(max_concurrent_runs=1))
    g.admit_run("alice", "run_a", "prj_a")
    # A different principal is unaffected by Alice's usage.
    g.admit_run("bob", "run_b", "prj_b")
    with pytest.raises(LimitExceeded):
        g.admit_run("alice", "run_c", "prj_c")


def test_two_runs_never_share_one_workspace():
    """Per-project exclusion is a correctness rule, not a quota."""
    g = Governor()
    g.admit_run("u1", "run_1", "prj_1")
    with pytest.raises(LimitExceeded) as exc:
        g.admit_run("u1", "run_2", "prj_1")
    assert exc.value.limit == "concurrent_runs_per_project"
    g.release_run("u1", "run_1")
    g.admit_run("u1", "run_2", "prj_1")   # allowed once the first finished


def test_iteration_count_is_clamped():
    g = Governor()
    assert g.clamp_iterations(999) == g.cfg.max_iterations_per_run
    assert g.clamp_iterations(0) == 1


def test_model_call_ceiling_holds_even_in_autonomous_mode():
    g = Governor()
    with pytest.raises(LimitExceeded) as exc:
        g.check_run_model_calls(g.cfg.max_model_calls_per_run, "run_1")
    assert exc.value.limit == "model_calls_per_run"
    g.check_run_model_calls(g.cfg.max_model_calls_per_run - 1, "run_1")


def test_execution_time_ceiling_holds():
    g = Governor()
    with pytest.raises(LimitExceeded) as exc:
        g.check_run_execution_time(g.cfg.max_execution_seconds_per_run + 1, "run_1")
    assert exc.value.limit == "execution_seconds_per_run"


def test_browser_sessions_are_capped():
    g = Governor()
    for i in range(g.cfg.max_browser_sessions):
        g.acquire_browser("u1", f"run_{i}")
    with pytest.raises(LimitExceeded) as exc:
        g.acquire_browser("u1", "run_x")
    assert exc.value.limit == "browser_sessions"
    g.release_browser("u1")
    g.acquire_browser("u1", "run_y")   # released capacity is reusable


def test_upload_limits_are_enforced():
    from helix.config import GovernanceSettings
    cfg = GovernanceSettings(max_upload_files_per_request=2,
                             max_upload_bytes_per_file=1024)
    g = Governor(cfg)
    with pytest.raises(LimitExceeded) as exc:
        g.check_upload("u1", files=3, total_bytes=10)
    assert exc.value.limit == "upload_files"
    # Per-request byte ceiling.
    with pytest.raises(LimitExceeded) as exc:
        g.check_upload("u1", files=1, total_bytes=4096)
    assert exc.value.limit == "upload_bytes"
    # Accepted uploads accumulate against a rolling bandwidth window.
    g.check_upload("u1", files=1, total_bytes=512)
    assert g.usage("u1")["upload_bytes_window"] == 512
    g._usage["u1"].upload_window_started = time.time() - 400
    g.check_upload("u1", files=1, total_bytes=8)
    assert g.usage("u1")["upload_bytes_window"] == 8, "the window must roll over"


def test_artifact_storage_budget_is_enforced():
    g = Governor()
    with pytest.raises(LimitExceeded) as exc:
        g.check_artifact_budget("u1", g.cfg.max_artifact_bytes_total + 1)
    assert exc.value.limit == "artifact_storage"


def test_usage_report_contains_no_credentials():
    g = Governor()
    g.admit_run("u1", "run_1", "prj_1")
    report = str(g.usage("u1"))
    assert "api_key" not in report and "sk-" not in report
    assert "run_1" in report


# --------------------------------------------------------------------------- #
# HTTP enforcement
# --------------------------------------------------------------------------- #
def _token(user_id="usr_rl", roles=("developer",)) -> str:
    plaintext, _rec = token_store.mint(user_id, label=user_id, roles=tuple(roles))
    return plaintext


def test_api_returns_a_structured_429_when_exhausted(monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    # monkeypatch restores the rule afterwards: settings is a process singleton,
    # so a bare assignment would silently throttle every later test.
    monkeypatch.setattr(settings.rate_limits, "api_read",
                        RateLimitRule(limit=2, window_s=60))
    tok = _token()
    with TestClient(app) as client:
        from helix.ratelimit import limiter
        limiter.reset()
        headers = {"x-helix-token": tok}
        assert client.get("/api/projects", headers=headers).status_code == 200
        assert client.get("/api/projects", headers=headers).status_code == 200
        res = client.get("/api/projects", headers=headers)
        assert res.status_code == 429
        body = res.json()
        assert body["error"] == "rate_limited"
        assert body["tier"] == "api_read"
        assert res.headers.get("retry-after")
        # No implementation detail in the response.
        assert "usr_rl" not in res.text
        limiter.reset()


def test_run_creation_has_its_own_tier(monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    monkeypatch.setattr(settings.rate_limits, "run_create",
                        RateLimitRule(limit=1, window_s=60))
    tok = _token()
    with TestClient(app) as client:
        from helix.ratelimit import limiter
        limiter.reset()
        headers = {"x-helix-token": tok}
        project = client.post("/api/projects", json={"name": "RL Project"},
                              headers=headers).json()
        first = client.post(f"/api/projects/{project['id']}/runs",
                            data={"request": "build"}, headers=headers)
        assert first.status_code == 200
        second = client.post(f"/api/projects/{project['id']}/runs",
                             data={"request": "build again"}, headers=headers)
        assert second.status_code == 429
        assert second.json()["tier"] == "run_create"
        # Cheap reads are unaffected by exhausting the expensive tier.
        assert client.get("/api/projects", headers=headers).status_code == 200
        limiter.reset()


def test_rate_limit_headers_ride_along_on_success(monkeypatch):
    from helix.config import settings

    monkeypatch.setattr(settings.auth, "mode", "token")
    tok = _token()
    with TestClient(app) as client:
        res = client.get("/api/agents", headers={"x-helix-token": tok})
        assert res.headers.get("x-ratelimit-tier") == "api_read"
        assert res.headers.get("x-ratelimit-limit")


def test_governance_refusal_is_a_429_not_a_500(monkeypatch):
    """A concurrency refusal must be a clean, structured refusal."""
    from helix.config import settings
    from helix.governance import governor

    monkeypatch.setattr(settings.auth, "mode", "token")
    monkeypatch.setattr(settings.governance, "max_concurrent_runs_per_project", 1)
    tok = _token()
    with TestClient(app) as client:
        governor.reset()
        headers = {"x-helix-token": tok}
        project = client.post("/api/projects", json={"name": "Gov"},
                              headers=headers).json()
        first = client.post(f"/api/projects/{project['id']}/runs",
                            data={"request": "build"}, headers=headers)
        assert first.status_code == 200
        second = client.post(f"/api/projects/{project['id']}/runs",
                             data={"request": "build again"}, headers=headers)
        assert second.status_code == 429
        assert second.json()["error"] == "limit_exceeded"
        governor.reset()