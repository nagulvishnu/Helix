"""Understanding agents: requirements, reference analysis, architecture, planning."""
from __future__ import annotations

import json
from typing import Any

from ..bus import bus
from ..schemas import (Capability, CapabilityRequest, Plan, ProjectSpec, ReferenceSpec, Task)
from ..store import artifact_path, get_artifact
from ..synthesis.blueprint import compose_spec
from .base import Agent, AgentContext, AgentResult, invoke_model

REQUIREMENTS_SCHEMA = """{
  "product_title": str, "domain": str, "summary": str,
  "components": [one of: navbar, sidebar, hero, stat_cards, chart, table, activity_feed, form,
                 footer, card_grid, search_bar, tabs, list, kanban, gallery, pricing, timeline,
                 chat, calendar, text_block, cta, progress, profile, filters, toolbar, modal],
  "excluded_components": [str], "features": [dark_mode_toggle, search_filter, sorting, crud,
   persistence, responsive, charts, auth_mock, pagination, animations, export],
  "entities": [{"name": str, "fields": [str]}],
  "theme": {"mode": "dark"|"light", "accent": "#rrggbb"|null, "density": "compact"|"regular"|"spacious"},
  "constraints": [str], "acceptance_criteria": [str], "ambiguities": [str]
}"""


class RequirementAgent(Agent):
    name = "Requirement Intelligence"
    capability = "requirements"
    description = "Converts the natural-language request into a machine-actionable requirement set."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.TEXT: 0.7, Capability.ANALYSIS: 0.75,
                   Capability.STRUCTURED_OUTPUT: 0.9, Capability.REASONING: 0.55},
            hard=[Capability.STRUCTURED_OUTPUT], label="requirements.extract")

    def execute(self, ctx: AgentContext) -> AgentResult:
        ref_components = [c.type for rs in ctx.run.reference_specs for c in rs.components]
        payload = {"request": ctx.run.request, "reference_components": ref_components,
                   "existing_components": (ctx.run.repo.helix_components if ctx.run.repo else []),
                   "conversation_context": list(ctx.run.conversation_context)}
        prompt = (
            f"Software request:\n\"\"\"{ctx.run.request}\"\"\"\n\n"
            + (f"Earlier turns in this conversation (context only, not new requirements):\n"
               + "\n".join(f"- {c[:400]}" for c in ctx.run.conversation_context) + "\n\n"
               if ctx.run.conversation_context else "")
            + (f"A visual reference was analysed and appears to contain these components: "
               f"{', '.join(sorted(set(ref_components)))}.\n" if ref_components else "")
            + (f"The existing project already contains: "
               f"{', '.join(ctx.run.repo.helix_components)}.\n"
               if ctx.run.repo and ctx.run.repo.helix_components else "")
            + "\nReturn ONLY JSON with this shape:\n" + REQUIREMENTS_SCHEMA)
        data, meta = invoke_model(
            ctx, task="requirements.extract", payload=payload,
            cap=self.capability_request(ctx),
            system=("You are a requirements engineer. Extract precise, buildable requirements. "
                    "Never invent features the user did not imply. Respond with JSON only."),
            user_prompt=prompt, max_tokens=2000,
            validate=lambda d: isinstance(d.get("components"), list))
        ctx.run.requirements = data
        comps = data.get("components", [])
        meta.summary = (f"{data.get('domain', 'generic')} · {len(comps)} components · "
                        f"{len(data.get('features', []))} features")
        meta.data = {"components": comps, "counts": {"components": len(comps)}}
        bus.publish("requirements.ready", ctx.run.id, requirements=data)
        return meta


class ReferenceAnalyst(Agent):
    name = "Reference Analyst"
    capability = "reference_analysis"
    description = "Extracts layout, palette and component structure from visual references."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.VISION: 0.85, Capability.ANALYSIS: 0.8,
                   Capability.STRUCTURED_OUTPUT: 0.8},
            hard=[], label="reference.interpret")

    def execute(self, ctx: AgentContext) -> AgentResult:
        from ..observe.vision import analyse_image

        specs: list[ReferenceSpec] = []
        used_model, used_provider, deterministic = None, None, True
        for aid in ctx.run.reference_artifacts:
            path = artifact_path(aid)
            art = get_artifact(aid)
            if not path or not path.exists():
                continue
            raw = path.read_bytes()
            features = analyse_image(raw)          # measured CV facts (always)
            bus.publish("reference.features", ctx.run.id, artifact=aid,
                        palette=features["palette"], mode=features["mode"],
                        regions=len(features["regions"]))
            prompt = (
                "A UI reference image is attached. Computer-vision pre-analysis measured:\n"
                f"{json.dumps({k: v for k, v in features.items() if k != 'regions'}, indent=2)}\n"
                f"Detected regions: {json.dumps(features['regions'][:12], indent=2)}\n\n"
                "Identify the UI components this design contains. Return ONLY JSON:\n"
                '{"mode":"dark|light","palette":["#rrggbb"],"accent":"#rrggbb","layout":str,'
                '"density":"compact|regular|spacious","confidence":0..1,'
                '"components":[{"type":<component type>,"region":"top|left|main|right|bottom",'
                '"confidence":0..1,"evidence":str}],"notes":[str]}')
            try:
                data, meta = invoke_model(
                    ctx, task="reference.interpret",
                    payload={"features": features, "artifact_id": aid},
                    cap=self.capability_request(ctx),
                    system=("You are a UI reverse-engineering specialist. Describe only what is "
                            "visible. Respond with JSON only."),
                    user_prompt=prompt,
                    images=[(raw, art.media_type if art else "image/png")],
                    max_tokens=2500,
                    validate=lambda d: isinstance(d.get("components"), list))
                used_model, used_provider = meta.model_id, meta.provider
                deterministic = deterministic and meta.deterministic
            except Exception as exc:
                bus.publish("reference.fallback", ctx.run.id, artifact=aid, reason=str(exc)[:200])
                from ..synthesis.engine import dispatch
                data = dispatch("reference.interpret", {"features": features})
            data.setdefault("width", features["width"])
            data.setdefault("height", features["height"])
            data["artifact_id"] = aid
            data["analyzer"] = "cv" if deterministic else "cv+vlm"
            data.setdefault("regions", features["regions"])
            data.setdefault("typography", features["typography"])
            try:
                specs.append(ReferenceSpec.model_validate(data))
            except Exception:
                specs.append(ReferenceSpec(artifact_id=aid, **{
                    k: v for k, v in features.items()
                    if k in ("width", "height", "mode", "palette", "accent", "density", "confidence")}))
        ctx.run.reference_specs = specs
        total = sum(len(s.components) for s in specs)
        result = AgentResult(
            ok=True, model_id=used_model, provider=used_provider, deterministic=deterministic,
            summary=(f"{len(specs)} reference(s) analysed · {total} component hypotheses"
                     if specs else "no usable references"),
            data={"components": sorted({c.type for s in specs for c in s.components})})
        bus.publish("reference.ready", ctx.run.id,
                    specs=[s.model_dump(mode="json") for s in specs])
        return result


class ArchitectAgent(Agent):
    name = "Architect"
    capability = "architecture"
    description = "Reconciles requirements, references and the existing project into one spec."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.REASONING: 0.8, Capability.PLANNING: 0.75,
                   Capability.STRUCTURED_OUTPUT: 0.95, Capability.CODING: 0.5},
            hard=[Capability.STRUCTURED_OUTPUT], label="spec.compose")

    def execute(self, ctx: AgentContext) -> AgentResult:
        from ..workspace.repo import existing_component_spec

        reference = ctx.run.reference_specs[0].model_dump(mode="json") if ctx.run.reference_specs else None
        existing = existing_component_spec(ctx.ws)
        payload = {"requirements": ctx.run.requirements, "reference": reference, "existing": existing}
        # The composition rules are deterministic and safety-critical (they decide what gets
        # written to disk), so the engine owns them; a hosted model refines metadata only.
        spec_dict = compose_spec(ctx.run.requirements, reference, existing)
        spec = ProjectSpec.model_validate(spec_dict)
        ctx.run.spec = spec
        bus.publish("spec.ready", ctx.run.id, spec=spec.model_dump(mode="json"))
        sources = {}
        for c in spec.all_components():
            sources[c.source] = sources.get(c.source, 0) + 1
        return AgentResult(
            ok=True, deterministic=True,
            summary=(f"{len(spec.all_components())} components "
                     f"({', '.join(f'{v} from {k}' for k, v in sources.items())}), "
                     f"{spec.theme.mode} theme, accent {spec.theme.accent}"),
            data={"components": spec.component_types(), "counts": sources})


class PlannerAgent(Agent):
    name = "Planner"
    capability = "planning"
    description = "Produces the execution plan, risks and acceptance criteria for the run."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.PLANNING: 0.85, Capability.REASONING: 0.8,
                   Capability.STRUCTURED_OUTPUT: 0.9},
            hard=[Capability.STRUCTURED_OUTPUT], label="plan.create")

    def execute(self, ctx: AgentContext) -> AgentResult:
        spec = ctx.run.spec.model_dump(mode="json") if ctx.run.spec else {}
        criteria = ctx.run.requirements.get("acceptance_criteria", [])
        payload = {"spec": spec, "has_reference": bool(ctx.run.reference_specs),
                   "adopted": bool(ctx.project.adopted), "acceptance_criteria": criteria}
        prompt = ("Create the engineering plan for this build.\n"
                  f"Specification: {json.dumps(spec)[:4000]}\n"
                  f"Reference provided: {bool(ctx.run.reference_specs)}\n"
                  f"Existing project: {bool(ctx.project.adopted)}\n\n"
                  'Return ONLY JSON: {"goal":str,"strategy":str,"tasks":[{"title":str,'
                  '"capability":"repo_intelligence|coding|execution|browser_observation|testing|'
                  'comparison|editing|verification","detail":str}],"risks":[str],'
                  '"acceptance_criteria":[str]}')
        data, meta = invoke_model(
            ctx, task="plan.create", payload=payload, cap=self.capability_request(ctx),
            system="You are a staff engineer planning an autonomous build. JSON only.",
            user_prompt=prompt, max_tokens=2000,
            validate=lambda d: isinstance(d.get("tasks"), list) and len(d["tasks"]) > 0)
        tasks = [Task(title=t.get("title", "task"), capability=t.get("capability", "coding"),
                      detail=t.get("detail", "")) for t in data.get("tasks", [])][:12]
        plan = Plan(goal=data.get("goal", ""), strategy=data.get("strategy", ""), tasks=tasks,
                    risks=data.get("risks", []),
                    acceptance_criteria=data.get("acceptance_criteria") or criteria)
        ctx.run.plan = plan
        meta.summary = f"{len(tasks)} tasks · {len(plan.risks)} risks identified"
        meta.data = {"counts": {"tasks": len(tasks)}}
        bus.publish("plan.ready", ctx.run.id, plan=plan.model_dump(mode="json"))
        return meta
