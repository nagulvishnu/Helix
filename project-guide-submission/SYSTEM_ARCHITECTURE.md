# System Architecture

**Project:** Adaptive Multi-Agent Development Platform (AMASE) — implemented as Helix.
This document presents the overall architecture diagram and a layer-by-layer explanation grounded in the actual source tree. Status labels match the other documents: `[I]` IMPLEMENTED, `[P]` PARTIALLY IMPLEMENTED, `[F]` PLANNED / FUTURE ENHANCEMENT.

---

## Overall architecture diagram

```mermaid
flowchart TD
    subgraph UI["User Interaction Layer"]
        FE["Control centre dashboard I"]
    end
    subgraph APIL["API and Presentation Layer"]
        API["FastAPI REST SSE preview proxy I"]
        SEC["Identity authz tickets rate limits governance I"]
    end
    subgraph IN["Input and Reference Processing"]
        UP["Upload validation artifacts I"]
    end
    subgraph REF["Reference Analysing Layer"]
        RA["Reference Analyst agent I"]
        CV["Computer vision CV measurement I"]
    end
    subgraph REQ["Requirement Document Generation"]
        RE["Requirement agent I"]
        AR["Architect agent spec composition I"]
        PL["Planning agent I"]
    end
    subgraph ORCHL["Orchestrator Layer"]
        OR["Engine phase machine I"]
        PO["Policy and completion gate I"]
    end
    subgraph AGENTL["Specialized Development Agents"]
        AG["15 capability keyed agents I"]
    end
    subgraph INFRA["Execution and Model Infrastructure"]
        EX["Runtime runner guarded commands I"]
        LLM["Model router scoring health failover I"]
        ADP["Provider adapters including deterministic engine I"]
    end
    subgraph VAL["Output Validation"]
        BR["Browser observation Playwright I"]
        CMP["Comparator findings and scoring I"]
        TS["Tester structural interaction project I"]
    end
    subgraph CORR["Missing Piece Analysis and Correction"]
        ED["Editor and debugger agents I"]
        MPA["Dedicated missing piece agent I"]
    end
    subgraph PERS["Persistence and Recovery"]
        ST["SQLite store events artifacts I"]
        CK["Checkpoints cancellation verified rollback I"]
    end

    FE --> API
    API --> SEC
    API --> UP
    UP --> RA
    RA --> CV
    CV --> RE
    RA --> RE
    RE --> AR
    AR --> PL
    PL --> OR
    OR --> PO
    OR --> AG
    AG --> EX
    AG --> LLM
    LLM --> ADP
    AG --> BR
    AG --> TS
    BR --> CMP
    TS --> CMP
    CMP --> PO
    PO --> ED
    ED --> CK
    ED --> ST
    AG --> ST
    CK --> ST
    ST --> API
    CMP --> MPA
```

---

## Layer-by-layer explanation

### 1. User Interaction Layer `[I]`
The dashboard (`frontend/index.html`, `frontend/js/`) is plain HTML/CSS/JavaScript. It provides project and run lists, a phase pipeline, inspector tabs, a live preview iframe, provider/model settings, and a new-build dialog with optional image attachments, mode selection (`autonomous`/`supervised`), and a maximum-iteration setting. Live progress is delivered over Server-Sent Events. The preview iframe is sandboxed (`allow-scripts` only) and receives a restricted CSP, so generated script cannot reach the control plane.

### 2. Input and Reference Processing Layer `[I]`
`helix/api/app.py` implements `POST /api/projects/{project_id}/runs` as a multipart endpoint. It checks declared media type, filename extension, and magic bytes, enforces per-file and per-request limits, meters upload bytes separately from run creation, and stores accepted images through `store.put_artifact` with a server-minted id. **Image references only** are supported; there is no video ingestion path `[F]`.

### 3. Reference Analysing Agent Layer `[I]`
`ReferenceAnalyst` (`helix/agents/intelligence.py`) reads stored artifacts and calls `helix/observe/vision.py::analyse_image`. The CV pipeline measures background mode, a k-means palette and accent, occupancy profiles, a sidebar corridor, content bands, repeating row rhythm, ragged top edges for charts, equal-width blocks for cards, and typographic rhythm. Each hypothesis carries a confidence and an evidence string. A vision-capable model may refine the result; on any failure the deterministic `h_reference` handler maps CV features to components. `VisualAnalyst` applies the same measurement to rendered screenshots.

### 4. Requirement Document Generation Layer `[I]` / export `[P]`
`RequirementAgent` extracts a structured requirement dictionary using a model or the grammar lexicon in `synthesis/nlu.py`. `ArchitectAgent` composes a Pydantic `ProjectSpec` via `blueprint.compose_spec`, with explicit precedence: component union minus exclusions; reference owns visual identity; text owns naming and intent; existing components are reused. `PlannerAgent` emits a `Plan` with capability-tagged tasks, risks, and acceptance criteria. These artefacts live in `RunState` (and `helix.project.json` in the workspace); a Markdown verification report is generated at the end. A single standalone "Requirement Document" export does not exist `[P]`.

### 5. Orchestrator Layer `[I]`
`helix/orchestrator/engine.py` is a persistent state machine, not a prompt chain. It:
- admits a run through governance before writing any state, and releases that admission if setup fails;
- dispatches work through a job seam (`helix/jobs.py`);
- serialises runs per project to avoid interleaved writes;
- calls agents through a single `_agent` helper with cancellation checks and a hard timeout;
- merges findings with stable identity and regression detection;
- executes the phase sequence and the iterative correction loop;
- verifies, applies the completion gate, and finalizes through a deterministic terminal guard;
- supports cancellation, teardown, graceful shutdown, and crash reconciliation.

`helix/orchestrator/policy.py` supplies a pure decision function with nine decision types and explicit quality thresholds (`QUALITY_TARGET = 0.85`, `MIN_IMPROVEMENT = 0.015`). The completion gate requires all green signals, independent of the verifier's self-report.

### 6. Specialized Development Agent Layer `[I]`
Fourteen agents registered in `helix/agents/registry.py`:

| Group | Capabilities |
| --- | --- |
| Intelligence | `requirements`, `reference_analysis`, `architecture`, `planning` |
| Engineering | `repo_intelligence`, `coding`, `editing`, `debugging` |
| Runtime | `execution`, `browser_observation`, `testing` |
| Quality | `visual_analysis`, `comparison`, `verification` |

Agents declare a `CapabilityRequest` when they need a model; `invoke_model` applies governance, rate limits, routing, failover, and structured-output validation. Deterministic agents return measured results directly. Assignment is now capability-based and dependency-aware (`orchestrator/tasks.py`), centrally recorded on `RunState.agent_tasks`, with retry/reassignment and bounded read-only concurrency. The main phase order stays deterministic where file conflicts are possible `[I]`.

### 7. Execution and Model Infrastructure Layer `[I]`
- **Jobs:** `helix/jobs.py` defines dispatcher/worker interfaces and an in-process dispatcher; distributed queue is a seam only `[F]`.
- **Processes:** `helix/execution/runner.py` allocates loopback ports, starts apps with scrubbed environments, probes health (only 2xx/3xx count), and kills the process tree on stop or cancel.
- **Commands:** `helix/execution/commands.py` parses argv with `shlex`, checks an allowlist, refuses path-form binaries unless trusted, disables shells by default, and enforces timeouts and cancellation.
- **Models:** `helix/llm/router.py` scores models from `models.json` by capability fit, reliability, cost, latency, and context, with per-owner health, circuit breakers, retries, failover, spend caps, and human-readable exhaustion reports. Six adapters exist, including the deterministic engine which guarantees progress with zero credentials.

### 8. Output Validation Layer `[I]`
`BrowserObserverAgent` captures desktop and mobile screenshots, component geometry, computed styles, console errors, failed requests, load time, horizontal overflow, broken images, unlabelled inputs, and alpha-composited WCAG contrast offenders. `TesterAgent` runs structural contract tests (DOM or explicit static fallback), smoke tests, feature-driven interaction tests, and the project's own test suite. `ComparatorAgent` fuses contract, pixel (SSIM + palette distance), and runtime channels into a weighted score (`0.45` structural, `0.20` layout, `0.12` palette, `0.23` content) and typed findings with fix directives.

### 9. Missing-Piece Analysis and Correction Layer `[I]`
A dedicated `MissingPieceAnalysingAgent` (`missing_piece_analysis`) compares the Reference Analysis Report, the Generated Output Analysis Report and the original requirements requirement by requirement, assigning `SATISFIED`, `PARTIALLY_SATISFIED`, `MISSING`, `INCORRECT` or `UNVERIFIABLE` with evidence and correction recommendations. Findings are tracked as `open`, `fixing`, `resolved`, `wontfix`, and `regressed`; the Orchestrator converts unresolved verdicts into targeted `CorrectionAssignment` records for `EditorAgent`/`DebuggerAgent`. Repairs are surgical, bounded by attempt limits and verified by fresh observation.

### 10. Persistence and Recovery Layer `[I]`
`helix/persistence.py` defines a storage contract and a SQLite implementation with WAL, named transaction boundaries, and in-place migrations. `helix/store.py` wraps it for projects, runs, events, artifacts, and retention sweeps. `helix/checkpoints.py` creates git commits or filesystem snapshots, verifies restores against content manifests, and protects adopted repositories. `helix/cancellation.py` provides tokens, mutation freeze, and terminal-state arbitration. `Orchestrator.reconcile()` finalizes runs left non-terminal at startup; mid-run resume is not implemented `[F]`.

### 11. Presentation and Cross-Cutting Services `[I]`
`helix/api/app.py` supplies REST routes, SSE, artifact serving, tickets, and the preview proxy. Cross-cutting services are `identity.py` (local/token/OIDC), `authz.py` and `ownership.py` (permissions and resource lineage, 404 instead of 403), `tickets.py` (short-lived signed read scopes), `ratelimit.py` (eight independent token buckets), `governance.py` (per-principal concurrency, iteration, browser, model-call, upload, spend ceilings), `health.py` (liveness/readiness/draining), and `observability.py` (request ids, structured logs, redaction).

---

## Data flow summary

1. Request and optional image → validated → stored as run + artifacts.
2. Run state → orchestrator → repo/reference/requirement/spec/plan agents → structured run state.
3. Spec → coding agent → jailed workspace files → supervised runtime process.
4. Runtime → Playwright observation → findings via comparator/tester → policy decision.
5. Policy `iterate` → editing agent → checkpointed repair → re-execute → re-observe (loop).
6. Policy `complete` or stop → verification → completion gate → terminal status → Markdown report.
7. All steps → event bus → SSE dashboard and SQLite event history.

## Key architectural decisions

- **Orchestrator is not a model selector.** Agent coordination and model routing are separate modules with separate responsibilities.
- **Evidence over assertion.** Completion requires measured runtime, test, and comparison evidence, not a model's claim.
- **Degradation over failure.** A deterministic engine, filesystem snapshot fallback, and per-agent error containment keep the loop running when optional components are unavailable.
- **Explicit budgets and arbitration.** Iteration, wall-clock, model-call, file, concurrency, and spend limits are enforced at defined checkpoints; terminal state is arbitrated once per run.
- **Tenant isolation.** Credentials, events, artifacts, and previews are resolved per principal, with value-based leak checks on outbound events.

## Known architectural limits

- Image references only; no video pipeline `[F]`.
- Arbitrary policy-chosen agent sets are not implemented `[P]`; capability assignment and dependencies are.
- No standalone requirements-document export `[P]`; structured reference analysis reports are implemented.
- Crash reconciliation finalizes rather than resumes `[P]`.
- SQLite and in-process dispatcher only; governance, cancellation, and the event bus are process-local `[P]/[F]`.
- No benchmark study was performed; no measured accuracy or performance superiority is claimed.
