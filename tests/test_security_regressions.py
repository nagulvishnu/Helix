"""Security regressions found while hardening for deployment.

Every test here corresponds to a defect that was reproduced against the code as
it stood, then fixed. They are kept as a separate file so the provenance is
obvious: none of these passed before.
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.checkpoints import CheckpointManager, build_manifest
from helix.config import WORKSPACES_DIR, settings
from helix.execution import commands
from helix.identity import token_store
from helix.schemas import Project
from helix.workspace.fs import Workspace, WorkspaceError


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    with TestClient(app) as c:
        yield c


def _h(user="usr_sec", roles=("developer",)):
    return {"x-helix-token": token_store.mint(user, label=user, roles=tuple(roles))[0]}


def _link_dir(link: Path, target: Path) -> bool:
    """Create a symlink, or a directory junction on Windows. False if neither works."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                             capture_output=True, text=True)
        return res.returncode == 0
    return False


@pytest.fixture
def escape_tree():
    """A workspace containing a link that points at a directory outside it."""
    base = WORKSPACES_DIR / f"esc-{uuid.uuid4().hex[:8]}"
    root = base / "project"
    outside = base / "outside"
    root.mkdir(parents=True)
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP-SECRET-OUTSIDE-THE-JAIL")
    (root / "index.html").write_text("<p>ok</p>")
    if not _link_dir(root / "link", outside):
        pytest.skip("neither symlinks nor junctions can be created here")
    return root, outside


# --------------------------------------------------------------------------- #
# links and junctions
# --------------------------------------------------------------------------- #
def test_jail_refuses_to_read_or_write_through_a_link(escape_tree):
    root, outside = escape_tree
    ws = Workspace(root)
    with pytest.raises(WorkspaceError):
        ws.read("link/secret.txt")
    with pytest.raises(WorkspaceError):
        ws.write("link/planted.html", "<p>x</p>")
    assert not (outside / "planted.html").exists()


def test_manifest_and_tree_do_not_walk_through_links(escape_tree):
    root, _ = escape_tree
    assert not any("secret" in p for p in build_manifest(root)), \
        "a manifest followed a link out of the workspace"
    assert not any("secret" in e["path"] for e in Workspace(root).tree())


def test_checkpoint_snapshots_never_copy_files_from_outside_the_workspace(escape_tree):
    """A hostile project can plant a link; a snapshot must not import what it points at."""
    root, _ = escape_tree
    mgr = CheckpointManager()
    mgr.enabled = False
    ck = mgr.checkpoint(root, run_id="run_links", label="baseline")
    copies = [p for p in (root / ".helix").rglob("secret.txt")]
    assert not copies, f"external file copied into the workspace: {copies}"
    assert "link/secret.txt" not in ck.manifest


def test_file_api_will_not_read_through_a_link(client, escape_tree):
    root, _ = escape_tree
    h = _h("usr_links")
    project = Project(name="links", slug=root.name, root=str(root), owner_id="usr_links")
    store.save_project(project)
    res = client.get(f"/api/projects/{project.id}/file", params={"path": "link/secret.txt"},
                     headers=h)
    assert res.status_code in (403, 404)
    assert "TOP-SECRET" not in res.text


# --------------------------------------------------------------------------- #
# command execution
# --------------------------------------------------------------------------- #
@pytest.fixture
def workdir():
    d = WORKSPACES_DIR / f"cmd-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_shell_metacharacters_are_data_not_syntax(workdir):
    for payload in ("&& python -c \"open('pwned','w').write('x')\"",
                    "; python -c \"open('pwned','w').write('x')\"",
                    "| python -c \"open('pwned','w').write('x')\"",
                    "$(python -c \"open('pwned','w').write('x')\")",
                    "`python -c \"open('pwned','w').write('x')\"`"):
        commands.run(f"python -c pass {payload}", workdir, timeout=20)
        assert not (workdir / "pwned").exists(), f"command injection via {payload!r}"


def test_a_binary_cannot_be_smuggled_in_by_giving_it_an_allowlisted_name(workdir, tmp_path):
    """Allowlisting ``python`` must not allow *any file* called ``python.exe``."""
    fake = tmp_path / ("python.exe" if os.name == "nt" else "python")
    fake.write_text("not really python")
    for spelled in (str(fake), f'"{fake}"', "./python", ".\\python.exe", "../python.exe",
                    str(workdir / "node.exe"), "/tmp/npm", "C:\\evil\\npm.cmd"):
        refusal = commands.validate(f"{spelled} -c pass", workdir)
        assert refusal, f"an arbitrary executable passed validation: {spelled}"


def test_the_interpreter_helix_runs_under_is_still_allowed(workdir):
    assert commands.validate(f'"{sys.executable}" -c pass', workdir) is None
    assert commands.validate("python -c pass", workdir) is None
    assert commands.validate("pytest -q", workdir) is None


def test_project_local_tool_shims_are_allowed_only_from_node_modules_bin(workdir):
    bin_dir = workdir / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True)
    shim = bin_dir / ("vite.cmd" if os.name == "nt" else "vite")
    shim.write_text("shim")
    assert commands.validate(f"{shim} --port 1", workdir) is None
    elsewhere = workdir / "vite.cmd" if os.name == "nt" else workdir / "vite"
    elsewhere.write_text("shim")
    assert commands.validate(f"{elsewhere} --port 1", workdir) is not None


# --------------------------------------------------------------------------- #
# filenames and downloads
# --------------------------------------------------------------------------- #
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_hostile_upload_filenames_are_sanitised_end_to_end(client, monkeypatch):
    h = _h("usr_names")
    pid = client.post("/api/projects", json={"name": "names"}, headers=h).json()["id"]
    from helix.orchestrator.engine import orchestrator
    monkeypatch.setattr(orchestrator, "start", lambda run: None)
    names = ['a"b.png', "../../evil.png", "..\\..\\evil.png", "x;y=z.png",
             "na\u202eme.png", "tab\there.png", "con.png", "a" * 300 + ".png"]
    for name in names:
        res = client.post(f"/api/projects/{pid}/runs", data={"request": "x"},
                          files=[("references", (name, PNG, "image/png"))], headers=h)
        assert res.status_code == 200, (name, res.text)
        run = store.get_run(res.json()["id"])
        art = store.get_artifact(run.reference_artifacts[0])
        assert art is not None
        stored = art.filename
        assert "/" not in stored and "\\" not in stored and ".." not in stored.split(".")[0:1]
        assert all(c.isalnum() or c in "._- " for c in stored), repr(stored)
        assert len(stored) <= 120
        dl = client.get(f"/api/artifacts/{art.id}", headers=h)
        assert dl.status_code == 200
        disp = dl.headers.get("content-disposition", "")
        assert "\r" not in disp and "\n" not in disp
        assert disp.count('"') in (0, 2), f"header parameter injection via {name!r}: {disp}"
        assert dl.headers["x-content-type-options"] == "nosniff"
        assert dl.headers["content-type"].startswith("image/png")
        from helix.governance import governor
        governor.release_run("usr_names", run.id)    # start() is stubbed: free the slot


def test_a_polyglot_upload_is_served_as_an_image_and_never_sniffed_as_html(client, monkeypatch):
    h = _h("usr_poly")
    pid = client.post("/api/projects", json={"name": "poly"}, headers=h).json()["id"]
    from helix.orchestrator.engine import orchestrator
    monkeypatch.setattr(orchestrator, "start", lambda run: None)
    polyglot = PNG + b"<html><script>alert(1)</script></html>"
    res = client.post(f"/api/projects/{pid}/runs", data={"request": "x"},
                      files=[("references", ("p.png", polyglot, "image/png"))], headers=h)
    assert res.status_code == 200
    art_id = store.get_run(res.json()["id"]).reference_artifacts[0]
    dl = client.get(f"/api/artifacts/{art_id}", headers=h)
    assert dl.headers["content-type"].startswith("image/png")
    assert dl.headers["x-content-type-options"] == "nosniff"
    assert "text/html" not in dl.headers["content-type"]


# --------------------------------------------------------------------------- #
# rate-limit bypass attempts
# --------------------------------------------------------------------------- #
def test_the_run_creation_tier_cannot_be_dodged_by_headers_or_projects(client, monkeypatch):
    from helix.orchestrator.engine import orchestrator

    monkeypatch.setattr(orchestrator, "start", lambda run: None)
    monkeypatch.setattr(settings.governance, "max_concurrent_runs", 1000)
    monkeypatch.setattr(settings.governance, "max_concurrent_runs_per_project", 1000)
    limit = settings.rate_limits.run_create.limit
    h = _h("usr_flood")
    pids = [client.post("/api/projects", json={"name": f"f{i}"}, headers=h).json()["id"]
            for i in range(3)]
    codes = []
    for i in range(limit + 4):
        headers = {**h, "x-request-id": f"fresh-{i}", "x-forwarded-for": f"198.51.100.{i}",
                   "x-real-ip": f"203.0.113.{i}"}
        res = client.post(f"/api/projects/{pids[i % 3]}/runs", data={"request": "x"},
                          headers=headers)
        codes.append(res.status_code)
    assert codes[:limit] == [200] * limit
    assert set(codes[limit:]) == {429}, codes
    body = res.json()
    assert body["error"] == "rate_limited" and body["tier"] == "run_create"
    assert "usr_flood" not in res.text and "bucket" not in res.text.lower()
    # Another principal keeps their own budget.
    other = _h("usr_calm")
    pid = client.post("/api/projects", json={"name": "calm"}, headers=other).json()["id"]
    assert client.post(f"/api/projects/{pid}/runs", data={"request": "x"},
                       headers=other).status_code == 200


def test_spoofed_forwarding_headers_do_not_reset_the_failed_auth_throttle(client):
    limit = settings.rate_limits.auth_failure.limit
    codes = []
    for i in range(limit + 5):
        codes.append(client.get("/api/projects", headers={
            "x-helix-token": f"hlx_nope{i}.{'a' * 30}",
            "x-forwarded-for": f"192.0.2.{i % 250}"}).status_code)
    assert 429 in codes, "rotating X-Forwarded-For escaped the credential-guessing brake"


def test_every_api_response_advertises_its_tier(client):
    res = client.get("/api/agents", headers=_h("usr_tier"))
    assert res.headers["x-ratelimit-tier"] == "api_read"
    assert res.headers["x-ratelimit-limit"] == str(settings.rate_limits.api_read.limit)


def test_reads_are_not_charged_against_the_expensive_tiers(client, monkeypatch):
    h = _h("usr_cheap")
    for _ in range(40):
        assert client.get("/api/projects", headers=h).status_code == 200
    from helix.ratelimit import limiter
    assert limiter.check("run_create", "usr_cheap").remaining >= settings.rate_limits.run_create.limit - 1
