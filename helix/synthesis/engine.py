"""Task dispatch for the deterministic engine.

Each handler is a pure ``payload -> dict`` function with the same output
contract the hosted models are prompted to produce.  That symmetry is what
lets the router swap between a frontier model and this engine mid-run without
any agent noticing.
"""
from __future__ import annotations

from typing import Any, Callable

from .blueprint import compose_spec, contrast_ratio


def _hex_to_rgb(h: str) -> tuple[float, float, float]:
    h = (h or "#000000").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return tuple(float(int(h[i:i + 2], 16)) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (0.0, 0.0, 0.0)


def _rgb_to_hex(rgb: tuple[float, float, float]) -> str:
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(round(c)))) for c in rgb)


def _shade_towards(color: str, target: str, amount: float) -> str:
    a, b = _hex_to_rgb(color), _hex_to_rgb(target)
    blended = (a[0] + (b[0] - a[0]) * amount,
               a[1] + (b[1] - a[1]) * amount,
               a[2] + (b[2] - a[2]) * amount)
    return _rgb_to_hex(blended)


def _ensure_contrast(color: str, background: str, target: float = 4.6) -> str:
    """Walk a colour towards white or black until it clears the contrast target."""
    if contrast_ratio(color, background) >= target:
        return color
    bg_lum = contrast_ratio(background, "#000000")
    goal = "#ffffff" if bg_lum < 10.5 else "#000000"
    best = color
    for step in range(1, 21):
        candidate = _shade_towards(color, goal, step / 20)
        best = candidate
        if contrast_ratio(candidate, background) >= target:
            return candidate
    return best
from .emit import SUPPORTED_COMPONENTS
from .nlu import understand

# --------------------------------------------------------------------------- #
# Requirements / spec / plan
# --------------------------------------------------------------------------- #
def h_requirements(payload: dict[str, Any]) -> dict[str, Any]:
    refs = payload.get("reference_components") or []
    result = understand(payload.get("request", ""), refs)
    context = [str(x) for x in (payload.get("conversation_context") or [])]
    if context:
        # Follow-up prompts keep the earlier user turns in the requirement
        # summary so the deterministic path honours conversation context too.
        result["conversation_context"] = context
        result["summary"] = (str(result.get("summary", ""))
                             + " Follow-up context: " + " ".join(context))[:400]
    return result


def h_spec(payload: dict[str, Any]) -> dict[str, Any]:
    return compose_spec(payload.get("requirements", {}), payload.get("reference"),
                        payload.get("existing"))


PHASE_TASKS = [
    ("Analyse project workspace and existing implementation", "repo_intelligence"),
    ("Synthesise application source from the specification", "coding"),
    ("Start the application and verify it serves", "execution"),
    ("Observe the rendered application in a real browser", "browser_observation"),
    ("Run functional and structural tests", "testing"),
    ("Compare rendered result against reference and specification", "comparison"),
    ("Apply repairs for every open finding", "editing"),
    ("Verify acceptance criteria and produce the evidence report", "verification"),
]


def h_plan(payload: dict[str, Any]) -> dict[str, Any]:
    spec = payload.get("spec", {}) or {}
    has_ref = bool(payload.get("has_reference"))
    adopted = bool(payload.get("adopted"))
    comps = [c["type"] for p in spec.get("pages", []) for c in p.get("components", [])]
    tasks = []
    for title, capability in PHASE_TASKS:
        if capability == "repo_intelligence" and not adopted:
            title = "Initialise workspace and establish project structure"
        tasks.append({"title": title, "capability": capability, "detail": "",
                      "payload": {}, "state": "pending"})
    strategy = (
        "Reference-driven closed loop: synthesise from the composed specification, run the real "
        "application, observe it in a browser, compare the rendered DOM and pixels against the "
        "reference, then repair and re-verify until the acceptance criteria hold."
        if has_ref else
        "Specification-driven closed loop: synthesise, execute, observe, test and verify, "
        "repairing any finding the observation stage surfaces."
    )
    risks = []
    if len(comps) > 10:
        risks.append("Large component surface — layout regressions are more likely at small viewports.")
    if has_ref:
        risks.append("Reference interpretation is probabilistic; low-confidence components are "
                     "flagged rather than assumed.")
    if not spec.get("features"):
        risks.append("No interactive features requested — verification will be mostly structural.")
    return {
        "goal": spec.get("title", "Application"),
        "strategy": strategy,
        "tasks": tasks,
        "risks": risks,
        "acceptance_criteria": payload.get("acceptance_criteria", []),
    }


# --------------------------------------------------------------------------- #
# Reference interpretation (consumes CV features extracted by the vision tool)
# --------------------------------------------------------------------------- #
def h_reference(payload: dict[str, Any]) -> dict[str, Any]:
    """Map low-level CV features onto component hypotheses."""
    feats = payload.get("features", {}) or {}
    regions = feats.get("regions", []) or []
    width = feats.get("width", 0)
    height = feats.get("height", 0)
    components: list[dict[str, Any]] = []
    notes: list[str] = []

    for reg in regions:
        ctype = reg.get("hypothesis")
        if not ctype or ctype not in SUPPORTED_COMPONENTS:
            continue
        components.append({
            "type": ctype,
            "region": reg.get("area", "main"),
            "confidence": round(float(reg.get("confidence", 0.5)), 2),
            "evidence": reg.get("evidence", ""),
            "props": {"bbox": reg.get("bbox")},
        })

    seen: dict[str, dict[str, Any]] = {}
    for c in components:
        prev = seen.get(c["type"])
        if not prev or c["confidence"] > prev["confidence"]:
            seen[c["type"]] = c
    components = list(seen.values())

    layout = "single-column"
    if any(c["type"] == "sidebar" for c in components):
        layout = "sidebar+topbar" if any(c["type"] == "navbar" for c in components) else "sidebar"
    elif any(c["type"] == "navbar" for c in components):
        layout = "topbar+content"
    if not components:
        notes.append("No high-confidence component regions were detected in the reference.")

    return {
        "width": width, "height": height,
        "mode": feats.get("mode", "dark"),
        "palette": feats.get("palette", []),
        "accent": feats.get("accent"),
        "layout": layout,
        "regions": regions,
        "components": components,
        "typography": feats.get("typography", {}),
        "density": feats.get("density", "regular"),
        "confidence": round(float(feats.get("confidence", 0.55)), 2),
        "notes": notes + list(feats.get("notes", [])),
        "analyzer": "cv",
    }


# --------------------------------------------------------------------------- #
# Code synthesis
# --------------------------------------------------------------------------- #
def h_synthesize(payload: dict[str, Any]) -> dict[str, Any]:
    from ..schemas import ProjectSpec
    from .emit import build_project

    spec = ProjectSpec.model_validate(payload.get("spec", {}))
    files = build_project(spec)
    return {
        "operations": [{"op": "write", "path": p, "content": c} for p, c in files.items()],
        "rationale": (f"Emitted {len(files)} files implementing "
                      f"{len(spec.all_components())} components for a {spec.domain} product."),
    }


# --------------------------------------------------------------------------- #
# Repair planning: findings → concrete, reversible edits
# --------------------------------------------------------------------------- #
#: Applied on a second attempt. Later rules with equal specificity win, so
#: this does not need !important: append_css_rule puts it at the end.
_DENSITY_SECOND_PASS = (".main > *, .content > *, .card, .panel, section { margin-block: 4px; }\n"
                       ".card, .panel, section { padding-block: 8px; }\n"
                       "body { line-height: 1.35; }")

_DENSITY_RULES: dict[str, str] = {
    "top": (".topbar, .navbar, header { padding-block: 8px; }\n"
            ".main, .content { margin-top: 6px; }\n"
            "h1 { margin-block: 4px 8px; }"),
    "middle": ("body { line-height: 1.45; }\n"
                ".main > *, .content > *, .card, .panel, section { margin-block: 6px; }\n"
                ".card, .panel, section { padding-block: 12px; }\n"
                ".stat-grid, .card-grid { gap: 10px; }"),
    "bottom": (".footer, footer { padding-block: 8px; }\n"
                ".main > *:last-child, .content > *:last-child { margin-bottom: 6px; }"),
}


def _diverging_band(cells: list[Any]) -> str:
    """Which horizontal band of the render diverges most from the reference.

    ``cells`` is a 3x3 map of the image (rows = top/middle/bottom). Picking the
    weakest row gives the repair something specific to act on; an empty or
    malformed map falls back to the middle band, which is where density drift
    usually shows up first.
    """
    if not isinstance(cells, list) or len(cells) != 3:
        return "middle"
    try:
        means = [sum(float(v) for v in row) / max(len(row), 1) for row in cells]
    except (TypeError, ValueError, ZeroDivisionError):
        return "middle"
    return ("top", "middle", "bottom")[means.index(min(means))]


def h_repair(payload: dict[str, Any]) -> dict[str, Any]:
    findings = payload.get("findings", []) or []
    spec = payload.get("spec", {}) or {}
    reference = payload.get("reference", {}) or {}
    theme = spec.get("theme", {}) or {}
    edits: list[dict[str, Any]] = []
    rationale: list[str] = []
    handled: list[str] = []
    unhandled: list[str] = []

    for f in findings:
        kind = f.get("kind")
        fid = f.get("id")
        comp = f.get("component")
        if kind == "missing_component" and comp in SUPPORTED_COMPONENTS:
            edits.append({"op": "add_component", "component_type": comp,
                          "region": f.get("evidence", {}).get("region", "main"),
                          "finding_id": fid})
            rationale.append(f"Insert the missing '{comp}' component into the layout.")
            handled.append(fid)
        elif kind == "unexpected_component" and comp:
            edits.append({"op": "remove_component", "component_type": comp, "finding_id": fid})
            rationale.append(f"Remove '{comp}', which is absent from the reference and the spec.")
            handled.append(fid)
        elif kind == "color_mismatch":
            tokens = {}
            expected = f.get("expected")
            token = (f.get("evidence", {}) or {}).get("token", "accent")
            if isinstance(expected, str) and expected.startswith("#"):
                tokens[token] = expected
            if tokens:
                edits.append({"op": "set_theme", "tokens": tokens, "finding_id": fid})
                rationale.append(f"Align the --{token} token with the reference palette ({expected}).")
                handled.append(fid)
            else:
                unhandled.append(fid)
        elif kind == "accessibility_issue" and (f.get("evidence", {}) or {}).get("contrast") is not None:
            ev = f.get("evidence", {}) or {}
            fg, bg = ev.get("fg"), ev.get("bg")
            if fg and bg:
                # Measured colours, not guesses: the editor matches the offending
                # foreground against the design tokens and lifts exactly that token.
                edits.append({"op": "fix_contrast", "fg": fg, "bg": bg, "target": 4.6,
                              "selector": ev.get("selector"), "finding_id": fid})
                rationale.append(f"Lift the token rendering {fg} on {bg} to at least 4.6:1.")
                handled.append(fid)
            else:
                bg2 = theme.get("background", "#0d1117")
                text_now = theme.get("text", "#e6edf3")
                if contrast_ratio(text_now, bg2) < 4.5:
                    edits.append({"op": "set_theme",
                                  "tokens": {"text": _ensure_contrast(text_now, bg2, 7.0)},
                                  "finding_id": fid})
                    handled.append(fid)
                else:
                    unhandled.append(fid)
        elif kind == "responsive_issue":
            edits.append({
                "op": "css_rule", "tag": f"responsive-{(comp or 'layout')}",
                "rule": ("@media (max-width: 880px) {\n"
                         "  body.has-sidebar .shell, body.has-rail .shell { grid-template-columns: minmax(0,1fr); }\n"
                         "  .main, .rail { padding: 12px; }\n"
                         "  .table-scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }\n"
                         "  table { min-width: 560px; }\n"
                         "  .stat-grid, .card-grid, .pricing-grid { grid-template-columns: 1fr; }\n"
                         "  img, svg, video { max-width: 100%; height: auto; }\n"
                         "  * { overflow-wrap: anywhere; }\n"
                         "}"),
                "finding_id": fid})
            rationale.append("Constrain the small-viewport layout so nothing overflows horizontally.")
            handled.append(fid)
        elif kind == "layout_mismatch" and comp:
            edits.append({"op": "move_component", "component_type": comp,
                          "region": (f.get("expected") or {}).get("region", "main")
                          if isinstance(f.get("expected"), dict) else "main",
                          "finding_id": fid})
            rationale.append(f"Relocate '{comp}' to the region indicated by the reference.")
            handled.append(fid)
        elif kind == "layout_mismatch":
            # Page-level divergence: no single component is misplaced, the whole
            # rendering is the wrong shape. Tighten the band that diverges most
            # rather than marking the finding unrepairable.
            ev = f.get("evidence", {}) or {}
            band = _diverging_band(ev.get("cells") or [])
            # The tag carries the attempt count: repair rules are idempotent by
            # tag, so a fixed tag would make the second attempt a silent no-op
            # and burn iterations without changing the page.
            attempts = int(f.get("attempts") or 0)
            rule = _DENSITY_RULES[band]
            if attempts:
                rule = rule + "\n" + _DENSITY_SECOND_PASS
            edits.append({"op": "css_rule", "tag": f"layout-{fid}-{attempts}",
                          "rule": rule, "finding_id": fid})
            rationale.append(f"Tighten the {band} band's vertical rhythm to match "
                             f"the reference density"
                             + (" (second pass: further compaction)." if attempts else "."))
            handled.append(fid)
        elif kind == "console_error":
            edits.append({"op": "harden_js", "detail": f.get("detail", ""), "finding_id": fid})
            rationale.append("Guard the failing script path so a single error cannot abort initialisation.")
            handled.append(fid)
        elif kind == "content_missing" and comp:
            edits.append({"op": "add_component", "component_type": comp, "region": "main",
                          "finding_id": fid})
            handled.append(fid)
        elif kind == "test_failure":
            target = (f.get("evidence", {}) or {}).get("component")
            if target in SUPPORTED_COMPONENTS:
                edits.append({"op": "add_component", "component_type": target, "region": "main",
                              "finding_id": fid})
                rationale.append(f"Test asserts '{target}' is present — adding it.")
                handled.append(fid)
            else:
                unhandled.append(fid)
        else:
            unhandled.append(fid)

    # de-duplicate (a finding may be reported by both the tester and the comparator).
    # The key includes fg/bg/selector so distinct contrast offenders do not
    # collapse into a single edit (which previously left siblings open with
    # attempts=0 forever while handled_findings over-reported).
    deduped, seen = [], set()
    for ed in edits:
        key = (ed["op"], ed.get("component_type"), ed.get("tag"),
               tuple(sorted((ed.get("tokens") or {}).items())),
               ed.get("fg"), ed.get("bg"), ed.get("selector"), ed.get("finding_id"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(ed)

    return {
        "edits": deduped,
        "handled_findings": handled,
        "unhandled_findings": unhandled,
        "rationale": " ".join(rationale) or "No actionable repair derived from the current findings.",
        "reference_used": bool(reference),
    }


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #
def h_verify(payload: dict[str, Any]) -> dict[str, Any]:
    criteria = payload.get("criteria", []) or []
    open_findings = payload.get("open_findings", []) or []
    tests = payload.get("tests", {}) or {}
    comparison = payload.get("comparison", {}) or {}
    runtime_ok = bool(payload.get("runtime_ok"))
    iterations = int(payload.get("iterations", 0))

    blockers = [f for f in open_findings if f.get("severity") == "blocker"]
    majors = [f for f in open_findings if f.get("severity") == "major"]
    passed = int(tests.get("passed", 0))
    failed = int(tests.get("failed", 0))
    test_ratio = passed / max(1, passed + failed)
    overall = float(comparison.get("overall_score", 0.0) or 0.0)

    checks = [
        {"criterion": "Application starts and serves successfully", "status": "pass" if runtime_ok else "fail",
         "evidence": payload.get("runtime_evidence", "")},
        {"criterion": "Automated tests pass", "status": "pass" if failed == 0 and passed > 0 else
         ("fail" if failed else "unknown"), "evidence": f"{passed} passed / {failed} failed"},
        {"criterion": "No blocking findings remain", "status": "pass" if not blockers else "fail",
         "evidence": f"{len(blockers)} blocker(s)"},
        {"criterion": "Rendered result matches reference/specification",
         "status": "pass" if overall >= 0.85 else ("partial" if overall >= 0.65 else "fail"),
         "evidence": f"similarity {overall:.2f}"},
    ]
    for c in criteria[:10]:
        checks.append({"criterion": c, "status": "pass" if not blockers and failed == 0 else "partial",
                       "evidence": "derived from acceptance criteria"})

    confidence = round(
        0.34 * (1.0 if runtime_ok else 0.0) + 0.26 * test_ratio + 0.30 * overall +
        0.10 * (1.0 if not majors else max(0.0, 1 - 0.2 * len(majors))), 3)

    # Hard gates: failing tests or an unhealthy runtime can never be
    # verified/partial — they force failed regardless of the confidence math.
    if blockers or not runtime_ok or failed > 0:
        verdict = "failed"
    elif confidence >= 0.85 and not majors:
        verdict = "verified"
    elif confidence >= 0.6:
        verdict = "partial"
    else:
        verdict = "failed"

    if verdict == "verified":
        recommendation = "Ship it, or request refinements — the evidence trail is attached to this run."
    elif verdict == "partial":
        recommendation = ("Acceptable but imperfect: review the remaining findings and run another "
                          "iteration if they matter for your use case.")
    else:
        recommendation = ("Not verified. Inspect the blocking findings and runtime log, then "
                          "re-run with an additional iteration budget or a stronger model.")

    return {
        "verdict": verdict, "confidence": confidence, "criteria": checks,
        "open_findings": len(open_findings), "iterations": iterations,
        "recommendation": recommendation,
        "summary": (f"{verdict.title()} after {iterations} iteration(s): runtime "
                    f"{'healthy' if runtime_ok else 'unhealthy'}, {passed} test(s) passing, "
                    f"similarity {overall:.2f}, {len(open_findings)} finding(s) still open."),
    }


HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "requirements.extract": h_requirements,
    "spec.compose": h_spec,
    "plan.create": h_plan,
    "reference.interpret": h_reference,
    "code.synthesize": h_synthesize,
    "repair.plan": h_repair,
    "verify.assess": h_verify,
}


def supports(task: str) -> bool:
    return task in HANDLERS


def dispatch(task: str, payload: dict[str, Any]) -> dict[str, Any]:
    return HANDLERS[task](payload)
