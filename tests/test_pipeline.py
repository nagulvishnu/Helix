"""Understanding → spec → code → comparison: the deterministic spine of a run.

No network, no browser: these assert that requirements and references turn into a
concrete specification, that the generator honours it, and that the comparator
produces *actionable* findings rather than "the images differ".
"""
from __future__ import annotations

import json

import pytest

from helix.observe.compare import compare
from helix.observe.vision import contrast_ratio_hex
from helix.schemas import Observation, ObservedNode, ProjectSpec
from helix.synthesis import emit
from helix.synthesis.blueprint import compose_spec
from helix.synthesis.nlu import understand


# ------------------------------------------------------------------ requirements
def test_requirements_extract_components_and_theme():
    req = understand("Build a dark analytics dashboard with a sidebar, KPI stat cards, "
                     "a revenue chart and a recent activity feed")
    assert req["domain"] == "analytics_dashboard"
    assert {"sidebar", "stat_cards", "chart", "activity_feed"} <= set(req["components"])
    assert req["theme"]["mode"] == "dark"


def test_requirements_record_ambiguity_instead_of_inventing():
    req = understand("make me a web page")
    assert req["ambiguities"], "a vague request must be flagged, not silently guessed"


def test_explicit_exclusion_is_respected():
    req = understand("A landing page with a hero and pricing, no sidebar")
    assert "sidebar" in req.get("excluded_components", [])
    assert "sidebar" not in req["components"]


# ------------------------------------------------------------------ composition
def test_reference_components_are_merged_into_the_spec():
    """The headline capability: an under-specified request + a reference image."""
    req = understand("Build a web page for Northwind that matches this design")
    reference = {
        "mode": "light", "accent": "#7c3aed", "palette": ["#ffffff", "#f4f6fb", "#7c3aed"],
        "layout": "sidebar+topbar", "density": "regular", "confidence": 0.9,
        "components": [
            {"type": "sidebar", "region": "left", "confidence": 0.67, "evidence": "left rail"},
            {"type": "chart", "region": "main", "confidence": 0.93, "evidence": "ragged top edge"},
            {"type": "table", "region": "main", "confidence": 0.85, "evidence": "repeating rows"},
        ],
    }
    spec = ProjectSpec.model_validate(compose_spec(req, reference))
    types = {c.type: c for c in spec.pages[0].components}
    assert {"sidebar", "chart", "table"} <= set(types)
    assert types["chart"].source == "reference"
    assert types["chart"].evidence                      # provenance is preserved
    assert spec.theme.mode == "light"                   # the reference owns visual identity
    assert spec.theme.accent.lower() == "#7c3aed"


def test_existing_components_are_reused_not_recreated():
    """Augmenting a project must preserve what is already there."""
    req = understand("add a pricing section")
    existing = {"components": [{"type": "table", "region": "main"},
                               {"type": "activity_feed", "region": "main"}]}
    spec = ProjectSpec.model_validate(compose_spec(req, None, existing))
    sources = {c.type: c.source for c in spec.pages[0].components}
    assert sources.get("table") == "existing"
    assert sources.get("activity_feed") == "existing"
    assert "pricing" in sources


# ------------------------------------------------------------------ generation
@pytest.fixture(scope="module")
def generated() -> dict[str, str]:
    req = understand("Build a dark analytics dashboard with a sidebar, stat cards, "
                     "a chart and a recent activity table")
    spec = ProjectSpec.model_validate(compose_spec(req))
    return emit.build_project(spec)


def test_generator_emits_the_declared_contract(generated):
    assert "index.html" in generated and "assets/styles.css" in generated
    html = generated["index.html"]
    assert "data-helix-component" in html
    assert "helix:region" in html
    assert 'data-helix-ready' in generated["assets/app.js"] or 'data-helix-ready' in html
    manifest = json.loads(generated["helix.project.json"])
    assert manifest["pages"][0]["components"], "the manifest must describe what was built"


def test_generated_markup_contains_every_specified_component(generated):
    req = understand("Build a dark analytics dashboard with a sidebar, stat cards, "
                     "a chart and a recent activity table")
    spec = ProjectSpec.model_validate(compose_spec(req))
    html = generated["index.html"]
    for comp in spec.pages[0].components:
        assert f'data-helix-component="{comp.type}"' in html, comp.type


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_generated_status_colours_meet_wcag_aa(mode):
    """Accessible-by-default: the generator must not need a repair pass to pass AA."""
    req = understand(f"Build a {mode} dashboard with stat cards and a table")
    spec = ProjectSpec.model_validate(compose_spec(req))
    css = emit.build_project(spec)["assets/styles.css"]
    tokens = dict(t for t in (
        (line.split(":")[0].strip().lstrip("-"), line.split(":")[1].strip().rstrip(";"))
        for line in css.splitlines() if line.strip().startswith("--") and ":" in line))
    surface = tokens["surface"]
    for name in ("text", "ok-text", "warn-text", "danger-text", "accent-text"):
        ratio = contrast_ratio_hex(tokens[name], surface)
        assert ratio >= 4.5, f"--{name} {tokens[name]} on {surface} is {ratio:.2f}:1 in {mode}"


# ------------------------------------------------------------------ comparison
def observation_with(components: list[str], *, width=1440) -> Observation:
    nodes = []
    y = 0.0
    for name in components:
        nodes.append(ObservedNode(component=name, tag="section", x=0, y=y, w=width, h=180,
                                  visible=True, color="#e6edf3", background="#161b22",
                                  text=name, children=3))
        y += 200
    return Observation(iteration=1, url="http://127.0.0.1:8600/", width=width, height=900,
                       nodes=nodes, components_present=components, title="App",
                       palette=["#0d1117", "#161b22", "#4f8cff"], load_time_ms=120)


def spec_with(components: list[str]) -> ProjectSpec:
    req = understand("Build a dashboard")
    spec = ProjectSpec.model_validate(compose_spec(req))
    page = spec.pages[0]
    page.components = [c for c in page.components if c.type in components]
    present = {c.type for c in page.components}
    for extra in components:
        if extra not in present:
            page.components.append(type(page.components[0])(type=extra, region="main"))
    return spec


def test_missing_component_is_named_and_actionable():
    spec = spec_with(["navbar", "sidebar", "chart", "footer"])
    obs = observation_with(["navbar", "sidebar", "footer"])
    report = compare(spec, obs)
    assert "chart" in report.missing
    finding = next(f for f in report.findings if f.kind == "missing_component")
    assert finding.component == "chart"
    assert finding.fix_directive, "a finding must tell the editor what to do"
    assert report.structural_score < 1.0


def test_perfect_match_scores_full_structure_and_raises_no_structural_findings():
    spec = spec_with(["navbar", "hero", "footer"])
    obs = observation_with(["navbar", "hero", "footer"])
    report = compare(spec, obs)
    assert report.structural_score == pytest.approx(1.0)
    assert not [f for f in report.findings if f.kind == "missing_component"]
    assert report.overall_score > 0.6


def test_console_errors_become_blocking_findings():
    spec = spec_with(["navbar", "hero"])
    obs = observation_with(["navbar", "hero"])
    obs.console_errors = ["TypeError: x is not a function"]
    report = compare(spec, obs)
    errs = [f for f in report.findings if f.kind == "console_error"]
    assert errs and errs[0].severity in ("blocker", "major")


def test_contrast_offenders_each_raise_their_own_finding():
    """One finding per offending selector — otherwise repair becomes whack-a-mole."""
    spec = spec_with(["navbar", "hero"])
    obs = observation_with(["navbar", "hero"])
    obs.a11y = {
        "worst_contrast": 2.1, "worst_contrast_text": "Pending",
        "worst_contrast_fg": "#8b949e", "worst_contrast_bg": "#161b22",
        "worst_contrast_selector": "span.badge.warn",
        "contrast_offenders": [
            {"selector": "span.badge.warn", "ratio": 2.1, "fg": "#8b949e", "bg": "#161b22"},
            {"selector": "span.badge.ok", "ratio": 2.4, "fg": "#7ee787", "bg": "#161b22"},
            {"selector": "a.btn", "ratio": 4.2, "fg": "#4f8cff", "bg": "#161b22"},
        ],
    }
    report = compare(spec, obs)
    a11y = [f for f in report.findings if f.kind == "accessibility_issue"]
    assert len(a11y) == 3
    selectors = {f.evidence.get("selector") for f in a11y}
    assert selectors == {"span.badge.warn", "span.badge.ok", "a.btn"}
    assert any(f.severity == "major" for f in a11y)     # below 3:1
    assert any(f.severity == "minor" for f in a11y)     # between 3 and 4.5


def test_responsive_overflow_is_reported():
    spec = spec_with(["navbar", "hero"])
    obs = observation_with(["navbar", "hero"])
    obs.scroll_overflow_x = True
    obs.viewport = "mobile"
    report = compare(spec, obs)
    assert any(f.kind in ("responsive_issue", "layout_mismatch") for f in report.findings)


# --------------------------------------------------------------------------- #
# visual divergence must be able to fail a run
#
# Regression: the page-level SSIM finding was hardcoded `minor`, so the gate
# could never refuse completion for a page that does not look like the
# reference; and the layout score gave half its weight to geometry, letting a
# render at SSIM 0.01 still score 0.86 overall.
def test_severe_pixel_divergence_is_blocking_and_drags_the_score():
    spec = spec_with(["navbar", "sidebar", "chart", "footer"])
    obs = observation_with(["navbar", "sidebar", "chart", "footer"])
    pixel = {"ssim": 0.01, "palette_score": 0.75,
             "cells": [[0.01, 0.07, 0.05], [0.09, -0.01, 0.01], [0.19, 0.52, 0.38]]}
    report = compare(spec, obs, pixel=pixel)

    divergence = next(f for f in report.findings if f.kind == "layout_mismatch")
    assert divergence.severity == "blocker"
    assert divergence.component is None          # page-level, so it needs its own repair
    assert "Tighten" in divergence.fix_directive

    assert report.structural_score == pytest.approx(1.0)   # presence alone is not enough
    assert report.layout_score < 0.35
    assert report.overall_score < 0.85                     # below the completion target


def test_mild_pixel_divergence_stays_minor():
    spec = spec_with(["navbar", "hero"])
    obs = observation_with(["navbar", "hero"])
    pixel = {"ssim": 0.50, "palette_score": 0.9, "cells": [[0.5, 0.5, 0.5]] * 3}
    report = compare(spec, obs, pixel=pixel)
    divergence = next(f for f in report.findings if f.kind == "layout_mismatch")
    assert divergence.severity == "minor"


def test_page_level_layout_divergence_produces_a_repair_edit():
    """The blocker must be actionable, not only loud: it previously planned zero edits."""
    from helix.synthesis.engine import h_repair

    out = h_repair({"findings": [{
        "id": "f1", "kind": "layout_mismatch", "severity": "blocker", "component": None,
        "evidence": {"cells": [[0.01, 0.07, 0.05], [0.09, -0.01, 0.01], [0.19, 0.52, 0.38]],
                     "ssim": 0.01}}],
        "spec": {}, "reference": {}})

    assert out["edits"], "a blocking finding must yield an edit"
    edit = out["edits"][0]
    assert edit["op"] == "css_rule"
    assert edit["tag"] == "layout-f1-0"
    assert "margin-block" in edit["rule"] or "padding-block" in edit["rule"]

    # A second attempt must produce a *different* rule, or the idempotent
    # tag makes the retry a no-op that burns an iteration.
    retry = h_repair({"findings": [{
        "id": "f1", "kind": "layout_mismatch", "severity": "blocker", "component": None,
        "attempts": 1,
        "evidence": {"cells": [[0.01, 0.07, 0.05], [0.09, -0.01, 0.01], [0.19, 0.52, 0.38]]}}],
        "spec": {}, "reference": {}})
    assert retry["edits"][0]["tag"] == "layout-f1-1"
    assert retry["edits"][0]["rule"] != edit["rule"]
