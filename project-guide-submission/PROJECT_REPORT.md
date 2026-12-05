# Adaptive Multi-Agent Development Platform (AMASE)

## Final-Year Project Report — B.Technology / B.Tech Computer Science

**Reference implementation in the repository:** the project is implemented under the codebase name **Helix** (source tree `FinalYearProject/`). Throughout this report the formal project identity **AMASE** is used, and "Helix" is used only when naming concrete files, classes, or the running product. The documentation describes what the repository actually contains; it does not assume that a feature exists merely because it appears in a design note.

**Prepared for:** Final-Year Project Guide
**Documentation scope:** documentation-only; no source code, configuration, or project file was modified.

---

## Status legend used throughout this report

| Label | Meaning |
| --- | --- |
| **IMPLEMENTED** | The behaviour is present in source code and reachable through a defined execution path. |
| **PARTIALLY IMPLEMENTED** | Some mechanism exists, but it is narrower than the stated concept (e.g. a plan is produced but not dynamically executed, or a capability is distributed across several components rather than a named agent). |
| **PLANNED / FUTURE ENHANCEMENT** | No implementation evidence was found in the repository. |

**Evidence rule:** a claim is made only when a concrete source file and execution path were identified. Where evidence is missing, the report says so explicitly.

---

## 7.1 Project Title

**Adaptive Multi-Agent Development Platform** (AMASE).

*Suggested academically descriptive subtitle (identity unchanged):* **"A Dual-Mode, Reference-Aware Multi-Agent Orchestration Framework for Automated Software Development with Requirement-Driven Validation and Correction."**

---

## 7.2 Abstract

Traditional AI-assisted coding tools typically answer a prompt with a single code artefact, leaving the questions of whether the artefact runs, whether it matches the user's intent, and whether it satisfies a supplied visual reference to the human developer. Single-agent systems must hold requirements interpretation, design, implementation, execution, testing, and review in one context, while fixed multi-agent pipelines repeat the same sequence of steps regardless of the task. Neither approach provides a systematic, evidence-backed loop from a visual or textual specification to a verified software output.

This project presents the Adaptive Multi-Agent Development Platform (AMASE), implemented in the repository as **Helix**. The platform operates in two modes. In **reference-driven development**, an uploaded image is analysed by computer-vision routines and an optional vision-capable model; measured regions, palette, and component hypotheses are converted into a structured requirement set and a machine-actionable product specification. In **reference-free development**, the same orchestrated engineering loop runs from the prompt alone. A central Orchestrator Layer—a persistent state machine rather than a prompt chain—coordinates fifteen capability-keyed agents across planning, coding, reading, execution, observation, comparison, and verification roles. Model selection is a separate, transparent capability-scored routing decision with health tracking and failover across cloud, compatible, local, and built-in deterministic providers.

Generated work is not assumed correct: the application is started as a real process, observed in Chromium at desktop and mobile viewports, tested, and compared against the specification and reference. Differences become typed findings with evidence and repair directives. An editing agent applies targeted repairs, a completion policy decides whether another iteration is needed, and a strict completion gate refuses success unless all quality signals are green. Git/filesystem checkpoints, verified rollback, cooperative cancellation, and persistent run state support recovery. The principal contribution is the engineering integration of reference understanding, structured specifications, adaptive orchestration, browser-grounded validation, and iterative correction into one auditable development loop. No experimental accuracy or performance claims are made here, because no benchmark study was performed.

---

## 7.3 Introduction

AI-assisted software engineering has progressed from code completion toward autonomous task execution. Two ideas are central to that progression. The first is the **specialized AI agent**: rather than one general assistant, a system can assign distinct responsibilities—requirements analysis, architecture, implementation, testing, review—to components that declare the capabilities their work requires. The second is **adaptive orchestration**: a control component that interprets state, chooses what happens next, enforces budgets, and coordinates workers.

Visual reference understanding addresses a recurring gap in text-only development requests. A screenshot or mockup often communicates layout, density, colour, and component composition more precisely than prose. Translating such an image into an actionable specification requires measured computer vision (background estimation, occupancy profiles, region segmentation, palette extraction) combined with semantic interpretation.

Requirement-based development then treats that specification as the contract against which the produced software is judged. Automated output validation closes the loop: the generated application is executed and observed, and the observation is compared with the contract. Differences are expressed as typed findings—for example `missing_component`, `layout_mismatch`, `color_mismatch`, `accessibility_issue`, `responsive_issue`, `console_error`—each carrying evidence and a fix directive. This is the mechanism the project uses instead of a vague "the result looks wrong" signal.

The motivation is therefore practical: to make autonomous development **reviewable**. Every phase transition, agent invocation, model routing decision, file change, finding, policy decision, and rollback is published on an event bus, persisted, and displayed in a control dashboard. A guide or developer can inspect why a component was included, which model handled a task, what the browser measured, and why a run was allowed—or refused—to complete.

---

## 7.4 Problem Statement

**Formal statement.** There is a need for a development platform that can convert a natural-language request, optionally accompanied by a visual reference, into a working software artefact through coordinated specialized agents, and that can validate the artefact against the derived requirements and iteratively correct identified gaps—while remaining auditable, recoverable, and functional in the absence of external model credentials.

Supporting problems addressed:

1. Conventional AI coding tools may not fully understand complex or implicit user requirements, particularly when intent is conveyed visually. *(Addressed: IMPLEMENTED for images; video not supported.)*
2. A single agent may struggle with several specialized responsibilities at once. *(Addressed: IMPLEMENTED — 15 capability-keyed agents.)*
3. Fixed multi-agent workflows cannot adapt their coordination to different task requirements. *(Addressed: the Orchestrator now performs capability-based assignment with dependency checks, retry/reassignment and bounded read-only concurrency; the main phase sequence remains deterministic where file conflicts are possible.)*
4. Visual references are difficult to translate into structured development specifications. *(Addressed: IMPLEMENTED via CV measurement + optional vision model + specification composition with provenance.)*
5. Generated outputs may omit requested design elements or functionality. *(Addressed: IMPLEMENTED — component contract comparison and structural tests.)*
6. Many development workflows lack systematic reference-to-output validation. *(Addressed: IMPLEMENTED — Playwright observation, SSIM/palette comparison, contrast audit.)*
7. Missing requirements may require repeated manual identification and correction. *(Addressed: IMPLEMENTED — typed findings, repair planner, corrective iterations.)*
8. Provider and execution failures may interrupt development workflows. *(Addressed: IMPLEMENTED — scoring/failover, deterministic floor, checkpoints, verified rollback, cancellation, crash reconciliation.)*

---

## 7.5 Existing System

Conventional AI-assisted development tools generally operate as a prompt-and-response exchange: the user describes a requirement, a language model produces source code, and the user manually integrates, runs, and evaluates it. Validation is external to the tool; the model's output is not accompanied by evidence that the application starts, renders correctly, or passes tests. Visual references, when accepted, are commonly treated as inspiration rather than as a measured specification with traceable provenance.

Fixed multi-agent development workflows improve on this by assigning named roles, but typically replay the same sequence for every task. Agent selection is static, coordination is hard-coded, and there is often no explicit completion policy distinguishing "the model said it was done" from "the evidence supports completion". Failure handling is usually limited to retrying the same call; provider outages, timeouts, and quota exhaustion terminate the workflow.

This report does not claim that any particular commercial product has these limitations; it describes the *class* of conventional workflow the project was designed to improve upon. The historical audit `AUDIT_REPORT.md`, included in the repository, records an earlier state of this codebase and is explicitly marked **superseded** by `README.md`; it is used here only as context for which engineering issues were addressed, not as a description of the current system.

---

## 7.6 Proposed System

The proposed platform is a closed engineering loop rather than a generator:

```
understand → analyse references → compose specification → plan
→ synthesise → execute → observe → test → compare → decide
→ repair → re-execute → verify → report
```

It supports two development modes.

**Mode A — Reference-driven development.** The user supplies a prompt and one or more reference images. A Reference Analyst combines measured computer-vision features with an optional vision-language interpretation to produce component hypotheses with confidence and evidence. A requirement agent extracts a structured requirement set; an architect agent composes a `ProjectSpec` (components, theme, features, entities, acceptance criteria) with explicit precedence rules—reference owns visual identity, text owns intent and naming. The orchestrator then runs the engineering loop and, on each iteration, compares the rendered application with both the specification and the reference. Differences become findings; an editor agent plans surgical repairs; a policy function decides whether to continue, polish, checkpoint, or stop; and a separate completion gate arbitrates final status. *(Status: IMPLEMENTED for image references; VIDEO INPUT IS NOT IMPLEMENTED.)*

**Mode B — Reference-free development.** The user supplies only a prompt. The reference-analysis phase is skipped entirely (the orchestrator checks `run.reference_artifacts` before invoking it). The remaining loop—requirement extraction, specification composition, planning, synthesis, execution, observation, testing, comparison against the specification, repair, and verification—runs unchanged. *(Status: the reference-free execution path is IMPLEMENTED; "dynamically selects suitable agents per task" is PARTIALLY IMPLEMENTED — see §7.8 and §7.12.)*

A key design decision is that **agent selection and model selection are different mechanisms**. The Orchestrator selects which specialized agent acts at each phase from a fixed, capability-keyed registry. The Model Router independently decides which AI model serves a structured capability request (coding, vision, structured output, long context, and so on), using a transparent scoring function with health, cost, latency, and failover.

---

## 7.7 Project Objectives

1. To implement a persistent orchestrator that coordinates a multi-phase software engineering loop with explicit state, budgets, and terminal-state arbitration. *(IMPLEMENTED)*
2. To extract measurable visual facts from reference images and convert them into component hypotheses with confidence and evidence. *(IMPLEMENTED)*
3. To compose a structured, machine-actionable product specification from text requirements, reference analysis, and existing-project context with explicit provenance. *(IMPLEMENTED)*
4. To register specialized agents by capability so that adding a capability does not change the orchestrator. *(IMPLEMENTED)*
5. To execute generated applications as supervised real processes and capture browser-grounded evidence at desktop and mobile viewports. *(IMPLEMENTED)*
6. To compare observed output against the specification and reference and emit typed, actionable findings. *(IMPLEMENTED)*
7. To apply targeted repairs and re-verify in an iterative correction loop governed by an explainable termination policy. *(IMPLEMENTED)*
8. To separate model routing from agent coordination and provide per-request, credential-aware model selection with health tracking and failover. *(IMPLEMENTED)*
9. To preserve execution progress with checkpoints, verified rollback, cancellation, and crash reconciliation. *(IMPLEMENTED)*
10. To support dynamic, plan-driven agent dispatch and video reference analysis as future extensions. *(PLANNED / FUTURE ENHANCEMENT)*

---

## 7.8 System Architecture

The implementation maps onto eleven conceptual layers. Names in parentheses are the actual source locations.

### Layer 1 — User Interaction Layer
A vanilla-JavaScript control centre (`frontend/index.html`, `frontend/js/api.js`, `ui.js`, `views.js`, `app.js`) presents project and run lists, a phase pipeline, eight inspector tabs (Activity, Plan & Spec, Findings, Files & Diffs, Observation, Tests, Model routing, Report), a live sandboxed preview, a routing simulator, and a new-build dialog that accepts optional image references and a mode choice (`autonomous` or `supervised`). Live progress arrives over Server-Sent Events from `/api/stream`. *(IMPLEMENTED)*

### Layer 2 — Input and Reference Processing Layer
`api/app.py` accepts multipart run creation (`request`, `mode`, `max_iterations`, `references`), enforces file-count/size/type/magic-byte checks, and stores uploads as signed artifact records (`store.put_artifact`). Reference content is later read back from disk by the analysis agent. *(IMPLEMENTED for images; VIDEO NOT IMPLEMENTED)*

### Layer 3 — Reference Analysing Agent Layer
`ReferenceAnalyst` (`helix/agents/intelligence.py`) calls `observe/vision.py::analyse_image`, which performs downscaling, background estimation, foreground masking, row/column occupancy profiling, sidebar corridor detection, band segmentation, rhythmic-row merging, k-means palette extraction, accent scoring, and band classification into component hypotheses with textual evidence. When credentials exist, a vision-capable model refines the hypotheses; otherwise `synthesis/engine.py::h_reference` provides a deterministic interpretation. `VisualAnalyst` performs the same measurement on the rendered screenshot. *(IMPLEMENTED)*

### Layer 4 — Requirement Document Generation Layer
`RequirementAgent` produces a structured requirement dictionary (`product_title`, `domain`, `components`, `exclusions`, `features`, `entities`, `theme`, `constraints`, `acceptance_criteria`, `ambiguities`). `ArchitectAgent` composes a Pydantic `ProjectSpec` through `synthesis/blueprint.py::compose_spec`, recording each component's `source` (`requirement`, `reference`, `repair`, `existing`) and `evidence`. `PlannerAgent` emits a `Plan` with capability-tagged tasks, risks, and acceptance criteria. The "Requirement Document" is therefore realized as structured run state plus a generated Markdown verification report, not as a single canonical file. *(IMPLEMENTED as structured artefacts; a dedicated exportable "Requirement Document" file is PARTIALLY IMPLEMENTED)*

### Layer 5 — Orchestrator Layer
`helix/orchestrator/engine.py` owns `RunState`, the phase machine (`schemas.Phase`), agent dispatch, budgets, cancellation, checkpoints, and terminal arbitration. `helix/orchestrator/policy.py::evaluate` is a pure function returning one of `complete`, `iterate`, `checkpoint`, `stop_budget`, `stop_no_progress`, `stop_unfixable`, `stop_regression`, `stop_rollback_failed`, or `fail`, each with a human-readable reason. The completion gate (`_gate_reasons`) requires **all** of: policy said `complete`, verifier verdict `verified`/`partial`, zero failing tests, healthy runtime, and no open blocker/major finding. *(IMPLEMENTED)*

### Layer 6 — Specialized Development Agent Layer
Fifteen agents are registered by capability in `helix/agents/registry.py`: `requirements`, `reference_analysis`, `architecture`, `planning`, `repo_intelligence`, `coding`, `editing`, `debugging`, `execution`, `browser_observation`, `testing`, `visual_analysis`, `comparison`, `verification`, `missing_piece_analysis`. All implement the `Agent` contract (`agents/base.py`), publish typed input/output metadata, and are dispatched through the orchestrator's `_agent`/`assign_capability` helpers under an orchestration-scope guard. *(IMPLEMENTED)*

### Layer 7 — Execution and Model Infrastructure Layer
`helix/jobs.py` provides a dispatcher/worker seam (the in-process dispatcher is the delivered backend). `helix/execution/runner.py` supervises application processes on allocated loopback ports with health probes and process-tree termination; `commands.py` provides an argv-only allowlisted command runner with scrubbed child environments. `helix/llm/router.py` scores 11 catalogue models across 6 provider adapters (`openai`, `anthropic`, `google`, `openai_compat`, `ollama`, `helix_local`) using policy weights, EWMA reliability, circuit breakers, and failover. *(IMPLEMENTED)*

### Layer 8 — Output Validation Layer
`BrowserObserverAgent` captures screenshots, component geometry, computed styles, console errors, failed requests, load timing, overflow, and an alpha-composited WCAG contrast audit via Playwright (`observe/browser.py`). `ComparatorAgent` fuses contract, pixel (SSIM + palette), and runtime channels into `ComparisonReport` and typed `Finding` objects; overall similarity weights are `0.45·structural + 0.20·layout + 0.12·palette + 0.23·content`. `TesterAgent` runs structural, smoke, interaction, and project test suites. *(IMPLEMENTED)*

### Layer 9 — Missing-Piece Analysis and Correction Layer
A dedicated **Missing-Piece Analysing Agent** (`helix/agents/missing_piece.py`, capability `missing_piece_analysis`) compares the Reference Analysis Report, the Generated Output Analysis Report and the original requirements requirement by requirement. It assigns `SATISFIED`, `PARTIALLY_SATISFIED`, `MISSING`, `INCORRECT` or `UNVERIFIABLE` with evidence, severity, confidence, a recommended capability and correction acceptance criteria, and never modifies files. Ancillary findings still come from `ComparatorAgent`, `TesterAgent`, `DebuggerAgent`, and `EditorAgent`/`synthesis/engine.py::h_repair`. *(IMPLEMENTED)*

### Layer 10 — Persistence and Recovery Layer
`helix/store.py` and `helix/persistence.py` implement a SQLite persistence contract (projects, runs, events, artifacts) with in-place migrations and WAL. `helix/checkpoints.py` implements git commits (or filesystem snapshots) with content-manifest verification and adopted-repository-safe rollback. `helix/cancellation.py` implements cooperative tokens, a mutation freeze, and a terminal-state guard. `Orchestrator.reconcile()` finalizes runs left non-terminal by a restart. *(IMPLEMENTED; resuming a run mid-iteration is PARTIALLY IMPLEMENTED — reconciliation finalizes rather than resumes)*

### Layer 11 — Presentation Layer
REST endpoints, SSE streaming, artifact serving, and a sandboxed preview proxy are defined in `api/app.py`; authentication (`identity.py`), authorization (`authz.py`, `ownership.py`), rate limits (`ratelimit.py`), governance (`governance.py`), tickets (`tickets.py`), health (`health.py`), and observability (`observability.py`) surround them. *(IMPLEMENTED)*

---

## 7.9 Detailed Methodology

### Mode A — Reference-driven workflow

1. A project is created or adopted; `POST /api/projects/{id}/runs` validates and stores request text plus up to eight image references, then creates and dispatches a `RunState`.
2. `_plan` runs `repo_intelligence` (workspace profile), then—only when `run.reference_artifacts` is non-empty—`reference_analysis`. CV features are measured first; a vision model may refine them; the deterministic `h_reference` handler is the fallback. Output is a `ReferenceSpec` with component hypotheses, confidence, regions, and evidence.
3. `requirements` extracts the structured requirement set; `architecture` composes the `ProjectSpec`; `planning` creates the `Plan`. In supervised mode the run pauses at a plan-approval checkpoint.
4. Iteration 1 dispatches `coding`, which either synthesizes a static project from the spec (`emit.py` renderers, CSS library, JS library, region fences) or augments an adopted project additively.
5. `_run_and_observe` dispatches `execution`, `browser_observation`, `visual_analysis`, `testing`, and `comparison` in order. Runtime failure routes to `debugging` and either retries or fails.
6. `policy.evaluate` classifies the current evidence. `complete` exits the loop; `iterate` continues; `checkpoint` asks for approval; `stop_*`/`fail` exit with a recorded reason. Minor untried findings are polished before completion when budget remains.
7. Iterations 2+ checkpoint the workspace, dispatch `editing` with typed findings, checkpoint again, re-run observation and comparison, and apply an automatic verified rollback if the repair regressed the application.
8. `_verify_and_gate` runs `verification`, creates a "verified" checkpoint, writes a Markdown evidence report artifact, and applies the completion gate through the terminal-state guard.
9. The requirement document acts as the reference specification throughout: component sets come from `ProjectSpec` plus `ReferenceSpec`; acceptance criteria come from requirements and plan; comparison measures spec/reference against observation; verification re-checks those same criteria.

**Correction loop detail.** A finding's identity `(kind, component, title)` is stable across iterations. The comparator marks still-visible findings `open` after a repair, previously `resolved` findings that return as `regressed`, and findings that disappear as `resolved`. The editor filters findings by `attempts < max_repair_attempts_per_finding` (default 3), applies operations such as `add_component`, `remove_component`, `move_component`, `set_theme`, `fix_contrast`, `css_rule`, and `harden_js`, and increments attempt counters only for real finding IDs. Blockers and majors are never silently laundered into `wontfix`. A repair that stops the service, raises failing tests, increases blocking findings, or lowers similarity by more than 0.05 triggers a verified rollback and re-verification.

### Mode B — Reference-free workflow

1. The user submits prompt text only; no reference artifacts exist.
2. The orchestrator runs `repo_intelligence` and skips the reference phase by conditional check.
3. `requirements`, `architecture`, and `planning` derive the specification entirely from the prompt and any adopted repository context.
4. The same build/execute/observe/test/compare/evaluate/repair loop executes. Comparison is against the specification (and browser-measured runtime evidence), without pixel similarity to a reference.
5. Verification and the completion gate apply unchanged.

**Important accuracy note.** Agent selection is capability-based and centrally recorded: `Orchestrator.assign_capability` resolves a capability through the authoritative registry, `TaskGraph` checks prerequisites, and `AgentTaskRecord` tracks attempts, retries, duration and artifacts. The main loop deliberately keeps a deterministic phase order wherever parallel execution could cause file conflicts; bounded read-only concurrency is available through `dispatch_ready`. Model selection remains a separate, fully dynamic capability-scored responsibility handled by the Model Router.

---

## 7.10 Technologies Used

| Technology | Purpose | Actual Usage | Justification |
| --- | --- | --- | --- |
| Python 3 | Backend implementation language | All modules under `helix/` | Type hints, Pydantic models, async orchestration |
| FastAPI + Uvicorn | HTTP API and ASGI server | `helix/api/app.py`, `helix/__main__.py` | REST, SSE, multipart upload, docs in development only |
| Pydantic v2 | Contracts and validation | `helix/schemas.py` | Single shared vocabulary for agents, store, API, frontend |
| SQLite | Persistent store | `helix/persistence.py`, `helix/store.py` | Zero-setup default; WAL, migrations; PostgreSQL refused at startup |
| NumPy + Pillow | Computer vision | `helix/observe/vision.py` | k-means palette, occupancy profiles, SSIM, contrast maths |
| Playwright + Chromium | Real browser observation | `helix/observe/browser.py` | Screenshots, DOM geometry, computed styles, interaction tests |
| httpx | Provider calls and preview proxy | LLM adapters, `api/app.py` | Async streaming proxy and sync provider requests |
| pytest | Automated tests | `tests/` (35 test files) | Behavioural tests for policy, router, workspace, vision, security |
| Vanilla JavaScript / HTML / CSS | Control-centre dashboard | `frontend/` | No frontend build step; sandboxed preview iframe |
| Git | Checkpoint backend | `helix/workspace/git.py`, `helix/checkpoints.py` | Forward commits, private refs for adopted repos, verified restore |
| OpenAI / Anthropic / Google / OpenAI-compatible / Ollama adapters | Model providers | `helix/llm/adapters/` | Pluggable `ProviderAdapter` implementations |
| Helix Deterministic Engine | Always-available model floor | `helix/llm/adapters/helix_local.py`, `helix/synthesis/` | Grammar/CV/synthesis inference with no credentials |
| HMAC signed tickets | Browser-only read authorization | `helix/tickets.py` | Short-lived scoped stream/artifact/preview access |
| PBKDF2/SHA-256 tokens, OIDC (HS256/JWKS) | Authentication | `helix/identity.py`, `helix/config.py` | Three auth modes; hashed or provider-neutral bearer verification |
| Token-bucket rate limits + governance | Multi-tenant safety | `helix/ratelimit.py`, `helix/governance.py` | Tiered budgets and per-principal concurrency ceilings |
| Server-Sent Events | Live evidence stream | `/api/stream`, `helix/bus.py` | Every phase, agent, model, file, finding, decision published |

No database server, external message broker, or frontend framework is present in this build. The repository README reports **466 passed, 1 skipped** tests; the test suite was not executed during this documentation task, so that figure is attributed to the README rather than independently verified.

---

## 7.11 Implemented Features

A detailed, file-referenced inventory is provided in `IMPLEMENTED_FEATURES.md`. Summary:

**Fully implemented (selected).** Persistent orchestrator with phase machine and terminal guard; 15-agent capability registry; reference CV analysis with evidence and optional VLM refinement; structured requirements/spec/plan with provenance; static and scaffolded code synthesis; supervised process execution with health probes; real-browser observation at desktop/mobile; typed finding generation with weighted comparison; repair planner with surgical edits and attempt control; completion policy plus strict completion gate; capability-scored model router with health, circuit breakers, and failover; BYOK credential isolation; git/filesystem checkpoints with verified rollback; cooperative cancellation and crash reconciliation; SQLite persistence with migrations; authenticated REST/SSE/preview API; vanilla-JS dashboard.

**Partially implemented.** (a) Dedicated exportable "Requirement Document" artefact—structured reference analysis now exists, but no single standalone requirements file is exported. (b) Policy-driven choice of arbitrary agent sets per task—capability assignment and dependency checks exist, but the main phase sequence is still deterministic. (c) Resumable workflows—crash reconciliation finalizes runs instead of resuming mid-iteration. (d) PostgreSQL persistence—interface exists; backend is explicitly refused at startup. (e) Distributed job queue—dispatcher/worker seam exists; only the in-process dispatcher ships.

**Planned / future enhancement.** Video reference analysis, advanced visual similarity beyond SSIM/palette, automated browser-based functional validation beyond the current interaction suite, agent-to-agent negotiation, multi-project orchestration, and benchmarking against single-agent/fixed-agent baselines.

---

## 7.12 Novel Contributions

Each item below states the technical idea, its significance, and its implementation status. Standard framework features are not claimed as inherently novel.

1. **Reference-Aware Requirement Extraction.** *Idea:* measure visual structure (corridors, ragged chart edges, rhythmic table rows) and attach evidence to component hypotheses before semantic interpretation. *Significance:* the reference becomes falsifiable input rather than inspiration. *Status:* IMPLEMENTED (`observe/vision.py`, `agents/intelligence.py`).
2. **Structured Requirement Document Generation.** *Idea:* reconcile text and reference into a typed `ProjectSpec` with per-component provenance and explicit precedence rules. *Significance:* enables deterministic validation and meaningful repair directives. *Status:* IMPLEMENTED as structured artefacts (`schemas.py`, `synthesis/blueprint.py`); standalone document export PARTIALLY IMPLEMENTED.
3. **Dual-Mode Adaptive Development.** *Idea:* the same orchestrated loop with and without visual references. *Significance:* one architecture covers both specification-rich and prompt-only tasks. *Status:* IMPLEMENTED for both execution paths (reference-free mode skips the analysis phase).
4. **Task-Based Specialized Agent Selection.** *Idea:* capability-keyed registration and dependency-aware assignment so orchestration does not depend on agent identities. *Significance:* extensibility and safe concurrency. *Status:* IMPLEMENTED with deterministic default ordering (`registry.py`, `orchestrator/tasks.py`, `engine.py`); arbitrary policy-chosen agent sets remain a future enhancement.
5. **Adaptive Multi-Agent Orchestration.** *Idea:* state-driven phase machine with budget-aware termination and a completion gate independent of the verifier. *Significance:* prevents success-by-assertion. *Status:* IMPLEMENTED (`orchestrator/engine.py`, `policy.py`).
6. **Reference-to-Output Validation.** *Idea:* combine contract, SSIM/palette, and runtime channels into similarity plus typed findings. *Significance:* grounds "looks right" in measurement. *Status:* IMPLEMENTED (`observe/compare.py`, `observe/browser.py`).
7. **Missing-Piece Analysis.** *Idea:* compare reference, output and original requirements requirement by requirement with evidence and a fix directive. *Significance:* converts validation into targeted corrective work. *Status:* IMPLEMENTED as a dedicated registered agent (`missing_piece_analysis`) that returns a structured report to the Orchestrator.
8. **Iterative Requirement-Driven Correction.** *Idea:* bounded find→repair→re-verify cycles with regression rollback and attempt limits. *Significance:* autonomous improvement without unbounded loops. *Status:* IMPLEMENTED (`engine.py::_iterate`, `synthesis/engine.py::h_repair`, `checkpoints.py`).
9. **Execution Reliability through Checkpoints and Failover.** *Idea:* preserve state, model availability, and workspace content across failures. *Significance:* long autonomous runs remain recoverable. *Status:* IMPLEMENTED (checkpoints, rollback, cancellation, router failover, deterministic engine floor, reconciliation).

---

## 7.13 Existing System vs Proposed System

| Dimension | Existing (conventional) system | Proposed platform (verified status) |
| --- | --- | --- |
| Requirement understanding | Prompt text interpreted by one model; implicit intent may be lost | Structured requirement set with domain lexicon, evidence spans, and optional model refinement — IMPLEMENTED |
| Visual reference processing | Reference treated as inspiration, or absent | Measured CV features + component hypotheses with provenance — IMPLEMENTED (images only; VIDEO NOT IMPLEMENTED) |
| Agent selection | Fixed sequence or single agent | 15 centrally registered capability-keyed agents; dependency-aware assignment, retry/reassignment and bounded concurrency; deterministic default ordering |
| Task coordination | Ad hoc, often one context | Persistent `RunState`, phase machine, budgets, event-sourced timeline — IMPLEMENTED |
| Development execution | Code emitted, integration manual | Supervised real process with health probes and preview proxy — IMPLEMENTED |
| Output validation | Manual inspection or generic diff | Browser observation + weighted contract/pixel/runtime comparison — IMPLEMENTED |
| Missing-element detection | Human notices omissions | Typed findings with evidence and fix directives — IMPLEMENTED (distributed across agents) |
| Iterative correction | Manual prompt-and-retry | Bounded find→repair→re-verify loop with verified rollback — IMPLEMENTED |
| Execution recovery | Restart from scratch | Checkpoints, verified rollback, cancellation, crash reconciliation, model failover — IMPLEMENTED |

---

## 7.14 Expected Outcomes

The platform is expected to:

- produce software artefacts whose components can be traced to explicit textual or visual evidence;
- make validation evidence inspectable through a dashboard and persisted event history;
- reduce manual cycles of "build, notice omission, re-prompt" through typed findings and targeted repairs;
- degrade gracefully when no provider credentials are configured, using the deterministic engine;
- keep autonomous work within explicit iteration, wall-clock, model-call, file, and concurrency budgets;
- recover from provider failures, timeouts, cancellation, and process restarts without silently reporting false success.

These are design expectations, not measured results. No comparative benchmark, accuracy figure, or performance improvement was produced in this documentation task, and none is claimed.

---

## 7.15 Applications

- **Web development:** generation of complete static sites and stack scaffolds from prompts or mockups.
- **Software application development:** adoption mode augments an existing codebase additively rather than rewriting it.
- **UI/UX implementation:** palette, density, theme, and component composition derived from screenshots.
- **Reference-based interface recreation:** SSIM and component-contract comparison drive correction toward a supplied design.
- **Automated code generation:** spec-driven renderers produce HTML/CSS/JS with progressive enhancement.
- **Code analysis:** repository profiling detects languages, frameworks, entry points, test commands, and existing components.
- **Testing and debugging:** structural, smoke, interaction, and project suites plus regex-pattern failure diagnosis.
- **Software development automation:** the orchestration, checkpointing, and event model generalise to other multi-agent engineering pipelines.

---

## 7.16 Future Enhancements

All items in this section are **PLANNED / FUTURE ENHANCEMENT** and are not implemented in the repository.

1. **Video reference analysis** — decode frames, sample scenes, and infer interaction sequences; current input accepts images only.
2. **More advanced reference understanding** — richer semantic segmentation and layout grammar beyond occupancy-profile heuristics.
3. **More specialized agents** — dedicated accessibility, security-review, and data-modelling agents.
4. **Agent-to-agent collaboration** — structured hand-off messages; current agents communicate only through shared run state and the event bus.
5. **Advanced visual similarity evaluation** — perceptual metrics beyond SSIM/palette (e.g. region-level embeddings), with calibrated thresholds.
6. **Automated browser-based functional validation** — broader interaction coverage and cross-browser runs.
7. **Improved missing-requirement detection** — a dedicated missing-piece agent with an explicit correction report artefact.
8. **More sophisticated adaptive agent selection** — let the completion policy choose arbitrary agent sets per task; capability-based assignment and prerequisites are already implemented.
9. **Multi-project support** — coordination across related workspaces and shared component libraries.
10. **Benchmarking** — controlled comparison against single-agent and fixed multi-agent baselines, with measured quality and cost.
11. **True mid-run resume and PostgreSQL backend** — replace crash finalization with checkpoint-based continuation and register a PostgreSQL persistence implementation.

---

## 7.17 Conclusion

This report documented the Adaptive Multi-Agent Development Platform as it exists in the repository. The implemented system is a stateful orchestrator coordinating fifteen capability-keyed agents around a closed loop of specification, synthesis, execution, browser observation, testing, comparison, repair, and verification. Reference-driven development is realized through measured computer vision, structured requirement extraction, and provenance-aware specification composition; reference-free development reuses the same loop with the analysis phase skipped. Model routing is a separate, explainable capability-scored decision with health tracking and failover, and is not confused with agent coordination. Validation is grounded in real runtime evidence, and completion is gated by an explicit policy plus a strict evidence predicate rather than by a model's self-report. Checkpoints, verified rollback, cancellation, and persistent run state provide recovery.

The work's principal contribution is integration: it brings reference understanding, structured specifications, specialized agents, browser-grounded validation, and iterative correction into one auditable pipeline that works with zero external credentials. The dedicated missing-piece agent, central agent lifecycle, two-level fallback and requirement-by-requirement evidence reports are now implemented. Concepts that remain narrower than their names suggest—arbitrary policy-chosen agent sets, standalone requirements-document export, video input, mid-run resumption, PostgreSQL and distributed queuing—are identified explicitly rather than claimed as complete. The architecture provides a sound base on which those enhancements can be built and evaluated.

---

### Implementation evidence — principal source files used

`README.md`; `AUDIT_REPORT.md` (historical, superseded); `helix/orchestrator/engine.py`; `helix/orchestrator/policy.py`; `helix/agents/registry.py`; `helix/agents/base.py`; `helix/agents/intelligence.py`; `helix/agents/engineering.py`; `helix/agents/quality.py`; `helix/agents/runtime.py`; `helix/schemas.py`; `helix/config.py`; `helix/synthesis/nlu.py`; `helix/synthesis/blueprint.py`; `helix/synthesis/engine.py`; `helix/synthesis/emit.py`; `helix/observe/vision.py`; `helix/observe/compare.py`; `helix/observe/browser.py`; `helix/llm/router.py`; `helix/llm/base.py`; `helix/llm/catalog.py`; `helix/llm/models.json`; `helix/llm/adapters/`; `helix/secrets.py`; `helix/checkpoints.py`; `helix/cancellation.py`; `helix/jobs.py`; `helix/persistence.py`; `helix/store.py`; `helix/governance.py`; `helix/execution/runner.py`; `helix/execution/commands.py`; `helix/workspace/fs.py`; `helix/api/app.py`; `helix/frontend/index.html`; `helix/frontend/js/`; `helix/tests/`; `helix/scripts/demo_run.py`.

### Missing implementation details to complete before claiming the corresponding feature

- No video ingestion or frame-analysis pipeline exists; do not claim video reference support.
- No code path consumes `run.plan.tasks` to select agents; do not claim dynamic agent selection.
- No distinct "Missing-Piece Analysing Agent" class is registered; describe the distributed capability instead.
- No standalone requirements-document exporter exists; describe structured run state and the Markdown verification report.
- `Orchestrator.reconcile()` finalizes non-terminal runs; it does not resume them. Do not claim resumable workflows.
- PostgreSQL and distributed job queues are interfaces/seams only; both are explicitly unavailable in this build.
