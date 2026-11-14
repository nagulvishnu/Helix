"""Internal git runner safety: workspace containment and subcommand allowlist."""
from __future__ import annotations

import uuid

from helix.config import WORKSPACES_DIR
from helix.workspace.git import (ALLOWED_SUBCOMMANDS, _run_git, is_git_available,
                                 init_repo)


def _scratch():
    root = WORKSPACES_DIR / f"gitrun-{uuid.uuid4().hex[:10]}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def test_git_refuses_to_run_outside_the_workspace_root(tmp_path):
    outside = tmp_path / "not-a-workspace"
    outside.mkdir()
    res = _run_git(outside, "init")
    assert res.ok is False
    assert res.exit_code == 126
    assert "outside the workspace root" in res.stderr


def test_git_refuses_subcommands_outside_the_allowlist():
    root = _scratch()
    res = _run_git(root, "clone", "https://example.com/x.git")
    assert res.ok is False
    assert res.exit_code == 126
    assert "not permitted" in res.stderr


def test_git_refuses_flags_that_escape_the_workspace():
    root = _scratch()
    res = _run_git(root, "config", "--global", "user.name", "attacker")
    assert res.ok is False
    assert res.exit_code == 126


def test_allowed_subcommand_set_excludes_remote_and_global_writes():
    for dangerous in ("clone", "fetch", "push", "remote", "daemon", "credential"):
        assert dangerous not in ALLOWED_SUBCOMMANDS
    for safe in ("init", "add", "commit", "status", "reset", "checkout", "log"):
        assert safe in ALLOWED_SUBCOMMANDS


def test_init_repo_succeeds_inside_a_workspace():
    if not is_git_available():
        return
    root = _scratch()
    assert init_repo(root) is True
    assert (root / ".git").is_dir()
    # .helix is ignored so checkpoints never commit their own state.
    assert ".helix" in (root / ".gitignore").read_text()


def test_init_repo_is_idempotent():
    if not is_git_available():
        return
    root = _scratch()
    assert init_repo(root) is True
    assert init_repo(root) is True