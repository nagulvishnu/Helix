"""Rollback and checkpoint safety against real repositories and real restarts."""
from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.checkpoints import CheckpointManager
from helix.config import WORKSPACES_DIR, settings
from helix.identity import token_store
from helix.orchestrator.engine import Orchestrator
from helix.schemas import Project, RunState, RunStatus
from helix.workspace.git import is_git_available

git_required = pytest.mark.skipif(not is_git_available(), reason="git is not installed")


@pytest.fixture
def ws():
    root = WORKSPACES_DIR / f"rbs-{uuid.uuid4().hex[:10]}"
    root.mkdir(parents=True, exist_ok=True)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _git(root: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    return out.stdout.strip()


def _user_repo(root: Path) -> None:
    """A repository that belongs to a user, with history and a dirty tree."""
    _git(root, "init", "-q", "-b", "trunk")
    _git(root, "config", "user.name", "Real User")
    _git(root, "config", "user.email", "real@example.com")
    (root / "app.py").write_text("print('v1')\n")
    (root / "notes.md").write_text("mine\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "user commit one")
    (root / "app.py").write_text("print('v2 uncommitted')\n")      # dirty
    (root / "scratch.txt").write_text("untracked user file\n")     # untracked


# --------------------------------------------------------------------------- #
# ids
# --------------------------------------------------------------------------- #
def test_checkpoint_ids_never_collide_even_in_a_tight_loop(ws):
    """Same-millisecond checkpoints used to share an id and a snapshot directory,
    and the writer deleted the existing directory — destroying the earlier restore point."""
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "a.txt").write_text("1")
    cks = [mgr.checkpoint(ws, run_id="run_ids", iteration=i, label=f"c{i}") for i in range(40)]
    assert len({c.id for c in cks}) == 40
    assert len({c.snapshot_dir for c in cks}) == 40
    assert all(Path(c.snapshot_dir, "a.txt").is_file() for c in cks), \
        "an earlier snapshot was destroyed by a later one"


# --------------------------------------------------------------------------- #
# a user's repository is left exactly as found
# --------------------------------------------------------------------------- #
@git_required
def test_checkpointing_an_adopted_repository_does_not_touch_it(ws):
    _user_repo(ws)
    head_before = _git(ws, "rev-parse", "HEAD")
    branch_before = _git(ws, "rev-parse", "--abbrev-ref", "HEAD")
    status_before = _git(ws, "status", "--porcelain")
    index_before = _git(ws, "ls-files", "--stage")
    config_before = (ws / ".git" / "config").read_text()
    app_before = (ws / "app.py").read_text()

    mgr = CheckpointManager()
    mgr.enabled = True
    ck = mgr.checkpoint(ws, run_id="run_adopt", label="baseline", helix_owned=False)

    assert ck.backend == "git" and ck.commit
    assert _git(ws, "rev-parse", "HEAD") == head_before, "the user's branch moved"
    assert _git(ws, "rev-parse", "--abbrev-ref", "HEAD") == branch_before
    assert _git(ws, "status", "--porcelain") == status_before, "the user's working state changed"
    assert _git(ws, "ls-files", "--stage") == index_before, "the user's index changed"
    assert (ws / ".git" / "config").read_text() == config_before, \
        "git configuration was written into the user's repository"
    assert "user commit one" in _git(ws, "log", "--oneline", "trunk")
    assert len(_git(ws, "log", "--oneline", "trunk").splitlines()) == 1, \
        "a checkpoint commit landed on the user's branch"
    assert (ws / "app.py").read_text() == app_before
    # The checkpoint is real and pinned in Helix's own ref namespace.
    refs = _git(ws, "for-each-ref", "refs/helix/")
    assert ck.commit in refs
    # ...and it contains the user's *uncommitted* work, not just HEAD.
    assert "v2 uncommitted" in _git(ws, "show", f"{ck.commit}:app.py")
    assert "untracked user file" in _git(ws, "show", f"{ck.commit}:scratch.txt")


@git_required
def test_rollback_in_an_adopted_repository_restores_content_and_spares_user_files(ws):
    _user_repo(ws)
    mgr = CheckpointManager()
    mgr.enabled = True
    ck = mgr.checkpoint(ws, run_id="run_adopt2", label="pre-repair", helix_owned=False)
    assert ck.backend == "git"

    # The run damages a file and creates one; the user independently adds a file.
    (ws / "app.py").write_text("BROKEN BY A REPAIR\n")
    (ws / "helix_generated.js").write_text("created by the run")
    (ws / "user_added_later.txt").write_text("the user wrote this meanwhile")

    result = mgr.rollback(ws, ck, helix_owned=False, run_id="run_adopt2",
                          removable=["helix_generated.js"])
    assert (ws / "app.py").read_text() == "print('v2 uncommitted')\n"
    assert not (ws / "helix_generated.js").exists(), "the run's own file should be removed"
    assert (ws / "user_added_later.txt").exists(), "a user's file must never be deleted"
    # The user's file makes the tree differ from the checkpoint: reported, not hidden.
    assert result.mode == "files"
    assert result.verified is False
    assert "user_added_later.txt" in result.mismatched
    assert result.ok is False
    # History untouched.
    assert len(_git(ws, "log", "--oneline", "trunk").splitlines()) == 1


def test_filesystem_rollback_of_an_adopted_workspace_spares_user_files(ws):
    mgr = CheckpointManager()
    mgr.enabled = False
    (ws / "index.html").write_text("good")
    ck = mgr.checkpoint(ws, run_id="run_fs_adopt", label="pre-repair")
    (ws / "index.html").write_text("broken")
    (ws / "gen.js").write_text("run created")
    (ws / "mine.txt").write_text("user created")
    result = mgr.rollback(ws, ck, helix_owned=False, removable=["gen.js"])
    assert (ws / "index.html").read_text() == "good"
    assert not (ws / "gen.js").exists()
    assert (ws / "mine.txt").exists()
    assert result.verified is False and "mine.txt" in result.mismatched


@git_required
def test_an_unusual_project_record_cannot_make_an_adopted_repo_resettable():
    """``adopted`` vetoes ``helix_owned``: a stale record must not enable reset --hard."""
    mgr = CheckpointManager()
    p = Project(name="a", slug="a", root=".", adopted=True, helix_owned=True)
    assert mgr.is_helix_owned(p.id, p) is False
    q = Project(name="b", slug="b", root=".", adopted=False, helix_owned=True)
    assert mgr.is_helix_owned(q.id, q) is True


def test_git_plumbing_is_confined_to_helix_refs_and_workspace_indexes(ws):
    from helix.workspace.git import _run_git

    refused = _run_git(ws, "update-ref", "refs/heads/trunk", "HEAD")
    assert refused.ok is False and refused.exit_code == 126
    refused = _run_git(ws, "update-ref", "-d", "refs/heads/trunk")
    assert refused.exit_code == 126
    elsewhere = _run_git(ws, "read-tree", "HEAD", index_file=ws.parent / "outside-index")
    assert elsewhere.exit_code == 126


# --------------------------------------------------------------------------- #
# rollback through the orchestrator and the API
# --------------------------------------------------------------------------- #
def _finished_run_with_checkpoint(owner="usr_alice"):
    root = WORKSPACES_DIR / f"rbs-api-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True)
    (root / "index.html").write_text("<p>verified</p>")
    project = Project(name="api-rb", slug=root.name, root=str(root), owner_id=owner)
    store.save_project(project)
    run = RunState(project_id=project.id, request="x", owner_id=owner,
                   status=RunStatus.COMPLETED)
    store.save_run(run)
    mgr = Orchestrator().checkpoints
    ck = mgr.checkpoint(root, run_id=run.id, label="verified", project_id=project.id)
    (root / "index.html").write_text("<p>drifted</p>")
    return project, run, ck, root


def test_rollback_works_after_a_restart_without_in_memory_context():
    """The durable checkpoint index must be enough: no live context, no old process."""
    project, run, ck, root = _finished_run_with_checkpoint()
    fresh = Orchestrator()                   # a restarted process: empty contexts
    assert run.id not in fresh.contexts
    result = fresh.rollback_to(run, ck.id, reason="after restart")
    assert result.ok and result.verified, result.reason
    assert (root / "index.html").read_text() == "<p>verified</p>"
    # The finished run's verdict no longer describes the tree it now sits on.
    assert run.workspace_diverged is True
    assert any("UNVERIFIED" in n for n in run.notes)
    shutil.rmtree(root, ignore_errors=True)


def test_rollback_of_an_unknown_checkpoint_reports_failure_not_success():
    project, run, ck, root = _finished_run_with_checkpoint()
    result = Orchestrator().rollback_to(run, "ckpt_does_not_exist")
    assert result.ok is False and result.verified is False
    assert (root / "index.html").read_text() == "<p>drifted</p>"
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _tok(user, roles=("developer",)):
    return token_store.mint(user, label=user, roles=tuple(roles))[0]


def test_rollback_endpoint_enforces_ownership_and_reports_verified_outcome(client, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    project, run, ck, root = _finished_run_with_checkpoint("usr_alice")
    alice, mallory = _tok("usr_alice"), _tok("usr_mallory")

    denied = client.post(f"/api/runs/{run.id}/rollback/{ck.id}", json={},
                         headers={"x-helix-token": mallory})
    assert denied.status_code == 404
    assert (root / "index.html").read_text() == "<p>drifted</p>", "a stranger rolled it back"

    ok = client.post(f"/api/runs/{run.id}/rollback/{ck.id}", json={"reason": "operator"},
                     headers={"x-helix-token": alice})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["ok"] is True and body["verified"] is True
    assert (root / "index.html").read_text() == "<p>verified</p>"
    shutil.rmtree(root, ignore_errors=True)


def test_rollback_endpoint_refuses_while_a_run_is_active_on_the_project(client, monkeypatch):
    from helix.orchestrator.engine import orchestrator

    monkeypatch.setattr(settings.auth, "mode", "token")
    project, run, ck, root = _finished_run_with_checkpoint("usr_alice")
    alice = _tok("usr_alice")
    live = RunState(project_id=project.id, request="live", owner_id="usr_alice",
                    status=RunStatus.RUNNING)
    orchestrator.runs[live.id] = live
    orchestrator.contexts[live.id] = object()      # type: ignore[assignment]
    try:
        res = client.post(f"/api/runs/{run.id}/rollback/{ck.id}", json={},
                          headers={"x-helix-token": alice})
        assert res.status_code == 409
        assert (root / "index.html").read_text() == "<p>drifted</p>"
    finally:
        orchestrator.runs.pop(live.id, None)
        orchestrator.contexts.pop(live.id, None)
    shutil.rmtree(root, ignore_errors=True)


def test_rollback_endpoint_refuses_a_cancelled_run(client, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    project, run, ck, root = _finished_run_with_checkpoint("usr_alice")
    run.status = RunStatus.CANCELLED
    store.save_run(run)
    res = client.post(f"/api/runs/{run.id}/rollback/{ck.id}", json={},
                      headers={"x-helix-token": _tok("usr_alice")})
    assert res.status_code == 409
    shutil.rmtree(root, ignore_errors=True)
