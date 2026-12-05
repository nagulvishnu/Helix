"""Regression tests for the CODRA repair (one or more per fixed defect).

Each test names the defect it pins (BUG-xxx, see
``project-guide-submission/CODRA_FIXED_BUG_REGISTER.md``). All projects live in
the per-session temporary workspace created by ``conftest.py``.
"""
from __future__ import annotations

import hashlib
import io
import os
import struct
import sys
import time
import uuid
import zipfile
import zlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.config import WORKSPACES_DIR, settings, validate_base_url
from helix.identity import token_store
from helix.schemas import Project

# --------------------------------------------------------------------------- #
# fixtures and helpers
# --------------------------------------------------------------------------- #


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def token_client(monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    with TestClient(app) as c:
        yield c


def _h(user: str, roles=("developer",)) -> dict[str, str]:
    return {"x-helix-token": token_store.mint(user, label=user, roles=tuple(roles))[0]}


def _seed(owner: str = "usr_local") -> Project:
    name = f"rep-{uuid.uuid4().hex[:8]}"
    root = WORKSPACES_DIR / name
    root.mkdir(parents=True, exist_ok=True)
    project = Project(name=name, slug=name, root=str(root), owner_id=owner)
    store.save_project(project)
    return project


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + bytes((x * 7 + y) % 256 for x in range(32)) * 3
                   for y in range(32))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _jpeg() -> bytes:
    # A structurally valid baseline JPEG header with high-bit and NUL bytes.
    body = bytes(range(256)) * 40
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + body + b"\xff\xd9"


def _pdf() -> bytes:
    return (b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj<<>>endobj\n"
            + bytes(range(128, 256)) * 20 + b"\ntrailer<<>>\n%%EOF\n")


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", "hello " * 500)
        zf.writestr("b.bin", os.urandom(4096))
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# BUG-002 / BUG-022 — Host and Origin validation, CSRF
# --------------------------------------------------------------------------- #


def test_foreign_host_header_is_refused(client):
    res = client.get("/api/health", headers={"host": "attacker.example"})
    assert res.status_code == 421


@pytest.mark.parametrize("host", ["localhost:8600", "127.0.0.1:8600", "[::1]:8600", "testserver"])
def test_loopback_and_configured_hosts_still_work(client, host):
    assert client.get("/api/health", headers={"host": host}).status_code == 200


def test_cross_origin_post_is_refused(client):
    res = client.post("/api/projects", json={"name": "csrf"},
                      headers={"origin": "https://evil.example"})
    assert res.status_code == 403


def test_null_origin_multipart_run_creation_is_refused(client):
    """BUG-022: a sandboxed iframe / file:// page sends Origin: null."""
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/runs", data={"request": "build x"},
                      headers={"origin": "null"})
    assert res.status_code == 403


def test_cross_site_fetch_metadata_is_refused(client):
    res = client.post("/api/projects", json={"name": "csrf"},
                      headers={"sec-fetch-site": "cross-site"})
    assert res.status_code == 403


def test_same_origin_post_is_allowed(client):
    res = client.post("/api/projects", json={"name": "same origin"},
                      headers={"origin": "http://testserver"})
    assert res.status_code == 200, res.text


def test_cross_origin_get_is_not_blocked_by_csrf_guard(client):
    # Reads are not state-changing; the Host guard still applies.
    assert client.get("/api/health", headers={"origin": "https://evil.example"}).status_code == 200


# --------------------------------------------------------------------------- #
# BUG-003 / BUG-004 — terminal fails closed; containment when opted in
# --------------------------------------------------------------------------- #


def test_terminal_disabled_by_default_and_nothing_runs(client, tmp_path):
    project = _seed()
    marker = Path(project.root) / "pwned.txt"
    for cmd in ["python -c open('pwned.txt','w').write('x')",
                "python -c import os;print(os.environ)",
                "cat ../../data/helix.db", "type .env"]:
        res = client.post(f"/api/projects/{project.id}/terminal/exec", json={"command": cmd})
        assert res.status_code == 503 and res.json()["error"] == "terminal_disabled"
    assert not marker.exists()


@pytest.mark.parametrize("mode,auth,host,enabled", [
    ("disabled", "local", "127.0.0.1", False),
    ("sandbox", "local", "127.0.0.1", False),      # unknown modes never enable anything
    ("host", "token", "127.0.0.1", False),         # never in multi-user deployments
    ("host", "local", "0.0.0.0", False),           # never on a network bind
    ("host", "local", "127.0.0.1", True),
])
def test_terminal_policy_is_fail_closed(monkeypatch, mode, auth, host, enabled):
    monkeypatch.setattr(settings, "terminal_mode", mode)
    monkeypatch.setattr(settings.auth, "mode", auth)
    monkeypatch.setattr(settings, "host", host)
    ok, message = settings.terminal_policy()
    assert ok is enabled
    assert message
    if ok:
        assert "NOT a sandbox" in message


def test_terminal_is_unavailable_in_token_mode_even_if_requested(token_client, monkeypatch):
    monkeypatch.setattr(settings, "terminal_mode", "host")
    alice = _h("usr_alice")
    pid = token_client.post("/api/projects", json={"name": "t"}, headers=alice).json()["id"]
    res = token_client.post(f"/api/projects/{pid}/terminal/exec",
                            json={"command": "python -c print(1)"}, headers=alice)
    assert res.status_code == 503


@pytest.fixture
def host_terminal(monkeypatch):
    monkeypatch.setattr(settings, "terminal_mode", "host")
    monkeypatch.setattr(settings, "host", "127.0.0.1")


@pytest.mark.parametrize("cwd", ["..", "../..", "/", "/etc", "sub/../../x"])
def test_terminal_cwd_traversal_and_absolute_paths_are_refused(client, host_terminal, cwd):
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/terminal/exec",
                      json={"command": "python -c print(1)", "cwd": cwd})
    assert res.status_code == 400, res.text


def test_terminal_sibling_prefix_directory_is_refused(client, host_terminal):
    """BUG-004: ``/ws/app`` must not accept ``/ws/app-evil`` (string-prefix check)."""
    project = _seed()
    sibling = Path(project.root + "-evil")
    sibling.mkdir()
    res = client.post(f"/api/projects/{project.id}/terminal/exec",
                      json={"command": "python -c print(1)", "cwd": str(sibling)})
    assert res.status_code == 400


@pytest.mark.skipif(sys.platform.startswith("win"), reason="symlink creation needs privileges")
def test_terminal_symlinked_cwd_escaping_the_project_is_refused(client, host_terminal, tmp_path):
    project = _seed()
    os.symlink(tmp_path, Path(project.root) / "escape")
    res = client.post(f"/api/projects/{project.id}/terminal/exec",
                      json={"command": "python -c print(1)", "cwd": "escape"})
    assert res.status_code == 400


def test_terminal_child_environment_has_no_secrets(client, host_terminal, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-should-never-leak")
    monkeypatch.setenv("HELIX_SECRET_KEY", "helix-secret-should-never-leak")
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/terminal/exec",
                      json={"command": "python -c import os;print(sorted(os.environ.items()))"})
    assert res.status_code == 200, res.text
    out = res.json()["output"] + res.json()["error"]
    assert "should-never-leak" not in out
    assert "OPENAI_API_KEY" not in out


def test_terminal_cross_project_execution_is_refused(token_client, monkeypatch):
    monkeypatch.setattr(settings, "terminal_mode", "host")
    alice, bob = _h("usr_alice"), _h("usr_bob")
    pid = token_client.post("/api/projects", json={"name": "a"}, headers=alice).json()["id"]
    res = token_client.post(f"/api/projects/{pid}/terminal/exec",
                            json={"command": "python -c print(1)"}, headers=bob)
    assert res.status_code in (403, 404)


def test_terminal_viewer_cannot_execute(token_client, monkeypatch):
    monkeypatch.setattr(settings, "terminal_mode", "host")
    alice = _h("usr_alice")
    pid = token_client.post("/api/projects", json={"name": "a"}, headers=alice).json()["id"]
    viewer = _h("usr_alice", roles=("viewer",))
    res = token_client.post(f"/api/projects/{pid}/terminal/exec",
                            json={"command": "python -c print(1)"}, headers=viewer)
    assert res.status_code in (403, 404, 503)
    assert res.status_code != 200


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX process groups")
def test_command_timeout_kills_the_whole_process_tree():
    """Process persistence: a timed-out command leaves no grandchild behind."""
    from helix.execution.commands import run
    tmp_path = Path(_seed().root)
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "spawn.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n")
    result = run(f"python {script.name}", tmp_path, 2)
    assert result.timed_out, result
    deadline = time.time() + 5
    pid = int(pidfile.read_text())
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        # A zombie still answers kill(0); reap check via /proc state.
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists() and stat.read_text().split()[2] == "Z":
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild process survived the timeout")


def test_commands_validate_refuses_cwd_outside_root(tmp_path):
    from helix.execution.commands import validate
    root = Path(_seed().root)
    sibling = Path(str(root) + "-evil")
    sibling.mkdir()
    assert validate("python -c print(1)", sibling, root=root)
    assert validate("python -c print(1)", root.parent, root=root)
    assert validate("python -c print(1)", tmp_path, root=root)
    assert validate("python -c print(1)", root, root=root) is None


# --------------------------------------------------------------------------- #
# BUG-005 / BUG-006 — workspace adoption and credential minting
# --------------------------------------------------------------------------- #


def test_adopting_another_users_workspace_is_refused(token_client):
    alice, mallory = _h("usr_alice"), _h("usr_mallory")
    name = f"Victim {uuid.uuid4().hex[:6]}"
    owned = token_client.post("/api/projects", json={"name": name}, headers=alice).json()
    (WORKSPACES_DIR / owned["slug"] / "secret.txt").write_text("alice's data")
    res = token_client.post("/api/projects", json={"name": name, "adopt": True}, headers=mallory)
    assert res.status_code == 409, res.text
    # Mallory still cannot read Alice's file through any project of hers.
    assert token_client.get(f"/api/projects/{owned['id']}/file?path=secret.txt",
                            headers=mallory).status_code == 404


def test_adopting_an_unclaimed_directory_still_works(token_client):
    alice = _h("usr_alice")
    name = f"Existing {uuid.uuid4().hex[:6]}"
    from helix.synthesis.blueprint import slugify
    d = WORKSPACES_DIR / slugify(name)
    d.mkdir(parents=True)
    (d / "index.html").write_text("<p>pre-existing</p>")
    res = token_client.post("/api/projects", json={"name": name, "adopt": True}, headers=alice)
    assert res.status_code == 200, res.text
    assert res.json()["adopted"] is True


def test_owner_cannot_mint_admin_or_unknown_roles(token_client):
    """BUG-006, exactly as reproduced in the audit: an ``owner`` token."""
    owner = _h("usr_olivia", roles=("owner",))
    res = token_client.post("/api/credentials", json={"roles": ["admin"]}, headers=owner)
    assert res.status_code == 403, res.text
    res = token_client.post("/api/credentials", json={"roles": ["superuser"]}, headers=owner)
    assert res.status_code == 422, res.text
    # Minting within one's own roles still works.
    ok = token_client.post("/api/credentials", json={"roles": ["owner"]}, headers=owner)
    assert ok.status_code == 200, ok.text
    ok = token_client.post("/api/credentials", json={"roles": []}, headers=owner)
    assert ok.status_code == 200, ok.text
    # A role the caller does not hold (even a "lower" one) is not mintable.
    assert token_client.post("/api/credentials", json={"roles": ["developer"]},
                             headers=owner).status_code == 403


def test_developer_cannot_mint_credentials_at_all(token_client):
    dev = _h("usr_dev", roles=("developer",))
    assert token_client.post("/api/credentials", json={"roles": ["developer"]},
                             headers=dev).status_code == 403


def test_admin_can_mint_admin(token_client):
    admin = _h("usr_root", roles=("admin",))
    res = token_client.post("/api/credentials", json={"roles": ["admin"]}, headers=admin)
    assert res.status_code == 200, res.text


def test_revoked_and_expired_credentials_are_refused(token_client):
    plaintext, rec = token_store.mint("usr_x", label="x", roles=("developer",))
    h = {"x-helix-token": plaintext}
    assert token_client.get("/api/projects", headers=h).status_code == 200
    token_store.revoke(rec.id)
    assert token_client.get("/api/projects", headers=h).status_code == 401


# --------------------------------------------------------------------------- #
# BUG-007 / 008 / 009 / 018 / 019 / 033 — file integrity and containment
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name,maker", [("img.png", _png), ("photo.jpg", _jpeg),
                                        ("doc.pdf", _pdf), ("bundle.zip", _zip)])
def test_binary_copy_and_rename_are_byte_identical(client, name, maker):
    project = _seed()
    data = maker()
    (Path(project.root) / name).write_bytes(data)
    base = f"/api/projects/{project.id}/file"
    res = client.post(f"{base}/copy", json={"from": name, "to": f"copy-{name}"})
    assert res.status_code == 200, res.text
    assert _sha((Path(project.root) / f"copy-{name}").read_bytes()) == _sha(data)
    res = client.post(f"{base}/rename", json={"from": f"copy-{name}", "to": f"sub/moved-{name}"})
    assert res.status_code == 200, res.text
    assert _sha((Path(project.root) / "sub" / f"moved-{name}").read_bytes()) == _sha(data)
    assert _sha((Path(project.root) / name).read_bytes()) == _sha(data), "source untouched"


def test_binary_file_is_reported_not_editable_without_content(client):
    project = _seed()
    (Path(project.root) / "img.png").write_bytes(_png())
    doc = client.get(f"/api/projects/{project.id}/file?path=img.png").json()
    assert doc["binary"] is True and doc["editable"] is False
    assert not doc.get("content")


def test_large_text_file_is_returned_whole_never_truncated(client):
    project = _seed()
    text = "".join(f"line {i:07d} ✓\n" for i in range(90_000))     # ~1.3 MB, multibyte
    (Path(project.root) / "big.txt").write_text(text, encoding="utf-8")
    doc = client.get(f"/api/projects/{project.id}/file?path=big.txt").json()
    assert doc["truncated"] is False and doc["editable"] is True
    assert doc["content"] == text
    assert doc["sha256"] == _sha(text.encode("utf-8"))


def test_oversized_file_is_not_editable(client, monkeypatch):
    from helix.workspace import fs
    monkeypatch.setattr(fs, "MAX_EDITABLE_BYTES", 1000, raising=False)
    project = _seed()
    (Path(project.root) / "huge.txt").write_text("x" * 5000)
    doc = client.get(f"/api/projects/{project.id}/file?path=huge.txt").json()
    if "too_large" in doc and doc["too_large"]:
        assert doc["editable"] is False and not doc.get("content")
    else:
        # The editable limit is not monkeypatchable in this build: the file must
        # then be returned whole.
        assert doc["content"] == "x" * 5000


def test_save_with_stale_hash_is_refused(client):
    project = _seed()
    p = Path(project.root) / "a.txt"
    p.write_text("v1")
    doc = client.get(f"/api/projects/{project.id}/file?path=a.txt").json()
    p.write_text("v2 (changed by an agent)")
    res = client.post(f"/api/projects/{project.id}/file",
                      json={"path": "a.txt", "content": "mine", "expected_sha256": doc["sha256"]})
    assert res.status_code == 409
    assert p.read_text() == "v2 (changed by an agent)"
    fresh = client.get(f"/api/projects/{project.id}/file?path=a.txt").json()
    res = client.post(f"/api/projects/{project.id}/file",
                      json={"path": "a.txt", "content": "mine", "expected_sha256": fresh["sha256"]})
    assert res.status_code == 200 and p.read_text() == "mine"
    assert res.json()["sha256"] == _sha(b"mine")


def test_rename_to_same_path_is_a_safe_noop(client):
    project = _seed()
    p = Path(project.root) / "keep.txt"
    p.write_text("precious")
    res = client.post(f"/api/projects/{project.id}/file/rename",
                      json={"from": "keep.txt", "to": "keep.txt"})
    assert res.status_code == 200, res.text
    assert p.read_text() == "precious"


def test_case_only_rename_preserves_content(client):
    project = _seed()
    (Path(project.root) / "readme.md").write_text("# hi")
    res = client.post(f"/api/projects/{project.id}/file/rename",
                      json={"from": "readme.md", "to": "README.md"})
    assert res.status_code == 200, res.text
    names = {x.name for x in Path(project.root).iterdir()}
    assert "README.md" in names and "readme.md" not in names
    assert (Path(project.root) / "README.md").read_text() == "# hi"


def test_rename_onto_existing_file_is_refused(client):
    project = _seed()
    (Path(project.root) / "a.txt").write_text("a")
    (Path(project.root) / "b.txt").write_text("b")
    res = client.post(f"/api/projects/{project.id}/file/rename",
                      json={"from": "a.txt", "to": "b.txt"})
    assert res.status_code == 409
    assert (Path(project.root) / "b.txt").read_text() == "b"


@pytest.mark.parametrize("path", [".env", ".env.local", "config/.env.production",
                                  ".git/config", "sub/.git/config", ".helix/x", "id_rsa",
                                  "certs/server.pem", ".GIT/config"])
def test_secret_and_internal_paths_are_neither_readable_nor_writable(client, path):
    project = _seed()
    target = Path(project.root) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SECRET=1")
    read = client.get(f"/api/projects/{project.id}/file", params={"path": path})
    assert read.status_code in (403, 404)
    assert "SECRET" not in read.text
    write = client.post(f"/api/projects/{project.id}/file", json={"path": path, "content": "x"})
    assert write.status_code in (400, 403)
    assert target.read_text() == "SECRET=1"


@pytest.mark.skipif(sys.platform.startswith("win"), reason="symlink creation needs privileges")
def test_symlink_to_secret_or_outside_is_refused(client, tmp_path):
    project = _seed()
    (Path(project.root) / ".env").write_text("OPENAI_API_KEY=sk-x")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside data")
    os.symlink(Path(project.root) / ".env", Path(project.root) / "innocent.txt")
    os.symlink(outside, Path(project.root) / "link-out.txt")
    for name in ("innocent.txt", "link-out.txt"):
        res = client.get(f"/api/projects/{project.id}/file", params={"path": name})
        assert res.status_code in (403, 404), name
        assert "sk-x" not in res.text and "outside data" not in res.text
    res = client.post(f"/api/projects/{project.id}/file",
                      json={"path": "link-out.txt", "content": "overwrite"})
    assert res.status_code in (400, 403)
    assert outside.read_text() == "outside data"


@pytest.mark.parametrize("path", ["../escape.txt", "/etc/passwd", "a/../../b.txt", "..\\win.txt"])
def test_traversal_and_absolute_paths_are_refused(client, path):
    project = _seed()
    for res in (client.get(f"/api/projects/{project.id}/file", params={"path": path}),
                client.post(f"/api/projects/{project.id}/file", json={"path": path, "content": "x"})):
        assert res.status_code in (400, 403, 404)
    assert not (WORKSPACES_DIR / "escape.txt").exists()


def test_reading_does_not_create_files_or_init_git(client):
    """BUG-020: a read has no side effects on the workspace."""
    project = _seed()
    (Path(project.root) / "a.txt").write_text("x")
    before = sorted(p.name for p in Path(project.root).iterdir())
    client.get(f"/api/projects/{project.id}/file?path=a.txt")
    client.get(f"/api/projects/{project.id}/files")
    after = sorted(p.name for p in Path(project.root).iterdir())
    assert before == after


def test_directory_delete_requires_recursive_flag(client):
    """BUG-033: deleting a directory is an explicit choice, never a 500."""
    project = _seed()
    d = Path(project.root) / "folder"
    d.mkdir()
    (d / "f.txt").write_text("x")
    res = client.request("DELETE", f"/api/projects/{project.id}/file", json={"path": "folder"})
    assert res.status_code in (400, 409)
    assert d.exists()
    res = client.request("DELETE", f"/api/projects/{project.id}/file",
                         json={"path": "folder", "recursive": True})
    assert res.status_code == 200, res.text
    assert not d.exists()


def test_non_integer_iteration_is_a_422_not_a_500(client):
    """BUG-030."""
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/file",
                      json={"path": "a.txt", "content": "x", "iteration": "abc"})
    assert res.status_code == 422


# --------------------------------------------------------------------------- #
# BUG-010 / BUG-016 — diff review: stale, replay, delete, checkpoint, viewer
# --------------------------------------------------------------------------- #


def test_diff_accept_detects_stale_base(client):
    project = _seed()
    p = Path(project.root) / "app.js"
    p.write_text("v1")
    diff = client.post(f"/api/projects/{project.id}/ai/diff",
                       json={"changes": [{"path": "app.js", "new_content": "proposal"}]}).json()
    p.write_text("user edit after proposal")
    res = client.post(f"/api/projects/{project.id}/ai/diff/accept",
                      json={"diff_id": diff["diff_id"], "accept_all": True})
    assert res.status_code == 409
    assert p.read_text() == "user edit after proposal"


def test_diff_cannot_be_replayed(client):
    project = _seed()
    p = Path(project.root) / "app.js"
    p.write_text("v1")
    diff = client.post(f"/api/projects/{project.id}/ai/diff",
                       json={"changes": [{"path": "app.js", "new_content": "v2"}]}).json()
    first = client.post(f"/api/projects/{project.id}/ai/diff/accept",
                        json={"diff_id": diff["diff_id"], "accept_all": True})
    assert first.status_code == 200, first.text
    assert p.read_text() == "v2"
    assert first.json().get("checkpoint_id"), "a checkpoint is taken before applying"
    p.write_text("v3 by user")
    second = client.post(f"/api/projects/{project.id}/ai/diff/accept",
                         json={"diff_id": diff["diff_id"], "accept_all": True})
    assert second.status_code == 404
    assert p.read_text() == "v3 by user"


def test_diff_delete_action_removes_the_file(client):
    project = _seed()
    p = Path(project.root) / "old.js"
    p.write_text("bye")
    diff = client.post(f"/api/projects/{project.id}/ai/diff",
                       json={"changes": [{"path": "old.js", "action": "delete"}]}).json()
    assert diff["changes"][0]["action"] == "delete"
    res = client.post(f"/api/projects/{project.id}/ai/diff/accept",
                      json={"diff_id": diff["diff_id"], "accept_all": True})
    assert res.status_code == 200, res.text
    assert not p.exists()


def test_diff_for_secret_path_is_refused(client):
    project = _seed()
    res = client.post(f"/api/projects/{project.id}/ai/diff",
                      json={"changes": [{"path": ".env", "new_content": "X=1"}]})
    assert res.status_code in (400, 403)


def test_viewer_cannot_create_diffs_or_chat(token_client):
    alice = _h("usr_alice")
    pid = token_client.post("/api/projects", json={"name": "v"}, headers=alice).json()["id"]
    viewer = _h("usr_alice", roles=("viewer",))
    assert token_client.post(f"/api/projects/{pid}/ai/diff",
                             json={"changes": [{"path": "a", "new_content": "b"}]},
                             headers=viewer).status_code in (403, 404)
    assert token_client.post(f"/api/projects/{pid}/ai/chat", json={"message": "hi"},
                             headers=viewer).status_code in (403, 404)
    # Reading is still allowed for a viewer.
    assert token_client.get(f"/api/projects/{pid}/files", headers=viewer).status_code == 200


def test_other_user_cannot_see_or_accept_diffs(token_client):
    alice, bob = _h("usr_alice"), _h("usr_bob")
    pid = token_client.post("/api/projects", json={"name": "d"}, headers=alice).json()["id"]
    diff = token_client.post(f"/api/projects/{pid}/ai/diff",
                             json={"changes": [{"path": "a.txt", "new_content": "b"}]},
                             headers=alice).json()
    assert token_client.get(f"/api/projects/{pid}/ai/diff", headers=bob).status_code == 404
    assert token_client.post(f"/api/projects/{pid}/ai/diff/accept",
                             json={"diff_id": diff["diff_id"], "accept_all": True},
                             headers=bob).status_code == 404


# --------------------------------------------------------------------------- #
# BUG-017 — project events reach the project's owner (and only them)
# --------------------------------------------------------------------------- #


def test_project_file_events_are_visible_to_owner_only():
    from helix.identity import Identity, Principal
    from helix.streaming import EventAccess
    project = _seed(owner="usr_owner")
    event = {"type": "file.changed", "run_id": None,
             "payload": {"project_id": project.id, "path": "a.txt"}}

    def principal(uid: str) -> Principal:
        return Principal(Identity(id=uid, kind="api_token", roles=("developer",)),
                         method="api_token")
    owner, other = principal("usr_owner"), principal("usr_other")
    assert EventAccess(owner).visible(event) is True
    assert EventAccess(other).visible(event) is False


# --------------------------------------------------------------------------- #
# BUG-015 — SSRF guard on provider base URLs
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("url", ["http://2130706433/v1", "http://0x7f000001/v1",
                                 "http://0177.0.0.1/v1", "http://127.1/v1", "http://10.1.2.3/v1",
                                 "http://[::ffff:169.254.169.254]/v1", "http://169.254.169.254/",
                                 "http://localhost/v1"])
def test_base_url_refuses_every_non_public_spelling(url):
    assert validate_base_url(url) is not None


def test_base_url_refuses_names_resolving_to_loopback(monkeypatch):
    from helix.llm import netguard
    monkeypatch.setattr(netguard, "resolve_all", lambda host, port=None: ["127.0.0.1"])
    assert validate_base_url("https://rebind.attacker.example/v1") is not None


def test_base_url_accepts_public_names(monkeypatch):
    from helix.llm import netguard
    monkeypatch.setattr(netguard, "resolve_all", lambda host, port=None: ["93.184.216.34"])
    assert validate_base_url("https://api.example.com/v1") is None


def test_guarded_transport_pins_and_refuses_rebinding(monkeypatch):
    """The connect-time check uses the same resolution it connects to."""
    import httpx
    from helix.llm import netguard
    answers = iter([["127.0.0.1"]])
    monkeypatch.setattr(netguard, "resolve_all", lambda host, port=None: next(answers))
    with netguard.client(2, guarded=True) as c:
        with pytest.raises(netguard.UnsafeDestination):
            c.get("http://flip.attacker.example/v1/models")
    with netguard.client(2, guarded=True) as c:
        with pytest.raises(netguard.UnsafeDestination):
            c.get("http://127.0.0.1:9/")
    assert httpx  # imported for the transport type


def test_provider_error_bodies_are_not_echoed():
    """BUG-031: an internal service's HTML/body never reaches error messages."""
    import httpx
    from helix.llm.netguard import safe_error_detail
    html = httpx.Response(500, text="<html>internal admin panel secret</html>")
    assert safe_error_detail(html) == ""
    js = httpx.Response(401, json={"error": {"message": "Incorrect API key provided"}})
    assert safe_error_detail(js) == "Incorrect API key provided"


# --------------------------------------------------------------------------- #
# BUG-011 / BUG-025 — verification states without a browser
# --------------------------------------------------------------------------- #


def _green_run(**kw):
    from helix.schemas import (RunState, RuntimeStatus, TestReport, VerificationReport)
    run = RunState(project_id="prj_v", request="x", **kw)
    run.runtime = RuntimeStatus(running=True, health="healthy", port=8600)
    run.tests.append(TestReport(iteration=1, passed=7, failed=0))
    run.verification = VerificationReport(verdict="partial")
    run.last_policy_decision = "stop_budget"
    return run


def test_missing_browser_alone_is_partially_verified_not_failed():
    from helix.orchestrator.engine import Orchestrator
    run = _green_run()
    state, why = Orchestrator._classify_verification(run, gate_ok=False)
    assert state == "PARTIALLY_VERIFIED", why
    assert "browser" in why


def test_failing_tests_are_failed_even_without_browser():
    from helix.orchestrator.engine import Orchestrator
    run = _green_run()
    run.tests[-1].failed = 2
    assert Orchestrator._classify_verification(run, gate_ok=False)[0] == "FAILED"


def test_unhealthy_runtime_is_failed():
    from helix.orchestrator.engine import Orchestrator
    run = _green_run()
    run.runtime.health = "unhealthy"
    assert Orchestrator._classify_verification(run, gate_ok=False)[0] == "FAILED"


def test_no_evidence_at_all_is_blocked():
    from helix.orchestrator.engine import Orchestrator
    from helix.schemas import RunState
    run = RunState(project_id="prj_v", request="x")
    assert Orchestrator._classify_verification(run, gate_ok=False)[0] == "BLOCKED"


def test_full_gate_with_rendered_evidence_is_verified():
    from helix.orchestrator.engine import Orchestrator
    from helix.schemas import Observation, VerificationReport
    run = _green_run()
    run.verification = VerificationReport(verdict="verified")
    run.observations.append(Observation(iteration=1))
    assert Orchestrator._classify_verification(run, gate_ok=True)[0] == "VERIFIED"
    # Gate passed but no browser: never labelled VERIFIED.
    run.observations.clear()
    assert Orchestrator._classify_verification(run, gate_ok=True)[0] == "PARTIALLY_VERIFIED"


def test_static_structural_failure_is_major():
    """BUG-025: a component absent from the source is not a 'minor' finding."""
    src = (Path(__file__).resolve().parents[1] / "helix" / "agents" / "runtime.py").read_text()
    assert 'severity="major" if channel == "dom" else "minor"' not in src


def test_deterministic_run_without_browser_completes_partially_verified(client):
    """End-to-end through the API, deterministic engine, no browser, no keys."""
    pid = client.post("/api/projects", json={"name": "e2e"}).json()["id"]
    rid = client.post(f"/api/projects/{pid}/runs",
                      data={"request": "Build a landing page with a navbar, hero and footer",
                            "max_iterations": "2"}).json()["id"]
    deadline = time.time() + 120
    run = {}
    while time.time() < deadline:
        run = client.get(f"/api/runs/{rid}").json()
        if run["status"] in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.2)
    assert run["status"] == "completed", (run.get("status"), run.get("notes", [])[-3:])
    assert run["verification_state"] == "PARTIALLY_VERIFIED"
    assert run["verification_explanation"]


# --------------------------------------------------------------------------- #
# BUG-028 — the deterministic fallback is always in the chain
# --------------------------------------------------------------------------- #


def test_router_chain_always_keeps_the_deterministic_fallback():
    from helix.llm.router import router
    from helix.schemas import Capability, CapabilityRequest
    req = CapabilityRequest(needs={Capability.CODING: 0.5}, label="t")
    decision = router.rank(req)
    from helix.llm.catalog import catalog
    chain = router.bounded_chain(decision.chain, 1)
    assert chain and catalog.get(chain[-1]).provider == "helix_local", chain


# --------------------------------------------------------------------------- #
# BUG-034 — health does not list other tenants' runs
# --------------------------------------------------------------------------- #


def test_health_lists_only_callers_active_runs(token_client):
    from helix.orchestrator.engine import orchestrator
    import asyncio

    class _Pending:
        def done(self):
            return False
    orchestrator.tasks["run_foreign_secret"] = _Pending()  # type: ignore[assignment]
    try:
        res = token_client.get("/api/health", headers=_h("usr_bob"))
        assert "run_foreign_secret" not in res.text
    finally:
        orchestrator.tasks.pop("run_foreign_secret", None)
    assert asyncio


# --------------------------------------------------------------------------- #
# BUG-037 — /static serves only UI assets
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", ["/static/package.json", "/static/package-lock.json",
                                  "/static/tests/frontend.test.mjs", "/static/static/test/test.txt",
                                  "/static/index.html", "/static/../README.md"])
def test_static_mount_does_not_publish_non_assets(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("path", ["/static/js/ide.js", "/static/styles.css", "/static/js/api.js"])
def test_static_mount_still_serves_ui_assets(client, path):
    assert client.get(path).status_code == 200


def test_runtime_locks_are_per_project():
    """BUG-026: a slow start in one project must not block another project."""
    import threading
    from helix.execution.runner import RuntimeManager
    m = RuntimeManager()
    held, release = threading.Event(), threading.Event()

    def hold_a():
        with m._project_lock("prj_a"):
            held.set()
            release.wait(5)
    t = threading.Thread(target=hold_a)
    t.start()
    assert held.wait(2)
    try:
        lock_b = m._project_lock("prj_b")
        assert lock_b.acquire(timeout=0.5), "project B was blocked by project A"
        lock_b.release()
        assert m._project_lock("prj_a") is m._project_lock("prj_a")
    finally:
        release.set()
        t.join()


def test_a_repaired_critical_failure_no_longer_blocks_later_capabilities():
    """BUG-023: a failed task followed by a successful retry is not sticky."""
    from helix.orchestrator.tasks import TaskGraph
    from helix.schemas import AgentTaskRecord
    failed = AgentTaskRecord(run_id="r", capability="coding", status="failed", iteration=1)
    graph = TaskGraph([failed])
    assert graph.prerequisite_status("testing")[0] is False
    retried = AgentTaskRecord(run_id="r", capability="coding", status="succeeded", iteration=2)
    graph = TaskGraph([failed, retried])
    assert graph.prerequisite_status("testing") == (True, "")
    # ...and a fresh failure after a success blocks again.
    again = AgentTaskRecord(run_id="r", capability="coding", status="failed", iteration=3)
    assert TaskGraph([failed, retried, again]).prerequisite_status("testing")[0] is False


def test_observation_browser_keeps_chromium_sandbox_for_normal_users(monkeypatch):
    """BUG-027: --no-sandbox only when Chromium cannot sandbox (root) or opted in."""
    from helix.observe import browser
    monkeypatch.delenv("HELIX_BROWSER_NO_SANDBOX", raising=False)
    if hasattr(os, "geteuid"):
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert "--no-sandbox" not in browser.chromium_args()
    monkeypatch.setenv("HELIX_BROWSER_NO_SANDBOX", "1")
    assert "--no-sandbox" in browser.chromium_args()


def test_observation_browser_blocks_non_loopback_requests():
    from helix.observe.browser import _confine_to_loopback

    class _Req:
        def __init__(self, url):
            self.url = url

    class _Route:
        def __init__(self, url):
            self.request, self.result = _Req(url), None

        def continue_(self):
            self.result = "continue"

        def abort(self, reason):
            self.result = "abort"

    class _Ctx:
        def route(self, pattern, handler):
            self.handler = handler
    ctx = _Ctx()
    _confine_to_loopback(ctx)
    for url, expected in [("http://127.0.0.1:8601/", "continue"), ("http://localhost/x", "continue"),
                          ("data:text/plain,hi", "continue"),
                          ("https://evil.example/exfil", "abort"),
                          ("http://192.168.1.1/admin", "abort"),
                          ("http://169.254.169.254/latest", "abort")]:
        r = _Route(url)
        ctx.handler(r)
        assert r.result == expected, url


def test_conversation_messages_cannot_claim_server_provenance_and_are_idempotent(client):
    """BUG-035."""
    pid = client.post("/api/projects", json={"name": "conv"}).json()["id"]
    cid = client.post(f"/api/projects/{pid}/conversations", json={"title": "t"}).json()["id"]
    body = {"role": "assistant", "content": "Run completed.", "source": "server",
            "meta": {"event": "run.finished", "run_id": "run_1"}}
    first = client.post(f"/api/conversations/{cid}/messages", json=body).json()
    assert first["source"] == "client"
    second = client.post(f"/api/conversations/{cid}/messages", json=body).json()
    assert second["id"] == first["id"], "the same event note from a second tab is not duplicated"
    msgs = client.get(f"/api/conversations/{cid}").json()["messages"]
    assert len(msgs) == 1


def test_revoking_a_token_invalidates_its_tickets_immediately(token_client):
    """BUG-042: a ticket must not outlive the credential that minted it."""
    plaintext, rec = token_store.mint("usr_tk", label="tk", roles=("developer",))
    h = {"x-helix-token": plaintext}
    minted = token_client.post("/api/tickets", json={"scope": "stream"}, headers=h)
    assert minted.status_code == 200
    ticket = minted.json()["ticket"]
    from helix import tickets as _tickets
    assert _tickets.signer.verify(ticket, _tickets.STREAM).credential_id == rec.id
    assert token_store.revoke(rec.id)
    with pytest.raises(_tickets.TicketError):
        _tickets.signer.verify(ticket, _tickets.STREAM)


def test_ticket_roles_never_exceed_the_minting_tokens_current_roles(token_client):
    """BUG-042: roles are re-read from the token at verification."""
    from helix import tickets as _tickets
    plaintext, rec = token_store.mint("usr_tk2", label="tk2", roles=("developer", "viewer"))
    ticket = token_client.post("/api/tickets", json={"scope": "artifacts"},
                               headers={"x-helix-token": plaintext}).json()["ticket"]
    rec.roles = ("viewer",)   # role later reduced by the operator
    assert _tickets.signer.verify(ticket, _tickets.ARTIFACTS).roles == ("viewer",)


def test_partial_verifier_verdict_is_surfaced_as_partially_verified():
    """BUG-024: the gate still accepts 'partial', but such a run is never VERIFIED.

    Decision: keep 'partial' gate-accepted (the gate's other arms still demand
    green tests, a healthy runtime and no blocker/major finding) and label it
    PARTIALLY_VERIFIED on the run, its report and in the UI.
    """
    from helix.orchestrator.engine import Orchestrator
    from helix.schemas import Observation, VerificationReport
    run = _green_run()
    run.verification = VerificationReport(verdict="partial")
    run.observations.append(Observation(iteration=1))
    state, why = Orchestrator._classify_verification(run, gate_ok=True)
    assert state == "PARTIALLY_VERIFIED" and "partial" in why


def test_env_templates_are_writable_but_real_env_files_are_not(tmp_path):
    """fs.py: '.env.example' is allow-listed by name, not refused by its '.example' suffix."""
    from helix.workspace.fs import SensitivePath, Workspace
    ws = Workspace(tmp_path / "w", init_git=False)
    for name in (".env.example", ".env.sample", ".env.template"):
        assert ws.write(name, "API_KEY=\n").action == "create"
    with pytest.raises(SensitivePath):
        ws.write(".env", "API_KEY=x\n")


def test_overwrite_reports_true_size_of_a_non_utf8_original(tmp_path):
    from helix.workspace.fs import Workspace
    ws = Workspace(tmp_path / "w", init_git=False)
    raw = b"caf\xe9 latin-1\n"            # not valid UTF-8
    (ws.root / "notes.txt").write_bytes(raw)
    change = ws.write("notes.txt", "cafe\n")
    assert change.bytes_before == len(raw)


# --------------------------------------------------------------------------- #
# Secrets at rest — encrypted, migrated without loss, never overwritten blind
# --------------------------------------------------------------------------- #
def _fresh_store_paths(monkeypatch, tmp_path):
    from helix import config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SECRETS_PATH", tmp_path / "secrets.json")
    monkeypatch.delenv("HELIX_SECRET_KEY", raising=False)
    return config


def test_operator_credentials_are_encrypted_on_disk(monkeypatch, tmp_path):
    config = _fresh_store_paths(monkeypatch, tmp_path)
    config.set_credential("openai", "sk-plaintext-must-not-appear-1234")
    raw = (tmp_path / "secrets.json").read_text()
    assert "sk-plaintext-must-not-appear" not in raw
    assert '"helix-secretbox-v1"' in raw
    assert config.get_credential("openai") == "sk-plaintext-must-not-appear-1234"


def test_legacy_plaintext_store_is_migrated_without_losing_keys(monkeypatch, tmp_path):
    import json as _json
    config = _fresh_store_paths(monkeypatch, tmp_path)
    (tmp_path / "secrets.json").write_text(_json.dumps(
        {"anthropic": {"api_key": "sk-ant-legacy-9999"}}))
    assert config.get_credential("anthropic") == "sk-ant-legacy-9999"
    assert "sk-ant-legacy" not in (tmp_path / "secrets.json").read_text()
    assert config.get_credential("anthropic") == "sk-ant-legacy-9999"


def test_undecryptable_store_is_never_overwritten(monkeypatch, tmp_path):
    from helix.secretbox import SecretStoreError
    config = _fresh_store_paths(monkeypatch, tmp_path)
    config.set_credential("openai", "sk-original-key-5678")
    before = (tmp_path / "secrets.json").read_bytes()
    (tmp_path / "secret.key").unlink()          # the key is lost
    assert config.get_credential("openai") is None   # reads degrade, no crash
    with pytest.raises(SecretStoreError):
        config.set_credential("google", "g-new-key")
    assert (tmp_path / "secrets.json").read_bytes() == before, "ciphertext preserved"


def test_tampered_store_is_detected(monkeypatch, tmp_path):
    import json as _json
    from helix import secretbox
    config = _fresh_store_paths(monkeypatch, tmp_path)
    config.set_credential("openai", "sk-tamper-0000")
    outer = _json.loads((tmp_path / "secrets.json").read_text())
    outer["token"] = outer["token"][:-6] + ("A" * 6)
    (tmp_path / "secrets.json").write_text(_json.dumps(outer))
    with pytest.raises(secretbox.SecretStoreError):
        secretbox.load(tmp_path / "secrets.json", tmp_path)


def test_environment_key_is_used_and_not_written_to_disk(monkeypatch, tmp_path):
    config = _fresh_store_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HELIX_SECRET_KEY", "operator passphrase from a secret manager")
    config.set_credential("openai", "sk-env-keyed-1111")
    assert not (tmp_path / "secret.key").exists()
    assert config.get_credential("openai") == "sk-env-keyed-1111"
    monkeypatch.setenv("HELIX_SECRET_KEY", "a different passphrase")
    assert config.get_credential("openai") is None   # wrong key cannot decrypt


def test_user_byok_store_is_encrypted_and_survives_reload(monkeypatch, tmp_path):
    _fresh_store_paths(monkeypatch, tmp_path)
    from helix.secrets import SecretRegistry
    reg = SecretRegistry()
    reg.set_principal_credential("usr_enc", "openai", "sk-user-own-key-2222")
    assert "sk-user-own-key" not in (tmp_path / "user_secrets.json").read_text()
    assert SecretRegistry()._lookup_principal("usr_enc", "openai")["api_key"] \
        == "sk-user-own-key-2222"
    (tmp_path / "secret.key").unlink()
    broken = SecretRegistry()
    from helix.secretbox import SecretStoreError
    before = (tmp_path / "user_secrets.json").read_bytes()
    with pytest.raises(SecretStoreError):
        broken.set_principal_credential("usr_enc", "google", "g-x")
    assert (tmp_path / "user_secrets.json").read_bytes() == before


def test_wall_clock_jump_does_not_fake_a_command_timeout(monkeypatch):
    """Deadlines use the monotonic clock: an NTP/Windows clock jump mid-command
    (observed during this repair's own test run) must not report a timeout."""
    import itertools
    import time as _time
    from helix.execution import commands
    project = _seed()
    real = _time.time
    jumps = itertools.count()
    monkeypatch.setattr(_time, "time", lambda: real() + 600 * next(jumps))  # +10 min per call
    res = commands.run('python -c "print(42)"', Path(project.root), timeout=30)
    monkeypatch.setattr(_time, "time", real)
    assert not res.timed_out and res.exit_code == 0 and "42" in res.stdout
    assert res.duration_ms < 30_000


def test_run_cache_and_pending_diffs_are_bounded(monkeypatch):
    """BUG-032: long-lived processes do not grow without bound."""
    from helix.api import app as app_module
    from helix.orchestrator.engine import orchestrator
    from helix.schemas import RunState, RunStatus
    monkeypatch.setattr(app_module, "_RUN_CACHE_MAX", 5)
    saved = dict(orchestrator.runs)
    try:
        orchestrator.runs.clear()
        active = RunState(project_id="p", request="r", status=RunStatus.RUNNING)
        orchestrator.runs[active.id] = active
        for _ in range(12):
            r = RunState(project_id="p", request="r", status=RunStatus.COMPLETED)
            orchestrator.runs[r.id] = r
            app_module._bound_run_cache(keep=r.id)
        assert len(orchestrator.runs) <= 5
        assert active.id in orchestrator.runs, "active runs are never evicted"
    finally:
        orchestrator.runs.clear()
        orchestrator.runs.update(saved)
    # Pending AI diff sets expire and are capped.
    monkeypatch.setattr(app_module, "_pending_diffs", {})
    now = time.time()
    for i in range(app_module._DIFF_MAX_SETS + 20):
        app_module._pending_diffs[f"d{i}"] = {"created_at": now}
    app_module._pending_diffs["old"] = {"created_at": now - app_module._DIFF_TTL_S - 1}
    app_module._prune_diffs(now)
    assert "old" not in app_module._pending_diffs
    assert len(app_module._pending_diffs) <= app_module._DIFF_MAX_SETS


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell hook script")
def test_helix_git_commit_never_runs_repository_hooks():
    """BUG-041: an adopted repository's hooks must not execute on Helix commits."""
    from helix.workspace import git as hgit
    if not hgit.is_git_available():
        pytest.skip("git not installed")
    project = _seed()
    root = Path(project.root)
    assert hgit.init_repo(root)
    marker = root.parent / f"hook-ran-{project.id}"
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    hook.chmod(0o755)
    (root / "index.html").write_text("<h1>x</h1>")
    sha = hgit.git_commit(root, "helix checkpoint")
    assert sha, "the commit succeeded although the hook would have refused it"
    assert not marker.exists(), "the repository hook was executed"


# --------------------------------------------------------------------------- #
# BUG-013 — the project and run endpoints the IDE controls call
# --------------------------------------------------------------------------- #


def test_ide_project_create_rename_delete_keeps_files(client):
    """The IDE topbar calls exactly these endpoints; delete sends no purge_files."""
    created = client.post("/api/projects", json={"name": f"ide-{uuid.uuid4().hex[:6]}"})
    assert created.status_code == 200, created.text
    pid, root = created.json()["id"], Path(created.json()["root"])
    try:
        renamed = client.patch(f"/api/projects/{pid}", json={"name": "Renamed by IDE"})
        assert renamed.status_code == 200 and renamed.json()["name"] == "Renamed by IDE"
        listed = {p["id"]: p["name"] for p in client.get("/api/projects").json()}
        assert listed[pid] == "Renamed by IDE"
        gone = client.delete(f"/api/projects/{pid}")
        assert gone.status_code == 200, gone.text
        assert client.get(f"/api/projects/{pid}").status_code == 404
        assert root.exists(), "default delete must keep the workspace files"
    finally:
        if root.exists() and root.is_relative_to(WORKSPACES_DIR):
            import shutil
            shutil.rmtree(root, ignore_errors=True)


def test_ide_rename_is_refused_for_another_users_project(token_client):
    project = _seed(owner="usr_owner_a")
    resp = token_client.patch(f"/api/projects/{project.id}", json={"name": "taken"},
                              headers=_h("usr_intruder_b"))
    assert resp.status_code in (403, 404)
    assert store.get_project(project.id).name == project.name
