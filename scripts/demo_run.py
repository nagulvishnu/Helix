"""End-to-end smoke driver: runs the full orchestration loop headlessly.

Usage:  python3 scripts/demo_run.py "build a dark analytics dashboard" [reference.png]
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# The demo is a smoke driver, not a user action: by default it runs against a
# throwaway data/workspace directory so it never writes into (or registers a
# project in) the real installation (BUG-040). Set HELIX_DEMO_USE_REAL_DATA=1
# to deliberately run against the configured installation instead.
import os                                             # noqa: E402
import tempfile                                       # noqa: E402

if os.environ.get("HELIX_DEMO_USE_REAL_DATA", "").strip() not in ("1", "true", "yes"):
    _demo_tmp = Path(tempfile.mkdtemp(prefix="codra-demo-"))
    os.environ["HELIX_DATA_DIR"] = str(_demo_tmp / "data")
    os.environ["HELIX_WORKSPACES_DIR"] = str(_demo_tmp / "workspaces")
    print(f"demo: using temporary data directory {_demo_tmp} "
          "(set HELIX_DEMO_USE_REAL_DATA=1 to use the real installation)")

from helix import store                              # noqa: E402
from helix.bus import bus                            # noqa: E402
from helix.config import WORKSPACES_DIR              # noqa: E402
from helix.orchestrator.engine import orchestrator    # noqa: E402
from helix.schemas import Project                     # noqa: E402
from helix.synthesis.blueprint import slugify         # noqa: E402

INTERESTING = {
    "run.phase", "agent.finished", "routing.decided", "model.call.failed", "model.failover",
    "policy.decision", "finding.raised", "finding.resolved", "comparison.ready",
    "tests.completed", "runtime.started", "runtime.failed", "observation.captured",
    "verification.ready", "run.finished", "repair.applied", "workspace.refused",
}


def log(ev: dict) -> None:
    if ev["type"] not in INTERESTING:
        return
    p = ev["payload"]
    if ev["type"] == "agent.finished":
        print(f"  ├─ {p['agent']:<24} {p['status']:<9} {p.get('summary', '')[:90]}"
              f"  [{p.get('model') or '-'}]")
    elif ev["type"] == "run.phase":
        print(f"▸ PHASE {p['phase'].upper()} (iter {p['iteration']}) — {p.get('note', '')}")
    elif ev["type"] == "routing.decided":
        print(f"     · route[{p['task']}] → {p['chosen']} :: {p['rationale'][:110]}")
    elif ev["type"] == "policy.decision":
        print(f"  ⇒ DECISION {p['decision']}: {p['reason']}")
    elif ev["type"] == "finding.raised":
        f = p["finding"]
        print(f"     ! {f['severity']:<7} {f['title'][:88]}")
    elif ev["type"] == "finding.resolved":
        print(f"     ✓ resolved: {p['finding']['title'][:80]}")
    elif ev["type"] == "comparison.ready":
        r = p["report"]
        print(f"     ≈ similarity {r['overall_score']:.2f} (struct {r['structural_score']:.2f}) "
              f"matched={len(r['matched'])} missing={r['missing']}")
    elif ev["type"] == "tests.completed":
        print(f"     ✎ tests: {p['passed']} passed / {p['failed']} failed / {p['skipped']} skipped")
    elif ev["type"] == "verification.ready":
        print(f"     ★ verdict {p['report']['verdict']} confidence {p['report']['confidence']}")
    elif ev["type"] == "run.finished":
        print(f"◼ RUN {p['status']} after {p['iterations']} iteration(s) in {p['duration_s']}s")
    else:
        print(f"     · {ev['type']}: {str(p)[:120]}")


async def main() -> None:
    request = sys.argv[1] if len(sys.argv) > 1 else \
        "Build a dark analytics dashboard with a sidebar, stat cards, a line chart and recent activity"
    refs = []
    for ref in sys.argv[2:]:
        refs.append((Path(ref).read_bytes(), Path(ref).name))

    bus.add_sink(log)
    name = "Demo " + request[:28]
    root = WORKSPACES_DIR / slugify(name)
    project = Project(name=name, slug=root.name, root=str(root))
    root.mkdir(parents=True, exist_ok=True)
    store.save_project(project)

    run = orchestrator.create_run(project, request, refs, mode="autonomous", max_iterations=4)
    await orchestrator.start(run)

    print("\n--- workspace ---")
    for f in sorted(root.rglob("*")):
        # Internal bookkeeping and the checkpoint repo are not the build output.
        if f.is_file() and not ({".helix", ".git"} & set(f.relative_to(root).parts)):
            print(f"  {f.relative_to(root)}  {f.stat().st_size}B")
    print("\n--- findings ---")
    for f in run.findings:
        print(f"  [{f.status:<9}] {f.severity:<7} {f.title[:80]}")
    orchestrator.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
