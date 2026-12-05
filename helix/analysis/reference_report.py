"""Build the Reference Analysis Report from measured reference evidence.

Every requirement in the report has a stable ID derived from the artifact id and
the underlying fact, so the same requirement can be tracked through validation
and correction. Extracted facts, explicit instructions and model/grammar
inferences are kept in separate fields and are never silently merged.
"""
from __future__ import annotations

from typing import Any

from ..schemas import (AcceptanceCriterion, ReferenceAnalysisReport, ReferenceSpec,
                       RequirementRecord, RunState, stable_id)


def _evidence(artifact_id: str, kind: str, description: str, **extra: Any) -> dict[str, Any]:
    return {"artifact_id": artifact_id, "kind": kind, "description": description, **extra}


def _record(artifact_id: str, key: str, description: str, *,
            category: str = "component", source: str = "inferred",
            confidence: float = 0.6, subject: str = "",
            evidence: list[dict[str, Any]] | None = None,
            acceptance: list[str] | None = None, mandatory: bool = True,
            notes: str = "") -> RequirementRecord:
    rid = ReferenceAnalysisReport.stable_id(artifact_id, key, description)
    criteria = [AcceptanceCriterion(id=stable_id("ac", rid, text), requirement_id=rid,
                                    description=text, source=source)
                for text in (acceptance or [])]
    return RequirementRecord(
        id=rid, description=description, subject=subject or key, category=category,
        source=source, confidence=round(float(confidence), 2), evidence=evidence or [],
        acceptance_criteria=criteria, mandatory=mandatory, notes=notes)


def build_reference_report(run: RunState, reference: ReferenceSpec | None = None,
                           requirements: dict[str, Any] | None = None) -> ReferenceAnalysisReport:
    """Compose a structured, evidence-backed report of the supplied references."""
    ref = reference or (run.reference_specs[0] if run.reference_specs else None)
    req = requirements if requirements is not None else (run.requirements or {})
    aid = ref.artifact_id if ref else (run.reference_artifacts[0] if run.reference_artifacts else "none")

    report = ReferenceAnalysisReport(
        run_id=run.id, reference_artifact_id=aid,
        input_details={
            "artifacts": list(run.reference_artifacts),
            "count": len(run.reference_artifacts),
            "width": ref.width if ref else 0,
            "height": ref.height if ref else 0,
            "analyzer": ref.analyzer if ref else "none",
            "original_request": run.request,
        },
        analyzer=ref.analyzer if ref else "none",
        palette=list(ref.palette) if ref else [],
        accent=ref.accent if ref else None,
        typography=dict(ref.typography) if ref else {},
        confidence=ref.confidence if ref else 0.0,
    )

    if ref is None:
        report.overall_description = (
            "No usable visual reference was supplied; requirements come from the "
            "user's text only.")
        report.ambiguities.append("No reference artifact was available for visual analysis.")
        return _add_text_requirements(report, req, aid)

    report.overall_description = (
        f"A {ref.mode} interface, approximately {ref.width}×{ref.height}px, with a "
        f"{ref.layout} layout and {len(ref.components)} detected component hypothesis(es).")
    report.structure = {
        "layout": ref.layout,
        "density": ref.density,
        "regions": [dict(r) for r in ref.regions],
    }
    report.components = [
        {"type": c.type, "region": c.region, "confidence": c.confidence,
         "evidence": c.evidence, "source": c.source, "props": dict(c.props)}
        for c in ref.components
    ]
    report.layout_measurements = [
        {"type": r.get("hypothesis"), "bbox": r.get("bbox"), "area": r.get("area"),
         "confidence": r.get("confidence"), "metrics": r.get("metrics", {}),
         "evidence": r.get("evidence", "")}
        for r in ref.regions
    ]
    report.assets_and_effects = {
        "images_detected": sum(1 for c in ref.components if c.type == "gallery"),
        "accent": ref.accent,
        "palette": list(ref.palette),
        "density": ref.density,
        "note": "Borders, shadows and radii are not directly measured by the CV pipeline.",
    }
    report.evidence = [
        _evidence(aid, "visual_measurement", r.get("evidence", ""),
                  bbox=r.get("bbox"), confidence=r.get("confidence"))
        for r in ref.regions
    ]
    # Responsive clues are recorded only when actually present in measured notes.
    report.responsive_observations = [
        n for n in (ref.notes or []) if "mobile" in n.lower() or "responsive" in n.lower()
    ]
    if not report.responsive_observations:
        report.responsive_observations = ["No responsive evidence was present in the reference."]

    return _add_text_requirements(report, req, aid, ref)


def _add_text_requirements(report: ReferenceAnalysisReport, req: dict[str, Any],
                           aid: str, ref: ReferenceSpec | None = None
                           ) -> ReferenceAnalysisReport:
    explicit: list[RequirementRecord] = []
    inferred: list[RequirementRecord] = []
    interaction: list[RequirementRecord] = []
    functional: list[RequirementRecord] = []

    for name in req.get("explicit_components", []) or req.get("components", []):
        explicit.append(_record(
            aid, f"explicit:{name}", f"The application must contain a {name} component.",
            category="component", source="explicit", confidence=0.95, subject=name,
            evidence=[_evidence(aid, "user_instruction", "Component named in the request")],
            acceptance=[f"A visible [{name}] component renders in the running application"],
        ))
    for name in req.get("excluded_components", []) or []:
        explicit.append(_record(
            aid, f"excluded:{name}", f"The application must not contain a {name} component.",
            category="component", source="explicit", confidence=0.95, subject=f"-{name}",
            evidence=[_evidence(aid, "user_instruction", "Component explicitly excluded")],
            acceptance=[f"No visible [{name}] component is rendered"], mandatory=False))

    if ref is not None:
        for c in ref.components:
            inferred.append(_record(
                aid, f"reference:{c.type}",
                f"The reference appears to contain a {c.type} in the {c.region} region.",
                category="component", source="reference", confidence=c.confidence,
                subject=c.type,
                evidence=[_evidence(aid, "visual_measurement", c.evidence,
                                    region=c.region, confidence=c.confidence)],
                acceptance=[f"A visible [{c.type}] component renders in the {c.region} region"],
                mandatory=c.confidence >= 0.7,
                notes="Visual hypothesis; not an explicit user instruction."))
        if ref.accent:
            inferred.append(_record(
                aid, "reference:accent", f"The accent colour should be {ref.accent}.",
                category="colour", source="visual", confidence=0.85, subject="accent",
                evidence=[_evidence(aid, "visual_measurement", "k-means accent extraction",
                                    value=ref.accent)],
                acceptance=[f"The rendered accent matches {ref.accent} within ΔRGB 40"]))
        inferred.append(_record(
            aid, "reference:mode", f"The interface should use a {ref.mode} theme.",
            category="colour", source="visual", confidence=0.8, subject="theme_mode",
            evidence=[_evidence(aid, "visual_measurement", "border-modal background luminance",
                                value=ref.mode)],
            acceptance=[f"The rendered page uses a {ref.mode} theme"], mandatory=False))
        for r in ref.regions:
            hyp = r.get("hypothesis")
            if hyp in ("navbar", "sidebar", "footer"):
                inferred.append(_record(
                    aid, f"reference:region:{hyp}",
                    f"A {hyp} occupies the {r.get('area')} region of the reference.",
                    category="layout", source="visual", confidence=r.get("confidence", 0.5),
                    subject=f"region:{hyp}",
                    evidence=[_evidence(aid, "visual_measurement", r.get("evidence", ""),
                                        bbox=r.get("bbox"))],
                    acceptance=[f"{hyp} is positioned in the {r.get('area')} region"],
                    mandatory=False))

    for feature in req.get("features", []) or []:
        interaction.append(_record(
            aid, f"feature:{feature}", f"The application should support {feature}.",
            category="interaction" if feature in ("search_filter", "sorting", "crud",
                                                   "dark_mode_toggle") else "functional",
            source="reference" if ref is not None else "explicit", confidence=0.8,
            subject=feature,
            evidence=[_evidence(aid, "user_instruction" if not ref else "reference_inference",
                                "Feature present in the extracted requirement set")],
            acceptance=[f"{feature} behaves as requested in the running application"],
            mandatory=False,
            notes="Interaction must be verified by a real interaction test."))

    for entity in req.get("entities", []) or []:
        name = entity.get("name", "item") if isinstance(entity, dict) else str(entity)
        functional.append(_record(
            aid, f"entity:{name}", f"Data entity '{name}' is represented in the application.",
            category="functional", source="inferred", confidence=0.7, subject=f"entity:{name}",
            evidence=[_evidence(aid, "requirement_extraction", "Entity in requirement set")],
            acceptance=[f"Content derived from '{name}' is visible"], mandatory=False))

    for text in req.get("acceptance_criteria", []) or []:
        inferred.append(_record(
            aid, f"criterion:{text}", str(text), category="quality", source="inferred",
            confidence=0.7, subject="criterion",
            evidence=[_evidence(aid, "requirement_extraction", "Generated acceptance criterion")],
            acceptance=[str(text)], mandatory=False))

    report.explicit_instructions = explicit
    report.inferred_requirements = inferred
    report.interaction_requirements = [r for r in interaction if r.category == "interaction"]
    report.functional_requirements = [r for r in interaction + functional
                                      if r.category == "functional"]
    report.requirements = [*explicit, *inferred, *interaction, *functional]
    report.ambiguities.extend(req.get("ambiguities", []) or [])
    if not report.requirements:
        report.ambiguities.append("No machine-actionable requirements could be extracted.")
    return report


def render_reference_markdown(report: ReferenceAnalysisReport) -> str:
    lines = [
        f"# Reference Analysis Report — {report.id}", "",
        f"**Run:** {report.run_id}  ",
        f"**Reference artifact:** {report.reference_artifact_id}  ",
        f"**Analyzer:** {report.analyzer}  ",
        f"**Confidence:** {report.confidence:.2f}", "",
        "## Overall description", "", report.overall_description or "—", "",
        "## Input material", "",
    ]
    for key, value in report.input_details.items():
        lines.append(f"- {key}: {value}")
    lines += ["", "## Structure", ""]
    for key, value in report.structure.items():
        lines.append(f"- {key}: {value}")
    lines += ["", "## Component inventory", ""]
    for c in report.components:
        lines.append(f"- **{c['type']}** ({c['region']}, confidence {c['confidence']}) — "
                     f"{c.get('evidence', '')}")
    lines += ["", "## Layout and geometry", ""]
    for m in report.layout_measurements:
        lines.append(f"- {m.get('type')}: bbox {m.get('bbox')} — {m.get('evidence', '')}")
    lines += ["", "## Palette", "", ", ".join(report.palette) or "—", "",
              "## Typography", "", str(report.typography), "",
              "## Assets and visual effects", "", str(report.assets_and_effects), "",
              "## Responsive observations", ""]
    lines += [f"- {o}" for o in report.responsive_observations] or ["- none"]
    lines += ["", "## Tracked requirements", "",
              "| ID | Category | Source | Subject | Confidence | Description |",
              "|---|---|---|---|---|---|"]
    for r in report.requirements:
        lines.append(f"| {r.id} | {r.category} | {r.source} | {r.subject} | "
                     f"{r.confidence:.2f} | {r.description} |")
    lines += ["", "## Ambiguities", ""]
    lines += [f"- {a}" for a in report.ambiguities] or ["- none"]
    lines += ["", "## Evidence", ""]
    for ev in report.evidence:
        lines.append(f"- {ev.get('kind')}: {ev.get('description')} "
                     f"(bbox {ev.get('bbox', 'n/a')}, artifact {ev.get('artifact_id')})")
    lines.append("")
    return "\n".join(lines)
