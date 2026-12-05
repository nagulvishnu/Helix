"""Git integration for autonomous revision control and safe rollbacks.

Enables commit-per-iteration checkpoints, workspace status inspection, unified diffs,
and deterministic rollback if an autonomous repair introduces regressions.
Never destroys preexisting user git history.

Why a dedicated runner
----------------------
These are Helix's *own* maintenance operations on a workspace Helix controls, not
commands an agent asked for. Running them through the agent command allowlist was
both wrong (git was being filtered by a policy designed for untrusted argv) and
accidentally coupled: the allowlist requires the working directory to be inside
``WORKSPACES_DIR``, so git silently failed for any other path.

The runner below is *stricter* than the agent allowlist, not looser:

* the working directory must resolve inside the configured workspace root;
* only an explicit set of git subcommands may be invoked;
* argv is always a list, never a shell string;
* every invocation is time-boxed and runs with a sanitised environment.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ..config import WORKSPACES_DIR, settings

#: Git subcommands Helix is allowed to run inside a workspace. Anything not
#: listed is refused — including ``git config --global`` and ``git remote``.
ALLOWED_SUBCOMMANDS = {
    "init", "add", "commit", "status", "diff", "log", "rev-parse", "show",
    "checkout", "reset", "clean", "config", "branch", "ls-files", "stash",
    # Plumbing used to record a checkpoint in a *user's* repository without
    # touching their branch, index, working tree or configuration.
    "read-tree", "write-tree", "commit-tree", "update-ref", "cat-file",
}

#: Flags that would escape the workspace or touch global/remote state.
FORBIDDEN_FLAGS = {"--global", "--system", "--exec", "--upload-pack", "--receive-pack"}

#: The only ref namespace Helix may write with ``update-ref``.
HELIX_REF_PREFIX = "refs/helix/"

GIT_TIMEOUT_S = 45


def is_git_available() -> bool:
    return bool(shutil.which("git"))


def is_git_repo(root: Path | str) -> bool:
    p = Path(root).resolve()
    return (p / ".git").is_dir()


def _within_workspaces(root: Path) -> bool:
    try:
        root.resolve().relative_to(WORKSPACES_DIR.resolve())
        return True
    except ValueError:
        return False
    except Exception:
        return False


def _run_git(root: Path | str, *args: str, index_file: Path | str | None = None,
             identity: tuple[str, str] | None = None) -> "GitResult":
    """Run one allow-listed git command inside a workspace.

    ``index_file`` points git at a *temporary* index (``GIT_INDEX_FILE``) so a
    checkpoint can be assembled without touching the repository's real index;
    it must live inside the workspace's ``.helix`` directory. ``identity`` is
    injected as ``-c user.name/user.email`` for this one invocation and never
    written to the repository configuration.
    """
    p = Path(root).resolve()
    if not _within_workspaces(p):
        return GitResult(ok=False, stdout="", stderr=(
            f"refusing to run git outside the workspace root: {p}"), exit_code=126)
    if not args or args[0] not in ALLOWED_SUBCOMMANDS:
        return GitResult(ok=False, stdout="", stderr=(
            f"git subcommand not permitted: {args[0] if args else '<none>'}"), exit_code=126)
    if any(a in FORBIDDEN_FLAGS for a in args):
        return GitResult(ok=False, stdout="", stderr="refusing git flag that escapes the workspace",
                         exit_code=126)
    if args[0] == "update-ref":
        refs = [a for a in args[1:] if not a.startswith("-")]
        if not refs or not refs[0].startswith(HELIX_REF_PREFIX):
            return GitResult(ok=False, stdout="", stderr=(
                f"update-ref is limited to {HELIX_REF_PREFIX}*"), exit_code=126)
    # Minimal environment: never inherit provider credentials into git.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME",
                                       "LANG", "LC_ALL", "GIT_TERMINAL_PROMPT")
           if k in os.environ}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("HOME", str(p))
    # Helix's own git calls must not execute anything the repository (or the
    # operator's global config) supplies: no hooks, no fsmonitor command, and
    # no global/system config (which could set either). See BUG-041.
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if index_file is not None:
        idx = Path(index_file).resolve()
        try:
            idx.relative_to((p / ".helix").resolve())
        except ValueError:
            return GitResult(ok=False, stdout="", stderr=(
                "a temporary git index must live inside the workspace .helix directory"),
                exit_code=126)
        env["GIT_INDEX_FILE"] = str(idx)
    prefix: list[str] = ["-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false"]
    if identity is not None:
        prefix += ["-c", f"user.name={identity[0]}", "-c", f"user.email={identity[1]}"]
    try:
        proc = subprocess.run(["git", *prefix, *args], cwd=str(p), capture_output=True,
                              text=True, timeout=GIT_TIMEOUT_S, env=env, shell=False,
                              errors="replace")
        return GitResult(ok=proc.returncode == 0, stdout=proc.stdout or "",
                         stderr=proc.stderr or "", exit_code=proc.returncode)
    except subprocess.TimeoutExpired:
        return GitResult(ok=False, stdout="", stderr=f"git timed out after {GIT_TIMEOUT_S}s",
                         exit_code=124)
    except (OSError, subprocess.SubprocessError) as exc:
        return GitResult(ok=False, stdout="", stderr=f"{type(exc).__name__}: {exc}",
                         exit_code=127)


class GitResult:
    __slots__ = ("ok", "stdout", "stderr", "exit_code")

    def __init__(self, ok: bool, stdout: str, stderr: str, exit_code: int) -> None:
        self.ok = ok
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code


def init_repo(root: Path | str, initial_branch: str = settings.checkpoints.branch) -> bool:
    """Initialize a git repository if not already present."""
    p = Path(root).resolve()
    if is_git_repo(p):
        return True
    if not is_git_available():
        return False
    res = _run_git(p, "init", "-b", initial_branch)
    if not res.ok:
        # Fallback for older git without -b
        res = _run_git(p, "init")
    if res.ok:
        # Configure a repo-local committer identity so commits never fail on a
        # missing global config. Repo-local only: --global is refused.
        _run_git(p, "config", "user.name", "Helix Autonomous Engineer")
        _run_git(p, "config", "user.email", "helix-agent@local")
        # Ensure .helix is ignored in git
        gitignore = p / ".gitignore"
        existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
        if ".helix" not in existing:
            with gitignore.open("a", encoding="utf-8") as f:
                if existing and not existing.endswith("\n"):
                    f.write("\n")
                f.write(".helix/\nnode_modules/\n__pycache__/\n*.pyc\n")
    return res.ok


def git_status(root: Path | str) -> dict[str, Any]:
    """Inspect working tree status."""
    p = Path(root).resolve()
    if not is_git_repo(p) or not is_git_available():
        return {"is_repo": False, "clean": True, "branch": None, "modified": [], "untracked": []}

    res = _run_git(p, "status", "--porcelain", "-b")
    if not res.ok:
        return {"is_repo": True, "clean": True, "branch": None, "modified": [], "untracked": [], "error": res.stderr}

    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    branch = "unknown"
    modified: list[str] = []
    untracked: list[str] = []

    for ln in lines:
        if ln.startswith("##"):
            branch = ln[2:].strip().split("...")[0].strip()
            continue
        status_code = ln[:2]
        file_path = ln[3:].strip()
        if status_code.startswith("?") or status_code.endswith("?"):
            untracked.append(file_path)
        else:
            modified.append(file_path)

    return {
        "is_repo": True,
        "clean": len(modified) == 0 and len(untracked) == 0,
        "branch": branch,
        "modified": modified,
        "untracked": untracked,
    }


def git_commit(root: Path | str, message: str, iteration: int = 0) -> str | None:
    """Stage all tracked and untracked changes and create a commit checkpoint."""
    p = Path(root).resolve()
    if not is_git_repo(p) or not is_git_available():
        return None

    # Stage changes
    _run_git(p, "add", "-A", "--", ".")
    commit_msg = f"[iter {iteration}] {message}".strip()
    res = _run_git(p, "commit", "-m", commit_msg)
    if not res.ok and "nothing to commit" not in res.stdout.lower() and "nothing to commit" not in res.stderr.lower():
        return None

    # Get latest commit sha
    rev = _run_git(p, "rev-parse", "HEAD")
    return rev.stdout.strip() if rev.ok else None


def git_diff(root: Path | str, ref: str = "HEAD") -> str:
    """Return unified diff relative to ref or working directory."""
    p = Path(root).resolve()
    if not is_git_repo(p) or not is_git_available():
        return ""
    res = _run_git(p, "diff", ref)
    return res.stdout if res.ok else ""


def git_log(root: Path | str, limit: int = 15) -> list[dict[str, str]]:
    """Return commit log history."""
    p = Path(root).resolve()
    if not is_git_repo(p) or not is_git_available():
        return []
    res = _run_git(p, "log", f"-n{limit}", "--pretty=format:%H|%an|%at|%s")
    if not res.ok:
        return []
    commits = []
    for ln in res.stdout.splitlines():
        parts = ln.strip().split("|", 3)
        if len(parts) == 4:
            commits.append({
                "hash": parts[0],
                "author": parts[1],
                "timestamp": parts[2],
                "message": parts[3],
            })
    return commits


def git_rollback(root: Path | str, commit_or_tag: str) -> bool:
    """Rollback working tree to a given checkpoint."""
    p = Path(root).resolve()
    if not is_git_repo(p) or not is_git_available():
        return False
    # Hard reset working directory to the target ref
    res = _run_git(p, "reset", "--hard", commit_or_tag)
    if res.ok:
        # Also clean untracked files generated after checkpoint
        _run_git(p, "clean", "-fd")
        return True
    return False
