"""The live event stream must not become a cross-tenant side channel.

Regression tests for: SSE streamed *every* user's events when ``run_id`` was
omitted, and run-less operational events (request paths, user ids, project
payloads, rate-limit subjects) reached every subscriber regardless of run.
"""
from __future__ import annotations

import json
import threading

import httpx
import pytest

from helix import store
from helix.bus import bus
from helix.config import settings
from helix.identity import token_store
from helix.schemas import Project, RunState

from _live import live_server


@pytest.fixture
def base():
    with live_server() as url:
        yield url


def _token(user_id: str, roles=("developer",)) -> str:
    plaintext, _ = token_store.mint(user_id, label=user_id, roles=tuple(roles))
    return plaintext


def _seed(owner: str, name: str) -> RunState:
    project = Project(name=name, slug=name.lower(), root=".", owner_id=owner)
    store.save_project(project)
    run = RunState(project_id=project.id, request="x", owner_id=owner)
    store.save_run(run)
    return run


def _collect_until(base: str, headers: dict, params: dict, publish, marker_type: str,
                   marker_run: str | None) -> list[dict]:
    """Open the stream, publish from this thread, read until the marker arrives."""
    events: list[dict] = []
    done = threading.Event()
    errors: list[str] = []

    def pump() -> None:
        try:
            with httpx.stream("GET", f"{base}/api/stream", headers=headers,
                              params=params, timeout=20) as resp:
                if resp.status_code != 200:
                    errors.append(f"status {resp.status_code}")
                    done.set()
                    return
                for line in resp.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    ev = json.loads(line[6:])
                    events.append(ev)
                    if ev.get("type") == "stream.open":
                        publish()
                    if (ev.get("type") == marker_type
                            and (marker_run is None or ev.get("run_id") == marker_run)
                            and ev.get("payload", {}).get("marker")):
                        done.set()
                        return
        except Exception as exc:  # pragma: no cover - diagnostic path
            errors.append(repr(exc))
            done.set()

    t = threading.Thread(target=pump, daemon=True)
    t.start()
    assert done.wait(20), f"never saw marker; got {[e.get('type') for e in events]}"
    assert not errors, errors
    return events


def test_stream_without_run_id_does_not_leak_other_users_events(base, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    mallory = _token("usr_mallory")
    alice_run = _seed("usr_alice", "AliceApp")
    mallory_run = _seed("usr_mallory", "MalloryApp")

    def publish() -> None:
        bus.publish("agent.finished", alice_run.id, note="ALICE-PRIVATE-RUN-EVENT")
        bus.publish("http.request", None, path="/api/ALICE-PATH", user_id="usr_alice")
        bus.publish("ratelimit.decision", None, subject="usr_alice", path="/api/x")
        bus.publish("project.created", None, project={"root": "C:/ALICE-ROOT"})
        bus.publish("agent.finished", mallory_run.id, note="MALLORY-OWN-EVENT")
        bus.publish("agent.finished", mallory_run.id, marker=True)

    events = _collect_until(base, {"x-helix-token": mallory}, {}, publish,
                            "agent.finished", mallory_run.id)
    blob = json.dumps(events)
    assert "ALICE" not in blob, "another user's events reached the stream"
    assert "MALLORY-OWN-EVENT" in blob, "the caller's own events must still arrive"


def test_stream_with_run_id_does_not_deliver_runless_events(base, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    mallory = _token("usr_mallory")
    run = _seed("usr_mallory", "MalloryOwn")

    def publish() -> None:
        bus.publish("http.request", None, path="/api/SOMEONE-ELSE", user_id="usr_alice")
        bus.publish("credential.minted", None, token_id="tok_x", user_id="usr_alice")
        bus.publish("run.phase", run.id, phase="intake")
        bus.publish("run.finished", run.id, marker=True)

    events = _collect_until(base, {"x-helix-token": mallory}, {"run_id": run.id},
                            publish, "run.finished", run.id)
    types = [e["type"] for e in events]
    assert "http.request" not in types
    assert "credential.minted" not in types
    assert "run.phase" in types


def test_admin_still_sees_platform_events(base, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    admin = _token("usr_root", ("admin",))
    run = _seed("usr_alice", "AdminSees")

    def publish() -> None:
        bus.publish("agent.finished", run.id, note="visible-to-admin")
        bus.publish("platform.marker", None, marker=True)

    events = _collect_until(base, {"x-helix-token": admin}, {}, publish,
                            "platform.marker", None)
    assert "visible-to-admin" in json.dumps(events)


def test_cannot_stream_someone_elses_run(base, monkeypatch):
    monkeypatch.setattr(settings.auth, "mode", "token")
    mallory = _token("usr_mallory")
    alice_run = _seed("usr_alice", "AliceRun")
    res = httpx.get(f"{base}/api/stream", params={"run_id": alice_run.id},
                    headers={"x-helix-token": mallory}, timeout=10)
    assert res.status_code == 404

