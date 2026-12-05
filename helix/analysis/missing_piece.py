"""Requirement-by-requirement comparison of reference and generated output.

The comparison is deterministic wherever a measurable property exists. A
requirement is never marked SATISFIED without supporting evidence, and a model
assertion is never used to override contradictory browser measurements.
"""
from __future__ import annotations

import re
from typing import Any

from ..observe.vision import colour_distance
from ..schemas import (MissingPieceReport, OutputAnalysisReport, ReferenceAnalysisReport,
                       RequirementAssessment, RequirementRecord, RunState, stable_id)

_SEVERITY_ORDER = {"blocker": 0, "major": 1, "minor": 2, "info": 3}
_STATUS_ORDER = {"MISSING": 0, "INCORRECT": 1, "PARTIALLY_SATISFIED": 2,
                 "UNVERIFIABLE": 3, "SATISFIED": 4}

_CAPABILITY_BY_CATEGORY = {
    "component": "editing", "layout": "editing", "colour": "editing",
    "typography": "editing", "asset": "editing", "responsive": "editing",
    "content": "coding", "interaction": "coding", "functional": "coding",
    "quality": "verification",
}


def _hex_from(record: RequirementRecord) -> str | None:
    for ev in record.evidence:
        value = ev.get("value")
        if isinstance(value, str) and re.match(r"^#[0-9a-fA-F]{3,6}$", value):
            return value
    found = re.search(r"#[0-9a-fA-F]{3,6}", record.description)
    return found.group(0) if found else None


def _static_case(output: OutputAnalysisReport, component: str) -> dict[str, Any] | None:
    """The tester's static structural test case for ``component``, if one ran."""
    needle = f"'{component}'"
    for case in output.tests.get("cases") or []:
        if str(case.get("kind", "")).endswith(":static") and needle in str(case.get("name", "")):
            return case
    return None


def _assess(record: RequirementRecord, output: OutputAnalysisReport
            ) -> tuple[str, list[dict[str, Any]], str, str, float]:
    """Return (status, evidence, difference, correction, confidence)."""
    actual_components = {c["type"]: c for c in output.components}
    visible = {k: c for k, c in actual_components.items() if c.get("visible")}
    evidence: list[dict[str, Any]] = []
    subject = record.subject

    if output.runtime.get("health") != "healthy":
        return ("UNVERIFIABLE",
                [{"kind": "runtime", "description": f"runtime health={output.runtime.get('health')}"}],
                "The application was not healthy, so no visual or functional property could be verified.",
                "Restore a healthy runtime before re-assessing this requirement.", 0.9)

    category = record.category
    # Without a browser observation there is no DOM to be absent from. A
    # component the static source analysis found is UNVERIFIABLE (present in
    # source, rendering unconfirmed) — never MISSING (BUG-011). A component the
    # static analysis positively did not find is still MISSING, on that evidence.
    dom_observed = output.runtime.get("dom_observed", True)
    if category == "component" and not dom_observed:
        if subject.startswith("-"):
            return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": "dom",
                                      "component": subject[1:]}],
                    "No browser observation: the absence of an excluded component "
                    "cannot be confirmed.",
                    "Install a browser (python -m playwright install chromium) to verify.",
                    0.3)
        static = _static_case(output, subject)
        if static is not None and static.get("status") == "passed":
            return ("UNVERIFIABLE",
                    [{"kind": "static_source", "component": subject, "present": True,
                      "test": static.get("name")}],
                    f"'{subject}' is present in the generated source; its rendering was "
                    "not verified because no browser observation was available.",
                    "Install a browser (python -m playwright install chromium) to verify "
                    "rendering.", 0.5)
        if static is not None:
            return ("MISSING",
                    [{"kind": "static_source", "component": subject, "present": False,
                      "test": static.get("name")}],
                    f"No [data-helix-component=\"{subject}\"] was found in the generated "
                    "source (static analysis).",
                    f"Add a '{subject}' component to the generated application.", 0.75)
        return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": "dom",
                                  "component": subject}],
                "Neither a browser observation nor a static structural test covered "
                f"'{subject}'.", "Re-run verification with a browser available.", 0.2)
    if category == "layout" and not dom_observed:
        return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": "geometry"}],
                "Layout positions need a rendered page; no browser observation was "
                "available.", "Install a browser to measure layout.", 0.3)
    if category == "component":
        if subject.startswith("-"):
            name = subject[1:]
            present = name in visible
            return (("INCORRECT" if present else "SATISFIED"),
                    [{"kind": "dom", "component": name, "visible": present}],
                    f"Excluded component '{name}' is rendered." if present else
                    f"Excluded component '{name}' is absent.",
                    f"Remove the '{name}' component." if present else "", 0.95)
        node = visible.get(subject)
        if node is not None:
            ev = [{"kind": "dom", "component": subject, "bbox": [
                node.get("x"), node.get("y"), node.get("width"), node.get("height")]}]
            return ("SATISFIED", ev, "", "", 0.95)
        hidden = actual_components.get(subject)
        if hidden is not None:
            return ("INCORRECT", [{"kind": "dom", "component": subject, "visible": False}],
                    f"'{subject}' exists in the DOM but is not visible.",
                    f"Make the '{subject}' component visible.", 0.9)
        return ("MISSING", [{"kind": "dom", "component": subject, "visible": False},
                            {"kind": "comparison",
                             "missing": output.comparison.get("missing", [])}],
                f"No visible '{subject}' component was rendered.",
                f"Add a '{subject}' component to the generated application.", 0.9)

    if category == "colour":
        if subject == "theme_mode":
            return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": "theme_mode"}],
                    "The output report does not contain a measured theme mode.",
                    "Measure the rendered background mode before judging this requirement.", 0.3)
        expected = _hex_from(record)
        if not expected or not output.colours:
            return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": "colour"}],
                    "No expected or observed colour was available.",
                    "Capture computed colours before judging this requirement.", 0.3)
        nearest = min(output.colours, key=lambda c: colour_distance(expected, c))
        delta = colour_distance(expected, nearest)
        if delta <= 40:
            return ("SATISFIED", [{"kind": "computed_style", "expected": expected,
                                   "observed": nearest, "delta_rgb": round(delta, 1)}],
                    "", "", 0.9)
        status = "PARTIALLY_SATISFIED" if delta <= 150 else "INCORRECT"
        return (status, [{"kind": "computed_style", "expected": expected,
                          "observed": nearest, "delta_rgb": round(delta, 1)}],
                f"Expected {expected}; nearest rendered colour {nearest} (ΔRGB {delta:.0f}).",
                f"Set the relevant design token to {expected}.", 0.85)

    if category == "layout":
        name = subject.split(":", 1)[1] if subject.startswith("region:") else subject
        node = visible.get(name)
        if node is None:
            return ("MISSING", [{"kind": "dom", "component": name, "visible": False}],
                    f"No visible '{name}' component was rendered to check its position.",
                    f"Add and position a '{name}' component.", 0.85)
        x, y = node.get("x", 0), node.get("y", 0)
        width = output.viewports.get("desktop", {}).get("width", 1440)
        ok = True
        if name == "navbar":
            ok = y <= 160
        elif name == "sidebar":
            ok = x <= max(40, width * 0.26) and node.get("height", 0) >= 180
        elif name == "footer":
            ok = True
        return (("SATISFIED" if ok else "INCORRECT"),
                [{"kind": "dom", "component": name, "x": x, "y": y}],
                "" if ok else f"'{name}' at ({x},{y}) violates the expected region.",
                "" if ok else f"Move '{name}' into its expected region.", 0.8 if ok else 0.85)

    if category == "interaction":
        matches = [c for c in output.interactions
                   if subject.lower() in c["name"].lower()
                   or subject.replace("_", " ").lower() in c["name"].lower()]
        if not matches:
            return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": subject}],
                    f"No interaction test covered '{subject}'.",
                    f"Add an interaction test for '{subject}'.", 0.4)
        ok = all(c["status"] == "passed" for c in matches)
        failed = [c for c in matches if c["status"] in ("failed", "error")]
        return (("SATISFIED" if ok else "INCORRECT"),
                [{"kind": "test", "case": c["name"], "status": c["status"]} for c in matches],
                "" if ok else "; ".join(c["message"] for c in failed)[:200],
                "" if ok else f"Repair the behaviour exercised by '{subject}'.", 0.9)

    if category == "responsive":
        probe = output.responsive[0] if output.responsive else {}
        if probe.get("ok") is None:
            return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": "responsive"}],
                    "No responsive probe result was available.",
                    "Run the mobile viewport probe before judging this requirement.", 0.3)
        ok = bool(probe["ok"])
        return (("SATISFIED" if ok else "INCORRECT"),
                [{"kind": "responsive", "viewport": probe.get("viewport"),
                  "issues": probe.get("issues", [])}],
                "" if ok else "; ".join(probe.get("issues") or []),
                "" if ok else "Add responsive constraints so the page fits the narrow viewport.", 0.9)

    if category == "typography":
        sizes = output.typography.get("observed_font_sizes_px") or []
        if not sizes:
            return ("UNVERIFIABLE", [{"kind": "unmeasured", "property": "typography"}],
                    "No computed font sizes were measured.",
                    "Capture computed typography before judging this requirement.", 0.3)
        return ("UNVERIFIABLE", [{"kind": "computed_style", "sizes": sizes[:5]}],
                "Typography was measured but no reference target was captured for this requirement.",
                "Add a measurable typography target to the reference report.", 0.4)

    # functional / quality / asset requirements need explicit evidence; never
    # assert satisfaction from a generic claim.
    evidence = list(record.evidence)
    return ("UNVERIFIABLE", [{"kind": "insufficient_evidence", "category": category}],
            f"No deterministic measurement is available for this {category} requirement.",
            f"Provide a measurable acceptance criterion for '{subject}'.", 0.2)


def _aggregate_requirements(records: list[Any]) -> tuple[list[Any], dict[str, list[str]]]:
    """Collapse only semantically identical generated acceptance criteria.

    Independent requirements are never merged. Every original stable ID remains
    traceable through the returned mapping keyed by the representative ID.
    """
    representatives: list[Any] = []
    groups: dict[str, list[Any]] = {}
    for record in records:
        if record.category == "quality" and record.subject == "criterion":
            key = re.sub(r"\s+", " ", (record.description or "").strip().lower())
            if key in groups:
                groups[key].append(record)
                continue
            groups[key] = [record]
        representatives.append(record)
    merged = {group[0].id: [r.id for r in group]
              for group in groups.values() if len(group) > 1}
    return representatives, merged


def compare_reports(reference: ReferenceAnalysisReport, output: OutputAnalysisReport,
                    run: RunState, iteration: int = 0) -> MissingPieceReport:
    """Compare every tracked requirement and produce a structured report."""
    report = MissingPieceReport(
        run_id=run.id, iteration=iteration,
        reference_report_id=reference.id, output_report_id=output.id,
    )
    assessed, merged = _aggregate_requirements(reference.requirements)
    report.original_requirement_count = len(reference.requirements)
    report.aggregated_requirement_count = len(assessed)
    report.aggregated_requirement_ids = merged
    for record in assessed:
        status, evidence, difference, correction, confidence = _assess(record, output)
        severity = "major" if record.mandatory else "minor"
        if record.category in ("functional", "interaction") and status in ("MISSING", "INCORRECT"):
            severity = "blocker"
        if status == "SATISFIED" and not evidence:
            status = "UNVERIFIABLE"
        aid = stable_id("ass", record.id, iteration, status)
        if record.id in merged:
            evidence = [*evidence, {"kind": "aggregation",
                                    "requirement_ids": merged[record.id],
                                    "note": "equivalent generated criteria assessed once"}]
        report.assessments.append(RequirementAssessment(
            id=aid, requirement_id=record.id,
            reference_report_id=reference.id, output_report_id=output.id,
            description=record.description,
            expected={"subject": record.subject, "category": record.category,
                      "criteria": [c.description for c in record.acceptance_criteria]},
            actual={"observed": evidence[:3]},
            status=status, severity=severity, confidence=round(confidence, 2),
            evidence=evidence, difference=difference,
            recommended_correction=correction,
            recommended_capability=(_CAPABILITY_BY_CATEGORY.get(record.category, "editing")
                                    if status != "SATISFIED" else None),
            correction_acceptance=[c.description for c in record.acceptance_criteria],
        ))

    if output.runtime.get("health") != "healthy":
        report.assessments.append(RequirementAssessment(
            id=stable_id("ass", reference.id, iteration, "runtime"),
            requirement_id=stable_id("req", reference.reference_artifact_id, "runtime_health"),
            reference_report_id=reference.id, output_report_id=output.id,
            description="The generated application must run and serve successfully.",
            expected={"health": "healthy"}, actual={"health": output.runtime.get("health")},
            status="INCORRECT", severity="blocker", confidence=0.95,
            evidence=[{"kind": "runtime", "health": output.runtime.get("health")}],
            difference=f"Runtime health is {output.runtime.get('health')}.",
            recommended_correction="Repair the runtime failure and restart the application.",
            recommended_capability="debugging",
            correction_acceptance=["Application serves with HTTP status below 400"],
        ))

    report.assessments.sort(key=lambda a: (_STATUS_ORDER.get(a.status, 9),
                                           _SEVERITY_ORDER.get(a.severity, 9),
                                           a.requirement_id))
    for a in report.assessments:
        report.summary[a.status] = report.summary.get(a.status, 0) + 1
        if a.status != "SATISFIED":
            report.unresolved.append(a.id)
    report.method = "deterministic"
    return report


def render_missing_markdown(report: MissingPieceReport) -> str:
    lines = [
        f"# Missing-Piece Analysis Report — {report.id}", "",
        f"**Run:** {report.run_id} · **Iteration:** {report.iteration}  ",
        f"**Reference report:** {report.reference_report_id}  ",
        f"**Output report:** {report.output_report_id}  ",
        f"**Method:** {report.method}", "",
        "## Summary", "",
    ]
    for key, value in report.summary.items():
        lines.append(f"- {key}: {value}")
    lines.append(f"- original_requirements: {report.original_requirement_count}")
    lines.append(f"- assessed_after_aggregation: {report.aggregated_requirement_count}")
    if report.aggregated_requirement_ids:
        lines.append(f"- equivalent_criteria_aggregated: "
                     f"{len(report.aggregated_requirement_ids)} group(s)")
    lines += ["", "## Requirement assessments", "",
              "| Requirement | Status | Severity | Confidence | Difference | Correction |",
              "|---|---|---|---|---|---|"]
    for a in report.assessments:
        lines.append(f"| {a.requirement_id} | {a.status} | {a.severity} | "
                     f"{a.confidence:.2f} | {a.difference[:120]} | "
                     f"{a.recommended_correction[:120]} |")
    lines += ["", "## Evidence", ""]
    for a in report.assessments:
        if a.evidence:
            lines.append(f"- {a.requirement_id}: {a.evidence[:3]}")
    lines.append("")
    return "\n".join(lines)
