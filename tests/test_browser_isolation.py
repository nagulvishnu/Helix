"""Browser cancellation is per run.

Regression: cancelling *any* run called ``browser.request_close_all`` which set a
process-global shutdown latch that was only cleared by an orderly shutdown. One
operator pressing Cancel therefore made every later browser session in the whole
process (every user, every run) abort immediately as "closed for shutdown".
"""
from __future__ import annotations

import threading

import pytest

from helix import store
from helix.cancellation import registry as cancel_registry
from helix.observe import browser
from helix.orchestrator.engine import Orchestrator
from helix.schemas import Project


@pytest.fixture(autouse=True)
def _clean_browser_state():
    browser.reset_close_requests()
    yield
    browser.reset_close_requests()


def _project(tmp_path, name="bi") -> Project:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    p = Project(name=name, slug=name, root=str(root), owner_id="usr_tester")
    store.save_project(p)
    return p


def test_cancelling_a_run_does_not_poison_other_browser_sessions(tmp_path):
    orch = Orchestrator()
    run = orch.create_run(_project(tmp_path), "x", [], max_iterations=1, user_id="usr_tester")
    assert orch.cancel(run.id, "operator") is True
    orch.wait_for_teardown(run.id, timeout=10)
    unrelated_run_cancel_event = threading.Event()
    browser._checkpoint(unrelated_run_cancel_event)  # must not raise
    browser._checkpoint(None)


def test_sessions_are_closed_per_cancel_event():
    mine, theirs = threading.Event(), threading.Event()
    k1 = browser._register_session(object(), cancel=mine)
    k2 = browser._register_session(object(), cancel=theirs)
    try:
        assert browser.request_close_for(mine) == 1
        entries = browser.session_snapshot()
        assert entries[k1]["close_requested"] is True
        assert entries[k2]["close_requested"] is False
        assert not browser._SHUTDOWN.is_set()
    finally:
        browser._unregister_session(k1)
        browser._unregister_session(k2)


def test_closed_session_aborts_at_its_next_checkpoint_only_for_that_session():
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(browser.BrowserCancelled):
        browser._checkpoint(cancel)
    browser._checkpoint(threading.Event())


def test_app_startup_clears_a_stale_shutdown_latch():
    """A previous in-process shutdown must not disable browsers after a restart."""
    from fastapi.testclient import TestClient

    from helix.api.app import app

    browser.request_close_all("shutdown")
    assert browser._SHUTDOWN.is_set()
    with TestClient(app):
        assert not browser._SHUTDOWN.is_set()
