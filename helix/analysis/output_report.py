"""Build the Generated Output Analysis Report from real browser and test evidence.

No property is inferred from source code alone. Where the observation pipeline
cannot measure something, the property is listed under ``unverified_properties``
instead of being asserted.
"""
from __future__ import annotations

from typing import Any

from ..observe.browser import VIEWPORTS
from ..schemas import OutputAnalysisReport, RunState


def build_output_report(run: RunState, failure: dict[str, Any] | None = None
                        ) -> OutputAnalysisReport:
    """Build a report from observed evidence, or from an explicit runtime failure.

    A failure report never fabricates screenshots, geometry, styles or browser
    results: only the runtime error, logs and supplied artifacts are recorded.
    """
    failure = failure or {}
    obs = run.latest_observation()
    tests = run.tests[-1] if run.tests else None
    comparison = run.latest_comparison()
    a11y = dict(obs.a11y) if obs else {}
    responsive = dict(a11y.get("responsive") or {})
    responsive.pop("screenshot", None)

    runtime = {
        # Whether a real browser rendered the page this iteration. Consumers
        # (missing-piece analysis) must not read "absent from the DOM" into
        # an observation that never happened (BUG-011).
        "dom_observed": bool(obs is not None and not obs.error),
        "health": run.runtime.health,
        "running": run.runtime.running,
        "url": run.runtime.url,
        "port": run.runtime.port,
        "command": run.runtime.command,
        "log_tail": list(run.runtime.log_tail),
    }
    if failure:
        runtime.update({
            "error": failure.get("error", ""),
            "summary": failure.get("summary", ""),
            "failure_evidence": list(failure.get("evidence") or []),
            "artifacts": list(failure.get("artifacts") or []),
        })

    report = OutputAnalysisReport(
        run_id=run.id,
        iteration=run.iteration,
        runtime=runtime,
        failure=failure,
        tests={
            "passed": tests.passed if tests else 0,
            "failed": tests.failed if tests else 0,
            "skipped": tests.skipped if tests else 0,
            "command": tests.command if tests else None,
            "cases": [c.model_dump(mode="json") for c in tests.cases] if tests else [],
        },
        comparison={
            "overall_score": comparison.overall_score if comparison else None,
            "structural_score": comparison.structural_score if comparison else None,
            "layout_score": comparison.layout_score if comparison else None,
            "palette_score": comparison.palette_score if comparison else None,
            "content_score": comparison.content_score if comparison else None,
            "matched": list(comparison.matched) if comparison else [],
            "missing": list(comparison.missing) if comparison else [],
        },
        accessibility=a11y,
        responsive=[{"viewport": responsive.get("viewport", "mobile"),
                     "ok": responsive.get("ok", None),
                     "issues": list(responsive.get("issues") or []),
                     "offenders": list(responsive.get("offenders") or [])}] if responsive else [],
    )

    if obs is not None:
        report.viewports = {"desktop": {"width": obs.width, "height": obs.height}}
        # Mobile dimensions come from the configured viewport used by the
        # responsive probe, and are recorded only when a probe actually ran.
        if responsive or a11y.get("responsive_artifact"):
            width, height = VIEWPORTS.get("mobile", VIEWPORTS["desktop"])
            report.viewports["mobile"] = {"width": width, "height": height}
        report.screenshots = ([{"artifact_id": obs.screenshot_artifact,
                                "viewport": obs.viewport, "iteration": obs.iteration}]
                              if obs.screenshot_artifact else [])
        report.components = [
            {"type": n.component, "tag": n.tag, "role": n.role,
             "x": n.x, "y": n.y, "width": n.w, "height": n.h, "visible": n.visible,
             "children": n.children}
            for n in obs.nodes if n.component
        ]
        report.computed_styles = [
            {"component": n.component, "color": n.color, "background": n.background,
             "font_size": n.font_size, "font_weight": n.font_weight, "z": n.z}
            for n in obs.nodes if n.component
        ]
        colours = list(obs.palette)
        for n in obs.nodes:
            for value in (n.color, n.background):
                if value and value not in colours:
                    colours.append(value)
        report.colours = colours
        sizes = [n.font_size for n in obs.nodes if n.font_size]
        weights = sorted({n.font_weight for n in obs.nodes if n.font_weight})
        report.typography = {
            "observed_font_sizes_px": sizes,
            "observed_font_weights": weights,
            "text_sample": list(obs.text_sample),
            "headings": list(a11y.get("headings") or []),
        }
        report.layout_measurements = [
            {"component": n.component, "x": n.x, "y": n.y, "w": n.w, "h": n.h,
             "visible": n.visible}
            for n in obs.nodes if n.component
        ]
        report.console_errors = list(obs.console_errors)
        report.network_failures = list(obs.network_failures)
        if obs.error:
            report.runtime["observation_error"] = obs.error
        if obs.screenshot_artifact:
            report.evidence.append({"artifact_id": obs.screenshot_artifact,
                                    "kind": "screenshot", "description": "Rendered page capture"})
        mobile = a11y.get("responsive_artifact")
        if mobile:
            report.screenshots.append({"artifact_id": mobile, "viewport": "mobile",
                                       "iteration": obs.iteration})
            report.evidence.append({"artifact_id": mobile, "kind": "screenshot",
                                    "description": "Mobile viewport capture"})

    report.interactions = [
        {"name": c.name, "status": c.status, "kind": c.kind, "message": c.message}
        for c in (tests.cases if tests else [])
        if c.kind in ("interaction", "smoke", "a11y")
    ]
    report.evidence.append({"run_id": run.id, "kind": "runtime",
                            "description": f"runtime health={run.runtime.health}"})
    if tests is not None:
        report.evidence.append({"run_id": run.id, "kind": "tests",
                                "description": f"{tests.passed} passed / {tests.failed} failed"})

    unverified = [
        "font family (computed style extraction records size and weight only)",
        "border radius, shadows and visual effects (no DOM measurement implemented)",
        "animation behaviour (static screenshots only)",
    ]
    if obs is None or obs.error:
        unverified.insert(0, "all visual properties: no browser observation was available")
    if failure:
        unverified = [
            "screenshots and viewport dimensions: the application did not start",
            "DOM components, geometry and computed styles: no page was loaded",
            "colours and typography: no rendered page was measured",
            "console and network errors: no browser session was started",
            "interaction behaviour: no application was available to interact with",
            "responsive layout: no mobile probe was possible",
            *unverified,
        ]
        report.evidence.append({"kind": "runtime_failure",
                                "description": failure.get("error") or failure.get("summary")
                                or "runtime execution failed",
                                "artifacts": list(failure.get("artifacts") or [])})
    if not responsive and not failure:
        unverified.append("mobile responsive layout: no responsive probe result available")
    if tests is None:
        unverified.append("interaction behaviour: no test report available")
    report.unverified_properties = list(dict.fromkeys(unverified))
    return report


def render_output_markdown(report: OutputAnalysisReport) -> str:
    lines = [
        f"# Generated Output Analysis Report — {report.id}", "",
        f"**Run:** {report.run_id} · **Iteration:** {report.iteration}  ",
        f"**Runtime:** {report.runtime.get('health')} on port {report.runtime.get('port')}", "",
        "## Runtime status", "",
    ]
    for key in ("health", "running", "url", "command", "error", "summary",
                "observation_error", "artifacts"):
        if key in report.runtime:
            lines.append(f"- {key}: {report.runtime[key]}")
    lines += ["", "## Screenshots and viewports", ""]
    for s in report.screenshots:
        lines.append(f"- {s['viewport']}: artifact {s['artifact_id']} (iteration {s['iteration']})")
    lines += [f"- {k}: {v}" for k, v in report.viewports.items()] or ["- none"]
    lines += ["", "## Detected components", "",
              "| Component | Region/position | Size | Visible |", "|---|---|---|---|"]
    for c in report.components:
        lines.append(f"| {c['type']} | {c['x']},{c['y']} | {c['width']}×{c['height']} | "
                     f"{c['visible']} |")
    lines += ["", "## Colours", "", ", ".join(report.colours) or "—", "",
              "## Typography", "", str(report.typography), "",
              "## Layout measurements", ""]
    for m in report.layout_measurements:
        lines.append(f"- {m['component']}: x={m['x']} y={m['y']} w={m['w']} h={m['h']}")
    lines += ["", "## Responsive observations", ""]
    for r in report.responsive:
        lines.append(f"- {r['viewport']}: ok={r['ok']} issues={r['issues']}")
    lines += ["", "## Interaction tests", ""]
    for c in report.interactions:
        lines.append(f"- {c['status']}: {c['name']} — {c['message']}")
    lines += ["", "## Console errors", ""]
    lines += [f"- {e}" for e in report.console_errors] or ["- none"]
    lines += ["", "## Failed network requests", ""]
    lines += [f"- {e}" for e in report.network_failures] or ["- none"]
    lines += ["", "## Accessibility", "", str(report.accessibility), "",
              "## Test results", "",
              f"{report.tests.get('passed', 0)} passed / {report.tests.get('failed', 0)} failed "
              f"/ {report.tests.get('skipped', 0)} skipped", "",
              "## Comparison", "", str(report.comparison), "",
              "## Unverified properties", ""]
    lines += [f"- {u}" for u in report.unverified_properties]
    lines.append("")
    return "\n".join(lines)
