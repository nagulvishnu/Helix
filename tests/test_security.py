"""Security regression suite for the production-hardening iteration.

Every test here corresponds to a real boundary. A boundary with no test is a
boundary that will be removed by someone who does not know it was load-bearing.
"""
from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helix.api.app import app
from helix.config import settings
from helix.secrets import (SecretRef, assert_no_secrets, find_leaked_secrets, secrets,
                           scrubbed_env)
from helix.store import put_artifact
from helix.workspace.fs import Workspace, WorkspaceError


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean():
    from helix.governance import governor
    from helix.ratelimit import limiter

    limiter.reset()
    governor.reset()
    yield
    limiter.reset()
    governor.reset()


# --------------------------------------------------------------------------- #
# secret containment
# --------------------------------------------------------------------------- #
def test_credential_values_never_leave_the_process_via_the_api(client):
    from helix.config import set_credential

    set_credential("openai", "sk-live-ABCDEFGHIJKLMNOP", None)
    body = client.get("/api/providers").text
    assert "sk-live-ABCDEFGHIJKLMNOP" not in body
    health = client.get("/api/health").text
    assert "sk-live-ABCDEFGHIJKLMNOP" not in health
    settings_view = client.get("/api/me").text
    assert "sk-live-ABCDEFGHIJKLMNOP" not in settings_view


def test_scrub_drops_fields_by_name_not_by_value():
    """Structural redaction: a credential field is dropped even if unlisted."""
    payload = {"api_key": "anything", "nested": {"authorization": "Bearer x"},
               "deep": [{"client_secret": "s"}], "harmless": "kept"}
    out = json.dumps(__import__("helix.observability", fromlist=["scrub"]).scrub(payload))
    assert "anything" not in out
    assert "Bearer x" not in out
    assert "kept" in out


def test_scrub_redacts_known_credential_values_in_free_text():
    from helix.config import set_credential
    from helix.observability import scrub

    set_credential("anthropic", "sk-ant-1234567890abcdef", None)
    out = scrub("the error said sk-ant-1234567890abcdef is invalid")
    assert "sk-ant-1234567890abcdef" not in out
    assert "redacted" in out


def test_leak_detector_finds_a_raw_credential_anywhere():
    from helix.config import set_credential

    set_credential("openai", "sk-leak-canary-value-99", None)
    assert find_leaked_secrets("prefix sk-leak-canary-value-99 suffix") == ["openai"]
    assert find_leaked_secrets({"a": ["sk-leak-canary-value-99"]}) == ["openai"]
    assert find_leaked_secrets("nothing here") == []
    with pytest.raises(Exception):
        assert_no_secrets("sk-leak-canary-value-99", "sse")


def test_secret_refs_never_carry_the_value():
    from helix.config import set_credential

    set_credential("google", "sk-google-secret-abcdef", None)
    ref = secrets.ref("google")
    assert isinstance(ref, SecretRef)
    assert ref.configured is True
    assert ref.fingerprint and "sk-google-secret-abcdef" not in ref.fingerprint
    assert "sk-google-secret-abcdef" not in json.dumps(ref.public())
    assert "sk-google-secret-abcdef" not in repr(ref)


def test_principal_scoped_credentials_are_isolated_between_users():
    from helix.config import set_credential

    set_credential("openai", "platform-key-aaaaaaaa", None)
    secrets.set_principal_credential("usr_a", "openai", "user-a-key-bbbbbbbb")
    assert secrets.resolve("openai", "usr_a") == "user-a-key-bbbbbbbb"
    assert secrets.resolve("openai", "usr_b") == "platform-key-aaaaaaaa"
    # The public view of A's credential is a ref, never the key.
    assert "user-a-key-bbbbbbbb" not in json.dumps(secrets.ref("openai", "usr_a").public())
    secrets.clear_principal("usr_a")


def test_changing_base_url_requires_resuplying_the_key(client):
    """The credential-overwrite → key-exfiltration chain is refused."""
    admin = {"x-helix-token": _admin_token()}
    client.post("/api/providers/openai/credentials",
                json={"api_key": "sk-secret-key-1234"}, headers=admin)
    res = client.post("/api/providers/openai/credentials",
                      json={"base_url": "https://evil.example/v1"}, headers=admin)
    assert res.status_code == 400
    assert "re-supplying" in res.text
    # And the stored credential still points at the original provider.
    from helix.config import get_base_url, get_credential
    assert get_credential("openai") == "sk-secret-key-1234"
    assert get_base_url("openai") in (None, "https://api.openai.com/v1")


def test_generated_processes_get_an_allowlisted_environment(monkeypatch):
    """An allowlist cannot leak a secret it was never told about."""
    monkeypatch.setenv("MY_SECRET_TOKEN", "do-not-leak")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pw@host/db")
    env = scrubbed_env({"PORT": "1234"})
    assert "MY_SECRET_TOKEN" not in env
    assert "DATABASE_URL" not in env
    assert env["PORT"] == "1234"
    assert "PATH" in env


def _admin_token() -> str:
    from helix.identity import token_store
    plaintext, _rec = token_store.mint("usr_admin", label="admin", roles=("admin",))
    return plaintext


# --------------------------------------------------------------------------- #
# path traversal / symlink escape / malicious filenames
# --------------------------------------------------------------------------- #
def test_path_traversal_is_refused(tmp_path):
    ws = Workspace(tmp_path / "p")
    ws.write("index.html", "<p>ok</p>")
    for evil in ("../../etc/passwd", "../outside.txt", "sub/../../escape.txt",
                 "..\\..\\windows\\system32\\config\\sam"):
        with pytest.raises(WorkspaceError):
            ws.write(evil, "x")
        with pytest.raises(WorkspaceError):
            ws.read(evil)
    # Nothing was created outside the root.
    assert not (tmp_path / "outside.txt").exists()


def test_absolute_paths_are_contained_rather_than_written_outside(tmp_path):
    """A leading slash must not escape the jail; it is re-rooted inside it."""
    root = tmp_path / "p"
    ws = Workspace(root)
    ws.write("/etc/passwd", "pwned")
    written = root / "etc" / "passwd"
    assert written.is_file(), "the write must land inside the workspace"
    assert not Path("/etc/passwd").read_text().startswith("pwned") \
        if Path("/etc/passwd").is_file() and os.name != "nt" else True
    # And it is readable back through the jail.
    assert ws.read("etc/passwd") == "pwned"


@pytest.mark.skipif(not hasattr(Path, "symlink_to"), reason="symlinks unsupported")
def test_symlink_escape_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    ws = Workspace(tmp_path / "p")
    link = ws.root / "link.txt"
    try:
        link.symlink_to(outside / "secret.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted here")
    # Reading through the link must not escape the jail.
    with pytest.raises(WorkspaceError):
        ws.read("link.txt")


def test_file_reader_denies_secret_and_vcs_paths(client):
    project = client.post("/api/projects", json={"name": "Deny Paths"}).json()
    pid = project["id"]
    root = Path(project["root"])
    # Written directly on disk: the writer's extension allowlist is a different
    # control, and these files must exist for the *reader* guard to be exercised.
    for rel in (".env", "id_rsa", "secrets.json", "app.pem", "keys/id_ed25519"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("SECRET-MATERIAL")
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "config").write_text("[core]")
    (root / ".helix" / "backups").mkdir(parents=True, exist_ok=True)
    (root / ".helix" / "backups" / "x").write_text("backup")
    for path in (".env", "id_rsa", "secrets.json", "app.pem", "keys/id_ed25519",
                 ".git/config", ".helix/backups/x", ".env.local"):
        res = client.get(f"/api/projects/{pid}/file", params={"path": path})
        assert res.status_code in (403, 404), f"{path} was served: {res.status_code}"
        assert "SECRET-MATERIAL" not in res.text
    client.delete(f"/api/projects/{pid}")


def test_malicious_filenames_are_neutralised(client):
    """A client filename must never steer a path or a response header."""
    from helix.ratelimit import limiter

    project = client.post("/api/projects", json={"name": "Evil Names"}).json()
    pid = project["id"]
    # Filenames with traversal, NUL, quotes and newlines.
    for evil in ("../../evil.png", "..\\..\\evil.png", 'a";b.png', "a\nb.png",
                 "\x00evil.png", "C:\\Windows\\evil.png"):
        limiter.reset()   # each attempt gets its own run-creation budget
        res = client.post(f"/api/projects/{pid}/runs",
                          data={"request": "build"},
                          files={"references": (evil, io.BytesIO(_png()), "image/png")})
        assert res.status_code in (200, 400, 415), (evil, res.status_code)
        if res.status_code == 200:
            run_id = res.json()["id"]
            for a in store_artifacts(run_id):
                assert "/" not in a.filename and "\\" not in a.filename
                assert "\x00" not in a.filename
                assert "\n" not in a.filename
            # Release the single per-project run slot before the next attempt.
            client.post(f"/api/runs/{run_id}/cancel")
            _await_terminal(run_id)
    client.delete(f"/api/projects/{pid}")


def _await_terminal(run_id: str, timeout: float = 30.0) -> None:
    """Wait for a run to leave RUNNING so the next one may start."""
    import time as _t

    from helix.orchestrator.engine import orchestrator
    from helix.schemas import RunStatus

    deadline = _t.time() + timeout
    while _t.time() < deadline:
        run = orchestrator.snapshot(run_id) or __import__(
            "helix.store", fromlist=["get_run"]).get_run(run_id)
        if run is None or run.status in (RunStatus.COMPLETED, RunStatus.FAILED,
                                         RunStatus.CANCELLED):
            return
        _t.sleep(0.05)
    raise AssertionError(f"run {run_id} did not reach a terminal state")


def store_artifacts(run_id: str):
    from helix import store
    return store.list_artifacts(run_id)


def _png() -> bytes:
    """A minimal valid PNG header plus an IDAT-sized body (magic bytes suffice)."""
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 20 +
            b"\x00\x00\x00\x00IEND\xaeB`\x82")


def test_malicious_content_types_are_refused(client):
    project = client.post("/api/projects", json={"name": "Types"}).json()
    pid = project["id"]
    for ctype in ("image/svg+xml", "text/html", "application/x-msdownload",
                  "application/javascript", "application/x-sh", "text/xml"):
        res = client.post(f"/api/projects/{pid}/runs", data={"request": "build"},
                          files={"references": ("x.png", io.BytesIO(_png()), ctype)})
        assert res.status_code == 415, (ctype, res.status_code)
    # A legitimate parameter after ';' is not a different type.
    ok = client.post(f"/api/projects/{pid}/runs", data={"request": "build"},
                     files={"references": ("x.png", io.BytesIO(_png()),
                                           "image/png; charset=binary")})
    assert ok.status_code == 200, ok.text
    client.post(f"/api/runs/{ok.json()['id']}/cancel")
    client.delete(f"/api/projects/{pid}")


def test_declared_image_type_with_wrong_bytes_is_refused(client):
    """A declared content type is not evidence of content."""
    project = client.post("/api/projects", json={"name": "Sniff"}).json()
    pid = project["id"]
    res = client.post(f"/api/projects/{pid}/runs", data={"request": "build"},
                      files={"references": ("x.png", io.BytesIO(b"<script>alert(1)</script>"),
                                            "image/png")})
    assert res.status_code == 415
    client.delete(f"/api/projects/{pid}")


def test_extension_must_match_the_declared_type(client):
    project = client.post("/api/projects", json={"name": "Ext"}).json()
    pid = project["id"]
    res = client.post(f"/api/projects/{pid}/runs", data={"request": "build"},
                      files={"references": ("payload.html", io.BytesIO(_png()), "image/png")})
    assert res.status_code == 415
    client.delete(f"/api/projects/{pid}")


def test_oversized_upload_is_refused_before_buffering(client):
    project = client.post("/api/projects", json={"name": "Big"}).json()
    pid = project["id"]
    cap = settings.governance.max_upload_bytes_per_file
    # Just under: accepted. Far over: refused with 413.
    res = client.post(f"/api/projects/{pid}/runs", data={"request": "build"},
                      files={"references": ("big.png", io.BytesIO(b"\x89PNG\r\n\x1a\n" +
                                                                   b"\x00" * (cap + 1)),
                                            "image/png")})
    assert res.status_code == 413
    client.delete(f"/api/projects/{pid}")


def test_too_many_upload_files_is_refused(client):
    project = client.post("/api/projects", json={"name": "Many"}).json()
    pid = project["id"]
    files = [("references", (f"r{i}.png", io.BytesIO(_png()), "image/png"))
             for i in range(settings.governance.max_upload_files_per_request + 1)]
    res = client.post(f"/api/projects/{pid}/runs", data={"request": "build"}, files=files)
    assert res.status_code == 400
    client.delete(f"/api/projects/{pid}")


def test_artifact_path_lookup_rejects_traversal():
    from helix import store
    art = put_artifact(b"data", "report", "r.md", run_id=None)
    assert store.artifact_path(art.id) is not None
    for evil in ("../../etc/passwd", "..\\..\\x", "../" + art.id, "."):
        assert store.artifact_path(evil) is None


def test_each_uploaded_reference_produces_exactly_one_artifact(client):
    """Regression: a reference image used to be stored and billed twice."""
    project = client.post("/api/projects", json={"name": "Single Ref"}).json()
    pid = project["id"]
    res = client.post(f"/api/projects/{pid}/runs", data={"request": "build"},
                      files={"references": ("one.png", io.BytesIO(_png()), "image/png")})
    assert res.status_code == 200, res.text
    run_id = res.json()["id"]
    arts = store_artifacts(run_id)
    assert len(arts) == 1, [a.filename for a in arts]
    client.post(f"/api/runs/{run_id}/cancel")
    client.delete(f"/api/projects/{pid}")


# --------------------------------------------------------------------------- #
# SSRF / base_url bypass
# --------------------------------------------------------------------------- #
def test_base_url_validation_blocks_internal_targets():
    from helix.config import validate_base_url

    for evil in ("http://127.0.0.1:9/x", "http://localhost/x", "http://0.0.0.0/",
                 "http://169.254.169.254/latest/meta-data/", "http://[::1]/",
                 "ftp://example.com/", "file:///etc/passwd",
                 "http://metadata.google.internal/computeMetadata/v1/",
                 "http://evil.local/", "https://", "http://10.0.0.5/",
                 "http://192.168.1.1/", "http://172.16.0.1/"):
        assert validate_base_url(evil) is not None, evil
    assert validate_base_url("https://api.openai.com/v1") is None
    assert validate_base_url("http://example.com") is None


def test_base_url_is_validated_on_write(client):
    admin = {"x-helix-token": _admin_token()}
    res = client.post("/api/providers/openai_compat/credentials",
                      json={"api_key": "k-abcdefgh", "base_url": "http://169.254.169.254/"},
                      headers=admin)
    assert res.status_code == 400


# --------------------------------------------------------------------------- #
# command injection
# --------------------------------------------------------------------------- #
def test_command_allowlist_still_rejects_unknown_binaries():
    from helix.config import WORKSPACES_DIR
    from helix.execution import commands

    for evil in ("curl http://x", "wget http://x", "chmod 777 /", "rm -rf /",
                 "powershell -enc AAA", "reg delete HKLM"):
        res = commands.run(evil, WORKSPACES_DIR)
        assert res.refused is not None, evil
        assert res.exit_code == 126


def test_command_cwd_must_stay_inside_the_workspace_root(tmp_path):
    from helix.execution import commands
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    res = commands.run("python --version", outside)
    assert res.refused and "workspace" in res.refused.lower()


def test_quoted_arguments_are_not_passed_through_with_their_quotes():
    """Regression: on Windows the quotes survived, so the script became a no-op."""
    from helix.config import WORKSPACES_DIR
    from helix.execution import commands

    workdir = WORKSPACES_DIR / "quote-probe"
    workdir.mkdir(parents=True, exist_ok=True)
    res = commands.run("python -c \"print(4242)\"", workdir, timeout=30)
    assert res.refused is None
    assert "4242" in res.stdout, res


# --------------------------------------------------------------------------- #
# preview isolation
# --------------------------------------------------------------------------- #
def test_preview_of_a_stopped_app_is_explicit(client):
    project = client.post("/api/projects", json={"name": "Preview Isolated"}).json()
    res = client.get(f"/preview/{project['id']}/")
    assert res.status_code == 503
    assert "not running" in res.text.lower()
    client.delete(f"/api/projects/{project['id']}")


def test_preview_never_inherits_control_origin_privileges(client, monkeypatch):
    """Even with an app running, upstream framing/cookie headers are stripped."""
    import httpx

    project = client.post("/api/projects", json={"name": "Preview Headers"}).json()
    pid = project["id"]

    class _FakeProc:
        port = 9999

        def alive(self):
            return True

    class _Resp:
        # The proxy now streams the upstream body so it can cap it while
        # receiving; the stand-in therefore exposes the streaming surface.
        status_code = 200
        headers = {"content-type": "text/html", "set-cookie": "session=admin",
                   "x-frame-options": "DENY", "etag": "x"}

        async def aiter_bytes(self):
            yield b"<html><body>app</body></html>"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *a, **k):
            return _Resp()

    from helix.execution import runner
    monkeypatch.setattr(runner.runtime_manager, "get", lambda _pid: _FakeProc())
    monkeypatch.setattr("helix.api.app.httpx.AsyncClient", _Client)
    res = client.get(f"/preview/{pid}/")
    assert res.status_code == 200
    assert "set-cookie" not in {k.lower() for k in res.headers}
    assert res.headers.get("content-security-policy")
    assert "frame-ancestors" in res.headers["content-security-policy"]
    client.delete(f"/api/projects/{pid}")


def test_api_responses_carry_hardening_headers(client):
    res = client.get("/api/projects")
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("referrer-policy") == "same-origin"
    assert res.headers.get("x-frame-options") == "SAMEORIGIN"
    assert res.headers.get("x-request-id")


def test_control_plane_sets_a_content_security_policy(client):
    res = client.get("/")
    csp = res.headers.get("content-security-policy", "")
    assert "frame-ancestors 'self'" in csp
    assert "object-src 'none'" in csp


# --------------------------------------------------------------------------- #
# run state integrity
# --------------------------------------------------------------------------- #
def test_completion_gate_still_refuses_red_signals():
    """The no-fake-success invariant is unchanged by this iteration."""
    from helix.schemas import (ComparisonReport, Finding, RunState, RuntimeStatus,
                               TestReport)
    from helix.orchestrator import policy

    run = RunState(project_id="p", request="x")
    run.runtime = RuntimeStatus(running=True, health="healthy", port=8600)
    run.iteration = run.max_iterations
    run.tests.append(TestReport(iteration=1, passed=1, failed=3))
    run.comparisons.append(ComparisonReport(iteration=1, overall_score=1.0,
                                            structural_score=1.0))
    run.findings.append(Finding(kind="layout_mismatch", severity="blocker", title="t"))
    out = policy.evaluate(run)
    assert out.decision != "complete", out.decision


def test_health_endpoint_reports_no_configuration_values(client):
    body = client.get("/api/health").text
    assert "sk-" not in body
    assert "SECRET" not in body
    # It reports capability, not credentials.
    caps = client.get("/api/health").json()["capabilities"]
    assert set(caps) >= {"environment", "auth_mode", "database_backend",
                         "rate_limits_enabled", "git_checkpoints"}


def test_liveness_is_cheap_and_never_touches_a_dependency(client):
    body = client.get("/api/live").json()
    assert body["ok"] is True
    names = {c["name"] for c in body["checks"]}
    assert "persistence" not in names, "liveness must not depend on the database"
    assert "process" in names


def test_readiness_distinguishes_required_from_optional_checks(client):
    body = client.get("/api/ready").json()
    checks = {c["name"]: c for c in body["checks"]}
    assert checks["persistence"]["required"] is True
    assert checks["workspaces"]["required"] is True
    assert checks["browser"]["required"] is False, "browser is a degradation, not a failure"
    assert body["db"]["ok"] is True
    assert "api_key" not in json.dumps(body)


def test_readiness_does_not_perform_expensive_work(client, monkeypatch):
    """A probe that shells out would make the endpoint a DoS amplifier."""
    import helix.checkpoints as cp

    def explode(*a, **k):
        raise AssertionError("readiness must not invoke git")

    monkeypatch.setattr(cp, "is_git_available", explode)
    assert client.get("/api/ready").json()["ok"] is True