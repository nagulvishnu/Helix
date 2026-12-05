"""Guarded command execution.

Agents never get a raw shell.  Commands are parsed with ``shlex``, the binary
must be on an explicit allowlist, the working directory must be inside the
project workspace, output is truncated, and every invocation is time-boxed.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import settings

ALLOWED_BINARIES = {
    "python3", "python", "pip", "node", "npm", "npx", "pnpm", "yarn", "uv", "pytest",
    "sh", "bash", "ls", "cat", "echo", "mkdir", "cp", "mv", "git", "http-server",
    "vite", "tsc", "eslint", "uvicorn",
}
# Argument patterns we refuse regardless of binary.
FORBIDDEN_FRAGMENTS = ("rm -rf /", "sudo", "curl http", "wget http", ":(){", "mkfs", "/etc/passwd",
                       "shutdown", "reboot", "chmod 777 /", "> /dev/sd", "powershell -enc",
                       "invoke-expression", "iex(", "downloadstring", "certutil",
                       "bitsadmin", "format c:", "del /f /s /q c:\\windows", "reg delete")


@dataclass
class CommandResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    refused: str | None = None
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.refused and not self.cancelled


def _strip_wrapping_quotes(token: str) -> str:
    """Remove one layer of matching quotes from a token.

    ``shlex.split(..., posix=False)`` — required for correct Windows paths —
    leaves the surrounding quotes attached to the token. Passing those straight
    through to ``subprocess`` (which re-quotes argv itself) means
    ``python -c "print(1)"`` becomes the *literal* script ``"print(1)"``, which
    is a no-op that exits 0. A test command containing any quoted argument would
    therefore silently do nothing while reporting success.
    """
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def resolve_command_args(command: str) -> list[str]:
    """Split and resolve binary cross-platform."""
    parts = shlex.split(command, posix=(os.name != "nt"))
    if not parts:
        return parts
    parts = [_strip_wrapping_quotes(p) for p in parts]
    bin_name = Path(parts[0]).stem.lower()
    # If python3 was specified but only python / sys.executable is available on this system
    if bin_name == "python3" and not shutil.which("python3"):
        parts[0] = sys.executable
    elif bin_name == "python" and not shutil.which("python"):
        parts[0] = sys.executable
    return parts


def _explicit_path_is_trusted(arg0: str, cwd: Path) -> bool:
    """May ``arg0`` be executed, given that it carries a directory component?

    A bare name is resolved by the OS through ``PATH`` and is judged by the
    allowlist alone. A *path* is only honoured when it points at a binary Helix
    would have found anyway (the running interpreter, or the one ``PATH``
    resolves for that tool) or at a shim inside the project's own
    ``node_modules/.bin``. Everything else — relative paths into the workspace,
    absolute paths elsewhere — is refused, because the allowlist cannot tell a
    real ``python`` from a file merely named like one.
    """
    if "/" not in arg0 and "\\" not in arg0:
        return True
    try:
        candidate = Path(arg0)
        resolved = (candidate if candidate.is_absolute() else Path(cwd) / candidate).resolve()
    except OSError:
        return False
    try:
        if resolved == Path(sys.executable).resolve():
            return True
    except OSError:
        pass
    for name in {resolved.name, resolved.stem}:
        located = shutil.which(name)
        if located:
            try:
                if Path(located).resolve() == resolved:
                    return True
            except OSError:
                continue
    try:
        shim_dir = (Path(cwd) / "node_modules" / ".bin").resolve()
        if resolved.parent == shim_dir and resolved.is_file():
            return True
    except OSError:
        pass
    return False


def validate(command: str, cwd: Path, root: Path | None = None) -> str | None:
    """Return a refusal reason, or ``None`` if the command may run.

    This is an allowlist for *usability and accident prevention*. It is not a
    sandbox: an allowed interpreter can do anything the server user can.
    ``root`` (when given) is the project root the working directory must
    resolve inside; every containment check fails closed.
    """
    low = command.lower()
    for frag in FORBIDDEN_FRAGMENTS:
        if frag in low:
            return f"command contains forbidden fragment: {frag!r}"
    try:
        parts = shlex.split(command, posix=(os.name != "nt"))
    except ValueError as exc:
        return f"unparsable command: {exc}"
    if not parts:
        return "empty command"
    parts = [_strip_wrapping_quotes(p) for p in parts]
    if not settings.allow_shell and parts[0].lower() in ("sh", "bash", "powershell", "pwsh", "cmd"):
        return "shell execution is disabled by configuration (HELIX_ALLOW_SHELL=0)"
    raw_binary = Path(parts[0]).name.lower()
    stem_binary = Path(parts[0]).stem.lower()
    is_sys_python = False
    try:
        is_sys_python = Path(parts[0]).resolve() == Path(sys.executable).resolve()
    except OSError:
        is_sys_python = False
    if raw_binary not in ALLOWED_BINARIES and stem_binary not in ALLOWED_BINARIES and not is_sys_python:
        return f"binary '{raw_binary}' is not on the execution allowlist"
    if not is_sys_python and not _explicit_path_is_trusted(parts[0], cwd):
        # The allowlist matches on a *name*. Without this, any file called
        # ``python.exe`` / ``npm`` / ``node`` anywhere on disk (or planted in the
        # project) would pass as the real tool.
        return (f"'{parts[0]}' names a path, not an allowlisted tool; only the system "
                f"interpreter, tools found on PATH, and the project's node_modules/.bin "
                f"may be invoked by path")
    if stem_binary in ("sh", "bash") and not (len(parts) > 1 and parts[1] in ("-c",)):
        return "shell invocations must use -c with an explicit script"
    if stem_binary in ("powershell", "pwsh", "cmd") and not settings.allow_shell:
        return "shell execution is disabled by configuration (HELIX_ALLOW_SHELL=0)"
    if not cwd.exists():
        return f"working directory does not exist: {cwd}"
    # The working directory must live inside the configured workspace root so a
    # crafted project path cannot turn the runner into a host-shell primitive.
    try:
        from ..config import WORKSPACES_DIR
        resolved = Path(cwd).resolve()
        if not resolved.is_relative_to(WORKSPACES_DIR.resolve()):
            return "working directory escapes the workspace root"
        if root is not None and not resolved.is_relative_to(Path(root).resolve()):
            return "working directory escapes the project root"
    except Exception:
        # Fail closed: an unresolvable path is never a reason to allow (BUG-004).
        return "working directory could not be verified"
    return None


def _terminate_tree(proc: subprocess.Popen) -> None:
    """Terminate a child and its descendants, escalating if it ignores us."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            os.killpg(os.getpgid(proc.pid), 15)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
        return
    except Exception:
        pass
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(proc.pid), 9)
        else:
            proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


def run(command: str, cwd: Path, timeout: int | None = None,
        env: dict[str, str] | None = None,
        cancel: threading.Event | None = None) -> CommandResult:
    """Run a guarded command, honouring a timeout *and* a cancellation signal.

    ``subprocess.run`` can express a timeout but not a cancel. Polling the child
    ourselves means a cancelled command is actually killed (process tree, with
    escalation) rather than being reported as cancelled while it keeps running
    and keeps writing to the workspace.
    """
    timeout = timeout or settings.budgets.command_timeout_s
    refusal = validate(command, cwd)
    if refusal:
        return CommandResult(command, 126, "", refusal, 0, refused=refusal)
    # Monotonic clock for deadlines and durations: a wall-clock jump (NTP,
    # Windows time sync, sleep/resume) must not fake a timeout.
    started = time.monotonic()
    # An allowlist, not a scrub list: the child sees only what it needs to run
    # plus what the caller passes explicitly. A scrub list had to be extended for
    # every new secret and silently leaked every one it had not heard of
    # (``GH_TOKEN``, ``DATABASE_URL``, cloud credentials, ``HELIX_*``).
    from ..secrets import scrubbed_env
    full_env = scrubbed_env({"NO_COLOR": "1", "CI": "1", **(env or {})})
    cmd_parts = resolve_command_args(command)
    popen_kwargs: dict = {"cwd": str(cwd), "stdout": subprocess.PIPE,
                          "stderr": subprocess.PIPE, "text": True,
                          "errors": "replace", "env": full_env}
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd_parts, **popen_kwargs)  # type: ignore[arg-type]
    except FileNotFoundError:
        return CommandResult(command, 127, "", f"binary not found: {cmd_parts[0]}",
                             int((time.monotonic() - started) * 1000))
    except Exception as exc:
        return CommandResult(command, 1, "", str(exc), int((time.monotonic() - started) * 1000))

    # Drain both pipes on background threads. A single communicate(timeout=...)
    # loop would either lose the partial output or deadlock on a full pipe when
    # the child is chatty (npm, vitest and pytest all are).
    captured: dict[str, list[str]] = {"out": [], "err": []}

    def _drain(stream: Any, key: str) -> None:
        try:
            for line in iter(stream.readline, ""):
                if len(captured[key]) < 4000:
                    captured[key].append(line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    readers = [threading.Thread(target=_drain, args=(proc.stdout, "out"), daemon=True),
               threading.Thread(target=_drain, args=(proc.stderr, "err"), daemon=True)]
    for r in readers:
        r.start()

    deadline = time.monotonic() + timeout
    cancelled = False
    timed_out = False
    while True:
        if proc.poll() is not None:
            break
        if cancel is not None and cancel.is_set():
            cancelled = True
            break
        if time.monotonic() > deadline:
            timed_out = True
            break
        time.sleep(0.1)
    if cancelled or timed_out:
        _terminate_tree(proc)
    for r in readers:
        r.join(timeout=3)

    out = "".join(captured["out"])
    err = "".join(captured["err"])
    duration = int((time.monotonic() - started) * 1000)
    if cancelled:
        return CommandResult(command, 130, out[-20000:], (err + "\ncancelled").strip()[-4000:],
                             duration, cancelled=True)
    if timed_out:
        return CommandResult(command, 124, out[-8000:], f"timed out after {timeout}s",
                             duration, timed_out=True)
    return CommandResult(command, proc.returncode, out[-20000:], err[-20000:], duration)

