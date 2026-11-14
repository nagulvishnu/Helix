"""Read tickets: browser loads that cannot carry an auth header.

``EventSource``, ``<img>`` and ``<iframe>`` cannot send ``X-Helix-Token``. Without
tickets the shipped UI is unusable the moment real authentication is switched on.
The security properties matter more than the plumbing: scoped, short-lived,
and never a way around ownership.
"""
from __future__ import annotations

import http.server
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from _live import live_server
from helix import store, tickets
from helix.api.app import PREVIEW_CSP, app
from helix.config import settings
from helix.identity import Identity, Principal, token_store
from helix.ratelimit import limiter
from helix.schemas import Project, RunState


def _principal(uid="usr_t", roles=("developer",)) -> Principal:
    return Principal(identity=Identity(id=uid, kind="api_token", roles=tuple(roles)),
                     method="api_token")


# --------------------------------------------------------------------------- #
# the signer
# --------------------------------------------------------------------------- #
def test_round_trip_carries_the_subject_and_roles():
    s = tickets.TicketSigner("k" * 40)
    ticket, exp = s.mint(_principal("usr_a", ("viewer",)), tickets.STREAM)
    got = s.verify(ticket, tickets.STREAM)
    assert got.user_id == "usr_a" and got.roles == ("viewer",)
    assert got.principal().method == "ticket"
    assert exp > time.time()


def test_a_ticket_is_only_good_for_its_own_scope():
    s = tickets.TicketSigner("k" * 40)
    ticket, _ = s.mint(_principal(), tickets.STREAM)
    for other in (tickets.ARTIFACTS, tickets.PREVIEW + "prj_1", "stream "):
        with pytest.raises(tickets.TicketError):
            s.verify(ticket, other)
    pv, _ = s.mint(_principal(), tickets.PREVIEW + "prj_1")
    with pytest.raises(tickets.TicketError):
        s.verify(pv, tickets.PREVIEW + "prj_2")


def test_expired_tampered_and_foreign_tickets_are_refused():
    s = tickets.TicketSigner("k" * 40)
    ticket, _ = s.mint(_principal(), tickets.STREAM, ttl_s=1)
    time.sleep(1.2)
    with pytest.raises(tickets.TicketError, match="expired"):
        s.verify(ticket, tickets.STREAM)

    good, _ = s.mint(_principal("usr_a"), tickets.STREAM)
    head, body, sig = good.split(".")
    import base64
    import json
    forged_body = base64.urlsafe_b64encode(json.dumps(
        {"sub": "usr_admin", "rol": ["admin"], "scp": tickets.STREAM,
         "exp": time.time() + 999}).encode()).decode().rstrip("=")
    for bad in (f"{head}.{forged_body}.{sig}", f"{head}.{body}.{sig[:-2]}AA",
                f"{head}.{body}", "tk1..", "", "x" * 5000, good.replace("tk1", "tk2")):
        with pytest.raises(tickets.TicketError):
            s.verify(bad, tickets.STREAM)
    other = tickets.TicketSigner("z" * 40)
    with pytest.raises(tickets.TicketError):
        other.verify(good, tickets.STREAM)


def test_ttl_is_clamped():
    s = tickets.TicketSigner("k" * 40)
    _, exp = s.mint(_principal(), tickets.STREAM, ttl_s=10 ** 9)
    assert exp - time.time() <= tickets.MAX_TTL_S + 1
    _, exp = s.mint(_principal(), tickets.STREAM, ttl_s=-5)
    assert exp - time.time() <= 2


def test_an_unconfigured_key_is_per_process_and_reported_as_such(monkeypatch):
    monkeypatch.delenv("HELIX_TICKET_SECRET", raising=False)
    a, b = tickets.TicketSigner(), tickets.TicketSigner()
    assert a.ephemeral and b.ephemeral
    ticket, _ = a.mint(_principal(), tickets.STREAM)
    with pytest.raises(tickets.TicketError):
        b.verify(ticket, tickets.STREAM)
    assert not tickets.TicketSigner("s" * 40).ephemeral


# --------------------------------------------------------------------------- #
# HTTP behaviour
# --------------------------------------------------------------------------- #
@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    with TestClient(app) as c:
        yield c


def _tok(user, roles=("developer",)):
    return token_store.mint(user, label=user, roles=tuple(roles))[0]


def _mint(client, token, **body):
    return client.post("/api/tickets", json=body, headers={"x-helix-token": token})


def _project_run_artifact(owner):
    project = Project(name="t", slug=f"t-{owner}", root=".", owner_id=owner)
    store.save_project(project)
    run = RunState(project_id=project.id, request="x", owner_id=owner)
    store.save_run(run)
    art = store.put_artifact(b"\x89PNG-data", "screenshot", "s.png", run_id=run.id)
    return project, run, art


def test_minting_requires_authentication_and_a_known_scope(client):
    assert client.post("/api/tickets", json={"scope": "stream"}).status_code == 401
    alice = _tok("usr_alice")
    assert _mint(client, alice, scope="nonsense").status_code == 400
    body = _mint(client, alice, scope="stream").json()
    assert body["ticket"].startswith("tk1.") and body["expires_in"] > 0


def test_a_ticket_cannot_call_anything_but_its_one_read(client):
    alice = _tok("usr_alice")
    stream_ticket = _mint(client, alice, scope="stream").json()["ticket"]
    art_ticket = _mint(client, alice, scope="artifacts").json()["ticket"]
    for ticket in (stream_ticket, art_ticket):
        assert client.get("/api/projects", params={"ticket": ticket}).status_code == 401
        assert client.get("/api/me", params={"ticket": ticket}).status_code == 401
        assert client.post("/api/projects", params={"ticket": ticket},
                           json={"name": "x"}).status_code == 401
        assert client.delete("/api/projects/prj_x", params={"ticket": ticket}).status_code == 401
        assert client.post("/api/tickets", params={"ticket": ticket},
                           json={"scope": "stream"}).status_code == 401
    assert client.get("/api/artifacts/art_nope", params={"ticket": stream_ticket}).status_code == 401


def test_artifact_ticket_authenticates_but_ownership_still_decides(client):
    alice, mallory = _tok("usr_alice"), _tok("usr_mallory")
    _, _, mine = _project_run_artifact("usr_alice")
    _, _, theirs = _project_run_artifact("usr_mallory")
    ticket = _mint(client, alice, scope="artifacts").json()["ticket"]

    assert client.get(f"/api/artifacts/{mine.id}", params={"ticket": ticket}).status_code == 200
    # Authenticated as alice, but the artifact is mallory's: same 404 as "absent".
    hidden = client.get(f"/api/artifacts/{theirs.id}", params={"ticket": ticket})
    absent = client.get("/api/artifacts/art_doesnotexist", params={"ticket": ticket})
    assert hidden.status_code == absent.status_code == 404
    assert hidden.json() == absent.json()
    del mallory


def test_bad_tickets_are_401_and_throttled_like_bad_credentials(client):
    limit = settings.rate_limits.auth_failure.limit
    codes = [client.get("/api/stream", params={"ticket": f"tk1.bad{i}.sig"}).status_code
             for i in range(limit + 4)]
    assert codes[0] == 401 and 429 in codes
    limiter.reset()


def test_stream_ticket_opens_the_event_stream_without_a_header(monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    alice = _tok("usr_alice")
    with live_server() as base:
        minted = httpx.post(f"{base}/api/tickets", json={"scope": "stream"},
                            headers={"x-helix-token": alice}, timeout=10).json()
        with httpx.stream("GET", f"{base}/api/stream", params={"ticket": minted["ticket"]},
                          timeout=10) as ok:
            assert ok.status_code == 200
        assert httpx.get(f"{base}/api/stream", timeout=10).status_code == 401


# --------------------------------------------------------------------------- #
# preview
# --------------------------------------------------------------------------- #
class _UpstreamHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/huge"):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b"x" * (1024 * 1024))
            except OSError:
                pass
            return
        body = b"<html><body><script>window.hello=1</script>hi</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "session=stolen; Path=/")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def upstream(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    class _App:
        port = server.server_address[1]

        def alive(self):
            return True

    from helix.execution.runner import runtime_manager
    monkeypatch.setattr(runtime_manager, "get", lambda pid: _App())
    yield server
    server.shutdown()


def test_preview_ticket_serves_only_its_own_project_and_still_checks_ownership(client, upstream):
    alice, mallory = _tok("usr_alice"), _tok("usr_mallory")
    proj_a, _, _ = _project_run_artifact("usr_alice")
    proj_m, _, _ = _project_run_artifact("usr_mallory")

    minted = _mint(client, alice, scope="preview", project_id=proj_a.id).json()
    assert minted["url"] == f"/preview-t/{minted['ticket']}/{proj_a.id}/"
    ok = client.get(minted["url"])
    assert ok.status_code == 200 and "hi" in ok.text
    # Another project's path with this ticket: refused.
    assert client.get(f"/preview-t/{minted['ticket']}/{proj_m.id}/").status_code == 401
    # Nobody can mint a ticket for a project that is not theirs, nor learn it exists.
    assert _mint(client, mallory, scope="preview", project_id=proj_a.id).status_code == 404
    assert _mint(client, mallory, scope="preview",
                 project_id="prj_does_not_exist").status_code == 404
    # No ticket, no header: no preview.
    assert client.get(f"/preview/{proj_a.id}/").status_code == 401


def test_preview_is_sandboxed_even_as_a_top_level_page_and_strips_upstream_authority(client, upstream):
    alice = _tok("usr_alice")
    proj, _, _ = _project_run_artifact("usr_alice")
    url = _mint(client, alice, scope="preview", project_id=proj.id).json()["url"]
    res = client.get(url)
    csp = res.headers["content-security-policy"]
    assert csp == PREVIEW_CSP
    assert csp.startswith("sandbox "), "a top-level preview must still be an opaque origin"
    assert "allow-same-origin" not in csp
    assert "set-cookie" not in res.headers, "an upstream app must not set cookies on our origin"
    # The upstream app's own framing header is dropped; Helix's policy (the UI may
    # frame same-origin content) is what applies.
    assert res.headers["x-frame-options"] == "SAMEORIGIN"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert res.headers["x-content-type-options"] == "nosniff"


def test_preview_refuses_to_buffer_an_unbounded_upstream_body(client, upstream):
    alice = _tok("usr_alice")
    proj, _, _ = _project_run_artifact("usr_alice")
    url = _mint(client, alice, scope="preview", project_id=proj.id).json()["url"]
    res = client.get(url + "huge")
    assert res.status_code == 502
    assert "too large" in res.text.lower()
