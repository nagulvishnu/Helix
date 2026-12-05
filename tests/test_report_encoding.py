"""Encoding regressions for the run report HTTP endpoint."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from helix import store
from helix.api.app import app
from helix.config import WORKSPACES_DIR
from helix.schemas import Project, RunState


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _seed_run(owner: str = "usr_local") -> RunState:
    name = f"report-encoding-{uuid.uuid4().hex[:8]}"
    root = WORKSPACES_DIR / name
    root.mkdir(parents=True, exist_ok=True)
    project = Project(name=name, slug=name, root=str(root), owner_id=owner)
    store.save_project(project)
    run = RunState(project_id=project.id, request="x", status="completed", owner_id=owner)
    store.save_run(run)
    return run


def _request(client: TestClient, run: RunState, data: bytes | None = None):
    if data is not None:
        store.put_artifact(data, "report", f"report-{run.id}.md", run_id=run.id)
    return client.get(f"/api/runs/{run.id}/report")


def test_ascii_report_is_returned():
    with TestClient(app) as client:
        res = _request(client, _seed_run(), b"# ASCII\n\nPlain text.\n")
    assert res.status_code == 200
    assert res.text == "# ASCII\n\nPlain text.\n"


def test_utf8_report_preserves_symbols_and_non_latin_text():
    text = "# Café — ✅ 日本語\n\nΩ ≈ π\n"
    with TestClient(app) as client:
        res = _request(client, _seed_run(), text.encode("utf-8"))
    assert res.status_code == 200
    assert res.text == text


def test_smart_quotes_and_special_punctuation_are_preserved():
    text = "“Quoted” — it’s fine…\n"
    with TestClient(app) as client:
        res = _request(client, _seed_run(), text.encode("utf-8"))
    assert res.status_code == 200
    assert res.text == text


def test_problematic_character_from_existing_report_is_decoded():
    text = "- ❗ **Text content outside the viewport**\n"
    with TestClient(app) as client:
        res = _request(client, _seed_run(), text.encode("utf-8"))
    assert res.status_code == 200
    assert "❗" in res.text
    assert "Text content outside the viewport" in res.text
    assert "\ufffd" not in res.text


def test_missing_report_and_missing_blob_return_404():
    with TestClient(app) as client:
        run = _seed_run()
        assert client.get(f"/api/runs/{run.id}/report").status_code == 404
        art = store.put_artifact(b"# gone\n", "report", f"gone-{run.id}.md", run_id=run.id)
        path = store.artifact_path(art.id)
        assert path is not None
        path.unlink()
        assert client.get(f"/api/runs/{run.id}/report").status_code == 404


def test_undecodable_content_is_a_controlled_error_without_path_leak():
    with TestClient(app) as client:
        res = _request(client, _seed_run(), b"# Broken\n\x81\x8d\x8f\n")
    assert res.status_code == 422
    body = res.text
    assert "UnicodeDecodeError" not in body
    assert "codec" not in body
    assert "artifacts" not in body
    assert "\\" not in body


def test_report_response_is_valid_markdown_with_utf8_content_type():
    with TestClient(app) as client:
        res = _request(client, _seed_run(), "# Verified\n\n- ✅ passed\n".encode("utf-8"))
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/markdown")
    assert "charset=utf-8" in res.headers["content-type"].lower()
    assert res.text.startswith("# Verified\n")


def test_ownership_and_path_restrictions_are_enforced(client, monkeypatch, tmp_path):
    other = _seed_run(owner="usr_other")
    assert client.get(f"/api/runs/{other.id}/report").status_code == 404

    secret = tmp_path / "outside.md"
    secret.write_text("# SECRET OUTSIDE\n", encoding="utf-8")
    assert store.artifact_path(str(secret)) is None
    monkeypatch.setattr(store, "list_artifacts", lambda _rid: [
        SimpleNamespace(id=str(secret), kind="report")])
    res = client.get(f"/api/runs/{_seed_run().id}/report")
    assert res.status_code == 404
    assert "SECRET OUTSIDE" not in res.text


def test_legacy_cp1252_report_is_decoded_explicitly():
    text = "# Legacy\n“quoted”\n"
    with TestClient(app) as client:
        res = _request(client, _seed_run(), text.encode("cp1252"))
    assert res.status_code == 200
    assert res.text == text


def test_strict_reader_never_replaces_invalid_characters():
    from helix.api.app import _ReportDecodeError, _read_report_markdown

    with pytest.raises(_ReportDecodeError):
        _read_report_markdown(_seed_run_blob(b"\x81\x8d"))


def _seed_run_blob(data: bytes):
    art = store.put_artifact(data, "report", f"blob-{uuid.uuid4().hex}.md")
    path = store.artifact_path(art.id)
    assert path is not None
    return path
