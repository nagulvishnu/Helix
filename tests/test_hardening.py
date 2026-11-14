"""Regression tests for the production-hardening pass (audit C/H findings)."""
from __future__ import annotations


def test_negation_does_not_cross_clause():
    from helix.synthesis.nlu import understand
    out = understand("I don't want a hero. Add a navbar")
    assert "navbar" in out["components"], out
    assert "hero" in out["excluded_components"]


def test_stack_word_boundary():
    from helix.synthesis.nlu import detect_stack
    assert detect_stack("expression parser in node") == "static"
    assert detect_stack("reaction-time trainer") == "static"
    assert detect_stack("build a react app") == "react-vite"
    assert detect_stack("python fastapi backend", []) == "fastapi"


def test_navbar_href_escaped():
    from helix.schemas import ComponentSpec, ProjectSpec
    from helix.synthesis import emit
    cmp = ComponentSpec(type="navbar", props={"links": ['"><img src=x onerror=alert(1)>']})
    spec = ProjectSpec(title="T", summary="s")
    html = emit.r_navbar(cmp, spec, {"nav": [], "sidebar": []})
    assert "<img src=x" not in html
    assert 'href="#section"' in html or 'href="#img' in html


def test_theme_css_injection_neutralised():
    from helix.schemas import ProjectSpec, ThemeSpec
    import pytest
    with pytest.raises(Exception):
        ThemeSpec(font_stack="Inter; } body{background:url(//evil)} /*")
    spec = ProjectSpec(title="T")
    spec.theme.accent = "#4f8cff"  # valid stays
    from helix.synthesis.emit import theme_css
    css = theme_css(spec)
    assert "evil" not in css


def test_repair_dedup_keeps_distinct_contrast():
    from helix.synthesis.engine import h_repair
    findings = [
        {"id": f"f{i}", "kind": "accessibility_issue", "component": "navbar",
         "evidence": {"contrast": 2.0, "fg": fg, "bg": "#000000", "selector": sel}}
        for i, (fg, sel) in enumerate([("#777777", ".a"), ("#888888", ".b"), ("#999999", ".c")])
    ]
    out = h_repair({"findings": findings, "spec": {}, "reference": {}})
    assert len(out["edits"]) == 3, out["edits"]


def test_verifier_forces_failed_on_failing_tests():
    from helix.synthesis.engine import h_verify
    out = h_verify({"criteria": [], "open_findings": [], "tests": {"passed": 5, "failed": 5},
                    "comparison": {"overall_score": 0.9}, "runtime_ok": True, "iterations": 1})
    assert out["verdict"] == "failed", out


def test_base_url_validation_blocks_loopback():
    from helix.config import validate_base_url
    assert validate_base_url("http://127.0.0.1:9/x") is not None
    assert validate_base_url("http://169.254.169.254/") is not None
    assert validate_base_url("ftp://example.com/") is not None
    assert validate_base_url("https://api.openai.com/v1") is None


def test_policy_never_completes_unhealthy():
    from helix.orchestrator import policy
    from helix.schemas import RunState
    run = RunState(project_id="p", request="x")
    run.runtime.health = "unhealthy"
    out = policy.evaluate(run)
    assert out.decision in ("iterate", "fail"), out.decision


def test_runner_rejects_404_as_unhealthy():
    import inspect
    from helix.execution import runner
    src = inspect.getsource(runner.AppProcess.wait_healthy)
    assert "status_code < 400" in src
