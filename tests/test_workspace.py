"""Workspace isolation: agents may only touch files inside their project root."""
from __future__ import annotations

import pytest

from helix.workspace.fs import Workspace, WorkspaceError
from helix.workspace.repo import profile


@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path / "project")


def test_write_read_roundtrip(ws):
    change = ws.write("index.html", "<h1>hi</h1>", by="tester")
    assert change.action == "create"
    assert ws.read("index.html") == "<h1>hi</h1>"
    second = ws.write("index.html", "<h1>hey</h1>", by="tester")
    assert second.action == "update"
    assert second.added_lines and second.diff


@pytest.mark.parametrize("escape", [
    "../outside.txt",
    "../../etc/passwd",
    "assets/../../escape.css",
])
def test_paths_cannot_escape_the_root(ws, escape):
    with pytest.raises(WorkspaceError):
        ws.resolve(escape, for_write=True)


def test_absolute_paths_are_reinterpreted_inside_the_root(ws):
    """An absolute path is contained, never followed to the real filesystem."""
    resolved = ws.resolve("/etc/hosts", for_write=True)
    assert resolved.is_relative_to(ws.root)
    assert resolved == ws.root / "etc" / "hosts"


def test_protected_internal_directory_is_read_only(ws):
    with pytest.raises(WorkspaceError):
        ws.write(".helix/backups/evil.txt", "nope")


def test_unsupported_binary_types_are_refused(ws):
    with pytest.raises(WorkspaceError):
        ws.write("payload.exe", "MZ")


def test_oversized_writes_are_refused(tmp_path):
    small = Workspace(tmp_path / "p", max_file_bytes=64)
    with pytest.raises(WorkspaceError):
        small.write("big.txt", "x" * 1000)


def test_delete_keeps_a_backup(ws):
    ws.write("notes.md", "keep me")
    ws.delete("notes.md")
    assert not ws.exists("notes.md")
    backups = list((ws.root / ".helix" / "backups").rglob("*"))
    assert any(b.is_file() for b in backups), "a deletion must be recoverable"


def test_tree_and_stats_ignore_internals(ws):
    ws.write("index.html", "<p>x</p>")
    ws.write("assets/app.js", "console.log(1)")
    paths = {entry["path"] for entry in ws.tree()}
    assert "index.html" in paths and "assets/app.js" in paths
    assert not any(p.startswith(".helix") for p in paths)
    assert ws.stats()["files"] >= 2


def test_repo_profile_detects_an_existing_static_site(ws):
    ws.write("index.html", "<html><body><div data-helix-component='navbar'>n</div></body></html>")
    ws.write("assets/styles.css", "body{color:red}")
    prof = profile(ws)
    assert prof.file_count >= 2
    assert "index.html" in prof.entrypoints
    assert prof.run_command and "http.server" in prof.run_command
    assert "navbar" in prof.helix_components


def test_existing_projects_are_adopted_not_overwritten(ws):
    """The platform must respect a repository it did not create."""
    ws.write("index.html", "<html><body>legacy</body></html>")
    ws.write("package.json", '{"name":"legacy","scripts":{"start":"node server.js"}}')
    prof = profile(ws)
    assert prof.package_manager == "npm"
    assert not ws.exists("helix.project.json")   # nothing was generated behind the user's back
