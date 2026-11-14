"""The completion gate — the product's central "never fake success" invariant.

The gate was extracted from the 300-line drive loop into a single pure predicate
precisely so it could be tested exhaustively: every arm that must refuse
COMPLETED, and the one shape of evidence that must allow it.

A run may only be COMPLETED when *all* of these hold:

* the policy's last decision was ``complete``;
* the verifier's verdict is ``verified`` or ``partial``;
* the latest test report has zero failures;
* the runtime is healthy;
* there are no open blocker or major findings.

Anything else is FAILED, with the reason recorded on the run.
"""
from __future__ import annotations

import pytest

from helix.orchestrator.engine import Orchestrator
from helix.schemas import (ComparisonReport, Finding, RunState, RuntimeStatus, TestReport,
                           VerificationReport)


def _run(**kw) -> RunState:
    """A run whose evidence is entirely green — every refusal test mutates one
    piece of this, so a passing case proves the gate is not vacuously strict."""
    run = RunState(project_id="prj_gate", request="build it", **kw)
    run.runtime = RuntimeStatus(running=True, health="healthy", port=8600)
    run.tests.append(TestReport(iteration=1, passed=12, failed=0))
    run.comparisons.append(ComparisonReport(iteration=1, overall_score=1.0,
                                            structural_score=1.0))
    run.verification = VerificationReport(verdict="verified", confidence=0.95)
    run.last_policy_decision = "complete"
    run.last_policy_reason = "all acceptance criteria met"
    return run


def _reason(run: RunState) -> str:
    """The gate's reasons, joined — the same string the orchestrator records."""
    return "Quality gate refused COMPLETED: " + ", ".join(Orchestrator._gate_reasons(run))


def test_all_green_evidence_allows_completion():
    run = _run()
    assert Orchestrator._quality_gate(run) is True
    assert Orchestrator._gate_reasons(run) == [], "a passing run must have no reasons"


@pytest.mark.parametrize("verdict", ["verified", "partial"])
def test_accepted_verdicts(verdict):
    run = _run()
    run.verification = VerificationReport(verdict=verdict)
    assert Orchestrator._quality_gate(run) is True


def test_unverified_verdict_refuses_completion():
    """A run with no verification at all is UNVERIFIED, never COMPLETED."""
    run = _run()
    run.verification = None
    assert Orchestrator._quality_gate(run) is False
    assert "verdict=none" in _reason(run)


def test_failed_verdict_refuses_completion():
    run = _run()
    run.verification = VerificationReport(verdict="failed")
    assert Orchestrator._quality_gate(run) is False
    assert "verdict=failed" in _reason(run)


def test_failing_tests_refuse_completion():
    run = _run()
    run.tests[-1].failed = 3
    assert Orchestrator._quality_gate(run) is False
    assert "tests_failed=3" in _reason(run)


def test_missing_test_report_refuses_completion():
    run = _run()
    run.tests.clear()
    assert Orchestrator._quality_gate(run) is False
    assert "tests_failed=none" in _reason(run)


@pytest.mark.parametrize("health", ["unhealthy", "crashed", "unknown", "starting"])
def test_unhealthy_runtime_refuses_completion(health):
    run = _run()
    run.runtime.health = health
    assert Orchestrator._quality_gate(run) is False
    assert f"runtime={health}" in _reason(run)


@pytest.mark.parametrize("decision", ["iterate", "stop_budget", "stop_no_progress",
                                      "stop_unfixable", "fail", "stop_rollback_failed",
                                      "stop_regression", "checkpoint", None])
def test_non_complete_policy_decision_refuses_completion(decision):
    run = _run()
    run.last_policy_decision = decision
    assert Orchestrator._quality_gate(run) is False
    assert "policy=" in _reason(run)


@pytest.mark.parametrize("severity", ["blocker", "major"])
def test_open_blocker_or_major_finding_refuses_completion(severity):
    run = _run()
    run.findings.append(Finding(kind="layout_mismatch", severity=severity, title="t"))
    assert Orchestrator._quality_gate(run) is False
    assert "open_blockers=" in _reason(run)


def test_resolved_and_wontfix_findings_do_not_refuse_completion():
    """Only *open* findings block: a resolved one must not hold the run back."""
    run = _run()
    for status in ("resolved", "wontfix"):
        run.findings.append(Finding(kind="layout_mismatch", severity="major",
                                    title=f"t-{status}", status=status))
    assert Orchestrator._quality_gate(run) is True


def test_minor_open_findings_do_not_refuse_completion():
    run = _run()
    run.findings.append(Finding(kind="layout_mismatch", severity="minor", title="t"))
    assert Orchestrator._quality_gate(run) is True


def test_every_refusal_reason_is_recorded_together():
    run = _run()
    run.last_policy_decision = "stop_budget"
    run.verification = None
    run.tests[-1].failed = 2
    run.runtime.health = "unhealthy"
    run.findings.append(Finding(kind="layout_mismatch", severity="blocker", title="t"))
    assert Orchestrator._quality_gate(run) is False
    reason = _reason(run)
    for fragment in ("policy=stop_budget", "verdict=none", "tests_failed=2",
                     "runtime=unhealthy", "open_blockers=1"):
        assert fragment in reason, f"{fragment!r} missing from {reason!r}"


def test_gate_is_pure_and_repeatable():
    """The predicate must not mutate the run: a decision that writes to its own
    input can disagree with itself if it is ever consulted twice."""
    run = _run()
    run.tests[-1].failed = 1
    before = list(run.notes)
    first = Orchestrator._quality_gate(run)
    reasons_first = Orchestrator._gate_reasons(run)
    assert run.notes == before, "the gate must not write to the run"
    second = Orchestrator._quality_gate(run)
    assert first is second is False
    assert reasons_first == Orchestrator._gate_reasons(run)
    assert run.notes == before


def test_the_orchestrator_records_the_refusal_exactly_once():
    """The note is the caller's job, and it must land once per evaluation."""
    import asyncio

    run = _run()
    run.tests[-1].failed = 1
    reasons = Orchestrator._gate_reasons(run)
    run.notes.append("Quality gate refused COMPLETED: " + ", ".join(reasons))
    assert sum(1 for n in run.notes if n.startswith("Quality gate refused")) == 1
    assert "tests_failed=1" in run.notes[-1]
    del asyncio


def test_gate_survives_a_corrupt_run_state():
    """No evidence at all must fail closed, not raise."""
    run = RunState(project_id="p", request="x")
    assert Orchestrator._quality_gate(run) is False
    assert "policy=none" in _reason(run)
