"""Completion policy — the rules that keep the loop from running forever.

The orchestrator asks this module one question after every iteration: *given
everything observed so far, what should happen next?*  The answer is always
explainable, which is what makes the autonomy reviewable.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..schemas import RunState

Decision = Literal["complete", "iterate", "checkpoint", "stop_budget", "stop_no_progress",
                   "stop_unfixable", "stop_blocked", "stop_regression",
                   "stop_rollback_failed", "fail"]

QUALITY_TARGET = 0.85
MIN_IMPROVEMENT = 0.015


@dataclass
class PolicyOutcome:
    decision: Decision
    reason: str
    detail: dict


def quality_snapshot(run: RunState) -> dict:
    """The few signals that decide whether a repair made things worse."""
    comparison = run.latest_comparison()
    tests = run.tests[-1] if run.tests else None
    open_findings = run.open_findings()
    return {
        "iteration": run.iteration,
        "blocking": sum(1 for f in open_findings if f.severity in ("blocker", "major")),
        "open": len(open_findings),
        "tests_failed": tests.failed if tests else None,
        "healthy": run.runtime.health == "healthy",
        "score": comparison.overall_score if comparison else None,
    }


def regression_between(before: dict, after: dict, score_drop: float = 0.05) -> list[str]:
    """Why ``after`` is worse than ``before`` — empty when it is not.

    Pure and conservative: a repair is only called a regression on hard evidence
    (the application stopped serving, tests started failing, blocking findings
    appeared, or similarity fell by more than ``score_drop`` without fewer
    blocking findings to show for it). Noise must not trigger a rollback.
    """
    reasons: list[str] = []
    if before.get("healthy") and not after.get("healthy"):
        reasons.append("the application stopped serving after the repair")
    bf, af = before.get("tests_failed"), after.get("tests_failed")
    if bf is not None and af is not None and af > bf:
        reasons.append(f"failing tests rose from {bf} to {af}")
    if after.get("blocking", 0) > before.get("blocking", 0):
        reasons.append(f"blocking findings rose from {before.get('blocking', 0)} "
                       f"to {after.get('blocking', 0)}")
    bs, as_ = before.get("score"), after.get("score")
    if (bs is not None and as_ is not None and as_ < bs - score_drop
            and after.get("blocking", 0) >= before.get("blocking", 0)):
        reasons.append(f"similarity fell from {bs:.2f} to {as_:.2f}")
    return reasons


def evaluate(run: RunState) -> PolicyOutcome:
    comparison = run.latest_comparison()
    tests = run.tests[-1] if run.tests else None
    open_findings = run.open_findings()
    blockers = [f for f in open_findings if f.severity == "blocker"]
    majors = [f for f in open_findings if f.severity == "major"]
    actionable = [f for f in open_findings if f.status != "wontfix" and f.attempts < 3]
    score = comparison.overall_score if comparison else 0.0
    tests_ok = bool(tests and tests.failed == 0)

    detail = {
        "score": score, "target": QUALITY_TARGET, "open": len(open_findings),
        "blockers": len(blockers), "majors": len(majors), "actionable": len(actionable),
        "tests_failed": tests.failed if tests else None, "iteration": run.iteration,
        "max_iterations": run.max_iterations,
    }

    quality_met = (run.runtime.health == "healthy" and not blockers and not majors
                   and tests_ok and score >= QUALITY_TARGET)
    polishable = [f for f in open_findings
                  if f.severity == "minor" and f.status != "wontfix" and f.attempts == 0]
    if quality_met and polishable and run.iteration < run.max_iterations:
        return PolicyOutcome("iterate", (
            f"Acceptance criteria are met, but {len(polishable)} minor finding(s) have not been "
            f"attempted yet and budget remains — polishing before finishing."),
            {**detail, "polishing": [f.title for f in polishable][:5]})

    if quality_met:
        return PolicyOutcome("complete", (
            f"Quality target met: similarity {score:.2f} ≥ {QUALITY_TARGET}, all tests passing, "
            f"no blocking or major findings."), detail)

    if run.iteration >= run.max_iterations:
        if run.mode == "supervised" and open_findings and actionable:
            return PolicyOutcome("checkpoint", (
                f"Iteration budget reached ({run.iteration}/{run.max_iterations}) with "
                f"{len(open_findings)} finding(s) still open — human approval required "
                f"to extend the budget."), detail)
        return PolicyOutcome("stop_budget", (
            f"Iteration budget exhausted ({run.iteration}/{run.max_iterations}) with "
            f"{len(open_findings)} finding(s) still open."), detail)

    if not actionable and open_findings:
        return PolicyOutcome("stop_unfixable", (
            f"{len(open_findings)} finding(s) remain but none are automatically repairable "
            f"(each exhausted its repair attempts)."), detail)

    if not open_findings and not tests_ok:
        return PolicyOutcome("iterate", "Tests are failing with no comparison findings — "
                                        "another pass is needed to surface the cause.", detail)

    if len(run.quality_history) >= 3:
        recent = run.quality_history[-3:]
        gain = recent[-1]["overall"] - recent[0]["overall"]
        findings_delta = recent[0]["open_findings"] - recent[-1]["open_findings"]
        if gain < MIN_IMPROVEMENT and findings_delta <= 0:
            return PolicyOutcome("stop_no_progress", (
                f"No meaningful progress across the last 3 iterations "
                f"(Δsimilarity {gain:+.3f}, Δopen findings {-findings_delta:+d}); stopping to "
                f"avoid burning budget."), {**detail, "gain": round(gain, 4)})

    if run.runtime.health != "healthy":
        return PolicyOutcome("iterate", (
            f"The application runtime is '{run.runtime.health}' — it must serve successfully "
            f"before the result can be accepted."), {**detail, "runtime": run.runtime.health})

    if blockers:
        return PolicyOutcome("iterate", f"{len(blockers)} blocking finding(s) must be repaired.", detail)
    if majors:
        return PolicyOutcome("iterate", f"{len(majors)} major finding(s) remain.", detail)
    if not tests_ok:
        return PolicyOutcome("iterate", f"{tests.failed if tests else '?'} test(s) failing.", detail)
    if score < QUALITY_TARGET:
        return PolicyOutcome("iterate", (
            f"Similarity {score:.2f} is below the {QUALITY_TARGET} target."), detail)
    # At this point every gate above passed, which implies runtime.health ==
    # "healthy" (the unhealthy branch returns "iterate" earlier). The final
    # safety net stays explicit: never complete an unhealthy runtime — fail
    # instead of reporting success without evidence.
    if run.runtime.health != "healthy":
        return PolicyOutcome("fail", (
            f"Every quality signal passed but the runtime is '{run.runtime.health}'; "
            f"refusing to report success for an application that does not run."), detail)
    return PolicyOutcome("complete", "All completion conditions satisfied.", detail)
