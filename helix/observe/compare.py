"""Expected vs actual comparison.

Produces *actionable* findings, never "the images differ".  Three independent
evidence channels are fused:

1. **Contract channel** — spec/reference component sets vs the components the
   browser actually rendered (presence, geometry, region, ordering).
2. **Pixel channel** — SSIM on a 3×3 cell grid plus palette distance between
   the reference image and the real screenshot.
3. **Runtime channel** — console errors, failed requests, responsive overflow,
   contrast and other a11y measurements taken from the live page.

Every finding carries a ``fix_directive`` the repair planner can act on, and a
severity that feeds the completion policy.
"""
from __future__ import annotations

import re

from typing import Any

from ..schemas import (ComparisonReport, Finding, Observation, ProjectSpec, ReferenceSpec,
                       Severity, as_severity)
from .vision import colour_distance

CORE_COMPONENTS = {"navbar", "sidebar", "hero", "chart", "table", "stat_cards", "footer",
                   "card_grid", "list", "kanban", "chat", "form"}

REGION_RULES = {
    "navbar": lambda n, vp: n.y <= 160,
    "sidebar": lambda n, vp: n.x <= max(40, vp[0] * 0.26) and n.h >= 180,
    "footer": lambda n, vp: True,
}


def _severity_for(ctype: str, source: str, confidence: float) -> Severity:
    """Severity is a contract value, not free text: always return a valid one."""
    if source == "requirement" or ctype in CORE_COMPONENTS and confidence >= 0.7:
        return as_severity("blocker" if ctype in CORE_COMPONENTS else "major")
    if confidence >= 0.5:
        return "major"
    return "minor"


def compare(spec: ProjectSpec, observation: Observation,
            reference: ReferenceSpec | None = None,
            pixel: dict[str, Any] | None = None,
            responsive: dict[str, Any] | None = None,
            iteration: int = 0,
            reference_artifact: str | None = None) -> ComparisonReport:
    findings: list[Finding] = []
    expected = {c.type: c for c in spec.all_components()}
    if reference:
        for rc in reference.components:
            expected.setdefault(rc.type, rc)

    present = set(observation.components_present)
    node_by_component = {n.component: n for n in observation.nodes if n.component}
    vp = (observation.width, observation.height)

    # ---------------- contract channel: presence ------------------------- #
    matched, missing, extra = [], [], []
    for ctype, cmp_spec in expected.items():
        if ctype in present:
            matched.append(ctype)
            continue
        node = node_by_component.get(ctype)
        missing.append(ctype)
        rendered_but_hidden = node is not None
        sev = _severity_for(ctype, cmp_spec.source, cmp_spec.confidence)
        findings.append(Finding(
            kind="missing_component", severity=sev,
            title=f"'{ctype.replace('_', ' ')}' is not visible in the running application",
            detail=("The element exists in the DOM but is not visible (zero size, hidden or "
                    "clipped)." if rendered_but_hidden else
                    f"No element with data-helix-component=\"{ctype}\" rendered. "
                    f"Expected from {cmp_spec.source} (confidence {cmp_spec.confidence:.2f})."),
            component=ctype, expected=ctype, actual=None,
            evidence={"source": cmp_spec.source, "confidence": cmp_spec.confidence,
                      "region": cmp_spec.region, "reference_evidence": cmp_spec.evidence,
                      "in_dom_but_hidden": rendered_but_hidden},
            fix_directive=(f"Make the existing '{ctype}' component visible"
                           if rendered_but_hidden else
                           f"Add a '{ctype}' component to the {cmp_spec.region} region"),
            source="comparator", iteration=iteration))

    for ctype in present:
        if ctype not in expected:
            extra.append(ctype)
            findings.append(Finding(
                kind="unexpected_component", severity="minor",
                title=f"'{ctype.replace('_', ' ')}' is rendered but not requested",
                detail="Present in the application but absent from both the requirement set and "
                       "the reference analysis.",
                component=ctype, expected=None, actual=ctype,
                fix_directive=f"Remove the '{ctype}' component unless intentionally added",
                source="comparator", iteration=iteration))

    # ---------------- contract channel: geometry ------------------------- #
    for ctype, node in node_by_component.items():
        rule = REGION_RULES.get(ctype)
        expected_spec = expected.get(ctype)
        expected_region = expected_spec.region if expected_spec is not None else "main"
        if rule and node.visible and not rule(node, vp):
            findings.append(Finding(
                kind="layout_mismatch", severity="major",
                title=f"'{ctype}' is positioned incorrectly",
                detail=f"Rendered at x={node.x}, y={node.y} ({node.w}×{node.h}) which violates the "
                       f"expected placement for a {ctype}.",
                component=ctype, expected={"region": expected_region},
                actual={"x": node.x, "y": node.y, "w": node.w, "h": node.h},
                fix_directive=f"Move '{ctype}' into its expected region",
                source="comparator", iteration=iteration))
        if node.visible and node.w > vp[0] + 4:
            findings.append(Finding(
                kind="responsive_issue", severity="major",
                title=f"'{ctype}' is wider than the viewport",
                detail=f"{node.w}px wide inside a {vp[0]}px viewport.",
                component=ctype, expected={"max_width": vp[0]}, actual={"width": node.w},
                fix_directive="Constrain the component width and allow internal scrolling",
                source="comparator", iteration=iteration))

    # ---------------- contract channel: ordering ------------------------- #
    if reference and reference.components:
        chrome = {"navbar", "sidebar", "footer", "profile"}   # placed by region, not flow order
        ref_order = [c.type for c in sorted(
            reference.components, key=lambda c: (c.props.get("bbox") or [0, 0, 0, 0])[1])
            if c.type not in chrome]
        obs_order = [c for c, _ in sorted(
            ((c, n.y) for c, n in node_by_component.items() if n.visible and c not in chrome),
            key=lambda t: t[1])]
        common = [c for c in ref_order if c in obs_order]
        for i in range(len(common) - 1):
            a, b = common[i], common[i + 1]
            if obs_order.index(a) > obs_order.index(b):
                findings.append(Finding(
                    kind="hierarchy_mismatch", severity="minor",
                    title=f"'{a}' and '{b}' appear in a different order than the reference",
                    detail=f"Reference order: {a} before {b}; rendered order is reversed.",
                    component=a, expected={"before": b}, actual={"after": b},
                    fix_directive=f"Reorder '{a}' above '{b}'",
                    source="comparator", iteration=iteration))
                break

    # ---------------- pixel channel -------------------------------------- #
    pixel = pixel or {}
    palette_score = float(pixel.get("palette_score", 0.0)) if pixel else 0.0
    ssim = float(pixel.get("ssim", 0.0)) if pixel else 0.0
    if reference and reference.accent:
        # Two different defects hide behind "the accent looks wrong":
        #   1. the specification never adopted the reference accent  → token fix
        #   2. it was adopted but is barely used in the rendering    → usage fix
        # A screenshot palette is area-weighted, so an accent on a few buttons and
        # bars scores poorly even when it is applied correctly; computed styles are
        # consulted as a second channel before anything is reported.
        spec_delta = colour_distance(reference.accent, spec.theme.accent)
        observed_accent = _closest_accent(observation.palette, reference.accent)
        dist = colour_distance(reference.accent, observed_accent) if observed_accent else 442.0
        style_colours = {h for node in observation.nodes
                         for h in (_as_hex(node.color), _as_hex(node.background)) if h}
        for colour in style_colours:
            d = colour_distance(reference.accent, colour)
            if d < dist:
                observed_accent, dist = colour, d
        if spec_delta > 40:
            findings.append(Finding(
                kind="color_mismatch", severity="major" if spec_delta > 160 else "minor",
                title="Accent colour differs from the reference",
                detail=f"Reference accent {reference.accent}; the specification uses "
                       f"{spec.theme.accent} (ΔRGB {spec_delta:.0f}).",
                component=None, expected=reference.accent, actual=spec.theme.accent,
                evidence={"token": "accent", "delta": round(spec_delta, 1),
                          "nearest_rendered": observed_accent},
                fix_directive=f"Set the --accent design token to {reference.accent}",
                source="comparator", iteration=iteration))
        elif dist > 150:
            findings.append(Finding(
                kind="hierarchy_mismatch", severity="minor",
                title="Reference accent is barely visible in the rendering",
                detail=f"The accent {reference.accent} is applied in the theme but the closest "
                       f"colour actually rendered is {observed_accent or 'none'} "
                       f"(ΔRGB {dist:.0f}).",
                component=None, expected=reference.accent, actual=observed_accent,
                evidence={"token": "accent", "delta": round(dist, 1)},
                fix_directive="Use the accent on primary actions, active navigation and "
                              "chart series so the visual hierarchy matches the reference",
                source="comparator", iteration=iteration))
    if pixel and ssim < 0.55:
        cells = pixel.get("cells") or []
        worst = _worst_cell(cells)
        # Severity scales with the margin. A page that renders at SSIM 0.01 does
        # not merely "diverge a little" — it does not look like the reference,
        # and reporting that as `minor` let a visually wrong result complete.
        severity = "blocker" if ssim < 0.25 else ("major" if ssim < 0.40 else "minor")
        findings.append(Finding(
            kind="layout_mismatch", severity=severity,
            title="Rendered layout diverges from the reference image",
            detail=(f"Structural similarity {ssim:.2f} against the reference "
                    f"(threshold 0.55); weakest area: {worst}."),
            expected={"ssim": ">=0.55"}, actual={"ssim": ssim, "cells": cells},
            evidence={"cells": cells, "ssim": ssim, "worst": worst},
            fix_directive=("Tighten page density and proportions so the rendered "
                           "layout matches the reference"),
            source="comparator", iteration=iteration))

    # ---------------- runtime channel ------------------------------------ #
    for err in observation.console_errors[:5]:
        findings.append(Finding(
            kind="console_error", severity="blocker",
            title="JavaScript error in the running application",
            detail=err, evidence={"raw": err},
            fix_directive="Fix the failing script path so initialisation completes",
            source="observer", iteration=iteration))
    for fail in observation.network_failures[:5]:
        findings.append(Finding(
            kind="runtime_error", severity="major",
            title="A request failed while loading the application",
            detail=fail, fix_directive="Correct or remove the failing resource reference",
            source="observer", iteration=iteration))
    if observation.error:
        findings.append(Finding(
            kind="runtime_error", severity="blocker",
            title="The application could not be observed",
            detail=observation.error,
            fix_directive="Repair the runtime so the page loads in a browser",
            source="observer", iteration=iteration))

    if observation.scroll_overflow_x:
        findings.append(Finding(
            kind="responsive_issue", severity="major",
            title="Horizontal overflow at desktop width",
            detail=f"Document scroll width {observation.a11y.get('scroll_width')} exceeds the "
                   f"{observation.a11y.get('inner_width')}px viewport.",
            fix_directive="Constrain overflowing elements at desktop width",
            source="observer", iteration=iteration))

    if responsive and not responsive.get("ok", True):
        offenders = ", ".join(f"{o['sel']} ({o['width']}px)" for o in responsive.get("offenders", [])[:3])
        findings.append(Finding(
            kind="responsive_issue", severity="major",
            title=f"Layout breaks at {responsive.get('viewport', 'mobile')} width",
            detail="; ".join(responsive.get("issues", [])) + (f" Offenders: {offenders}" if offenders else ""),
            component=(responsive.get("offenders") or [{}])[0].get("sel", "").split("[")[-1].rstrip("]") or None,
            evidence={"offenders": responsive.get("offenders", [])},
            fix_directive="Add responsive constraints so the layout fits a 390px viewport",
            source="observer", iteration=iteration))

    for off in (observation.a11y.get("contrast_offenders") or [])[:6]:
        ratio = off.get("ratio", 21)
        findings.append(Finding(
            kind="accessibility_issue", severity="major" if ratio < 3.0 else "minor",
            title=f"Text contrast below WCAG AA on {off.get('selector', 'element')} ({ratio}:1)",
            detail=(f"“{off.get('text', '')}” renders {off.get('fg')} on {off.get('bg')} "
                    f"({ratio}:1, AA requires 4.5:1)."),
            component=None, expected=4.5, actual=ratio,
            evidence={"contrast": ratio, "fg": off.get("fg"), "bg": off.get("bg"),
                      "selector": off.get("selector")},
            fix_directive=f"Raise the contrast of {off.get('selector')} to at least 4.5:1",
            source="observer", iteration=iteration))

    if observation.a11y.get("unlabelled_inputs"):
        findings.append(Finding(
            kind="accessibility_issue", severity="minor",
            title=f"{observation.a11y['unlabelled_inputs']} form control(s) without an accessible name",
            detail="Inputs need a <label> or aria-label to be usable with assistive technology.",
            fix_directive="Add aria-label or associated labels to the unlabelled inputs",
            source="observer", iteration=iteration))
    if observation.a11y.get("broken_images"):
        findings.append(Finding(
            kind="content_missing", severity="major",
            title=f"{observation.a11y['broken_images']} image(s) failed to load",
            detail="Broken image references leave visible gaps in the layout.",
            fix_directive="Fix or replace the broken image sources",
            source="observer", iteration=iteration))
    if len(observation.text_sample) < 3 and not observation.error:
        findings.append(Finding(
            kind="content_missing", severity="major",
            title="The page renders almost no text content",
            detail=f"Only {len(observation.text_sample)} text node(s) found — the application "
                   f"may be rendering an empty shell.",
            fix_directive="Populate the page with the specified content",
            source="observer", iteration=iteration))

    # ---------------- scoring -------------------------------------------- #
    denom = len(matched) + len(missing) + 0.5 * len(extra)
    structural = (len(matched) / denom) if denom else 1.0
    geometry_penalty = 0.12 * sum(1 for f in findings if f.kind in ("layout_mismatch", "hierarchy_mismatch"))
    geometry = 1.0 - min(geometry_penalty, 1.0)
    # Pixel similarity is the only channel that measures "looks like the
    # reference", so it must dominate. An even split let a page at SSIM 0.01
    # still score ~0.45 here, which is how a 2x-too-tall page reached 0.86.
    layout = max(0.0, (ssim * 0.65 + geometry * 0.35) if pixel else geometry)
    palette = palette_score if pixel else (0.85 if not any(
        f.kind == "color_mismatch" for f in findings) else 0.5)
    runtime_penalty = sum({"blocker": 0.35, "major": 0.12, "minor": 0.04, "info": 0.0}[f.severity]
                          for f in findings if f.source == "observer")
    content = max(0.0, 1.0 - min(runtime_penalty, 1.0))

    overall = round(0.45 * structural + 0.2 * layout + 0.12 * palette + 0.23 * content, 3)

    summary = (f"{len(matched)}/{len(expected)} expected components rendered; "
               f"{len(missing)} missing, {len(extra)} unexpected; "
               f"{sum(1 for f in findings if f.severity == 'blocker')} blocker(s), "
               f"{sum(1 for f in findings if f.severity == 'major')} major issue(s). "
               f"Similarity {overall:.2f}.")

    return ComparisonReport(
        iteration=iteration, reference_artifact=reference_artifact,
        actual_artifact=observation.screenshot_artifact,
        structural_score=round(structural, 3), palette_score=round(palette, 3),
        layout_score=round(layout, 3), content_score=round(content, 3),
        overall_score=overall, matched=sorted(matched), missing=sorted(missing),
        extra=sorted(extra), findings=findings, summary=summary)


def _as_hex(value: str | None) -> str | None:
    """Normalise a computed style colour (`rgb()`, `rgba()`, `#rrggbb`) to hex."""
    if not value:
        return None
    value = value.strip()
    if value.startswith("#") and len(value) == 7:
        return value.lower()
    m = re.match(r"rgba?\(([^)]+)\)", value)
    if not m:
        return None
    parts = [p.strip() for p in m.group(1).replace("/", ",").split(",")]
    try:
        r, g, b = (int(float(p)) for p in parts[:3])
    except ValueError:
        return None
    if len(parts) > 3:
        try:
            if float(parts[3]) < 0.25:      # effectively transparent
                return None
        except ValueError:
            pass
    return "#%02x%02x%02x" % (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)))


def _closest_accent(palette: list[str], reference_accent: str) -> str | None:
    best, best_d = None, 1e9
    for c in palette:
        d = colour_distance(reference_accent, c)
        if d < best_d:
            best, best_d = c, d
    return best


def _worst_cell(cells: list[list[float]]) -> str:
    names = [["top-left", "top-centre", "top-right"],
             ["middle-left", "centre", "middle-right"],
             ["bottom-left", "bottom-centre", "bottom-right"]]
    worst, pos = 2.0, "centre"
    for r, row in enumerate(cells or []):
        for c, v in enumerate(row):
            if v < worst:
                worst, pos = v, names[r][c]
    return f"{pos} (ssim {worst:.2f})"
