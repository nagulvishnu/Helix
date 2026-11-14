"""Production hardening regression tests (part 1): bus, store, router."""
from __future__ import annotations

import threading

from helix import store
from helix.bus import EventBus
from helix.llm.base import ErrorKind, ProviderError
from helix.llm.router import ModelRouter
from helix.schemas import RunState, RuntimeStatus


def _run(**kw) -> RunState:
    run = RunState(project_id="prj_test", request="build it", **kw)
    run.runtime = RuntimeStatus(running=True, health="healthy", port=8600)
    return run


def test_bus_publish_is_thread_safe():
    bus = EventBus()
    seen: list[int] = []
    lock = threading.Lock()

    def worker(n: int):
        for _ in range(50):
            ev = bus.publish("t", f"run_{n}")
            with lock:
                seen.append(ev["seq"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(seen) == 200
    assert sorted(seen) == list(range(1, 201))
    assert len(bus.history()) == 200


def test_store_conn_initialises_schema_on_new_thread():
    import helix.store as store_mod
    if hasattr(store_mod._local, "conn"):
        delattr(store_mod._local, "conn")
    c = store_mod.conn()
    tables = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {"projects", "runs", "events", "artifacts"} <= tables


def test_artifact_size_cap_refuses_huge_blobs():
    import pytest
    with pytest.raises(ValueError):
        store.put_artifact(b"x" * (25 * 1024 * 1024 + 1), "screenshot", "huge.png")


def test_artifact_retention_sweep_bounds_storage():
    art = store.put_artifact(b"data", "screenshot", "old.png", run_id="run_old")
    out = store.artifact_retention_sweep(max_age_days=-1, max_bytes=0)
    assert out["removed"] >= 1
    assert store.get_artifact(art.id) is None


def test_router_health_accounting_survives_unknown_models():
    r = ModelRouter.__new__(ModelRouter)
    r._lock = threading.RLock()
    r.health = {}
    r._record_success("ghost:model", 0.5)
    assert r.health["ghost:model"].calls == 1
    r._record_failure("ghost:model",
                      ProviderError(ErrorKind.SERVER, "boom", "p", "ghost:model"))
    assert r.health["ghost:model"].failures == 1
