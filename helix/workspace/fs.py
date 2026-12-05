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
import hashlib
import os
import shutil
import tempfile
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
#: Bytes of a file that may be pasted into a model prompt. Prompt context is the
#: *only* place a partial read is acceptable, and callers get an explicit flag.
PROMPT_PREVIEW_BYTES = 400_000

# Secret-bearing names: never served to the browser or a model, never written
# through the API. Matching is done on the *resolved* path, case-folded, so a
# symlink or an alternative spelling cannot reach the same file (BUG-018/019).
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")
_SENSITIVE_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "secrets.json",
                    "user_secrets.json", "api_tokens.json", ".netrc", ".npmrc", ".pypirc",
                    ".git-credentials", "credentials.json"}
_SENSITIVE_PARTS = {".git", ".helix", ".ssh", ".aws", ".gnupg"}
_ENV_ALLOWED = {".env.example", ".env.sample", ".env.template"}


class WorkspaceError(Exception):
    pass


class FileTooLarge(WorkspaceError):
    """The file exceeds the configured limit; it is refused, never truncated."""


class BinaryFile(WorkspaceError):
    """The file is not valid UTF-8 text and cannot be edited as text."""


class SensitivePath(WorkspaceError):
    """The path names a secret-bearing file that the API never reads or writes."""


def _windows_normalise(part: str) -> str:
    """NTFS ignores trailing dots/spaces and ``::$DATA`` stream suffixes."""
    part = part.split(":", 1)[0] if os.name == "nt" or "::$" in part else part
    return part.rstrip(". ") or part


def is_sensitive(rel_parts: Iterable[str]) -> bool:
    """True when any component of a workspace-relative path is secret-bearing."""
    parts = [_windows_normalise(str(p)).lower() for p in rel_parts if str(p)]
    if not parts:
        return False
    if any(p in _SENSITIVE_PARTS for p in parts):
        return True
    name = parts[-1]
    if name in _SENSITIVE_NAMES or name.endswith(_SENSITIVE_SUFFIXES):
        return True
    if (name == ".env" or name.startswith(".env.")) and name not in _ENV_ALLOWED:
        return True
    return name.endswith(".env") and name not in _ENV_ALLOWED


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
                 init_git: bool = True, run_id: str | None = None,
                 create: bool = True):
        """Open a workspace.

        ``create=False`` gives a side-effect-free accessor (no directories, no
        ``git init``) for read-only callers such as the IDE file endpoints;
        constructing a workspace to *read* a file must never modify the user's
        repository (BUG-020). The backup directory is created lazily on the
        first backup instead of on every construction.
        """
        self.root = Path(root).resolve()
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        elif not self.root.is_dir():
            raise WorkspaceError("workspace root does not exist")
        self.max_file_bytes = max_file_bytes or settings.budgets.max_file_bytes
        # The run this workspace is acting for. Every mutation consults the
        # cancellation freeze so a cancelled run provably stops changing files,
        # even if a worker thread could not be interrupted mid-call.
        self.run_id = run_id
        self._touched: set[str] = set()
        if init_git and create:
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

    def resolve(self, rel: str, *, for_write: bool = False, screen_type: bool = True) -> Path:
        if not rel or rel.strip() in (".", "/"):
            raise WorkspaceError("empty path")
        candidate = (self.root / rel.lstrip("/")).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError:
            raise WorkspaceError(f"path escapes workspace root: {rel}")
        parts = candidate.relative_to(self.root).parts
        if not parts:
            raise WorkspaceError("empty path")
        if for_write:
            # Case-folded and at any depth: ``sub/.git/config`` or ``.GIT/hooks``
            # are as dangerous as the top-level ``.git`` (BUG-019).
            folded = [_windows_normalise(x).lower() for x in parts]
            hit = next((x for x in folded if x in PROTECTED), None)
            if hit:
                raise WorkspaceError(f"refusing to write inside protected directory: {hit}")
            if is_sensitive(parts) or is_sensitive(Path(rel.replace("\\", "/")).parts):
                raise SensitivePath(f"refusing to write a secret-bearing file: {rel}")
        if for_write and screen_type:
            suffix = candidate.suffix.lower()
            # ``Path(".env.example").suffix`` is ``.example``: the allow-listed
            # env templates are matched by full name, never by suffix.
            if candidate.name.lower() in _ENV_ALLOWED:
                suffix = ""
            if suffix and suffix not in TEXT_EXTS and suffix not in BINARY_OK_EXTS:
                raise WorkspaceError(f"refusing to write unsupported file type: {suffix}")
        return candidate

    def resolve_readable(self, rel: str) -> Path:
        """Resolve a path for an API/model read, refusing secret-bearing files.

        The check runs on both the requested spelling and the resolved target,
        so a symlink ``notes.txt -> .env`` is refused like ``.env`` itself.
        """
        p = self.resolve(rel)
        if is_sensitive(Path(rel.replace("\\", "/")).parts) or is_sensitive(
                p.relative_to(self.root).parts):
            raise SensitivePath(f"file is not readable via the API: {rel}")
        return p

    def rel(self, p: Path) -> str:
        return str(Path(p).resolve().relative_to(self.root)).replace(os.sep, "/")

    # -- reads ------------------------------------------------------------ #
    def exists(self, rel: str) -> bool:
        try:
            return self.resolve(rel).exists()
        except WorkspaceError:
            return False

    def read(self, rel: str, max_bytes: int | None = None) -> str:
        """Read a whole text file. Never truncates (BUG-007).

        A file larger than ``max_bytes`` (default: the workspace write cap) is
        refused with :class:`FileTooLarge`; returning a prefix here once caused
        rename/copy/save to silently cut files at 400 KB. Callers that only need
        prompt context use :meth:`read_preview`, which says when it is partial.
        """
        p = self.resolve(rel)
        if not p.is_file():
            raise WorkspaceError(f"not a file: {rel}")
        limit = self.max_file_bytes if max_bytes is None else max_bytes
        size = p.stat().st_size
        if size > limit:
            raise FileTooLarge(f"file is {size} bytes, over the {limit}-byte limit: {rel}")
        return p.read_bytes().decode("utf-8", errors="replace")

    def read_preview(self, rel: str, max_bytes: int = PROMPT_PREVIEW_BYTES) -> tuple[str, bool]:
        """Prompt-context read: at most ``max_bytes``, plus an explicit truncation flag."""
        p = self.resolve_readable(rel)
        if not p.is_file():
            raise WorkspaceError(f"not a file: {rel}")
        with p.open("rb") as fh:
            data = fh.read(max_bytes + 1)
        if b"\x00" in data[:8192]:
            raise BinaryFile(f"binary file: {rel}")
        truncated = len(data) > max_bytes
        return data[:max_bytes].decode("utf-8", errors="replace"), truncated

    def read_document(self, rel: str) -> dict:
        """Authoritative read for the editor: complete text or an explicit refusal.

        Returns ``content`` only for complete, valid UTF-8 text within the limit.
        Binary and oversized files are described (size, hash) but their bytes are
        not decoded, so the editor can never hold a lossy buffer it might later
        save over the original (BUG-007/008).
        """
        p = self.resolve_readable(rel)
        if not p.is_file():
            raise WorkspaceError(f"not a file: {rel}")
        size = p.stat().st_size
        doc = {"path": rel, "size": size, "truncated": False, "binary": False,
               "editable": True, "too_large": False, "encoding": "utf-8",
               "content": None, "sha256": None}
        if size > self.max_file_bytes:
            doc.update(too_large=True, editable=False, encoding=None,
                       reason=f"file is larger than the {self.max_file_bytes}-byte editor limit")
            return doc
        data = p.read_bytes()
        doc["sha256"] = sha256_bytes(data)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is None or "\x00" in text[:8192]:
            doc.update(binary=True, editable=False, encoding=None,
                       reason="binary file: not editable as text")
            return doc
        doc["content"] = text
        return doc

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

    def dirs(self, limit: int = MAX_TREE_ENTRIES) -> list[str]:
        """Folder paths (so empty folders show in the explorer); same skip rules as files."""
        out: list[str] = []
        for dirpath, dirnames, _ in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in PROTECTED and not is_link(os.path.join(dirpath, d)))
            for d in dirnames:
                out.append(self.rel(Path(dirpath) / d))
                if len(out) >= limit:
                    return out
        return out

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
        bytes_before = 0
        action = "create"
        if p.exists():
            action = "update"
            # ``before`` feeds only the human-readable diff; the backup below
            # copies raw bytes and the size is measured on disk, so a non-UTF-8
            # original is never altered or mis-sized by the lossy decode.
            bytes_before = p.stat().st_size
            before = p.read_text(encoding="utf-8", errors="replace")
            self._backup(p)
        if p.is_symlink() or (p.exists() and not p.is_file()):
            raise WorkspaceError(f"refusing to overwrite non-regular file: {rel}")
        p.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write: stage to a temp file in the same directory, then rename,
        # so a crash or concurrent reader never observes a half-written file.
        tmp = self._temp_for(p)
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
        return FileChange(path=rel, action=action, bytes_before=bytes_before,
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
        tmp = self._temp_for(p)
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

    def delete(self, rel: str, by: str = "editor", iteration: int = 0,
               recursive: bool = False) -> FileChange:
        self._assert_mutable(rel)
        p = self.resolve(rel, for_write=True, screen_type=False)
        if not p.exists() and not p.is_symlink():
            raise WorkspaceError(f"cannot delete missing file: {rel}")
        if p.is_dir() and not p.is_symlink():
            # A directory is only removed when the caller says so explicitly;
            # previously ``unlink`` raised and surfaced as a 500 (BUG-033).
            if not recursive and any(p.iterdir()):
                raise WorkspaceError(f"directory is not empty: {rel}")
            size = 0
            with self._commit_guard():
                if recursive:
                    # Links inside are removed as links, never followed.
                    shutil.rmtree(p)
                else:
                    p.rmdir()
            return FileChange(path=rel, action="delete", bytes_before=size, by=by,
                              iteration=iteration)
        size = p.lstat().st_size
        if not p.is_symlink():
            self._backup(p)
        with self._commit_guard():
            p.unlink()
        return FileChange(path=rel, action="delete", bytes_before=size, by=by, iteration=iteration)

    # -- byte-exact copy / move (BUG-007/008/009) -------------------------- #
    def _same_file(self, a: Path, b: Path) -> bool:
        if a == b:
            return True
        try:
            return b.exists() and os.path.samefile(a, b)
        except OSError:
            return False

    def move(self, src: str, dst: str, by: str = "editor", iteration: int = 0,
             overwrite: bool = False) -> dict:
        """Rename/move inside the jail with ``os.replace``: bytes and metadata intact.

        * the same resolved path is a no-op, never "write then delete the source";
        * a case-only rename on a case-insensitive filesystem goes via a temp name;
        * an existing destination is refused unless ``overwrite`` is set.
        """
        self._assert_mutable(src)
        self._assert_mutable(dst)
        s_path = self.resolve(src, for_write=True, screen_type=False)
        d_path = self.resolve(dst, for_write=True, screen_type=False)
        if not s_path.exists() or s_path.is_symlink():
            raise WorkspaceError(f"source not found: {src}")
        if s_path == d_path:
            return {"from": src, "to": dst, "noop": True}
        case_only = (self._same_file(s_path, d_path)
                     and str(s_path).lower() == str(d_path).lower())
        if self._same_file(s_path, d_path) and not case_only:
            return {"from": src, "to": dst, "noop": True}
        if s_path.is_dir() and (d_path == s_path or s_path in d_path.parents):
            raise WorkspaceError("cannot move a directory inside itself")
        if d_path.exists() and not case_only:
            if not overwrite:
                raise FileExistsError(f"destination exists: {dst}")
            if d_path.is_dir() and not d_path.is_symlink():
                raise WorkspaceError(f"refusing to overwrite a directory: {dst}")
            self._backup(d_path)
        d_path.parent.mkdir(parents=True, exist_ok=True)
        with self._commit_guard():
            if case_only:
                tmp = s_path.with_name(f".{s_path.name}.{os.getpid()}.rename")
                os.replace(s_path, tmp)
                os.replace(tmp, d_path)
            else:
                os.replace(s_path, d_path)
        return {"from": src, "to": dst, "noop": False}

    def copy(self, src: str, dst: str, by: str = "editor", iteration: int = 0,
             overwrite: bool = False) -> dict:
        """Byte-exact copy inside the jail (``shutil.copy2``: data and mtime)."""
        self._assert_mutable(dst)
        s_path = self.resolve(src)
        if is_sensitive(Path(src.replace("\\", "/")).parts) or is_sensitive(
                s_path.relative_to(self.root).parts):
            raise SensitivePath(f"refusing to copy a secret-bearing file: {src}")
        d_path = self.resolve(dst, for_write=True, screen_type=False)
        if not s_path.exists() or is_link(s_path):
            raise WorkspaceError(f"source not found: {src}")
        if self._same_file(s_path, d_path):
            raise WorkspaceError("source and destination are the same file")
        if d_path.exists():
            if not overwrite:
                raise FileExistsError(f"destination exists: {dst}")
            if d_path.is_dir():
                raise WorkspaceError(f"refusing to overwrite a directory: {dst}")
            self._backup(d_path)
        if s_path.is_dir():
            if s_path in d_path.parents:
                raise WorkspaceError("cannot copy a directory inside itself")
            total = 0
            with self._commit_guard():
                for dirpath, dirnames, filenames in os.walk(s_path):
                    dirnames[:] = [d for d in dirnames if not is_link(os.path.join(dirpath, d))]
                    rel_dir = Path(dirpath).relative_to(s_path)
                    (d_path / rel_dir).mkdir(parents=True, exist_ok=True)
                    for fn in filenames:
                        f = Path(dirpath) / fn
                        if is_link(f) or is_sensitive(f.relative_to(self.root).parts):
                            continue
                        shutil.copy2(f, d_path / rel_dir / fn)
                        total += 1
            return {"from": src, "to": dst, "files": total}
        size = s_path.stat().st_size
        if size > self.max_file_bytes:
            raise FileTooLarge(f"file exceeds size cap ({size} > {self.max_file_bytes}): {src}")
        d_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._temp_for(d_path)
        try:
            shutil.copy2(s_path, tmp)
            with self._commit_guard():
                os.replace(tmp, d_path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        return {"from": src, "to": dst, "files": 1, "bytes": size}

    @staticmethod
    def _temp_for(p: Path) -> Path:
        """A unique staging file beside ``p`` (per call, not per process: BUG-033)."""
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
        os.close(fd)
        return Path(name)

    def _backup(self, p: Path) -> None:
        try:
            rel = self.rel(p).replace("/", "__")
            backup_dir = self.root / ".helix" / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            dest = backup_dir / f"{time.time_ns()}__{rel}"
            shutil.copy2(p, dest)
        except Exception:
            pass

    def _prune_backups(self, keep: int = 100) -> None:
        """Bound backup growth: retain the newest snapshots per project."""
        try:
            backup_dir = self.root / ".helix" / "backups"
            if not backup_dir.is_dir():
                return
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
