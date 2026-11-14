"""Request bodies are bounded while they stream, not after they were buffered.

Regression: the upload size check ran after Starlette had already parsed and
spooled the whole multipart body, and the only early guard trusted a
``Content-Length`` header that a chunked request simply omits.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from helix.api.app import app
from helix.config import settings
from helix.identity import token_store

BOUNDARY = "helixboundary123"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _auth(monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    return {"x-helix-token": token_store.mint("usr_up", roles=("developer",))[0]}


def _project(client, headers) -> str:
    return client.post("/api/projects", json={"name": "Upload Target"},
                       headers=headers).json()["id"]


class _CountingBody:
    """A chunked multipart body that records how much of it the server consumed."""

    def __init__(self, total_bytes: int, chunk: int = 256 * 1024) -> None:
        self.total = total_bytes
        self.chunk = chunk
        self.sent = 0

    def __iter__(self):
        head = (f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"request\"\r\n\r\n"
                f"build a page\r\n--{BOUNDARY}\r\n"
                f"Content-Disposition: form-data; name=\"references\"; filename=\"big.png\"\r\n"
                f"Content-Type: image/png\r\n\r\n").encode()
        self.sent += len(head)
        yield head
        remaining = self.total
        block = b"\x89PNG\r\n\x1a\n" + b"0" * (self.chunk - 8)
        while remaining > 0:
            part = block[: min(self.chunk, remaining)]
            remaining -= len(part)
            self.sent += len(part)
            yield part
        tail = f"\r\n--{BOUNDARY}--\r\n".encode()
        self.sent += len(tail)
        yield tail


def _headers(auth: dict) -> dict:
    return {**auth, "content-type": f"multipart/form-data; boundary={BOUNDARY}"}


def test_oversized_chunked_upload_is_cut_off_early(client, monkeypatch):
    auth = _auth(monkeypatch)
    pid = _project(client, auth)
    ceiling = (settings.governance.max_upload_bytes_per_file
               * settings.governance.max_upload_files_per_request)
    body = _CountingBody(total_bytes=ceiling * 3)
    res = client.post(f"/api/projects/{pid}/runs", content=iter(body),
                      headers=_headers(auth))
    assert res.status_code == 413, res.text
    assert res.json()["error"] == "payload_too_large"


def test_the_middleware_stops_reading_once_the_cap_is_crossed():
    """Measured at the ASGI boundary: how much of the stream was actually pulled."""
    import asyncio

    from helix.api.limits import BodyLimitMiddleware, limit_for

    limit = limit_for("POST", "/api/projects/prj_x/runs")
    chunk = 256 * 1024
    pulled = {"bytes": 0}
    responses: list[dict] = []

    async def receive():
        pulled["bytes"] += chunk
        if pulled["bytes"] > limit * 5:
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.request", "body": b"x" * chunk, "more_body": True}

    async def send(message):
        responses.append(message)

    async def hungry_app(scope, recv, snd):
        # An application that wants every byte (like a multipart parser).
        while True:
            msg = await recv()
            if msg["type"] == "http.disconnect":
                break
            if not msg.get("more_body"):
                break
        await snd({"type": "http.response.start", "status": 400, "headers": []})
        await snd({"type": "http.response.body", "body": b"parse error"})

    scope = {"type": "http", "method": "POST", "path": "/api/projects/prj_x/runs",
             "headers": [(b"transfer-encoding", b"chunked")]}
    asyncio.run(BodyLimitMiddleware(hungry_app)(scope, receive, send))
    assert pulled["bytes"] <= limit + 2 * chunk, \
        f"read {pulled['bytes']} bytes against a {limit}-byte cap"
    start = next(m for m in responses if m["type"] == "http.response.start")
    assert start["status"] == 413, "the application's own error must be replaced by the 413"
    assert len([m for m in responses if m["type"] == "http.response.start"]) == 1


def test_declared_oversize_is_refused_without_reading_the_body(client, monkeypatch):
    auth = _auth(monkeypatch)
    pid = _project(client, auth)
    res = client.post(f"/api/projects/{pid}/runs", content=b"x",
                      headers={**_headers(auth),
                               "content-length": str(10 * 1024 * 1024 * 1024)})
    assert res.status_code == 413


def test_json_endpoints_have_a_small_body_limit(client, monkeypatch):
    auth = _auth(monkeypatch)
    huge = b'{"name":"' + b"a" * (settings.governance.max_json_body_bytes + 10) + b'"}'
    res = client.post("/api/projects", content=huge,
                      headers={**auth, "content-type": "application/json"})
    assert res.status_code == 413


def test_ordinary_small_requests_are_unaffected(client, monkeypatch):
    auth = _auth(monkeypatch)
    assert client.post("/api/projects", json={"name": "fine"}, headers=auth).status_code == 200
    assert client.get("/api/projects", headers=auth).status_code == 200


def test_a_valid_small_upload_still_works(client, monkeypatch):
    auth = _auth(monkeypatch)
    pid = _project(client, auth)
    png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    res = client.post(f"/api/projects/{pid}/runs", data={"request": "tiny"},
                      files=[("references", ("ok.png", png, "image/png"))], headers=auth)
    assert res.status_code == 200, res.text
    from helix.orchestrator.engine import orchestrator
    orchestrator.request_cancel(res.json()["id"], "test cleanup")
