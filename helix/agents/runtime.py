"""Execution agents: running the app, observing it in a browser, testing it."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from ..bus import bus
from ..cancellation import RunCancelledError
from ..execution import commands
from ..execution.runner import runtime_manager
from ..governance import LimitExceeded, governor
from ..observe import browser
from ..ratelimit import limiter as rate_limiter
from ..schemas import Finding, Observation, TestCase, TestReport
from ..store import put_artifact
from .base import Agent, AgentContext, AgentResult


@contextmanager
def browser_slot(ctx: AgentContext, purpose: str) -> Iterator[bool]:
    """A governed, rate-limited right to open a real browser.

    Every Chromium launch — observation, the interaction suite, the responsive
    probe — is the most expensive thing an iteration does, so every one of them
    goes through here. Yields ``False`` (and records why) when the principal is
    at their concurrent-session limit or out of browser-session budget; the slot
    is always released on exit, including on cancellation.
    """
    subject = ctx.user_id or ctx.run.project_id
    try:
        governor.acquire_browser(subject, ctx.run.id)
    except LimitExceeded as exc:
        ctx.run.notes.append(f"Browser {purpose} skipped: {exc.message}")
        yield False
        return
    decision = rate_limiter.check("browser_session", subject)
    if not decision.allowed:
        governor.release_browser(subject)
        bus.publish("ratelimit.browser", ctx.run.id, **decision.audit(subject, "browser_session"))
        ctx.run.notes.append(f"Browser {purpose} skipped: rate limit reached.")
        yield False
        return
    try:
        yield True
    finally:
        governor.release_browser(subject)


class RuntimeAgent(Agent):
    name = "Runtime"
    capability = "execution"
    description = "Starts the application as a real process and proves it serves."

    def execute(self, ctx: AgentContext) -> AgentResult:
        ctx.check_cancelled("runtime-start")
        restart = bool(ctx.extras.get("restart"))
        run_cmd = ctx.run.repo.run_command if ctx.run.repo else None
        app, healthy, detail = runtime_manager.ensure(
            ctx.project.id, ctx.ws.root, run_cmd, run_id=ctx.run.id, restart=restart,
            cancel=ctx.cancel_event())
        status = app.status(healthy=healthy)
        ctx.run.runtime = status
        ctx.check_cancelled("runtime-started")
        if not healthy:
            return AgentResult(
                ok=False, error=detail, summary=f"application did not become healthy: {detail}",
                data={"log": status.log_tail})
        return AgentResult(
            ok=True, deterministic=True,
            summary=f"serving on port {status.port} · {detail}",
            data={"url": status.url, "port": status.port, "command": status.command})


class BrowserObserverAgent(Agent):
    name = "Browser Observer"
    capability = "browser_observation"
    description = "Loads the running application in Chromium and records what actually rendered."

    def execute(self, ctx: AgentContext) -> AgentResult:
        ctx.check_cancelled("browser-observation")
        ok, detail = browser.available()
        if not ok:
            ctx.run.notes.append(f"Browser observation unavailable: {detail}")
            bus.publish("observation.unavailable", ctx.run.id, reason=detail)
            return AgentResult(ok=False, error=detail,
                               summary=f"browser unavailable — {detail}")
        url = ctx.run.runtime.url
        if not url:
            return AgentResult(ok=False, error="application is not running")
        with browser_slot(ctx, "observation") as granted:
            if not granted:
                return AgentResult(ok=False, error="browser session limit or rate limit reached",
                                   summary="browser session limit or rate limit reached")
            return self._observe(ctx, url)

    def _observe(self, ctx: AgentContext, url: str) -> AgentResult:
        obs, png = browser.observe(url, viewport="desktop", iteration=ctx.iteration,
                                   cancel=ctx.cancel_event())
        ctx.check_cancelled("browser-observe")
        if png:
            art = put_artifact(png, "screenshot", f"screenshot-iter{ctx.iteration}.png",
                               run_id=ctx.run.id,
                               meta={"iteration": ctx.iteration, "viewport": "desktop",
                                     "components": obs.components_present})
            obs.screenshot_artifact = art.id
        ctx.run.observations.append(obs)
        bus.publish("observation.captured", ctx.run.id, iteration=ctx.iteration,
                    screenshot=obs.screenshot_artifact, components=obs.components_present,
                    console_errors=len(obs.console_errors), title=obs.title,
                    load_ms=obs.load_time_ms, error=obs.error)

        responsive = browser.responsive_probe(url, "mobile", cancel=ctx.cancel_event())
        mobile_shot = responsive.pop("screenshot", None)
        if mobile_shot:
            art_m = put_artifact(mobile_shot, "screenshot", f"mobile-iter{ctx.iteration}.png",
                                 run_id=ctx.run.id, meta={"iteration": ctx.iteration,
                                                          "viewport": "mobile"})
            responsive["artifact"] = art_m.id
            obs.a11y["responsive_artifact"] = art_m.id
        # Keep the probe result on the observation itself so the Generated
        # Output Analysis Report can be rebuilt from persisted run state alone.
        obs.a11y["responsive"] = {k: v for k, v in responsive.items() if k != "screenshot"}
        ctx.extras["responsive"] = responsive
        bus.publish("observation.responsive", ctx.run.id, iteration=ctx.iteration, **{
            k: v for k, v in responsive.items()
            if k in ("ok", "issues", "artifact", "viewport")})

        if obs.error:
            return AgentResult(ok=False, error=obs.error, data={"observation": obs.id},
                               summary=f"observation failed: {obs.error}")
        return AgentResult(
            ok=True, deterministic=True,
            summary=(f"{len(obs.components_present)} components visible · "
                     f"{len(obs.console_errors)} console error(s) · "
                     f"{'mobile layout ok' if responsive.get('ok') else 'mobile layout breaks'}"),
            data={"components": obs.components_present,
                  "screenshot": obs.screenshot_artifact,
                  "counts": {"nodes": len(obs.nodes)}})


class TesterAgent(Agent):
    name = "Tester"
    capability = "testing"
    description = "Runs structural, interaction and project test suites against the live app."

    def execute(self, ctx: AgentContext) -> AgentResult:
        ctx.check_cancelled("testing")
        spec = ctx.run.spec
        obs: Observation | None = ctx.run.latest_observation()
        cases: list[TestCase] = []
        findings: list[Finding] = []

        # 1. structural contract tests.
        #    Evidence channel depends on what is actually available: the rendered DOM
        #    when a browser observation exists, otherwise static source analysis — and
        #    the test result says which, so no claim is stronger than its evidence.
        expected = [c.type for c in spec.all_components()] if spec else []
        if obs and not obs.error:
            present = set(obs.components_present)
            channel, channel_note = "dom", "rendered DOM"
        else:
            present = self._components_in_source(ctx)
            channel, channel_note = "static", "static source analysis (no browser observation)"
            ctx.run.notes.append(
                "Structural tests fell back to static source analysis — the rendered DOM "
                "could not be observed in this iteration.")
        for ctype in expected:
            ok = ctype in present
            cases.append(TestCase(
                name=f"component '{ctype}' renders and is visible",
                status="passed" if ok else "failed", kind=f"structural:{channel}",
                message=(f"verified via {channel_note}" if ok else
                         f"no [data-helix-component=\"{ctype}\"] found via {channel_note}")))
            if not ok:
                findings.append(Finding(
                    # Static analysis that positively finds no such component is
                    # real evidence of absence; it is as severe as a DOM miss (BUG-025).
                    kind="test_failure", severity="major",
                    title=f"Structural test failed: '{ctype}' not rendered",
                    detail=(f"The specification requires a {ctype} component but it was not found "
                            f"via {channel_note}."),
                    component=ctype, evidence={"component": ctype, "channel": channel},
                    fix_directive=f"Add or unhide the '{ctype}' component",
                    source="tester", iteration=ctx.iteration))

        if obs:
            cases.append(TestCase(name="page has a document title",
                                  status="passed" if obs.title else "failed", kind="structural",
                                  message=obs.title or "empty <title>"))
            cases.append(TestCase(
                name="no console errors during load",
                status="passed" if not obs.console_errors else "failed", kind="smoke",
                message="; ".join(obs.console_errors[:2]) or "clean"))
            cases.append(TestCase(
                name="progressive enhancement initialised",
                status="passed" if obs.a11y.get("js_initialised") else "skipped", kind="smoke",
                message="data-helix-ready flag present" if obs.a11y.get("js_initialised")
                else "application did not set the ready flag (static-only page)"))

        # 2. real interaction tests in Chromium
        ok, _detail = browser.available()
        if ok and ctx.run.runtime.url:
            ctx.check_cancelled("interaction-tests")
            with browser_slot(ctx, "interaction tests") as granted:
                if granted:
                    cases += browser.interaction_tests(
                        ctx.run.runtime.url,
                        features=(spec.features if spec else []),
                        components=expected,
                        cancel=ctx.cancel_event())
                else:
                    # Not run is not passed: say so on the report itself rather
                    # than leaving a silent gap in the evidence.
                    cases.append(TestCase(
                        name="browser interaction suite", status="skipped", kind="smoke",
                        message="not run: browser session limit or rate limit reached"))

        # 3. project's own test suite, when it has one
        command = None
        raw_tail = ""
        if ctx.run.repo and ctx.run.repo.test_commands:
            ctx.check_cancelled("project-suite")
            command = ctx.run.repo.test_commands[0]
            res = commands.run(command, ctx.ws.root, timeout=120,
                               cancel=ctx.cancel_event())
            if res.cancelled:
                raise RunCancelledError("project test suite cancelled")
            raw_tail = (res.stdout + res.stderr)[-2000:]
            cases.append(TestCase(
                name=f"project suite: {command}",
                status="passed" if res.ok else ("error" if res.refused else "failed"),
                duration_ms=res.duration_ms, kind="project",
                message=(res.refused or raw_tail[-300:])))

        failed = [c for c in cases if c.status in ("failed", "error")]
        report = TestReport(
            iteration=ctx.iteration, suite="helix+project",
            passed=sum(1 for c in cases if c.status == "passed"),
            failed=len(failed), skipped=sum(1 for c in cases if c.status == "skipped"),
            duration_ms=sum(c.duration_ms for c in cases), cases=cases,
            command=command, raw_tail=raw_tail)
        ctx.run.tests.append(report)
        for c in failed:
            if c.kind in ("interaction", "smoke") and not any(
                    f.title.endswith(c.name) for f in findings):
                findings.append(Finding(
                    kind="interaction_issue" if c.kind == "interaction" else "test_failure",
                    severity="major", title=f"Test failed: {c.name}",
                    detail=c.message, source="tester", iteration=ctx.iteration,
                    fix_directive="Repair the behaviour this test exercises"))
        if obs is None or obs.error:
            report.raw_tail = (report.raw_tail + "\n[helix] structural tests used static source "
                                                 "analysis because no browser observation exists.")
        bus.publish("tests.completed", ctx.run.id, iteration=ctx.iteration,
                    passed=report.passed, failed=report.failed, skipped=report.skipped,
                    cases=[c.model_dump() for c in cases])
        return AgentResult(
            ok=report.failed == 0, findings=findings, deterministic=True,
            summary=f"{report.passed} passed · {report.failed} failed · {report.skipped} skipped",
            data={"counts": {"passed": report.passed, "failed": report.failed}})

    @staticmethod
    def _components_in_source(ctx: AgentContext) -> set[str]:
        """Fallback evidence channel: which components exist in the emitted markup."""
        import re
        found: set[str] = set()
        for candidate in ("index.html", "public/index.html", "src/index.html"):
            if ctx.ws.exists(candidate):
                try:
                    found |= set(re.findall(r'data-helix-component="([a-z_]+)"',
                                            ctx.ws.read(candidate)))
                except Exception:
                    continue
        return found
