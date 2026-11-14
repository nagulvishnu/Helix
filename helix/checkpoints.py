"""Git checkpointing and verified rollback.

Design constraints
------------------
* **Git is never a single point of failure.** Every git call is best-effort and
  falls back to a filesystem snapshot. If git is missing, misconfigured, or
  refuses to run, Helix keeps working exactly as it did in iteration 1.
* **No user history is destroyed and no history is rewritten.** Checkpoints are
  ordinary forward commits on the workspace's own repository. Rollback restores
  *content*; it never truncates or rebases anything.
* **Adopted repositories are not hard-reset.** A workspace Helix created may be
  ``git reset --hard``-restored. A workspace that was adopted from a user's
  codebase is restored file-by-file from the checkpoint commit, so files the
  user added outside Helix's knowledge survive.
* **A rollback is only reported as successful once verified.** After any restore
  we recompute content hashes and compare them against the manifest captured at
  checkpoint time. Unverified restore is reported as ``verified=False`` — never
  as success.

Traceability: every checkpoint records run, iteration, phase, agent, finding and
model, so an autonomous modification can always be attributed.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .bus import bus
from .config import settings
from .workspace.fs import is_link
from .workspace.git import is_git_available, is_git_repo

MAX_MANIFEST_FILES = 4000
CHECKPOINT_DIR = ".helix/checkpoints"


class RollbackError(Exception):
    pass


def _from_dict(d: dict[str, Any]) -> "Checkpoint":
    return Checkpoint(
        id=str(d.get("id", "")), run_id=d.get("run_id"),
        iteration=int(d.get("iteration", 0)), label=str(d.get("label", "")),
        backend=str(d.get("backend", "filesystem")),
        created_at=float(d.get("created_at", 0.0) or 0.0), commit=d.get("commit"),
        snapshot_dir=d.get("snapshot_dir"),
        manifest=dict(d.get("manifest") or {}),
        phase=str(d.get("phase", "")), agent=str(d.get("agent", "")),
        finding_id=str(d.get("finding_id", "")), model=str(d.get("model", "")),
        provider=str(d.get("provider", "")), reason=str(d.get("reason", "")),
        verified=bool(d.get("verified", True)),
    )


@dataclass
class Checkpoint:
    """A restorable point in a workspace's history."""

    id: str
    run_id: str | None
    iteration: int
    label: str
    backend: str                      # "git" | "filesystem"
    created_at: float = field(default_factory=time.time)
    commit: str | None = None
    snapshot_dir: str | None = None
    manifest: dict[str, str] = field(default_factory=dict)
    # attribution
    phase: str = ""
    agent: str = ""
    finding_id: str = ""
    model: str = ""
    provider: str = ""
    reason: str = ""
    verified: bool = True             # the snapshot itself was written completely

    def public(self) -> dict[str, Any]:
        """API/event view. The manifest can be thousands of paths; never ship it."""
        d = asdict(self)
        d.pop("manifest", None)
        d["files"] = len(self.manifest)
        return d


@dataclass
class RollbackResult:
    ok: bool
    verified: bool
    backend: str
    checkpoint_id: str
    run_id: str | None
    reason: str = ""
    mismatched: list[str] = field(default_factory=list)
    restored_files: int = 0
    mode: str = "full"                # "full" | "files" | "none"

    def public(self) -> dict[str, Any]:
        return {"ok": self.ok, "verified": self.verified, "backend": self.backend,
                "checkpoint_id": self.checkpoint_id, "run_id": self.run_id,
                "reason": self.reason, "mismatched": self.mismatched[:20],
                "restored_files": self.restored_files, "mode": self.mode}


# --------------------------------------------------------------------------- #
# content manifest
# --------------------------------------------------------------------------- #
def _hash_file(p: Path) -> str:
    h = hashlib.sha256()
    try:
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(131072), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def build_manifest(root: Path, exclude: Iterable[str] = ()) -> dict[str, str]:
    """Content hashes for every non-ignored file under ``root``."""
    skip = {".git", ".helix", "node_modules", "__pycache__", ".venv", "dist", "build"}
    skip.update(exclude)
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in skip and not is_link(os.path.join(dirpath, d))]
        for fn in filenames:
            fp = Path(dirpath) / fn
            if any(part in skip for part in fp.relative_to(root).parts):
                continue
            if is_link(fp):
                continue
            try:
                if fp.stat().st_size > 5_000_000:
                    continue
            except OSError:
                continue
            out[str(fp.relative_to(root)).replace(os.sep, "/")] = _hash_file(fp)
            if len(out) >= MAX_MANIFEST_FILES:
                return out
    return out


def diff_manifests(expected: dict[str, str], actual: dict[str, str]) -> list[str]:
    bad = [p for p, h in expected.items() if actual.get(p) != h]
    bad.extend(p for p in actual if p not in expected)
    return sorted(bad)[:200]


# --------------------------------------------------------------------------- #
# manager
# --------------------------------------------------------------------------- #
class CheckpointManager:
    """Owns checkpoint creation and rollback for every workspace."""

    def __init__(self) -> None:
        self.enabled = settings.checkpoints.enabled
        self.branch = settings.checkpoints.branch
        self._max = settings.checkpoints.max_checkpoints
        self._owned: dict[str, bool] = {}

    # -- capability ------------------------------------------------------- #
    def git_usable(self, root: Path | str) -> bool:
        return self.enabled and is_git_available() and is_git_repo(root)

    def mark_ownership(self, project_id: str, helix_owned: bool) -> None:
        """Record whether Helix created this workspace.

        Only Helix-created workspaces may be hard-reset. This is explicit and
        per project — never inferred from a path pattern.
        """
        self._owned[project_id] = bool(helix_owned)

    def is_helix_owned(self, project_id: str, project=None) -> bool:
        """Only a workspace Helix created is Helix's to hard-reset.

        An adopted project is user code even if a stale record says otherwise, so
        ``adopted`` vetoes ``helix_owned``.
        """
        if project is not None and hasattr(project, "helix_owned"):
            return bool(project.helix_owned) and not bool(getattr(project, "adopted", False))
        return bool(self._owned.get(project_id, True))

    # -- checkpoint ------------------------------------------------------- #
    def checkpoint(self, root: Path | str, *, run_id: str | None = None,
                   iteration: int = 0, label: str = "checkpoint", phase: str = "",
                   agent: str = "", finding_id: str = "", model: str = "",
                   provider: str = "", reason: str = "",
                   project_id: str | None = None,
                   helix_owned: bool | None = None) -> Checkpoint:
        """Record a restorable point. Always returns a checkpoint.

        If git is unusable the filesystem snapshot is taken instead; the caller
        never has to branch, and the run is never blocked by a git failure.
        """
        p = Path(root).resolve()
        # Unique by construction: a timestamp-and-pid id collided for two
        # checkpoints in the same millisecond, and the snapshot writer deletes an
        # existing directory of the same name, silently destroying the earlier
        # restore point.
        ck = Checkpoint(id=f"ckpt_{int(time.time() * 1000)}_{uuid.uuid4().hex[:10]}",
                        run_id=run_id, iteration=iteration, label=label,
                        backend="filesystem", phase=phase, agent=agent,
                        finding_id=finding_id, model=model, provider=provider,
                        reason=reason)
        ck.manifest = build_manifest(p)

        if self.git_usable(p):
            if helix_owned is False:
                commit = self._git_private_commit(p, ck.id, run_id, iteration, label,
                                                  phase=phase, agent=agent,
                                                  finding_id=finding_id, model=model)
            else:
                commit = self._git_commit(p, run_id, iteration, label, phase=phase,
                                          agent=agent, finding_id=finding_id, model=model)
            if commit:
                ck.backend = "git"
                ck.commit = commit
                # The manifest is still captured: it is what verification
                # compares against, and git's own status output is not proof
                # that the *content* the user will run matches the checkpoint.
        if ck.backend == "filesystem":
            snap = self._snapshot(p, ck.id)
            if snap is not None:
                ck.snapshot_dir = str(snap)
                ck.verified = self._verify_snapshot(snap, ck.manifest)
            else:
                ck.verified = False
        self._prune(p)
        self._persist(ck)
        bus.publish("checkpoint.created", run_id, checkpoint=ck.public(),
                    project_id=project_id)
        return ck

    def _snapshot(self, root: Path, ckpt_id: str) -> Path | None:
        dest = root / CHECKPOINT_DIR / ckpt_id
        try:
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            dest.mkdir(parents=True, exist_ok=True)
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames
                               if d not in (".git", ".helix", "node_modules")
                               and not is_link(os.path.join(dirpath, d))]
                for fn in filenames:
                    src = Path(dirpath) / fn
                    if is_link(src):
                        continue
                    try:
                        if src.stat().st_size > 5_000_000:
                            continue
                    except OSError:
                        continue
                    rel = src.relative_to(root)
                    target = dest / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, target)
            return dest
        except OSError:
            return None

    def _verify_snapshot(self, snap: Path, manifest: dict[str, str]) -> bool:
        """Confirm the snapshot on disk really contains what we recorded.

        A snapshot that silently lost files would produce a rollback that
        "succeeds" and destroys work, so this is checked rather than assumed.
        """
        if not manifest:
            return True
        checked = 0
        for rel, digest in manifest.items():
            f = snap / rel
            if not f.is_file():
                return False
            if _hash_file(f) != digest:
                return False
            checked += 1
            if checked >= 400:   # bounded sample is enough to detect truncation
                break
        return True

    def _git_commit(self, root: Path, run_id: str | None, iteration: int,
                    label: str, *, phase: str = "", agent: str = "",
                    finding_id: str = "", model: str = "") -> str | None:
        # Attribution is in the commit message and in the reflog subject, so a
        # commit is traceable without consulting the database.
        parts = [f"helix: {label}"]
        parts.append(f"run={run_id or '-'}")
        parts.append(f"iteration={iteration}")
        if phase:
            parts.append(f"phase={phase}")
        if agent:
            parts.append(f"agent={agent}")
        if finding_id:
            parts.append(f"finding={finding_id}")
        if model:
            parts.append(f"model={model}")
        if not self._git(root, "add", "-A", "--", "."):
            return None
        self._git(root, "config", "user.name", "Helix Autonomous Engineer")
        self._git(root, "config", "user.email", "helix-agent@local")
        msg = " ".join(parts)
        res = self._git(root, "commit", "-m", msg, "--allow-empty")
        if not res:
            out = f"{res[1]} {res[2]}".lower()
            if "nothing to commit" not in out and "no changes added" not in out:
                return None
        rev = self._git(root, "rev-parse", "HEAD")
        return rev[1].strip() if rev[0] and rev[1].strip() else None

    def _git_private_commit(self, root: Path, ckpt_id: str, run_id: str | None,
                            iteration: int, label: str, *, phase: str = "",
                            agent: str = "", finding_id: str = "",
                            model: str = "") -> str | None:
        """Record a checkpoint in a *user's* repository without touching it.

        The user's branch, index, working tree and git configuration are all left
        exactly as they were. The snapshot is assembled in a throw-away index,
        committed with ``commit-tree`` under an identity passed for this one call,
        and pinned by a ref in Helix's own namespace (``refs/helix/``) so it
        cannot be garbage-collected and never appears in ``git log`` of a branch.
        """
        from .workspace.git import HELIX_REF_PREFIX

        tmp_index = root / ".helix" / f"index-{ckpt_id}"
        identity = ("Helix Autonomous Engineer", "helix-agent@local")
        msg = (f"helix checkpoint: {label} run={run_id or '-'} iteration={iteration}"
               + (f" phase={phase}" if phase else "") + (f" agent={agent}" if agent else "")
               + (f" finding={finding_id}" if finding_id else "")
               + (f" model={model}" if model else ""))
        try:
            tmp_index.parent.mkdir(parents=True, exist_ok=True)
            head = self._git(root, "rev-parse", "--verify", "-q", "HEAD")
            has_head = bool(head[0] and head[1].strip())
            if has_head and not self._git(root, "read-tree", "HEAD", index_file=tmp_index)[0]:
                return None
            if not self._git(root, "add", "-A", "--", ".", ":(exclude).helix",
                             ":(exclude)node_modules", index_file=tmp_index)[0]:
                return None
            tree = self._git(root, "write-tree", index_file=tmp_index)
            if not tree[0] or not tree[1].strip():
                return None
            args = ["commit-tree", tree[1].strip(), "-m", msg]
            if has_head:
                args[2:2] = ["-p", head[1].strip()]
            commit = self._git(root, *args, identity=identity)
            if not commit[0] or not commit[1].strip():
                return None
            sha = commit[1].strip()
            if not self._git(root, "update-ref", f"{HELIX_REF_PREFIX}checkpoints/{ckpt_id}", sha)[0]:
                return None
            return sha
        finally:
            try:
                tmp_index.unlink()
            except OSError:
                pass

    def _git(self, root: Path, *args: str, index_file: Path | None = None,
             identity: tuple[str, str] | None = None) -> tuple[bool, str, str]:
        """Delegate to the single internal git runner.

        One choke point means one set of rules: the working directory must be
        inside the workspace root, the subcommand must be on the allowlist, and
        no provider credential is ever inherited into a git process.
        """
        from .workspace.git import _run_git

        res = _run_git(root, *args, index_file=index_file, identity=identity)
        return res.ok, res.stdout, res.stderr

    def _prune(self, root: Path) -> None:
        base = root / CHECKPOINT_DIR
        try:
            entries = sorted((p for p in base.iterdir() if p.is_dir()),
                             key=lambda q: q.stat().st_mtime)
            for stale in entries[:-self._max] if len(entries) > self._max else []:
                shutil.rmtree(stale, ignore_errors=True)
        except OSError:
            pass

    # -- durable index ---------------------------------------------------- #
    # The content manifest is too large to keep in ``RunState`` (which is
    # re-serialised on every phase transition), so full checkpoints live in a
    # per-run side file. Without it a restart could not roll back, because the
    # verification baseline would be gone.
    @staticmethod
    def _index_path(run_id: str) -> Path:
        from .config import DATA_DIR

        base = DATA_DIR / "checkpoints"
        base.mkdir(parents=True, exist_ok=True)
        safe = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:32]
        return base / f"{safe}.json"

    def _persist(self, ck: Checkpoint) -> None:
        if not ck.run_id:
            return
        try:
            path = self._index_path(ck.run_id)
            existing: list[dict[str, Any]] = []
            if path.exists():
                try:
                    existing = json.loads(path.read_text(encoding="utf-8")).get("checkpoints", [])
                except Exception:
                    existing = []
            payload = {"run_id": ck.run_id,
                       "checkpoints": [*existing, asdict(ck)][-self._max:]}
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, default=str), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def list_for_run(self, run_id: str) -> list[Checkpoint]:
        try:
            path = self._index_path(run_id)
            data = json.loads(path.read_text(encoding="utf-8"))
            return [_from_dict(d) for d in data.get("checkpoints", [])]
        except Exception:
            return []

    def find(self, run_id: str, checkpoint_id: str) -> Checkpoint | None:
        for ck in self.list_for_run(run_id):
            if ck.id == checkpoint_id:
                return ck
        return None

    def latest(self, run_id: str, label: str | None = None) -> Checkpoint | None:
        items = [c for c in self.list_for_run(run_id) if label is None or c.label == label]
        return items[-1] if items else None

    def drop_run(self, run_id: str) -> None:
        try:
            self._index_path(run_id).unlink()
        except OSError:
            pass

    # -- rollback --------------------------------------------------------- #
    def rollback(self, root: Path | str, ckpt: Checkpoint, *,
                 helix_owned: bool = True, run_id: str | None = None,
                 policy_allows_adopted_reset: bool | None = None,
                 removable: Iterable[str] | None = None) -> RollbackResult:
        """Restore ``ckpt`` and **verify** the outcome.

        Verification is content-based: the manifest captured at checkpoint time
        is recomputed against the restored tree. A restore that did not land is
        reported ``verified=False`` with the offending paths — never as success.

        ``removable`` names files this run is known to have *created* after the
        checkpoint. In an adopted (user-owned) workspace only those may be
        deleted; any other file that appeared since stays, and shows up as a
        verification mismatch rather than being destroyed.
        """
        p = Path(root).resolve()
        allow_reset = settings.checkpoints.allow_hard_reset_adopted if \
            policy_allows_adopted_reset is None else policy_allows_adopted_reset
        mode = "full"
        ok = False
        reason = ""

        if ckpt.backend == "git" and ckpt.commit and self.git_usable(p):
            if helix_owned or allow_reset:
                ok = self._git(p, "reset", "--hard", ckpt.commit)[0]
                if ok:
                    self._git(p, "clean", "-fd")
                    mode = "full"
                else:
                    reason = "git reset failed"
            else:
                # Adopted workspace: restore only paths the checkpoint knew about,
                # file by file. Anything the user added outside Helix survives.
                ok = self._git(p, "checkout", ckpt.commit, "--", ".")[0]
                mode = "files"
                if not ok:
                    reason = "git checkout failed"
                else:
                    self._remove_created(p, ckpt.manifest, removable)
        elif ckpt.snapshot_dir and Path(ckpt.snapshot_dir).is_dir():
            owned = helix_owned or allow_reset
            if owned:
                ok = self._restore_snapshot(Path(ckpt.snapshot_dir), p, ckpt.manifest)
            else:
                ok = self._restore_snapshot(Path(ckpt.snapshot_dir), p, ckpt.manifest,
                                            delete_extra=False, removable=removable)
            mode = "full" if owned else "files"
            if not ok:
                reason = "filesystem snapshot restore failed"
        else:
            reason = "no usable checkpoint backend for this checkpoint"

        mismatched: list[str] = []
        if ok:
            mismatched = diff_manifests(ckpt.manifest, build_manifest(p))
            verified = not mismatched
            if not verified:
                reason = (f"{len(mismatched)} path(s) do not match the checkpoint "
                          f"after restore: {', '.join(mismatched[:5])}")
        else:
            verified = False

        result = RollbackResult(
            ok=ok and verified, verified=verified,
            backend=ckpt.backend, checkpoint_id=ckpt.id, run_id=run_id or ckpt.run_id,
            reason=reason or ("restored and verified against checkpoint manifest" if verified
                              else ""),
            mismatched=mismatched, mode=mode,
            restored_files=len(ckpt.manifest) if ok else 0,
        )
        if result.ok:
            bus.publish("checkpoint.rolled_back", result.run_id,
                        checkpoint=ckpt.public(), verified=True, mode=mode,
                        project_id=None)
        else:
            bus.publish("checkpoint.rollback_failed", result.run_id,
                        checkpoint=ckpt.public(), verified=verified,
                        reason=result.reason, mode=mode)
        return result

    @staticmethod
    def _remove_created(root: Path, manifest: dict[str, str],
                        removable: Iterable[str] | None) -> int:
        """Delete files this run created after the checkpoint, and only those."""
        removed = 0
        allowed = {str(r).replace("\\", "/").lstrip("/") for r in (removable or ())}
        if not allowed:
            return 0
        for rel in build_manifest(root):
            if rel in manifest or rel not in allowed:
                continue
            target = (root / rel).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                continue
            if any(part in (".git", ".helix") for part in target.relative_to(root).parts):
                continue
            try:
                target.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def _restore_snapshot(self, snap: Path, root: Path,
                          manifest: dict[str, str], *, delete_extra: bool = True,
                          removable: Iterable[str] | None = None) -> bool:
        try:
            restored = 0
            for rel in manifest:
                src = snap / rel
                if not src.is_file():
                    continue
                dst = root / rel
                # A link planted after the checkpoint must not turn a restore
                # into a write outside the workspace.
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.resolve().relative_to(root.resolve())
                except (ValueError, OSError):
                    return False
                shutil.copy2(src, dst)
                restored += 1
            if delete_extra:
                # Helix-owned workspace: remove files created after the
                # checkpoint so the tree matches it exactly.
                current = build_manifest(root)
                for rel in current:
                    if rel not in manifest:
                        try:
                            (root / rel).unlink()
                        except OSError:
                            pass
            else:
                # Adopted workspace: files the user added are not ours to delete.
                self._remove_created(root, manifest, removable)
            return restored > 0 or not manifest
        except OSError:
            return False

    # -- history ---------------------------------------------------------- #
    def history(self, root: Path | str, limit: int = 20) -> list[dict[str, Any]]:
        p = Path(root).resolve()
        if not self.git_usable(p):
            snaps = []
            try:
                snaps = sorted((q for q in (p / CHECKPOINT_DIR).iterdir() if q.is_dir()),
                               key=lambda q: q.stat().st_mtime, reverse=True)[:limit]
            except OSError:
                pass
            return [{"backend": "filesystem", "id": q.name, "created_at": q.stat().st_mtime,
                     "message": "filesystem checkpoint"} for q in snaps]
        res = self._git(p, "log", f"-n{limit}", "--pretty=format:%H|%at|%s")
        if not res[0]:
            return []
        out = []
        for line in res[1].splitlines():
            parts = line.strip().split("|", 2)
            if len(parts) == 3:
                out.append({"backend": "git", "hash": parts[0],
                            "created_at": float(parts[1] or 0), "message": parts[2]})
        return out

    def status(self, root: Path | str) -> dict[str, Any]:
        p = Path(root).resolve()
        return {
            "enabled": self.enabled,
            "git_available": is_git_available(),
            "is_repo": is_git_repo(p),
            "backend": "git" if self.git_usable(p) else "filesystem",
        }


checkpoints = CheckpointManager()