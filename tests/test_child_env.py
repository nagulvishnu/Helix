"""Child processes never inherit the host's secrets.

Regression: only five provider variables were removed from the environment of
project commands, so ``GH_TOKEN``, ``DATABASE_URL``, cloud credentials and every
``HELIX_*`` setting (including the OIDC shared secret and the ticket key) reached
code Helix did not write.
"""
from __future__ import annotations

import json
import uuid

import pytest

from helix.config import WORKSPACES_DIR
from helix.execution import commands

SECRETS = {
    "GH_TOKEN": "ghp_hostsecret1234567890",
    "DATABASE_URL": "postgres://admin:hostpw@db.internal/prod",
    "AWS_SECRET_ACCESS_KEY": "aws-secret-abcdef",
    "HELIX_OIDC_SHARED_SECRET": "oidc-shared-secret-value",
    "HELIX_TICKET_SECRET": "ticket-secret-value",
    "NPM_TOKEN": "npm_secrettoken",
    "OPENAI_API_KEY": "sk-host-openai-key",
    "MY_SERVICE_PASSWORD": "hunter2hunter2",
}


@pytest.fixture
def workdir():
    d = WORKSPACES_DIR / f"env-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _child_env(workdir, **kwargs) -> dict:
    res = commands.run('python -c "import os,json;print(json.dumps(dict(os.environ)))"',
                       workdir, timeout=30, **kwargs)
    assert res.refused is None, res.refused
    assert res.ok, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_project_commands_do_not_inherit_host_secrets(workdir, monkeypatch):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    env = _child_env(workdir)
    leaked = {k for k in SECRETS if k in env}
    assert not leaked, f"host secrets reached a child process: {sorted(leaked)}"
    blob = json.dumps(env)
    for value in SECRETS.values():
        assert value not in blob


def test_children_still_get_what_they_need_to_run(workdir):
    env = _child_env(workdir)
    assert env.get("PATH"), "a child without PATH cannot find its tools"
    assert env.get("CI") == "1" and env.get("NO_COLOR") == "1"


def test_explicit_pass_through_is_still_possible(workdir, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", SECRETS["GH_TOKEN"])
    env = _child_env(workdir, env={"EXPLICIT_FLAG": "yes"})
    assert env.get("EXPLICIT_FLAG") == "yes"
    assert "GH_TOKEN" not in env


def test_allowlist_never_contains_anything_secret_shaped():
    from helix.secrets import SAFE_ENV_FOR_CHILDREN

    for name in SAFE_ENV_FOR_CHILDREN:
        upper = name.upper()
        assert not any(w in upper for w in ("TOKEN", "SECRET", "KEY", "PASSWORD", "HELIX_"))


def test_application_runtime_uses_the_same_allowlist(monkeypatch, workdir):
    """The long-running app process and test commands share one policy."""
    from helix.execution.runner import AppProcess

    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    captured: dict = {}

    class _Fake:
        pid = 1
        stdout = iter(())

        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return _Fake()

    monkeypatch.setattr("helix.execution.runner.subprocess.Popen", fake_popen)
    app = AppProcess("prj_x", workdir, "python -m http.server 8999 --bind 127.0.0.1", 8999)
    app.start()
    env = captured["env"]
    assert not (set(SECRETS) & set(env))
    assert env["PORT"] == "8999"
