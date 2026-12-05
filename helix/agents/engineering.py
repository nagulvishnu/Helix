"""Engineering agents: repository intelligence, coding, editing, debugging."""
from __future__ import annotations

import json
import re
from typing import Any

from ..bus import bus
from ..schemas import (Capability, CapabilityRequest, ComponentSpec, Finding, FileChange,
                       ProjectSpec, as_region)
from ..synthesis import emit
from ..workspace import repo as repo_intel
from ..workspace.fs import WorkspaceError
from .base import Agent, AgentContext, AgentResult, invoke_model

OWNED_FILES = {"index.html", "assets/styles.css", "assets/app.js", "helix.project.json", "README.md",
               "package.json", "vite.config.js", "src/main.jsx", "src/App.jsx",
               "server.js", "app.py", "requirements.txt"}

STACK_SCAFFOLD_FILES = {
    "react-vite": {"package.json", "vite.config.js", "src/main.jsx", "src/App.jsx"},
    "node-express": {"package.json", "server.js"},
    "fastapi": {"app.py", "requirements.txt"},
}


class RepoAnalyst(Agent):
    name = "Repository Intelligence"
    capability = "repo_intelligence"
    description = "Profiles the workspace before anything is modified."

    def execute(self, ctx: AgentContext) -> AgentResult:
        profile = repo_intel.profile(ctx.ws)
        ctx.run.repo = profile
        bus.publish("repo.profiled", ctx.run.id, profile=profile.model_dump(mode="json"))
        langs = ", ".join(f"{k}" for k, _ in sorted(profile.languages.items(),
                                                    key=lambda kv: -kv[1])[:3]) or "empty workspace"
        return AgentResult(
            ok=True, deterministic=True,
            summary=(f"{profile.file_count} files · {langs}"
                     + (f" · frameworks: {', '.join(profile.frameworks)}" if profile.frameworks else "")
                     + (f" · existing components: {len(profile.helix_components)}"
                        if profile.helix_components else "")),
            data={"files": profile.file_count, "components": profile.helix_components})


class CoderAgent(Agent):
    name = "Coder"
    capability = "coding"
    description = "Creates and modifies real project files from the specification."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.CODING: 0.9, Capability.STRUCTURED_OUTPUT: 0.85,
                   Capability.LONG_CONTEXT: 0.6, Capability.REASONING: 0.6},
            hard=[Capability.CODING], min_context_tokens=32_000, label="code.synthesize")

    def execute(self, ctx: AgentContext) -> AgentResult:
        spec = ctx.run.spec
        if not spec:
            return AgentResult(ok=False, error="no specification available")

        adopt = self._is_foreign_project(ctx)
        if adopt:
            return self._augment_existing(ctx, spec)

        payload = {"spec": spec.model_dump(mode="json"),
                   "existing_files": [t["path"] for t in ctx.ws.tree()][:200]}
        prompt = ("Generate a complete static web application for this specification.\n"
                  f"{json.dumps(spec.model_dump(mode='json'))[:6000]}\n\n"
                  "Requirements:\n"
                  "- Every section must carry data-helix-component=\"<type>\" and data-helix-id.\n"
                  "- Wrap layout regions in <!-- helix:region top|left|main|right|bottom --> fences.\n"
                  "- Content must be present in the HTML (no client-side-only rendering).\n"
                  "- Ship assets/styles.css and assets/app.js; no external network dependencies.\n\n"
                  'Return ONLY JSON: {"operations":[{"op":"write","path":str,"content":str}],'
                  '"rationale":str}')
        data, meta = invoke_model(
            ctx, task="code.synthesize", payload=payload, cap=self.capability_request(ctx),
            system=("You are a senior frontend engineer. Produce complete, runnable files. "
                    "JSON only, no commentary."),
            user_prompt=prompt, max_tokens=16000,
            validate=lambda d: isinstance(d.get("operations"), list) and bool(d["operations"]))

        changes = self._apply(ctx, data.get("operations", []))
        meta.changes = changes
        meta.summary = (f"{len(changes)} file(s) written · "
                        f"{sum(c.added_lines for c in changes)} lines added")
        meta.data = {"files": [c.path for c in changes],
                     "counts": {"files": len(changes)}}
        return meta

    # -- helpers ---------------------------------------------------------- #
    def _is_foreign_project(self, ctx: AgentContext) -> bool:
        if ctx.ws.exists("helix.project.json"):
            return False
        return bool(ctx.run.repo and ctx.run.repo.file_count > 0 and
                    (ctx.ws.exists("index.html") or ctx.run.repo.package_manager))

    def _apply(self, ctx: AgentContext, operations: list[dict[str, Any]]) -> list[FileChange]:
        changes: list[FileChange] = []
        for op in operations:
            kind = op.get("op", "write")
            path = (op.get("path") or "").strip()
            if not path:
                continue
            try:
                if kind == "write":
                    changes.append(ctx.ws.write(path, op.get("content", ""), by=self.name,
                                                iteration=ctx.iteration))
                elif kind == "delete":
                    changes.append(ctx.ws.delete(path, by=self.name, iteration=ctx.iteration))
            except WorkspaceError as exc:
                bus.publish("workspace.refused", ctx.run.id, path=path, reason=str(exc))
                ctx.run.errors.append({"stage": "coding", "path": path, "error": str(exc)})
                continue
            bus.publish("file.changed", ctx.run.id, path=path, action=changes[-1].action,
                        added=changes[-1].added_lines, removed=changes[-1].removed_lines,
                        by=self.name, iteration=ctx.iteration)
        ctx.run.changes.extend(changes)
        return changes

    def _augment_existing(self, ctx: AgentContext, spec: ProjectSpec) -> AgentResult:
        """Adoption mode: extend an existing codebase instead of rewriting it."""
        entry = next((p for p in ("index.html", "public/index.html", "src/index.html")
                      if ctx.ws.exists(p)), None)
        if not entry:
            return AgentResult(ok=False, error="existing project has no HTML entrypoint to augment; "
                                               "refusing to restructure it automatically")
        doc = ctx.ws.read(entry)
        present = set(re.findall(r'data-helix-component="([a-z_]+)"', doc))
        added: list[str] = []
        for cmp in spec.all_components():
            if cmp.type in present:
                continue
            markup = emit.render_component(cmp, spec)
            if "<!-- helix:region" in doc:
                doc, ok = emit.insert_component(doc, cmp, spec)
                if ok:
                    added.append(cmp.type)
            elif "</main>" in doc:
                doc = doc.replace("</main>", f"{markup}\n</main>", 1)
                added.append(cmp.type)
            elif "</body>" in doc:
                doc = doc.replace("</body>", f"{markup}\n</body>", 1)
                added.append(cmp.type)
        changes: list[FileChange] = []
        if added:
            css_path = "assets/helix-augment.css"
            css = f"/* Helix augmentation styles (additive only) */\n{emit.theme_css(spec)}\n{emit.CSS_LIB}"
            changes.append(ctx.ws.write(css_path, css, by=self.name, iteration=ctx.iteration))
            if css_path not in doc:
                doc = doc.replace("</head>", f'<link rel="stylesheet" href="{css_path}">\n</head>', 1)
            if "assets/helix-augment.js" not in doc:
                changes.append(ctx.ws.write("assets/helix-augment.js", emit.JS_LIB, by=self.name,
                                            iteration=ctx.iteration))
                doc = doc.replace("</body>", '<script src="assets/helix-augment.js" defer></script>\n</body>', 1)
            changes.append(ctx.ws.write(entry, doc, by=self.name, iteration=ctx.iteration))
        ctx.run.changes.extend(changes)
        for c in changes:
            bus.publish("file.changed", ctx.run.id, path=c.path, action=c.action,
                        added=c.added_lines, removed=c.removed_lines, by=self.name,
                        iteration=ctx.iteration)
        ctx.run.notes.append(f"Adoption mode: augmented existing project at {entry} "
                             f"({len(added)} component(s) added, no files rewritten).")
        return AgentResult(ok=True, deterministic=True, changes=changes,
                           summary=f"adoption mode · added {len(added)} component(s) to {entry}",
                           data={"files": [c.path for c in changes], "components": added})


class EditorAgent(Agent):
    name = "Editor"
    capability = "editing"
    description = "Applies targeted repairs derived from findings."
    uses_model = True

    def capability_request(self, ctx: AgentContext) -> CapabilityRequest:
        return CapabilityRequest(
            needs={Capability.CODING: 0.8, Capability.REASONING: 0.7,
                   Capability.STRUCTURED_OUTPUT: 0.9, Capability.ANALYSIS: 0.7},
            hard=[Capability.STRUCTURED_OUTPUT], label="repair.plan")

    def execute(self, ctx: AgentContext) -> AgentResult:
        spec = ctx.run.spec
        if not spec:
            return AgentResult(ok=False, error="no specification available")
        open_findings = [f for f in ctx.run.open_findings()
                         if f.attempts < ctx.extras.get("max_attempts", 3)]
        if not open_findings:
            return AgentResult(ok=True, summary="nothing to repair", deterministic=True)

        payload = {"findings": [f.model_dump(mode="json") for f in open_findings],
                   "spec": spec.model_dump(mode="json"),
                   "reference": ctx.run.reference_specs[0].model_dump(mode="json")
                   if ctx.run.reference_specs else {}}
        prompt = ("These findings were produced by observing the running application.\n"
                  f"{json.dumps(payload['findings'])[:6000]}\n\n"
                  "Plan minimal, surgical repairs. Allowed operations: add_component, "
                  "remove_component, move_component, set_theme (tokens), css_rule (tag+rule), "
                  "harden_js.\n"
                  'Return ONLY JSON: {"edits":[{"op":str,...,"finding_id":str}],'
                  '"handled_findings":[str],"unhandled_findings":[str],"rationale":str}')
        data, meta = invoke_model(
            ctx, task="repair.plan", payload=payload, cap=self.capability_request(ctx),
            system="You are a meticulous engineer fixing verified defects. JSON only.",
            user_prompt=prompt, max_tokens=4000,
            validate=lambda d: isinstance(d.get("edits"), list))

        changes, applied, failed = self._apply_edits(ctx, spec, data.get("edits", []))
        by_id = {f.id: f for f in ctx.run.findings}
        for edit in applied:
            # Model output is untrusted: only a real finding id may be matched.
            finding_id = edit.get("finding_id")
            f = by_id.get(finding_id) if isinstance(finding_id, str) else None
            if f:
                f.status = "fixing"
                f.attempts += 1
        for fid in data.get("unhandled_findings", []):
            f = by_id.get(fid) if isinstance(fid, str) else None
            if f:
                f.attempts += 1
                if f.attempts >= 3 and f.status != "wontfix":
                    # Blockers/majors must never be silently laundered out of the
                    # open set by a model-proposed list — they stay open so the
                    # policy's stop_unfixable path fires instead of completion.
                    if f.severity in ("blocker", "major"):
                        f.detail += " | No automated repair available after 3 attempts; kept open for human review."
                    else:
                        f.status = "wontfix"
                        f.detail += " | No automated repair available after 3 attempts."

        meta.changes = changes
        meta.summary = (f"{len(applied)} repair(s) applied across {len(changes)} file(s)"
                        + (f", {len(failed)} could not be applied" if failed else ""))
        meta.data = {"files": [c.path for c in changes],
                     "counts": {"edits": len(applied), "failed": len(failed)}}
        bus.publish("repair.applied", ctx.run.id, edits=applied, rationale=data.get("rationale", ""),
                    files=[c.path for c in changes])
        return meta

    def _apply_edits(self, ctx: AgentContext, spec: ProjectSpec,
                     edits: list[dict[str, Any]]) -> tuple[list[FileChange], list[dict], list[dict]]:
        entry = next((p for p in ("index.html", "public/index.html", "src/index.html")
                      if ctx.ws.exists(p)), "index.html")
        css_path = ("assets/styles.css" if ctx.ws.exists("assets/styles.css")
                    else "assets/helix-augment.css")
        doc = ctx.ws.read(entry) if ctx.ws.exists(entry) else ""
        css = ctx.ws.read(css_path) if ctx.ws.exists(css_path) else ""
        doc_dirty = css_dirty = spec_dirty = False
        applied, failed = [], []

        for edit in edits:
            op = edit.get("op")
            try:
                if op == "add_component":
                    ctype = edit.get("component_type")
                    if ctype not in emit.SUPPORTED_COMPONENTS:
                        failed.append({**edit, "reason": "unsupported component type"})
                        continue
                    existing = next((c for c in spec.all_components() if c.type == ctype), None)
                    cmp = existing or ComponentSpec(
                        type=ctype,
                        region=as_region(edit.get("region")
                                         or emit.REGION_OF_TYPE.get(ctype, "main")),
                        source="repair", confidence=0.9, evidence="added by repair")
                    new_doc, ok = emit.insert_component(doc, cmp, spec)
                    if ok:
                        doc, doc_dirty = new_doc, True
                        if not existing and spec.pages:
                            spec.pages[0].components.append(cmp)
                            spec_dirty = True
                        applied.append(edit)
                    else:
                        failed.append({**edit, "reason": "component already present or no region"})
                elif op == "remove_component":
                    new_doc, ok = emit.remove_component(doc, edit.get("component_type", ""))
                    if ok:
                        doc, doc_dirty = new_doc, True
                        if spec.pages:
                            spec.pages[0].components = [
                                c for c in spec.pages[0].components
                                if c.type != edit.get("component_type")]
                            spec_dirty = True
                        applied.append(edit)
                    else:
                        failed.append({**edit, "reason": "component not found"})
                elif op == "move_component":
                    ctype = edit.get("component_type", "")
                    new_doc, removed = emit.remove_component(doc, ctype)
                    if removed:
                        cmp = next((c for c in spec.all_components() if c.type == ctype), None) or \
                            ComponentSpec(type=ctype, source="repair")
                        cmp.region = edit.get("region", "main")
                        new_doc, ok = emit.insert_component(new_doc, cmp, spec)
                        if ok:
                            doc, doc_dirty = new_doc, True
                            applied.append(edit)
                            spec_dirty = True
                        else:
                            failed.append({**edit, "reason": "re-insert failed"})
                    else:
                        failed.append({**edit, "reason": "component not found"})
                elif op == "set_theme":
                    tokens = edit.get("tokens", {}) or {}
                    if tokens:
                        css = emit.set_theme_tokens(css, tokens)
                        css_dirty = True
                        for k, v in tokens.items():
                            if hasattr(spec.theme, k):
                                setattr(spec.theme, k, v)
                                spec_dirty = True
                        applied.append(edit)
                elif op == "fix_contrast":
                    from ..synthesis.engine import _ensure_contrast
                    from ..observe.vision import colour_distance
                    fg, bg = edit.get("fg", ""), edit.get("bg", "")
                    target = float(edit.get("target", 4.6))
                    fixed = _ensure_contrast(fg, bg, target)
                    tokens_in_css = dict(re.findall(r"--([a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{3,8})\s*;", css))
                    match = next((name for name, value in tokens_in_css.items()
                                  if colour_distance(value, fg) < 14), None)
                    if match:
                        css = emit.set_theme_tokens(css, {match: fixed})
                        css_dirty = True
                        applied.append({**edit, "token": match, "new_value": fixed})
                    else:
                        selector = edit.get("selector") or ""
                        safe = re.sub(r"[^a-zA-Z0-9_.#\- ]", "", selector)[:80] or "body"
                        css = emit.append_css_rule(
                            css, f"{safe} {{ color: {fixed}; }}", f"contrast-{abs(hash(fg)) % 9999}")
                        css_dirty = True
                        applied.append({**edit, "selector": safe, "new_value": fixed})
                elif op == "css_rule":
                    rule, tag = edit.get("rule", ""), edit.get("tag", "custom")
                    if rule:
                        css = emit.append_css_rule(css, rule, tag)
                        css_dirty = True
                        applied.append(edit)
                elif op == "harden_js":
                    js_path = "assets/app.js" if ctx.ws.exists("assets/app.js") else "assets/helix-augment.js"
                    if ctx.ws.exists(js_path):
                        js = ctx.ws.read(js_path)
                        if "helix:guard" not in js:
                            js = ("/* helix:guard — repairs must not abort initialisation */\n"
                                  "window.addEventListener('error', function (e) {\n"
                                  "  console.warn('[helix] recovered from script error:', e.message);\n"
                                  "});\n" + js)
                            ctx.run.changes.append(ctx.ws.write(js_path, js, by=self.name,
                                                                iteration=ctx.iteration))
                        applied.append(edit)
                else:
                    failed.append({**edit, "reason": f"unknown operation '{op}'"})
            except Exception as exc:
                failed.append({**edit, "reason": f"{type(exc).__name__}: {exc}"})

        changes: list[FileChange] = []
        if doc_dirty:
            changes.append(ctx.ws.write(entry, doc, by=self.name, iteration=ctx.iteration))
        if css_dirty:
            changes.append(ctx.ws.write(css_path, css, by=self.name, iteration=ctx.iteration))
        if spec_dirty:
            changes.append(ctx.ws.write("helix.project.json",
                                        json.dumps(spec.model_dump(mode="json"), indent=2),
                                        by=self.name, iteration=ctx.iteration))
        ctx.run.changes.extend(changes)
        for c in changes:
            bus.publish("file.changed", ctx.run.id, path=c.path, action=c.action,
                        added=c.added_lines, removed=c.removed_lines, by=self.name,
                        iteration=ctx.iteration)
        return changes, applied, failed


class DebuggerAgent(Agent):
    name = "Debugger"
    capability = "debugging"
    description = "Diagnoses runtime, build and test failures and proposes a recovery."

    PATTERNS: list[tuple[str, str, str, str]] = [
        (r"Address already in use|EADDRINUSE", "port_conflict",
         "The chosen port is already bound.", "Restart the runtime on a fresh port."),
        (r"No such file or directory|ENOENT", "missing_file",
         "A referenced file does not exist.", "Create the missing file or correct the reference."),
        (r"ModuleNotFoundError|Cannot find module", "missing_dependency",
         "A dependency is not installed.", "Install the dependency or remove the import."),
        (r"SyntaxError|Unexpected token", "syntax_error",
         "Generated source contains a syntax error.", "Regenerate the offending file."),
        (r"is not defined|undefined is not a function|null is not an object", "runtime_js",
         "A script referenced something that does not exist at runtime.",
         "Guard the access or define the missing symbol."),
        (r"Permission denied|EACCES", "permissions",
         "The process lacks permission for that path.", "Use a path inside the project workspace."),
        (r"timed out|Timeout", "timeout", "An operation exceeded its time budget.",
         "Increase the timeout or simplify the operation."),
    ]

    def execute(self, ctx: AgentContext) -> AgentResult:
        evidence: str = str(ctx.extras.get("evidence", ""))
        stage: str = ctx.extras.get("stage", "runtime")
        runtime_error = str(ctx.extras.get("runtime_error", ""))
        runtime_status = ctx.extras.get("runtime_status") or {}
        log_tail = [str(x) for x in (ctx.extras.get("log_tail") or [])]
        artifacts = [str(x) for x in (ctx.extras.get("artifacts") or [])]
        # Structured evidence is folded into the pattern scan without losing
        # its original form in the returned diagnostic payload.
        scan_text = "\n".join([evidence, runtime_error, *log_tail])
        diagnoses = []
        for pattern, kind, explanation, action in self.PATTERNS:
            if re.search(pattern, scan_text, re.I):
                diagnoses.append({"kind": kind, "explanation": explanation, "action": action,
                                  "matched": pattern})
        findings = [Finding(
            kind="runtime_error" if stage == "runtime" else "build_failure",
            severity="blocker",
            title=f"{stage.title()} failure: {d['kind'].replace('_', ' ')}",
            detail=f"{d['explanation']} Evidence: {scan_text[:300]}",
            fix_directive=d["action"], source="debugger", iteration=ctx.iteration)
            for d in diagnoses]
        if not diagnoses:
            findings.append(Finding(
                kind="runtime_error" if stage == "runtime" else "build_failure",
                severity="blocker", title=f"Unclassified {stage} failure",
                detail=scan_text[:500],
                fix_directive="Inspect the runtime log; the failure did not match a known pattern.",
                source="debugger", iteration=ctx.iteration))
        bus.publish("debug.diagnosis", ctx.run.id, stage=stage, diagnoses=diagnoses)
        return AgentResult(
            ok=True, deterministic=True, findings=findings,
            summary=(f"{len(diagnoses)} known failure pattern(s) matched"
                     if diagnoses else "failure did not match a known pattern"),
            data={"counts": {"diagnoses": len(diagnoses)},
                  "diagnoses": diagnoses, "stage": stage,
                  "runtime_error": runtime_error, "runtime_status": runtime_status,
                  "log_tail": log_tail, "artifacts": artifacts,
                  "evidence": scan_text[:2000]})
