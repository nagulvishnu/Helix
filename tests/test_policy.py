"""Termination policy: the loop must always end, and end for a stated reason."""
from __future__ import annotations

from helix.orchestrator import policy
from helix.schemas import (ComparisonReport, Finding, RunState, RuntimeStatus, TestReport)


def make_run(*, score=0.9, tests=(10, 0), findings=(), iteration=1, max_iterations=4,
             running=True, health="healthy", history=None, mode="autonomous") -> RunState:
    run = RunState(project_id="prj_test", request="build it", iteration=iteration,
                   max_iterations=max_iterations, mode=mode)
    run.runtime = RuntimeStatus(running=running, health=health, port=8600)
    passed, failed = tests
    run.tests.append(TestReport(iteration=iteration, passed=passed, failed=failed))
    run.comparisons.append(ComparisonReport(iteration=iteration, overall_score=score,
                                            structural_score=score))
    run.findings.extend(findings)
    run.quality_history = history if history is not None else [
        {"iteration": iteration, "overall": score, "open_findings": len(run.open_findings())}]
    return run


def finding(severity="major", status="open", attempts=0, title="t", kind="layout_mismatch"):
    return Finding(kind=kind, severity=severity, status=status, attempts=attempts, title=title)


def test_completes_when_quality_target_met():
    out = policy.evaluate(make_run())
    assert out.decision == "complete"
    assert "0.9" in out.reason or "similarity" in out.reason


def test_does_not_complete_below_quality_target():
    out = policy.evaluate(make_run(score=0.62))
    assert out.decision == "iterate"


def test_blocker_prevents_completion():
    out = policy.evaluate(make_run(findings=[finding(severity="blocker")]))
    assert out.decision == "iterate"
    assert "blocker" in out.reason.lower() or "finding" in out.reason.lower()


def test_failing_tests_prevent_completion():
    out = policy.evaluate(make_run(tests=(8, 2)))
    assert out.decision == "iterate"


def test_runtime_down_prevents_completion():
    out = policy.evaluate(make_run(running=False, health="crashed"))
    assert out.decision in ("iterate", "stop_unfixable", "fail")
    assert out.decision != "complete"


def test_fixing_findings_are_still_open():
    """A repair that has not been re-observed must not satisfy completion."""
    run = make_run(findings=[finding(severity="major", status="fixing")])
    assert len(run.open_findings()) == 1
    assert policy.evaluate(run).decision == "iterate"


def test_stops_when_no_progress_across_three_iterations():
    history = [{"iteration": 1, "overall": 0.70, "open_findings": 3},
               {"iteration": 2, "overall": 0.705, "open_findings": 3},
               {"iteration": 3, "overall": 0.706, "open_findings": 3}]
    out = policy.evaluate(make_run(score=0.706, iteration=3, history=history,
                                   findings=[finding()]))
    assert out.decision == "stop_no_progress"


def test_stops_when_every_finding_exhausted_its_attempts():
    out = policy.evaluate(make_run(score=0.5, findings=[finding(attempts=3), finding(attempts=3)]))
    assert out.decision == "stop_unfixable"


def test_iteration_budget_terminates_autonomous_runs():
    out = policy.evaluate(make_run(score=0.5, iteration=4, max_iterations=4,
                                   findings=[finding()]))
    assert out.decision == "stop_budget"


def test_supervised_budget_exhaustion_asks_the_human():
    out = policy.evaluate(make_run(score=0.5, iteration=4, max_iterations=4, mode="supervised",
                                   findings=[finding()]))
    assert out.decision in ("checkpoint", "stop_budget")
    assert out.detail.get("iteration") == 4 or out.reason


def test_minor_polish_is_attempted_once_then_completes():
    """One polish pass for un-attempted minors, then the run must finish."""
    first = policy.evaluate(make_run(score=0.9, findings=[finding(severity="minor", attempts=0)]))
    assert first.decision == "iterate"
    second = policy.evaluate(make_run(score=0.9, iteration=2,
                                      findings=[finding(severity="minor", attempts=1)]))
    assert second.decision == "complete"


def test_decision_is_always_one_of_the_known_terminal_or_loop_states():
    allowed = {"complete", "iterate", "checkpoint", "stop_budget", "stop_no_progress",
               "stop_unfixable", "fail"}
    for score in (0.0, 0.4, 0.86, 1.0):
        for it in (1, 4):
            out = policy.evaluate(make_run(score=score, iteration=it, max_iterations=4))
            assert out.decision in allowed
            assert out.reason
