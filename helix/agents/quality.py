"""Quality agents: visual analysis, comparison, verification."""
from __future__ import annotations

import json

from ..bus import bus
from ..observe import compare as compare_mod
from ..observe.vision import analyse_image, perceptual_similarity
from ..schemas import Capability, CapabilityRequest, VerificationReport
from ..store import artifact_path, put_artifact
from .base import Agent, AgentContext, AgentResult, invoke_model


class VisualAnalyst(Agent):
    name = "Visual Analyst"
    capability = "visual_analysis"
    description = "Interprets the rendered screenshot as a design artefact."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.VISION: 0.8, Capability.ANALYSIS: 0.75,
                   Capability.STRUCTURED_OUTPUT: 0.7},
            label="visual.analyse")

    def execute(self, ctx: AgentContext) -> AgentResult:
        obs = ctx.run.latest_observation()
        if not obs or not obs.screenshot_artifact:
            return AgentResult(ok=False, error="no screenshot to analyse")
        path = artifact_path(obs.screenshot_artifact)
        if not path:
            return AgentResult(ok=False, error="screenshot artifact missing from storage")
        features = analyse_image(path.read_bytes())
        analysis = {
            "mode": features["mode"],
            "palette": features["palette"],
            "accent": features["accent"],
            "detected_regions": [
                {"type": r["hypothesis"], "confidence": r["confidence"], "evidence": r["evidence"]}
                for r in features["regions"]],
            "density": features["density"],
            "typography": features["typography"],
            "rendered_components": obs.components_present,
            "notes": features["notes"],
        }
        ctx.extras["visual_analysis"] = analysis
        bus.publish("visual.analysis", ctx.run.id, iteration=ctx.iteration, analysis=analysis)
        return AgentResult(
            ok=True, deterministic=True,
            summary=(f"{features['mode']} UI · {len(features['regions'])} visual regions · "
                     f"accent {features['accent'] or 'n/a'}"),
            data={"components": [r["hypothesis"] for r in features["regions"]]})


class ComparatorAgent(Agent):
    name = "Comparator"
    capability = "comparison"
    description = "Compares the rendered application against the reference and the specification."

    def execute(self, ctx: AgentContext) -> AgentResult:
        spec = ctx.run.spec
        obs = ctx.run.latest_observation()
        if not spec or not obs:
            return AgentResult(ok=False, error="comparison needs a spec and an observation")

        reference = ctx.run.reference_specs[0] if ctx.run.reference_specs else None
        pixel = None
        if reference and obs.screenshot_artifact:
            ref_path = artifact_path(reference.artifact_id)
            shot_path = artifact_path(obs.screenshot_artifact)
            if ref_path and shot_path:
                try:
                    pixel = perceptual_similarity(ref_path.read_bytes(), shot_path.read_bytes())
                    bus.publish("comparison.pixel", ctx.run.id, iteration=ctx.iteration, **pixel)
                except Exception as exc:
                    ctx.run.notes.append(f"Pixel comparison failed: {exc}")

        report = compare_mod.compare(
            spec=spec, observation=obs, reference=reference, pixel=pixel,
            responsive=ctx.extras.get("responsive"), iteration=ctx.iteration,
            reference_artifact=reference.artifact_id if reference else None)
        ctx.run.comparisons.append(report)

        # merge findings into the run ledger, preserving identity across iterations
        existing = {(f.kind, f.component, f.title): f for f in ctx.run.findings}
        new_count = 0
        for f in report.findings:
            key = (f.kind, f.component, f.title)
            prev = existing.get(key)
            if prev:
                # Still observed → it was not actually fixed. A previously resolved
                # finding that returns is a regression; one we just edited is simply
                # still open (and keeps its attempt count).
                if prev.status == "resolved":
                    prev.status = "regressed"
                    prev.iteration = ctx.iteration
                    bus.publish("finding.regressed", ctx.run.id,
                                finding=prev.model_dump(mode="json"))
                elif prev.status == "fixing":
                    prev.status = "open"
                    prev.detail = (prev.detail.split(" | repair attempt")[0] +
                                   f" | repair attempt {prev.attempts} did not resolve it")
                continue
            ctx.run.findings.append(f)
            new_count += 1

        # anything previously open that no longer appears is resolved
        current_keys = {(f.kind, f.component, f.title) for f in report.findings}
        for f in ctx.run.findings:
            if f.status in ("open", "fixing", "regressed") and (f.kind, f.component, f.title) not in current_keys:
                f.status = "resolved"
                f.resolved_iteration = ctx.iteration
                bus.publish("finding.resolved", ctx.run.id, finding=f.model_dump(mode="json"))

        ctx.run.quality_history.append({
            "iteration": ctx.iteration, "overall": report.overall_score,
            "structural": report.structural_score, "layout": report.layout_score,
            "palette": report.palette_score, "content": report.content_score,
            "open_findings": len(ctx.run.open_findings()),
        })
        bus.publish("comparison.ready", ctx.run.id, iteration=ctx.iteration,
                    report=report.model_dump(mode="json"))
        return AgentResult(
            ok=True, deterministic=True,
            summary=(f"similarity {report.overall_score:.2f} · {len(report.matched)} matched · "
                     f"{len(report.missing)} missing · {new_count} new finding(s)"),
            data={"scores": {"overall": report.overall_score,
                             "structural": report.structural_score},
                  "counts": {"missing": len(report.missing), "new_findings": new_count}})


class VerifierAgent(Agent):
    name = "Verifier"
    capability = "verification"
    description = "Decides whether the requested result has actually been achieved."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.REASONING: 0.85, Capability.ANALYSIS: 0.85,
                   Capability.STRUCTURED_OUTPUT: 0.9},
            hard=[Capability.STRUCTURED_OUTPUT], label="verify.assess")

    def execute(self, ctx: AgentContext) -> AgentResult:
        comparison = ctx.run.latest_comparison()
        tests = ctx.run.tests[-1] if ctx.run.tests else None
        criteria = (ctx.run.plan.acceptance_criteria if ctx.run.plan else []) or \
                   ctx.run.requirements.get("acceptance_criteria", [])
        payload = {
            "criteria": criteria,
            "open_findings": [f.model_dump(mode="json") for f in ctx.run.open_findings()],
            "tests": tests.model_dump(mode="json") if tests else {},
            "comparison": comparison.model_dump(mode="json") if comparison else {},
            "runtime_ok": ctx.run.runtime.health == "healthy",
            "runtime_evidence": f"{ctx.run.runtime.command} on port {ctx.run.runtime.port}",
            "iterations": ctx.run.iteration,
        }
        prompt = ("Decide whether this build satisfies the request. Evidence:\n"
                  f"{json.dumps(payload)[:7000]}\n\n"
                  'Return ONLY JSON: {"verdict":"verified|partial|failed","confidence":0..1,'
                  '"criteria":[{"criterion":str,"status":"pass|partial|fail","evidence":str}],'
                  '"recommendation":str,"summary":str}')
        data, meta = invoke_model(
            ctx, task="verify.assess", payload=payload, cap=self.capability_request(ctx),
            system=("You are a rigorous QA lead. Only declare success when the evidence supports "
                    "it. JSON only."),
            user_prompt=prompt, max_tokens=2500,
            validate=lambda d: d.get("verdict") in ("verified", "partial", "failed"))

        # Never trust a model-declared verdict against contrary evidence:
        # failing tests or an unhealthy runtime force "failed" even if the
        # model answered "verified". Unverified work is never reported passed.
        _verdict = data.get("verdict", "unverified")
        if _verdict in ("verified", "partial"):
            _tests_failed = tests.failed if tests else 1
            if _tests_failed > 0 or ctx.run.runtime.health != "healthy":
                _verdict = "failed"
        report = VerificationReport(
            verdict=_verdict,
            confidence=float(data.get("confidence", 0.0)),
            criteria=data.get("criteria", []),
            open_findings=len(ctx.run.open_findings()),
            resolved_findings=sum(1 for f in ctx.run.findings if f.status == "resolved"),
            iterations=ctx.run.iteration,
            evidence={
                "screenshots": [o.screenshot_artifact for o in ctx.run.observations
                                if o.screenshot_artifact],
                "tests": {"passed": tests.passed if tests else 0,
                          "failed": tests.failed if tests else 0},
                "similarity": comparison.overall_score if comparison else None,
                "files_changed": sorted({c.path for c in ctx.run.changes}),
                "models_used": sorted({r.chosen for r in ctx.run.routing_log if r.chosen}),
            },
            recommendation=data.get("recommendation", ""),
            summary=data.get("summary", ""))
        ctx.run.verification = report
        bus.publish("verification.ready", ctx.run.id, report=report.model_dump(mode="json"))

        md = _render_report_markdown(ctx, report)
        art = put_artifact(md.encode("utf-8"), "report", f"verification-{ctx.run.id}.md",
                           run_id=ctx.run.id, meta={"verdict": report.verdict})
        ctx.extras["report_artifact"] = art.id
        meta.summary = f"{report.verdict} (confidence {report.confidence:.2f})"
        meta.data = {"verdict": report.verdict, "scores": {"confidence": report.confidence}}
        return meta


def _render_report_markdown(ctx: AgentContext, report: VerificationReport) -> str:
    run = ctx.run
    comparison = run.latest_comparison()
    tests = run.tests[-1] if run.tests else None
    lines = [
        f"# Verification report — {ctx.project.name}", "",
        f"**Verdict:** {report.verdict.upper()}  ",
        f"**Confidence:** {report.confidence:.2f}  ",
        f"**Iterations:** {report.iterations}  ",
        f"**Run:** `{run.id}`", "",
        "## Request", "", f"> {run.request}", "",
        "## Evidence", "",
        f"- Runtime: `{run.runtime.command}` → {run.runtime.health} on port {run.runtime.port}",
        f"- Tests: {tests.passed if tests else 0} passed / {tests.failed if tests else 0} failed",
        f"- Visual similarity: {comparison.overall_score if comparison else 'n/a'}",
        f"- Screenshots captured: {len([o for o in run.observations if o.screenshot_artifact])}",
        f"- Files changed: {len({c.path for c in run.changes})}",
        f"- Models used: {', '.join(sorted({r.chosen for r in run.routing_log if r.chosen})) or 'n/a'}",
        "", "## Acceptance criteria", "",
    ]
    for c in report.criteria:
        mark = {"pass": "✅", "partial": "🟡", "fail": "❌"}.get(c.get("status", ""), "•")
        lines.append(f"- {mark} {c.get('criterion', '')} — _{c.get('evidence', '')}_")
    lines += ["", "## Findings", ""]
    if not run.findings:
        lines.append("_No findings were raised._")
    for f in run.findings:
        mark = {"resolved": "✅", "open": "❗", "regressed": "🔁", "wontfix": "⚠️", "fixing": "🔧"}.get(f.status, "•")
        lines.append(f"- {mark} **{f.title}** ({f.severity}, {f.status}) — {f.detail[:200]}")
    lines += ["", "## Iteration quality", "", "| Iteration | Overall | Structural | Layout | Palette | Content | Open findings |",
              "|---|---|---|---|---|---|---|"]
    for q in run.quality_history:
        lines.append(f"| {q['iteration']} | {q['overall']:.2f} | {q['structural']:.2f} | "
                     f"{q['layout']:.2f} | {q['palette']:.2f} | {q['content']:.2f} | {q['open_findings']} |")
    lines += ["", "## Recommendation", "", report.recommendation or "—", ""]
    return "\n".join(lines)
