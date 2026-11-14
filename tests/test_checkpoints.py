"""Workspace checkpointing and verified rollback.

The properties that matter:

* git is additive, never a single point of failure;
* no user history is destroyed and nothing is rewritten;
* an adopted user repository is never hard-reset;
* a rollback is only reported as successful once the restored tree has been
  verified against the checkpoint's content manifest.
"""
from __future__ import annotations

import shutil

import pytest

from helix.checkpoints import (CheckpointManager, build_manifest, diff_manifests)
from helix.config import settings
from helix.workspace.git import is_git_available, is_git_repo

git_required = pytest.mark.skipif(not is_git_available(), reason="git is not installed")


@pytest.fixture
def ws():
    """A workspace inside the configured root.

    Helix refuses to operate on anything outside ``WORKSPACES_DIR`` — that is a
    deliberate boundary, so the fixture lives inside it rather than bypassing it.
    """
    import uuid

    from helix.config import WORKSPACES_DIR

    root = WORKSPACES_DIR / f"ckpt-{uuid.uuid4().hex[:10]}"
    root.mkdir(parents=True, exist_ok=True)
    yield root
    shutil.rmtree(root, ignore_errors=True)


# --------------------------------------------------------------------------- #
# manifests — the verification baseline
# --------------------------------------------------------------------------- #
def test_manifest_captures_content_not_timestamps(ws):
    (ws / "a.html").write_text("<p>a</p>")
    (ws / "sub").mkdir()
    (ws / "sub" / "b.css").write_text("body{}")
    before = build_manifest(ws)
    assert set(before) == {"a.html", "sub/b.css"}
    # Rewriting identical content must not change the hash.
    (ws / "a.html").write_text("<p>a</p>")
    assert build_manifest(ws) == before
    # Changing content must.
    (ws / "a.html").write_text("<p>changed</p>")
    assert build_manifest(ws)["a.html"] != before["a.html"]


def test_manifest_excludes_vcs_and_build_noise(ws):
    for junk in (".git/config", "node_modules/x/i.js", ".helix/backups/1_a.html",
                 "__pycache__/m.pyc"):
        p = ws / junk
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    (ws / "keep.html").write_text("y")
    assert set(build_manifest(ws)) == {"keep.html"}


def test_diff_reports_changed_added_and_removed_paths(ws):
    expected = {"a": "1", "b": "2", "c": "3"}
    actual = {"a": "9", "b": "2", "d": "4"}
    assert diff_manifests(expected, actual) == ["a", "c", "d"]


# --------------------------------------------------------------------------- #
# checkpoint creation
# --------------------------------------------------------------------------- #
def test_checkpoint_always_returns_something_even_without_git(ws, monkeypatch):
    """Git is an optimisation; its absence must not stop checkpointing."""
    mgr = CheckpointManager()
    mgr.enabled = False                      # simulate git unavailable
    (ws / "index.html").write_text("<p>v1</p>")
    ck = mgr.checkpoint(ws, run_id="run_a", iteration=1, label="baseline")
    assert ck.id and ck.label == "baseline"
    assert ck.backend == "filesystem"
    assert ck.verified is True
    assert ck.manifest["index.html"]
    assert ck.snapshot_dir


def test_checkpoint_records_attribution(ws):
    mgr = CheckpointManager()
    mgr.enabled = False
    ck = mgr.checkpoint(ws, run_id="run_b", iteration=3, label="post-repair",
                        phase="repair", agent="editing", finding_id="find_9",
                        model="openai:gpt-x", reason="iteration 3 repair")
    assert (ck.run_id, ck.iteration, ck.phase, ck.agent) == ("run_b", 3, "repair", "editing")
    assert ck.finding_id == "find_9"
    assert ck.model == "openai:gpt-x"


def test_public_view_never_ships_the_manifest(ws):
    mgr = CheckpointManager()
    mgr.enabled = False
    for i in range(20):
        (ws / f"f{i}.html").write_text("x")
    ck = mgr.checkpoint(ws, run_id="run_c", label="baseline")
    pub = ck.public()
    assert "manifest" not in pub
    assert pub["files"] == 20


def test_snapshot_is_verified_not_assumed(ws):
    """A snapshot that lost files must be reported unverified."""
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "index.html").write_text("<p>v1</p>")
    ck = mgr.checkpoint(ws, run_id="run_d", label="baseline")
    assert ck.verified is True
    # Corrupt the stored snapshot behind Helix's back.
    from pathlib import Path
    Path(ck.snapshot_dir, "index.html").write_text("tampered")
    assert mgr._verify_snapshot(Path(ck.snapshot_dir), ck.manifest) is False
    Path(ck.snapshot_dir, "index.html").unlink()
    assert mgr._verify_snapshot(Path(ck.snapshot_dir), ck.manifest) is False


def test_checkpoints_are_indexed_per_run(ws):
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "a").write_text("1")
    first = mgr.checkpoint(ws, run_id="run_e", iteration=1, label="baseline")
    (ws / "a").write_text("2")
    second = mgr.checkpoint(ws, run_id="run_e", iteration=2, label="post-repair")
    found = mgr.list_for_run("run_e")
    assert [c.id for c in found] == [first.id, second.id]
    assert mgr.find("run_e", second.id).manifest["a"]
    assert mgr.latest("run_e").label == "post-repair"
    assert mgr.latest("run_e", label="baseline").id == first.id
    assert mgr.find("run_e", "ckpt_nope") is None
    mgr.drop_run("run_e")
    assert mgr.list_for_run("run_e") == []


# --------------------------------------------------------------------------- #
# rollback — filesystem backend
# --------------------------------------------------------------------------- #
def test_rollback_restores_and_verifies_filesystem_checkpoint(ws):
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "index.html").write_text("<p>good</p>")
    (ws / "app.js").write_text("console.log(1)")
    ck = mgr.checkpoint(ws, run_id="run_f", label="verified")

    # A repair makes things worse: content changed and a file appeared.
    (ws / "index.html").write_text("<p>BROKEN")
    (ws / "bug.js").write_text("throw new Error('regression')")

    result = mgr.rollback(ws, ck)
    assert result.ok is True
    assert result.verified is True
    assert result.backend == "filesystem"
    assert (ws / "index.html").read_text() == "<p>good</p>"
    assert (ws / "app.js").exists()
    # Files created after the checkpoint are gone: the tree matches it.
    assert not (ws / "bug.js").exists()


def test_rollback_of_an_unknown_backend_fails_loudly(ws):
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "a").write_text("1")
    ck = mgr.checkpoint(ws, run_id="run_g", label="baseline")
    ck.backend = "git"
    ck.commit = "deadbeef"
    ck.snapshot_dir = None
    result = mgr.rollback(ws, ck)
    assert result.ok is False
    assert result.verified is False
    assert result.reason


def test_rollback_that_cannot_land_is_never_reported_as_success(ws, monkeypatch):
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "a").write_text("1")
    ck = mgr.checkpoint(ws, run_id="run_h", label="baseline")
    monkeypatch.setattr(mgr, "_restore_snapshot", lambda *a, **k: False)
    result = mgr.rollback(ws, ck)
    assert result.ok is False
    assert result.verified is False
    assert "snapshot restore failed" in result.reason


def test_verification_catches_a_partial_restore(ws, monkeypatch):
    """If the restore silently misses a file, verification must say so."""
    mgr = CheckpointManager()
    mgr.enabled = False
    for name in ("a", "b", "c"):
        (ws / name).write_text(name)
    ck = mgr.checkpoint(ws, run_id="run_i", label="baseline")
    for name in ("a", "b", "c"):
        (ws / name).write_text("corrupted")
    real_build = build_manifest

    def sabotage(root, exclude=()):
        # Pretend one file restored correctly while the others stayed broken.
        out = real_build(root)
        return out

    monkeypatch.setattr("helix.checkpoints.build_manifest", sabotage)
    result = mgr.rollback(ws, ck)
    # The restored copies are genuine, so this verifies; corrupt the snapshot to
    # force a mismatch and confirm it is reported rather than hidden.
    monkeypatch.undo()
    from pathlib import Path
    Path(ck.snapshot_dir, "b").write_text("wrong")
    result2 = mgr.rollback(ws, ck)
    assert result2.ok is False
    assert result2.verified is False
    assert "do not match the checkpoint" in result2.reason
    assert "b" in result2.mismatched
    del result


# --------------------------------------------------------------------------- #
# rollback — git backend
# --------------------------------------------------------------------------- #
@git_required
def test_git_checkpoint_commits_and_rolls_back(ws):
    mgr = CheckpointManager()
    mgr.enabled = True
    from helix.workspace import git as gitmod
    assert gitmod.init_repo(ws)
    (ws / "index.html").write_text("<p>v1</p>")
    ck = mgr.checkpoint(ws, run_id="run_git", iteration=1, label="baseline")
    if ck.backend != "git":
        pytest.skip("git repository could not be initialised in this environment")
    assert ck.commit and len(ck.commit) >= 7

    (ws / "index.html").write_text("<p>v2 broken</p>")
    (ws / "extra.js").write_text("boom")
    result = mgr.rollback(ws, ck, helix_owned=True)
    assert result.ok is True, result.reason
    assert result.verified is True
    assert (ws / "index.html").read_text() == "<p>v1</p>"
    assert not (ws / "extra.js").exists()


@git_required
def test_adopted_repositories_are_not_hard_reset(ws, monkeypatch):
    """A user's own repository must never be `reset --hard`-ed by Helix."""
    mgr = CheckpointManager()
    mgr.enabled = True
    from helix.workspace import git as gitmod
    assert gitmod.init_repo(ws)
    (ws / "index.html").write_text("<p>mine</p>")
    ck = mgr.checkpoint(ws, run_id="run_adopted", label="baseline")
    if ck.backend != "git":
        pytest.skip("git unavailable in this environment")

    (ws / "user-notes.md").write_text("written after the checkpoint")
    calls: list[tuple[str, ...]] = []
    original = mgr._git

    def spy(root, *args):
        calls.append(args)
        return original(root, *args)

    monkeypatch.setattr(mgr, "_git", spy)
    result = mgr.rollback(ws, ck, helix_owned=False)   # adopted: not Helix-owned
    assert ("reset", "--hard", ck.commit) not in calls, "hard reset ran on a user repo"
    assert result.mode == "files"
    assert ("checkout", ck.commit, "--", ".") in calls


@git_required
def test_helix_owned_workspace_may_be_hard_reset(ws, monkeypatch):
    mgr = CheckpointManager()
    mgr.enabled = True
    from helix.workspace import git as gitmod
    assert gitmod.init_repo(ws)
    (ws / "index.html").write_text("<p>v1</p>")
    ck = mgr.checkpoint(ws, run_id="run_owned", label="baseline")
    if ck.backend != "git":
        pytest.skip("git unavailable in this environment")
    calls: list[tuple[str, ...]] = []
    original = mgr._git

    def spy(root, *args):
        calls.append(args)
        return original(root, *args)

    monkeypatch.setattr(mgr, "_git", spy)
    mgr.rollback(ws, ck, helix_owned=True)
    assert ("reset", "--hard", ck.commit) in calls


def test_ownership_flag_defaults_to_helix_owned_and_is_explicit(ws):
    mgr = CheckpointManager()
    mgr.mark_ownership("prj_new", True)
    mgr.mark_ownership("prj_adopted", False)
    assert mgr.is_helix_owned("prj_new") is True
    assert mgr.is_helix_owned("prj_adopted") is False

    from helix.schemas import Project
    adopted = Project(name="A", slug="a", root=".", helix_owned=False)
    assert mgr.is_helix_owned("prj_new", adopted) is False, "the project record wins"


# --------------------------------------------------------------------------- #
# no-git fallback
# --------------------------------------------------------------------------- #
def test_checkpoints_still_work_when_git_is_missing(ws, monkeypatch):
    """Git being absent degrades checkpointing; it never disables it."""
    import helix.checkpoints as cp
    monkeypatch.setattr(cp, "is_git_available", lambda: False)
    mgr = CheckpointManager()
    mgr.enabled = True
    (ws / "index.html").write_text("<p>v1</p>")
    ck = mgr.checkpoint(ws, run_id="run_nogit", label="baseline")
    assert ck.backend == "filesystem"
    assert ck.verified
    (ws / "index.html").write_text("<p>broken</p>")
    result = mgr.rollback(ws, ck)
    assert result.ok and result.verified
    assert (ws / "index.html").read_text() == "<p>v1</p>"


def test_a_broken_git_binary_does_not_raise(ws, monkeypatch):
    """A git that always fails must not take the run down with it."""
    import helix.checkpoints as cp
    monkeypatch.setattr(cp, "is_git_available", lambda: True)
    monkeypatch.setattr(cp, "is_git_repo", lambda root: True)
    mgr = CheckpointManager()
    mgr.enabled = True
    monkeypatch.setattr(mgr, "_git", lambda root, *a: (False, "", "git exploded"))
    (ws / "index.html").write_text("<p>v1</p>")
    ck = mgr.checkpoint(ws, run_id="run_brokengit", label="baseline")
    assert ck.backend == "filesystem"
    assert ck.verified
    result = mgr.rollback(ws, ck)
    assert result.ok and result.verified


def test_history_reports_a_backend_even_without_git(ws, monkeypatch):
    import helix.checkpoints as cp
    monkeypatch.setattr(cp, "is_git_available", lambda: False)
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "a").write_text("1")
    mgr.checkpoint(ws, run_id="run_hist", label="baseline")
    hist = mgr.history(ws)
    assert hist and hist[0]["backend"] == "filesystem"


def test_status_reports_backend_selection(ws):
    mgr = CheckpointManager()
    assert set(mgr.status(ws)) == {"enabled", "git_available", "is_repo", "backend"}


# --------------------------------------------------------------------------- #
# orchestrator integration
# --------------------------------------------------------------------------- #
def test_orchestrator_brackets_a_run_with_checkpoints(tmp_path):
    import asyncio

    from helix.agents import registry
    from helix.agents.base import Agent, AgentContext, AgentResult
    from helix.cancellation import mutations, registry as cancel_registry
    from helix.orchestrator.engine import Orchestrator
    from helix.schemas import Project
    from helix import store

    mutations.clear()
    cancel_registry.release_all()

    class _Done(Agent):
        name = "Quick"
        capability = "repo_intelligence"

        def execute(self, ctx: AgentContext) -> AgentResult:
            ctx.check_cancelled("quick")
            return AgentResult(ok=True, summary="ok", deterministic=True)

    original = registry.AGENTS["repo_intelligence"]
    registry.AGENTS["repo_intelligence"] = _Done()
    root = tmp_path / "cp-project"
    root.mkdir()
    project = Project(name="CP", slug="cp", root=str(root), owner_id="usr_cp")
    store.save_project(project)
    orch = Orchestrator()
    run = orch.create_run(project, "build", [], max_iterations=1, user_id="usr_cp")

    try:
        asyncio.run(asyncio.wait_for(asyncio.create_task(orch._drive(run.id)), 60)
                    if False else _drive(orch, run.id))
    finally:
        registry.AGENTS["repo_intelligence"] = original

    labels = [c["label"] for c in run.workspace_checkpoints]
    assert "baseline" in labels, run.workspace_checkpoints
    assert run.status.value in ("failed", "completed", "cancelled")
    # The baseline is on disk and restorable.
    found = orch.checkpoints.list_for_run(run.id)
    assert found and found[0].label == "baseline"
    assert found[0].verified is True


async def _drive(orch, run_id):
    await orch._drive(run_id)