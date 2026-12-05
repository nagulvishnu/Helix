"""Reference, output and missing-piece reports: evidence, stable IDs, verdicts."""
from __future__ import annotations

from helix.analysis import (build_output_report, build_reference_report, compare_reports,
                            render_missing_markdown, render_output_markdown,
                            render_reference_markdown)
from helix.orchestrator.engine import Orchestrator
from helix.schemas import (ComponentSpec, Finding, Observation, ObservedNode, ReferenceSpec,
                           RunState, RuntimeStatus, TestCase, TestReport, VerificationReport,
                           ComparisonReport)


def _run() -> RunState:
    run = RunState(project_id="prj_reports",
                   request="Build a dark analytics dashboard with a navbar and a chart")
    ref = ReferenceSpec(
        artifact_id="art_reference", width=1440, height=900, mode="dark",
        palette=["#0d1117", "#161b22", "#8b5cf6"], accent="#8b5cf6",
        layout="sidebar+topbar", analyzer="cv", confidence=0.82,
        components=[
            ComponentSpec(type="navbar", region="top", confidence=0.82,
                          evidence="thin band at the very top"),
            ComponentSpec(type="chart", region="main", confidence=0.93,
                          evidence="ragged top edge across the band"),
        ],
        regions=[{"hypothesis": "navbar", "area": "top", "bbox": [0, 0, 1440, 60],
                  "confidence": 0.82, "evidence": "thin band at the very top"},
                 {"hypothesis": "chart", "area": "main", "bbox": [260, 180, 1400, 620],
                  "confidence": 0.93, "evidence": "ragged top edge across the band"}],
        typography={"line_gap_px": 18, "estimated_base_font_px": 11},
    )
    run.reference_artifacts = ["art_reference"]
    run.reference_specs = [ref]
    run.requirements = {
        "product_title": "Operations Dashboard", "domain": "analytics_dashboard",
        "components": ["navbar", "chart", "sidebar"],
        "explicit_components": ["navbar", "chart"], "excluded_components": [],
        "features": ["search_filter"], "entities": [{"name": "metric", "fields": ["label"]}],
        "acceptance_criteria": ["A chart is visible in the running application"],
        "ambiguities": ["No project name supplied"],
    }
    return run


def test_reference_report_has_stable_ids_facts_and_separate_sources():
    run = _run()
    first = build_reference_report(run)
    second = build_reference_report(run)
    assert [r.id for r in first.requirements] == [r.id for r in second.requirements]
    assert len({r.id for r in first.requirements}) == len(first.requirements)
    sources = {r.source for r in first.requirements}
    assert {"explicit", "reference", "visual", "inferred"} <= sources
    assert first.reference_artifact_id == "art_reference"
    assert first.input_details["width"] == 1440
    assert any(e.get("bbox") for e in first.evidence)
    assert any(a.description for a in first.requirements[0].acceptance_criteria)
    assert "No project name supplied" in first.ambiguities
    markdown = render_reference_markdown(first)
    assert "Reference Analysis Report" in markdown and first.requirements[0].id in markdown


def test_output_report_uses_real_observation_and_lists_unverified_properties():
    run = _run()
    obs = Observation(iteration=1, url="http://127.0.0.1:1/", viewport="desktop",
                      width=1440, height=900, screenshot_artifact="art_shot",
                      components_present=["navbar"], palette=["#0d1117", "#8b5cf6"])
    obs.nodes.append(ObservedNode(component="navbar", tag="header", x=0, y=0, w=1440, h=60,
                                  visible=True, color="#e6edf3", background="#0d1117",
                                  font_size=16, font_weight="600"))
    obs.a11y = {"responsive": {"viewport": "mobile", "ok": False,
                               "issues": ["horizontal overflow"]},
                "responsive_artifact": "art_mobile"}
    run.observations.append(obs)
    run.runtime = RuntimeStatus(running=True, health="healthy", port=1)
    run.tests.append(TestReport(iteration=1, passed=2, failed=1,
                                cases=[TestCase(name="search filters the visible result set",
                                                status="failed", kind="interaction")]))
    report = build_output_report(run)
    assert report.runtime["health"] == "healthy"
    assert report.components[0]["type"] == "navbar"
    assert report.screenshots[0]["artifact_id"] == "art_shot"
    assert report.responsive[0]["ok"] is False
    assert any(c["status"] == "failed" for c in report.interactions)
    assert any("animation" in u for u in report.unverified_properties)
    assert "Generated Output Analysis Report" in render_output_markdown(report)


def test_missing_piece_reports_requirement_by_requirement_with_evidence():
    run = _run()
    obs = Observation(iteration=1, url="x", viewport="desktop", width=1440, height=900,
                      components_present=["navbar"], palette=["#0d1117", "#8b5cf6"])
    obs.nodes.append(ObservedNode(component="navbar", tag="header", x=0, y=0, w=1440, h=60,
                                  visible=True))
    run.observations.append(obs)
    run.runtime = RuntimeStatus(running=True, health="healthy", port=1)
    run.tests.append(TestReport(iteration=1, passed=2, failed=0))
    run.comparisons.append(ComparisonReport(iteration=1, overall_score=0.9))
    reference = build_reference_report(run)
    output = build_output_report(run)
    report = compare_reports(reference, output, run, iteration=1)

    by_subject = {a.expected.get("subject"): a for a in report.assessments}
    assert by_subject["navbar"].status == "SATISFIED"
    assert by_subject["navbar"].evidence
    assert by_subject["chart"].status == "MISSING"
    assert by_subject["chart"].recommended_capability == "editing"
    assert by_subject["chart"].correction_acceptance
    assert all(a.status == "UNVERIFIABLE" or a.evidence for a in report.assessments)
    assert report.unresolved
    assert "Missing-Piece Analysis Report" in render_missing_markdown(report)


def test_unhealthy_runtime_makes_requirements_unverifiable_not_satisfied():
    run = _run()
    run.runtime = RuntimeStatus(health="unhealthy")
    reference = build_reference_report(run)
    output = build_output_report(run)
    report = compare_reports(reference, output, run)
    assert all(a.status == "UNVERIFIABLE" for a in report.assessments
               if not a.description.startswith("The generated application must run"))
    assert any(a.status == "INCORRECT" and a.severity == "blocker"
               and a.recommended_capability == "debugging" for a in report.assessments)


def test_completion_gate_refuses_unresolved_critical_requirements():
    run = _run()
    run.runtime = RuntimeStatus(running=True, health="healthy", port=1)
    run.tests.append(TestReport(iteration=1, passed=5, failed=0))
    run.verification = VerificationReport(verdict="verified", confidence=0.9)
    run.last_policy_decision = "complete"
    assert Orchestrator._quality_gate(run) is True
    reference = build_reference_report(run)
    output = build_output_report(run)
    run.missing_piece_reports.append(compare_reports(reference, output, run))
    assert Orchestrator._quality_gate(run) is False
    assert any("unresolved_critical_requirements" in r for r in Orchestrator._gate_reasons(run))
