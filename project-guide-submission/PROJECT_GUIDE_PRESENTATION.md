# Project Guide Presentation

**Adaptive Multi-Agent Development Platform (AMASE)**
*Reference implementation in the repository: Helix*

---

## 1. Title slide

**Adaptive Multi-Agent Development Platform**
*A dual-mode, reference-aware multi-agent orchestration framework for automated software development with requirement-driven validation and correction*

Documentation-only submission · Existing repository preserved unchanged.

---

## 2. Abstract (short)

Traditional AI coding tools produce code without proving that it runs, matches the user's intent, or satisfies a supplied visual reference. This project implements a closed development loop: it measures reference images, extracts structured requirements, composes a machine-actionable specification, coordinates specialized agents, generates and executes code, observes the result in a real browser, compares it against the requirements, identifies missing elements, and applies targeted repairs until the evidence supports completion or a budget is exhausted. A prompt-only mode runs the same loop without reference analysis.

---

## 3. Problem statement

There is a need for a development platform that turns a request—optionally accompanied by a visual reference—into working software through coordinated specialized agents, and that validates the result against derived requirements and iteratively corrects gaps while remaining auditable and recoverable.

Supporting points:
- Complex or implicit requirements are lost in single-prompt code generation.
- One agent struggles with analysis, design, coding, execution, and review at once.
- Fixed agent sequences do not reflect task-specific needs.
- Screenshots are hard to translate into buildable specifications.
- Generated outputs omit requested elements or functionality.
- Few workflows systematically compare output with the original specification.
- Provider and process failures interrupt long autonomous runs.

---

## 4. Objectives

1. Persistent orchestrator with a phase machine, budgets, and terminal-state arbitration.
2. Measured visual analysis of reference images with evidence-backed component hypotheses.
3. Structured requirement set and product specification with per-component provenance.
4. Capability-keyed registration of specialised agents.
5. Real process execution and browser-grounded observation at desktop and mobile.
6. Typed, actionable findings from specification/reference-to-output comparison.
7. Bounded corrective iterations with verified regression rollback.
8. Explainable model routing separate from agent coordination.
9. Checkpoints, cancellation, crash reconciliation, and persistent evidence history.
10. Future work: dynamic plan-driven agent dispatch and video reference analysis.

---

## 5. Proposed methodology

**Mode A — reference-driven:** prompt + image → CV analysis + optional vision model → requirement set → specification → plan → code → runtime → browser observation → tests → comparison → decision → repair → re-verify → verified output.

**Mode B — reference-free:** prompt → orchestrator understanding → repo/requirement/architecture/planning agents → same engineering loop, with comparison against the specification rather than a reference image.

**Distinction to emphasise:** the API `mode` parameter is `autonomous` or `supervised` (human approval checkpoints). The A/B development mode is determined by whether reference artifacts are present.

---

## 6. Main features

| Feature | Status |
| --- | --- |
| Persistent orchestrator, policy, completion gate | Implemented |
| 15 centrally registered capability-keyed agents with lifecycle records | Implemented |
| Reference CV analysis with evidence and deterministic fallback | Implemented (images) |
| Structured requirements, spec with provenance, plan | Implemented |
| Code synthesis and additive adoption of existing projects | Implemented |
| Real process execution with health probes and sandboxed preview | Implemented |
| Playwright observation, interaction tests, WCAG contrast audit | Implemented |
| Weighted comparison and typed findings with fix directives | Implemented |
| Iterative repairs with attempt limits and verified rollback | Implemented |
| Capability-scored model router with health, circuit breakers, failover | Implemented |
| BYOK credential isolation and zero-credential deterministic engine | Implemented |
| SQLite persistence, checkpoints, cancellation, crash reconciliation | Implemented |
| Authenticated REST/SSE API and vanilla-JS dashboard | Implemented |
| Dedicated Missing-Piece Analysing Agent, reference/output/missing-piece reports | Implemented |
| Capability-based assignment, dependencies, bounded concurrency, two-level fallback | Implemented |
| Standalone requirements export / arbitrary policy-chosen agent sets | Planned |
| Video reference analysis, mid-run resume, PostgreSQL, distributed queue | Planned |

---

## 7. Innovation

The contribution is **integration with evidence**, not a novel algorithm claimed without measurement:

1. Reference image → measured component hypotheses with provenance.
2. Requirement + reference → typed specification with explicit precedence rules.
3. One orchestrator supporting both reference-driven and reference-free work.
4. Specialised agents registered by capability, coordinated by a state machine.
5. Real browser observation fused with structural/pixel/runtime comparison.
6. Findings with evidence and fix directives drive bounded corrective iterations.
7. Checkpoints, verified rollback, failover, and a deterministic floor keep long runs recoverable.

Standard framework features (FastAPI, Pydantic, Playwright, SQLite) are not claimed as novel.

---

## 8. Expected outcomes

- Traceable link between user intent/reference and generated components.
- Inspectable evidence trail: phases, agents, models, files, findings, decisions.
- Fewer manual build–notice–re-prompt cycles through typed repairs.
- Works without external API keys; degrades gracefully on provider failure.
- Explicit budgets keep autonomous work bounded; false success is gated out.

*No measured accuracy, performance, or superiority is claimed; no benchmark was run.*

---

## 9. Suggested closing slide

The platform demonstrates that autonomous development can be made **reviewable**: every claim about the output is backed by a process that started, a page that loaded, a screenshot that was captured, a test that ran, a finding that was repaired, and a policy that decided the run was—or was not—finished.
