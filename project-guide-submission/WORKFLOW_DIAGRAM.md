# Workflow Diagrams

Three diagrams follow: (A) reference-driven development, (B) reference-free development, and (C) overall system architecture. All are `flowchart TD`. Solid arrows denote implemented paths; dotted arrows denote planned components or planned links.

**Status key:** `[I]` IMPLEMENTED · `[P]` PARTIALLY IMPLEMENTED · `[F]` PLANNED / FUTURE ENHANCEMENT.

---

## Diagram A — Reference-Driven Development

```mermaid
flowchart TD
    A["User prompt plus reference image"] --> B["Run creation and reference artifact storage I"]
    B --> C["Reference Analysing Agent CV plus optional vision model I"]
    C --> D["ReferenceSpec components palette regions evidence I"]
    D --> E["Requirement Agent structured requirement set I"]
    E --> F["Architect Agent ProjectSpec with provenance I"]
    F --> G["Planning Agent plan tasks acceptance criteria I"]
    G --> H["Orchestrator Layer capability keyed coordination I"]
    H --> I["Repo Reading Planning Coding and other registered agents I"]
    I --> J["Development execution files written I"]
    J --> K["Runtime start browser observation tests I"]
    K --> L["Generated output with measured evidence I"]
    L --> M["Requirement comparison spec plus reference I"]
    M --> N{"Policy decision I"}
    N -->|"requirements satisfied"| O["Verified final output and report I"]
    N -->|"budget exhausted"| P["Stop with recorded reason I"]
    N -->|"correction needed"| Q["Findings raised comparator tester debugger I"]
    Q --> R["Missing-Piece Analysis Report typed findings with fix directives I"]
    R --> S["Orchestrator corrective agent selection I"]
    S --> T["Editor Agent targeted surgical repairs I"]
    T --> U["Re-execution and re-verification I"]
    U --> M
    R --> V["Dedicated Missing-Piece Analysing Agent I"]
```

### Explanation of major blocks

| Block | Explanation | Status |
| --- | --- | --- |
| User prompt plus reference image | The user supplies intent in text and a screenshot or mockup. The control centre uploads PNG, JPEG, WebP, or GIF files. Video input is not accepted. | `[I]` images; `[F]` video |
| Run creation and reference artifact storage | The API validates content type, extension, magic bytes, size, and count, then stores the image as an artifact linked to the run. | `[I]` |
| Reference Analysing Agent | Computer-vision routines measure background mode, palette, accent, layout corridors, bands, and component signatures. A vision-capable model may refine the hypotheses; a deterministic handler is the fallback. | `[I]` |
| ReferenceSpec | The analysis result records dimensions, palette, accent, layout, regions, component hypotheses with confidence and evidence, typography, and density. | `[I]` |
| Requirement Agent | Converts text and reference component names into a structured requirement set: domain, components, exclusions, features, entities, theme, constraints, acceptance criteria, and ambiguities. | `[I]` |
| Architect Agent | Reconciles requirements, reference, and any existing project into a `ProjectSpec`. It records where each component came from and attaches evidence, so validation can check a contract rather than a guess. | `[I]` |
| Planning Agent | Produces a goal, strategy, capability-tagged tasks, risks, and acceptance criteria. These tasks are recorded but are not executed as a dynamic schedule. | `[I]` output; `[P]` dynamic use |
| Orchestrator Layer | Owns run state, advances phases, enforces budgets, dispatches agents, handles cancellation, and arbitrates the final status. | `[I]` |
| Repo Reading, Planning, Coding and other agents | Fifteen agents are registered by capability. The orchestrator assigns them by capability with prerequisite checks and a deterministic default phase order: repo intelligence, reference analysis, requirements, architecture, planning, coding, editing, execution, browser observation, visual analysis, testing, comparison, missing-piece analysis, verification, and debugging on failure. | `[I]` |
| Development execution | The coding agent writes files through a jailed workspace, or augments an adopted project additively. Every mutation produces a diff record. | `[I]` |
| Runtime and observation | The application is started as a supervised process, then loaded in Chromium at desktop and mobile; screenshots, DOM geometry, styles, console errors, and accessibility measurements are captured. | `[I]` |
| Generated output with evidence | The artefact is not just source code: it is accompanied by runtime, screenshot, test, and comparison evidence stored on the run. | `[I]` |
| Requirement comparison | Contract presence/geometry/ordering, SSIM and palette similarity, and runtime signals are fused into a weighted similarity score and typed findings. | `[I]` |
| Policy decision | A pure function chooses `complete`, `iterate`, `checkpoint`, `stop_budget`, `stop_no_progress`, `stop_unfixable`, `stop_regression`, `stop_rollback_failed`, or `fail`, always with a reason. | `[I]` |
| Findings raised | Missing components, layout drift, colour mismatch, console errors, accessibility issues, responsive overflow, and test failures become findings with evidence and fix directives. | `[I]` |
| Missing-Piece Analysis Report | A dedicated registered agent produces a requirement-by-requirement report with stable assessment IDs, statuses, evidence and correction recommendations; it is stored as an artifact. | `[I]` |
| Orchestrator corrective selection | On correction, the orchestrator dispatches the editing agent and, for runtime failures, the debugging agent. It is not selecting from a dynamic plan task list. | `[I]` |
| Editor Agent repairs | Findings are mapped to surgical operations such as adding or moving a component, setting a theme token, lifting contrast, appending a CSS rule, or hardening JavaScript. Attempts are bounded. | `[I]` |
| Re-execution and re-verification | A repair is checkpointed, the app is restarted and re-observed, and a regression triggers a verified rollback. The loop returns to comparison until the policy stops it. | `[I]` |
| Verified final output | The completion gate requires policy `complete`, a positive verifier verdict, zero failing tests, a healthy runtime, and no open blocker or major finding. Otherwise the run is `FAILED` with reasons. | `[I]` |
| Stop with recorded reason | Budget or policy stop conditions end the run and persist the explanation. | `[I]` |

---

## Diagram B — Reference-Free Development

```mermaid
flowchart TD
    A["User prompt only"] --> B["Run creation without references I"]
    B --> C["Orchestrator task understanding I"]
    C --> D["Repo Reading Agent workspace profile I"]
    D --> E["Requirement Architecture and Planning agents I"]
    E --> F["Fixed phase sequence coordination P"]
    F --> G["Coding Execution Browser Testing Comparison agents I"]
    G --> H["Output with runtime and test evidence I"]
    H --> I["Validation against specification I"]
    I --> J{"Findings open I"}
    J -->|"yes and budget remains"| K["Editor Agent repairs and re-verification I"]
    K --> G
    J -->|"no"| L["Verification and final delivery I"]
    F -.-> M["Dynamic capability based agent dispatch F"]
```

### Explanation of major blocks

| Block | Explanation | Status |
| --- | --- | --- |
| User prompt only | No image or video is supplied. Intent is expressed entirely in text. | `[I]` |
| Run creation without references | The run is created with an empty reference list; no upload analysis occurs. | `[I]` |
| Orchestrator task understanding | The orchestrator begins its phase machine with intake and workspace profiling. | `[I]` |
| Repo Reading Agent | Profiles languages, frameworks, entry points, test commands, and existing components; adopted projects trigger additive augmentation. | `[I]` |
| Requirement, Architecture, Planning agents | The specification is derived from prompt text and repository context alone. Grammar-based NLU and domain presets provide a deterministic fallback. | `[I]` |
| Fixed phase sequence coordination | Agents are invoked in the orchestrator's defined order. The plan's capability-tagged tasks are produced but are not used to dispatch agents. | `[P]` |
| Coding, Execution, Browser, Testing, Comparison agents | The same engineering loop runs; comparison uses the specification and browser evidence rather than pixel similarity to a reference. | `[I]` |
| Output with evidence | The output includes runtime health, screenshots, test reports, and comparison reports. | `[I]` |
| Validation against specification | Structural and runtime checks determine whether the generated application satisfies the specification's components and acceptance criteria. | `[I]` |
| Findings and correction loop | If findings remain and budget allows, the editor repairs them and the application is re-verified. This is the same correction mechanism as Diagram A. | `[I]` |
| Verification and final delivery | Verification produces a Markdown evidence report; the completion gate decides `COMPLETED` or `FAILED`. | `[I]` |
| Capability-based assignment | Agents are selected by capability with dependency checks and centrally recorded lifecycle; arbitrary policy-chosen agent sets remain a future enhancement. | `[I]` / `[F]` policy choice |

---

## Diagram C — Overall System Architecture

```mermaid
flowchart TD
    U["User or project guide"] --> FE["Frontend control centre dashboard I"]
    FE --> API["FastAPI REST SSE preview proxy I"]
    API --> SEC["Identity Authorization Tickets Rate limits Governance I"]
    API --> ORCH["Orchestrator phase machine policy terminal guard I"]
    ORCH --> REG["Agent registry 15 capabilities I"]
    REG --> AG["Specialized development and quality agents I"]
    AG --> SYN["Synthesis NLU blueprint emitters deterministic handlers I"]
    AG --> OBS["Observation Playwright vision comparator I"]
    AG --> EXE["Execution runner guarded commands I"]
    AG --> LLM["Model router scoring health circuit breakers failover I"]
    LLM --> ADP["Provider adapters cloud compatible local deterministic I"]
    ORCH --> CK["Checkpoints cancellation verified rollback I"]
    ORCH --> ST["Persistence SQLite store event history artifacts I"]
    OBS --> ST
    EXE --> ST
    REG --> ST
    ST --> API
    CK -.-> RS["Mid-run resume from checkpoint F"]
    ADP -.-> DB["Distributed job queue and PostgreSQL backend F"]
```

### Explanation of major blocks

| Block | Explanation | Status |
| --- | --- | --- |
| User or project guide | The human who submits requests, approves checkpoints in supervised mode, and inspects evidence. | `[I]` |
| Frontend control centre | A vanilla-JavaScript dashboard with project/run lists, phase pipeline, eight inspector tabs, live sandboxed preview, provider settings, and a routing simulator. | `[I]` |
| FastAPI REST, SSE, preview proxy | Authenticated HTTP surface; Server-Sent Events stream every run event; the preview proxy serves the running app into a sandboxed iframe. | `[I]` |
| Identity, Authorization, Tickets, Rate limits, Governance | Local/token/OIDC authentication, per-resource ownership checks rendered as 404, short-lived signed read tickets, eight rate tiers, and per-principal concurrency and spend ceilings. | `[I]` |
| Orchestrator | The central controller. It owns run state, calls agents, applies budgets, evaluates policy, gates completion, and arbitrates terminal state. | `[I]` |
| Agent registry | Maps capability strings to agent instances so orchestration does not depend on concrete classes. | `[I]` |
| Specialized agents | Intelligence, engineering, runtime, and quality agents perform the actual work and return structured results. | `[I]` |
| Synthesis | Grammar/lexicon requirement understanding, specification composition, component renderers, CSS/JS libraries, stack scaffolds, and deterministic handlers for every routed task. | `[I]` |
| Observation | Computer vision for reference and screenshot measurement; Playwright for browser evidence; comparator for weighted findings. | `[I]` |
| Execution | Supervised process startup, health probing, process-tree termination, and allowlisted argv command execution with scrubbed environments. | `[I]` |
| Model router | Independent of agent coordination; ranks models by capability fit, reliability, cost, latency, and context with exclusions, circuit breakers, retries, and failover. | `[I]` |
| Provider adapters | OpenAI, Anthropic, Google, OpenAI-compatible, Ollama, and the always-available deterministic engine. | `[I]` |
| Checkpoints, cancellation, rollback | Restorable git/filesystem points with manifest verification; cooperative cancellation with mutation freeze; automatic rollback on measured regression. | `[I]` |
| Persistence | SQLite store for projects, runs, events, and artifacts, with in-place migrations and a backend interface. | `[I]` SQLite only |
| Mid-run resume | A future enhancement would continue from a checkpoint; the current reconciliation finalizes interrupted runs instead. | `[F]` |
| Distributed queue / PostgreSQL | Seams exist, but this build ships only the in-process dispatcher and SQLite backend. | `[F]` |




