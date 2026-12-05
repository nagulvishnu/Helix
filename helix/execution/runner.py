"""Application runtime manager.

Starts the generated/adopted application as a real process on a dedicated
port, probes it until it actually serves, keeps a rolling log, and exposes it
to the UI through the platform's reverse proxy (so the preview works from the
user's browser without touching sandbox internals).
"""
from __future__ import annotations

import os
import shlex
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import httpx

from ..bus import bus
from ..config import settings
from ..schemas import RuntimeStatus
from .commands import validate


MAX_PORT_ATTEMPTS = 8

#: A connection reset/refused while a server is still starting is transient.
TRANSIENT_PROBE_ERRORS = (
    getattr(httpx, "RemoteProtocolError", Exception),
    getattr(httpx, "ConnectError", Exception),
    getattr(httpx, "ConnectTimeout", Exception),
    getattr(httpx, "ReadTimeout", Exception),
    getattr(httpx, "WriteTimeout", Exception),
    getattr(httpx, "PoolTimeout", Exception),
)

ADDRESS_IN_USE_MARKERS = ("address already in use", "eaddrinuse", "winerror 10048",
                          "errno 10048", "[errno 10048]", "10048")


def reserve_port(start: int, end: int) -> tuple[socket.socket, int]:
    """Bind a port and return the still-open socket to close before launch.

    Holding the socket between selection and launch removes most of the
    check/use gap; the bounded retry in ``RuntimeManager.ensure`` handles the
    remaining race where another process claims the port immediately after it
    is released.
    """
    last_error: OSError | None = None
    for port in range(start, end):
        # No SO_REUSEADDR: on Windows it can allow a second bind to the same
        # port, which would defeat collision detection.
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return s, port
        except OSError as exc:
            last_error = exc
            s.close()
    raise RuntimeError("no free port available for the application runtime"
                       + (f": {last_error}" if last_error else ""))


def free_port(start: int, end: int) -> int:
    """Backward-compatible helper; callers that need reservation use reserve_port."""
    sock, port = reserve_port(start, end)
    sock.close()
    return port


def address_in_use_text(detail: str) -> bool:
    low = (detail or "").lower()
    return any(marker in low for marker in ADDRESS_IN_USE_MARKERS)


class AppProcess:
    def __init__(self, project_id: str, root: Path, command: str, port: int):
        self.project_id = project_id
        self.root = root
        self.command = command
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.logs: deque[str] = deque(maxlen=400)
        self.started_at: float | None = None
        self._reader: threading.Thread | None = None
        self.probe_errors: list[str] = []

    # -- lifecycle -------------------------------------------------------- #
    def start(self, run_id: str | None = None) -> None:
        refusal = validate(self.command, self.root)
        if refusal:
            raise RuntimeError(f"refused to start application: {refusal}")
        # Minimal environment for the child: never inherit the host's secrets
        # (provider keys, tokens, connection strings) into generated code.
        from ..secrets import scrubbed_env
        env = scrubbed_env({"PORT": str(self.port), "NODE_ENV": "development", "CI": "1",
                            "NO_COLOR": "1"})
        from .commands import resolve_command_args
        cmd_parts = resolve_command_args(self.command)
        # Windows has no start_new_session/process-group semantics; creationflags
        # keep the child in its own group so stop() can terminate the tree.
        popen_kwargs: dict = {"cwd": str(self.root), "stdout": subprocess.PIPE,
                              "stderr": subprocess.STDOUT, "text": True, "env": env}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(cmd_parts, **popen_kwargs)  # type: ignore[arg-type]
        self.started_at = time.time()
        bus.publish("runtime.starting", run_id, command=self.command, port=self.port)

        def pump() -> None:
            assert self.proc and self.proc.stdout
            for line in self.proc.stdout:
                self.logs.append(line.rstrip()[:500])
        self._reader = threading.Thread(target=pump, daemon=True)
        self._reader.start()

    def wait_healthy(self, timeout: float = 25.0, path: str = "/",
                     cancel: threading.Event | None = None) -> tuple[bool, str]:
        deadline = time.monotonic() + timeout  # immune to wall-clock jumps
        last = "no response"
        transient = 0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                self.stop()
                return False, "cancelled while waiting for the application to become healthy"
            if self.proc and self.proc.poll() is not None:
                return False, (f"process exited with code {self.proc.returncode}: "
                               + " | ".join(list(self.logs)[-5:]))
            try:
                r = httpx.get(f"http://127.0.0.1:{self.port}{path}", timeout=2.5)
                # A 4xx (notably 404 from a bare static server or an error
                # page) is NOT a healthy application — only 2xx/3xx count.
                if r.status_code < 400:
                    return True, f"HTTP {r.status_code} in {int(r.elapsed.total_seconds() * 1000)}ms"
                last = f"HTTP {r.status_code}"
                transient = 0
            except TRANSIENT_PROBE_ERRORS as exc:
                # A reset/refused connection during startup is not a permanent
                # verdict. Retry with bounded exponential backoff until the
                # existing startup deadline is reached.
                transient += 1
                last = f"transient:{type(exc).__name__}"
                self.probe_errors.append(last)
                time.sleep(min(0.4 * (2 ** min(transient, 4)), 2.0))
                continue
            except Exception as exc:
                last = type(exc).__name__
                self.probe_errors.append(last)
            time.sleep(0.4)
        return False, f"health probe failed: {last}"

    def address_in_use(self, detail: str = "") -> bool:
        text = " ".join([detail, *list(self.logs)[-10:]])
        return address_in_use_text(text)

    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def stop(self) -> None:
        if not self.proc:
            return
        pid = self.proc.pid
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        else:
            try:
                os.killpg(os.getpgid(pid), 15)
            except Exception:
                try:
                    self.proc.terminate()
                except Exception:
                    pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(pid), 9)
                except Exception:
                    pass
            else:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None

    def status(self, healthy: bool | None = None) -> RuntimeStatus:
        return RuntimeStatus(
            running=self.alive(), url=f"http://127.0.0.1:{self.port}/",
            preview_path=f"/preview/{self.project_id}/", port=self.port,
            pid=self.proc.pid if self.proc else None, command=self.command,
            health=("healthy" if healthy else "unhealthy") if healthy is not None else
            ("healthy" if self.alive() else "crashed"),
            log_tail=list(self.logs)[-30:], started_at=self.started_at,
        )


class RuntimeManager:
    """One running application per project, reused across iterations."""

    def __init__(self) -> None:
        self.apps: dict[str, AppProcess] = {}
        # Guards only the lock map. Start/stop/health waits hold a *per-project*
        # lock, so one slow app (health waits up to ~25 s) no longer serialises
        # every other project's runtime (BUG-026). Port collisions between
        # concurrent starts are handled by the bounded retry below.
        self._lock = threading.RLock()
        self._project_locks: dict[str, threading.RLock] = {}

    def _project_lock(self, project_id: str) -> threading.RLock:
        with self._lock:
            lock = self._project_locks.get(project_id)
            if lock is None:
                lock = self._project_locks[project_id] = threading.RLock()
            return lock

    def command_for(self, root: Path, repo_run_command: str | None, port: int) -> str:
        py_bin = "python" if (os.name == "nt" or not shutil.which("python3")) else "python3"
        if repo_run_command:
            cmd = repo_run_command.replace("{port}", str(port)).replace("$PORT", str(port))
            if "http.server" in cmd:
                return f"{py_bin} -m http.server {port} --bind 127.0.0.1"
            if cmd.startswith("python3 ") or cmd.startswith("python "):
                parts = cmd.split(maxsplit=1)
                rest = parts[1] if len(parts) > 1 else ""
                return f"{py_bin} {rest}"
            if cmd.startswith("npm "):
                if "vite" in cmd or "dev" in cmd:
                    # Vite defaults to 5173; the orchestrator proxies by project, so
                    # align the dev server port with the allocated preview port.
                    return f"{cmd} --port {port} --strictPort --host 127.0.0.1"
                return cmd
            if cmd.startswith("uvicorn "):
                return cmd if str(port) in cmd else f"{cmd} --port {port}"
            if cmd.startswith("node ") and cmd.strip() == "node server.js":
                return cmd  # server.js reads PORT from the environment
        return f"{py_bin} -m http.server {port} --bind 127.0.0.1"

    def ensure(self, project_id: str, root: Path, repo_run_command: str | None = None,
               run_id: str | None = None, restart: bool = False,
               cancel: threading.Event | None = None) -> tuple[AppProcess, bool, str]:
        with self._project_lock(project_id):
            if cancel is not None and cancel.is_set():
                return self.apps.get(project_id) or AppProcess(project_id, root, "", 0), \
                    False, "cancelled before the application was started"
            app = self.apps.get(project_id)
            if app and app.alive() and not restart:
                healthy, detail = app.wait_healthy(timeout=6, cancel=cancel)
                if healthy:
                    return app, True, f"reused existing runtime ({detail})"
                app.stop()
                app = None
            if app:
                app.stop()
            last_detail = "no port attempted"
            for _attempt in range(MAX_PORT_ATTEMPTS):
                if cancel is not None and cancel.is_set():
                    return self.apps.get(project_id) or AppProcess(project_id, root, "", 0), \
                        False, "cancelled while reserving a runtime port"
                sock, port = reserve_port(*settings.preview_port_range)
                try:
                    command = self.command_for(root, repo_run_command, port)
                    app = AppProcess(project_id, root, command, port)
                    self.apps[project_id] = app
                finally:
                    sock.close()   # the child cannot inherit the reserved socket
                try:
                    app.start(run_id)
                except Exception as exc:
                    last_detail = str(exc)
                    continue
                if app.address_in_use():
                    app.stop()
                    last_detail = "address already in use"
                    bus.publish("runtime.port_collision", run_id, port=port,
                                attempt=_attempt + 1)
                    continue
                healthy, detail = app.wait_healthy(cancel=cancel)
                if not healthy and app.address_in_use(detail):
                    app.stop()
                    last_detail = detail
                    bus.publish("runtime.port_collision", run_id, port=port,
                                attempt=_attempt + 1)
                    continue
                bus.publish("runtime.started" if healthy else "runtime.failed", run_id,
                            port=port, command=command, detail=detail)
                return app, healthy, detail
            detail = (f"runtime startup failed after {MAX_PORT_ATTEMPTS} bounded port "
                      f"attempts: {last_detail}")
            bus.publish("runtime.failed", run_id, port=None, detail=detail)
            return app, False, detail

    def get(self, project_id: str) -> AppProcess | None:
        return self.apps.get(project_id)

    def stop(self, project_id: str) -> None:
        with self._project_lock(project_id):
            app = self.apps.pop(project_id, None)
            if app:
                app.stop()

    def stop_all(self) -> None:
        for pid in list(self.apps):
            self.stop(pid)


runtime_manager = RuntimeManager()
