"""Test isolation.

The suite must never touch a real installation's database, artifacts, secret
store or project workspaces, so the data/workspace roots are redirected to a
temporary directory *before* `helix.config` is imported.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="helix-tests-"))
# Unconditional: a pre-exported HELIX_DATA_DIR would otherwise make the suite
# run against the real installation (and destructive tests would wipe it).
os.environ["HELIX_DATA_DIR"] = str(_TMP / "data")
os.environ["HELIX_WORKSPACES_DIR"] = str(_TMP / "workspaces")
os.environ["HELIX_BROWSER"] = "0"
# Starlette's TestClient always sends ``Host: testserver``. The anti-DNS-rebinding
# guard refuses unknown Host names, so the in-process test host is allowed the
# same way an operator allows a reverse-proxy name. Tests that exercise the guard
# itself send foreign Host values explicitly.
os.environ["HELIX_ALLOWED_HOSTS"] = "testserver"

# Keep ambient provider keys out of the deterministic tests: routing decisions
# would otherwise depend on whoever happens to have an API key exported.
for _var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY",
             "OPENAI_COMPAT_API_KEY", "OPENAI_COMPAT_BASE_URL"):
    os.environ.pop(_var, None)


import pytest  # noqa: E402  (must follow the environment setup above)


@pytest.fixture(autouse=True)
def _reset_platform_counters():
    """Per-test isolation for the process-scoped counters.

    Rate-limit buckets and governance counters are *global by design* — that is
    what makes them effective — which means tests would otherwise spend each
    other's budget and fail depending on execution order. Resetting between
    tests is the correct fix; relaxing the limits would not be.
    """
    from helix.cancellation import mutations, registry as cancel_registry, terminal_guard
    from helix.governance import governor
    from helix.identity import token_store
    from helix.ownership import ownership
    from helix.ratelimit import limiter

    def _reset() -> None:
        limiter.reset()
        governor.reset()
        token_store.reset()
        ownership.clear()
        terminal_guard.reset()
        mutations.clear()
        cancel_registry.release_all()

    _reset()
    yield
    _reset()
