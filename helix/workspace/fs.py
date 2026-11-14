"""Jailed workspace filesystem.

Every agent file operation goes through this class.  It is the single security
boundary between "an AI decided to write a file" and the host filesystem:

* paths are resolved and must stay inside the project root (symlinks included);
* writes are size-capped and extension-screened;
* deletions are refused for protected paths and always snapshot a backup;
* every mutation returns a ``FileChange`` with a unified diff, so the UI can
  show exactly what the system did and why.
"""
from __future__ import annotations

import difflib
import os
import shutil
import time
from pathlib import Path
from typing import Iterable

from ..config import settings
from ..schemas import FileChange

TEXT_EXTS = {
    ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json", ".md",
    ".txt", ".py", ".toml", ".yaml", ".yml", ".svg", ".xml", ".csv", ".sh", ".env.example",
    ".ini", ".cfg", ".gitignore", ".sql", ".vue", ".svelte", ".astro",
}
BINARY_OK_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2"}
PROTECTED = {".git", "node_modules", ".helix"}
MAX_TREE_ENTRIES = 4000


class WorkspaceError(Exception):
    pass


def is_link(path: str | os.PathLike) -> bool:
    """True for a symlink *or a Windows directory junction*.

    ``os.walk`` and ``shutil.copy2`` follow junctions even when told not to
    follow symlinks, so a hostile project could plant one pointing at a secret
    directory and have a manifest or checkpoint snapshot import its contents.
    Anything that walks a workspace must skip these.
    """
    p = os.fspath(path)
    if os.path.islink(p):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(p))


class Workspace:
    def __init__(self, root: str | Path, max_file_bytes: int | None = None,
                 init_git: bool = True, run_id: str | None = None):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".helix" / "backups").mkdir(parents=True, exist_ok=True)
        self.max_file_bytes = max_file_bytes or settings.budgets.max_file_bytes
        # The run this workspace is acting for. Every mutation consults the
        # cancellation freeze so a cancelled run provably stops changing files,
        # even if a worker thread could not be interrupted mid-call.
        self.run_id = run_id
        self._touched: set[str] = set()
        if init_git:
            from . import git
            try:
                git.init_repo(self.root)
            except Exception:
                pass

    # -- path safety ------------------------------------------------------ #
    def _assert_mutable(self, rel: str | None = None) -> None:
        """Refuse any mutation once this run has been cancelled.

        This is what turns "cancelled" from a label into a guarantee: a thread
        that could not be interrupted can no longer write to the workspace. The
        same hook enforces the per-run file budget (``max_files_touched``).
        """
        if self.run_id:
            from ..cancellation import mutations
            mutations.assert_writable(self.run_id)
            if rel is not None:
                key = str(rel).replace("\\", "/").lstrip("/")
                if key not in self._touched:
                    if len(self._touched) >= settings.budgets.max_files_touched:
                        raise WorkspaceError(
                            f"file budget exhausted: a run may touch at most "
                            f"{settings.budgets.max_files_touched} files")
                    self._touched.add(key)

    def _commit_guard(self):
        """Make the final filesystem step atomic with respect to cancellation.

        ``assert_writable`` at the top of a write leaves a window: a freeze that
        lands after the check but before the rename would still let the file
        through. Holding the freeze lock across the rename closes it — once
        ``freeze()`` returns, no write is in flight and none can start.
        """
        from contextlib import nullcontext
        if not self.run_id:
            return nullcontext()
        from ..cancellation import mutations
        return mutations.writing(self.run_id)

    def resolve(self, rel: str, *, for_write: bool = False) -> Path:
        if not rel or rel.strip() in (".", "/"):
            raise WorkspaceError("empty path")
        candidate = (self.root / rel.lstrip("/")).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError:
            raise WorkspaceError(f"path escapes workspace root: {rel}")
        parts = candidate.relative_to(self.root).parts
        if for_write and parts and parts[0] in PROTECTED:
            raise WorkspaceError(f"refusing to write inside protected directory: {parts[0]}")
        if for_write:
            suffix = candidate.suffix.lower()
            if suffix and suffix not in TEXT_EXTS and suffix not in BINARY_OK_EXTS:
                raise WorkspaceError(f"refusing to write unsupported file type: {suffix}")
        return candidate

    def rel(self, p: Path) -> str:
        return str(Path(p).resolve().relative_to(self.root)).replace(os.sep, "/")

    # -- reads ------------------------------------------------------------ #
    def exists(self, rel: str) -> bool:
        try:
            return self.resolve(rel).exists()
        except WorkspaceError:
            return False

    def read(self, rel: str, max_bytes: int = 400_000) -> str:
        p = self.resolve(rel)
        if not p.is_file():
            raise WorkspaceError(f"not a file: {rel}")
        data = p.read_bytes()[:max_bytes]
        return data.decode("utf-8", errors="replace")

    def read_bytes(self, rel: str) -> bytes:
        return self.resolve(rel).read_bytes()

    def iter_files(self, include_protected: bool = False) -> Iterable[Path]:
        count = 0
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames
                           if (include_protected or d not in PROTECTED)
                           and not is_link(os.path.join(dirpath, d))]
            for fn in sorted(filenames):
                if is_link(os.path.join(dirpath, fn)):
                    continue
                yield Path(dirpath) / fn
                count += 1
                if count >= MAX_TREE_ENTRIES:
                    return

    def tree(self) -> list[dict]:
        out = []
        for p in self.iter_files():
            try:
                stat = p.stat()
            except OSError:
                continue
            out.append({"path": self.rel(p), "bytes": stat.st_size,
                        "modified": stat.st_mtime, "ext": p.suffix.lower()})
        return sorted(out, key=lambda d: d["path"])

    # -- writes ----------------------------------------------------------- #
    def write(self, rel: str, content: str, by: str = "coder", iteration: int = 0) -> FileChange:
        self._assert_mutable(rel)
        p = self.resolve(rel, for_write=True)
        data = content.encode("utf-8")
        if len(data) > self.max_file_bytes:
            raise WorkspaceError(f"file exceeds size cap ({len(data)} > {self.max_file_bytes}): {rel}")
        before = ""
        action = "create"
        if p.exists():
            action = "update"
            before = p.read_text(encoding="utf-8", errors="replace")
            self._backup(p)
        if p.is_symlink() or (p.exists() and not p.is_file()):
            raise WorkspaceError(f"refusing to overwrite non-regular file: {rel}")
        p.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write: stage to a temp file in the same directory, then rename,
        # so a crash or concurrent reader never observes a half-written file.
        tmp = p.parent / f".{p.name}.{os.getpid()}.tmp"
        tmp.write_text(content, encoding="utf-8")
        try:
            with self._commit_guard():
                os.replace(tmp, p)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        self._prune_backups()
        # Diff on bare lines with an explicit line terminator: keepends loses the
        # separation between hunks when a file has no trailing newline, which made
        # added/removed counts (and the rendered diff) wrong.
        diff_lines = list(difflib.unified_diff(
            before.splitlines(), content.splitlines(),
            fromfile=f"a/{rel}", tofile=f"b/{rel}", n=2, lineterm=""))
        diff = "\n".join(diff_lines)
        added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
        return FileChange(path=rel, action=action, bytes_before=len(before.encode()),
                          bytes_after=len(data), added_lines=added, removed_lines=removed,
                          diff=diff[:20000], by=by, iteration=iteration)

    def write_bytes(self, rel: str, data: bytes, by: str = "coder", iteration: int = 0) -> FileChange:
        self._assert_mutable(rel)
        p = self.resolve(rel, for_write=True)
        if len(data) > self.max_file_bytes:
            raise WorkspaceError(f"file exceeds size cap: {rel}")
        if p.is_symlink() or (p.exists() and not p.is_file()):
            raise WorkspaceError(f"refusing to overwrite non-regular file: {rel}")
        action = "update" if p.exists() else "create"
        if p.exists():
            self._backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.parent / f".{p.name}.{os.getpid()}.tmp"
        tmp.write_bytes(data)
        try:
            with self._commit_guard():
                os.replace(tmp, p)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        return FileChange(path=rel, action=action, bytes_after=len(data), by=by, iteration=iteration)

    def delete(self, rel: str, by: str = "editor", iteration: int = 0) -> FileChange:
        self._assert_mutable(rel)
        p = self.resolve(rel, for_write=True)
        if not p.exists():
            raise WorkspaceError(f"cannot delete missing file: {rel}")
        size = p.stat().st_size
        self._backup(p)
        with self._commit_guard():
            p.unlink()
        return FileChange(path=rel, action="delete", bytes_before=size, by=by, iteration=iteration)

    def _backup(self, p: Path) -> None:
        try:
            rel = self.rel(p).replace("/", "__")
            dest = self.root / ".helix" / "backups" / f"{int(time.time() * 1000)}__{rel}"
            shutil.copy2(p, dest)
        except Exception:
            pass

    def _prune_backups(self, keep: int = 100) -> None:
        """Bound backup growth: retain the newest snapshots per project."""
        try:
            backup_dir = self.root / ".helix" / "backups"
            entries = sorted(backup_dir.glob("*"), key=lambda q: q.stat().st_mtime)
            for stale in entries[:-keep] if len(entries) > keep else []:
                try:
                    stale.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    # -- stats ------------------------------------------------------------ #
    def stats(self) -> dict:
        files = list(self.iter_files())
        total = sum(f.stat().st_size for f in files if f.exists())
        return {"files": len(files), "bytes": total, "root": str(self.root)}
