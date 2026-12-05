# Implemented Features — Verified Inventory

**Project:** Adaptive Multi-Agent Development Platform (AMASE), implemented as Helix.
**Method:** each entry below was verified by reading the named source file and tracing its execution path. No feature was inferred from design documents alone.
**Status labels:** IMPLEMENTED · PARTIALLY IMPLEMENTED · PLANNED / FUTURE ENHANCEMENT.

---

## A. Fully implemented features

### A1. Persistent orchestrator and phase machine
- **Description:** A stateful controller owns `RunState`, advances through explicit phases, enforces budgets, and arbitrates one terminal transition per run.
- **Implementation:** `helix/orchestrator/engine.py` (`Orchestrator`, `_drive`, `_plan`, `_iterate`, `_verify_and_gate`), `helix/schemas.py` (`Phase`, `RunStatus`, `RunState`).
- **Source files:** `helix/orchestrator/engine.py:74-1242`, `helix/schemas.py:465-606`.
- **Benefits:** auditable execution; cancellation wins races against completion; no stale `RUNNING` runs after restart.
- **Status:** IMPLEMENTED.

### A2. Explainable completion policy and strict completion gate
- **Description:** A pure policy function decides the next action; a separate gate refuses `COMPLETED` unless all evidence is green.
- **Implementation:** `policy.evaluate` returns one of nine decisions with reasons; `_gate_reasons` requires policy `complete`, verdict `verified`/`partial`, zero failing tests, healthy runtime, no open blocker/major; `terminal_guard.finalize` arbitrates status.
- **Source files:** `helix/orchestrator/policy.py:14-151`, `helix/orchestrator/engine.py:933-1010`, `helix/cancellation.py:223-302`.
- **Benefits:** prevents success-by-verifier-alone; every decision is explainable and testable.
- **Status:** IMPLEMENTED.

### A3. Capability-keyed agent registry
- **Description:** Fifteen agents registered by capability string; orchestrator looks up by capability, not by concrete class.
- **Implementation:** `AGENTS` dict maps capability → agent instance; `registry.get`/`describe`/`metadata`; every agent declares typed input/output contracts, dependencies and whether it mutates the workspace. An orchestration-scope guard prevents an agent from being invoked inside another run's workflow.
- **Source files:** `helix/agents/registry.py`, `helix/agents/base.py`, `helix/agents/missing_piece.py`.
- **Capabilities:** `requirements`, `reference_analysis`, `architecture`, `planning`, `repo_intelligence`, `coding`, `editing`, `debugging`, `execution`, `browser_observation`, `testing`, `visual_analysis`, `comparison`, `verification`, `missing_piece_analysis`.
- **Benefits:** adding an agent capability does not change the orchestrator; `/api/agents` exposes the registry.
- **Status:** IMPLEMENTED.

### A4. Reference image analysis with measured evidence
- **Description:** Converts a screenshot/mockup into structured component hypotheses with confidence and textual evidence.
- **Implementation:** `analyse_image` performs border-modal background estimation, foreground mask, row/column occupancy, sidebar corridor detection, band segmentation, rhythmic-row merging, chart ragged-edge scoring, k-means palette/accent, typography rhythm, and band classification. `ReferenceAnalyst` calls it, optionally refines with a vision-language model, and falls back to `h_reference`.
- **Source files:** `helix/observe/vision.py:151-350`, `helix/agents/intelligence.py:66-140`, `helix/synthesis/engine.py:117-166`, `helix/schemas.py:240-256`.
- **Benefits:** visual identity is measured and attributable; graceful degradation when no vision model is configured.
- **Status:** IMPLEMENTED (image inputs only; video not implemented).

### A5. Structured requirements, specification, and plan
- **Description:** Text requirements, reference components, and existing-project context are reconciled into typed artifacts with provenance.
- **Implementation:** `RequirementAgent` (model-backed, grammar lexicon fallback), `ArchitectAgent` (deterministic `compose_spec`), `PlannerAgent` (model-backed, deterministic `h_plan` fallback). Precedence: component union minus exclusions; reference wins visual identity; requirement wins naming/intent; adopted components reused.
- **Source files:** `helix/agents/intelligence.py:26-217`, `helix/synthesis/blueprint.py:49-160`, `helix/synthesis/nlu.py:179-361`, `helix/schemas.py:158-291`.
- **Benefits:** validation and repair operate against an explicit contract; clause-bounded negation and word-boundary stack detection prevent common interpretation errors.
- **Status:** IMPLEMENTED (as structured run state); standalone document export PARTIALLY IMPLEMENTED.

### A6. Code synthesis and adoption mode
- **Description:** Generates a complete static web project or augments an existing codebase additively.
- **Implementation:** `CoderAgent` uses a model-generated operations list or the deterministic `h_synthesize` handler; `emit.py` provides 26 component renderers, theme CSS, a CSS/JS library, region fences, and stack scaffolds (static, react-vite, node-express, fastapi). Foreign projects are augmented without rewriting their files.
- **Source files:** `helix/agents/engineering.py:47-169`, `helix/synthesis/emit.py:929-1034`, `helix/synthesis/engine.py:172-182`.
- **Benefits:** covers greenfield and brownfield tasks; generated markup carries `data-helix-component` contracts for later observation.
- **Status:** IMPLEMENTED.

### A7. Real process execution with health probes and preview
- **Description:** Starts the generated app as a supervised OS process on an allocated loopback port and proves it serves.
- **Implementation:** `RuntimeManager.ensure`, `AppProcess.start/wait_healthy/stop`, argv allowlist in `commands.validate`, scrubbed child environment, process-tree termination, and a preview reverse proxy with a sandboxed CSP.
- **Source files:** `helix/execution/runner.py:28-226`, `helix/execution/commands.py:22-285`, `helix/api/app.py:1209-1302`, `helix/secrets.py:295-317`.
- **Benefits:** runtime evidence is real; generated script cannot reach the control origin; credentials never reach child processes.
- **Status:** IMPLEMENTED.

### A8. Real-browser observation and testing
- **Description:** Loads the running app in Chromium, captures screenshots, DOM geometry, computed styles, console/network errors, overflow, WCAG contrast, and runs interaction tests.
- **Implementation:** `BrowserObserverAgent`, `TesterAgent`, `browser.observe`, `browser.interaction_tests`, `browser.responsive_probe`; governed browser slots; per-run cooperative session closure.
- **Source files:** `helix/agents/runtime.py:19-268`, `helix/observe/browser.py:24-510`.
- **Benefits:** validation uses ground truth from a rendered page rather than generated-code self-report; structural tests fall back to static source analysis with an explicit note.
- **Status:** IMPLEMENTED.

### A9. Expected-vs-actual comparison and typed findings
- **Description:** Fuses contract, pixel, and runtime channels into a weighted similarity score and actionable findings.
- **Implementation:** `ComparatorAgent` calls `compare_mod.compare` and `perceptual_similarity`; findings carry identity `(kind, component, title)`, severity, evidence, and `fix_directive`; lifecycle `open → fixing → resolved → regressed`; weights `0.45/0.20/0.12/0.23`.
- **Source files:** `helix/agents/quality.py:55-129`, `helix/observe/compare.py:45-313`, `helix/observe/vision.py:365-415`, `helix/schemas.py:380-421`.
- **Benefits:** "what is missing" becomes a specific, repairable item with evidence.
- **Status:** IMPLEMENTED.

### A10. Missing-piece analysis and corrective execution (distributed)
- **Description:** Missing components, layout/colour/hierarchy problems, console errors, accessibility issues, and test failures are detected and converted into repairs.
- **Implementation:** `ComparatorAgent` and `TesterAgent` raise findings; `DebuggerAgent` diagnoses runtime/build failures from patterns; `EditorAgent` plus `h_repair` map finding kinds to surgical edit operations (`add_component`, `remove_component`, `move_component`, `set_theme`, `fix_contrast`, `css_rule`, `harden_js`) with attempt control; blockers/majors are not laundered into `wontfix`.
- **Source files:** `helix/agents/quality.py:55-129`, `helix/agents/runtime.py:137-268`, `helix/agents/engineering.py:172-371`, `helix/synthesis/engine.py:188-361`.
- **Benefits:** requirement gaps are corrected without a full regeneration; repair attempts are bounded.
- **Status:** IMPLEMENTED. A separately registered **Missing-Piece Analysing Agent** (`capability = missing_piece_analysis`, `helix/agents/missing_piece.py`) now compares the reference and output reports requirement by requirement and returns a structured report to the Orchestrator; it never edits files.

### A11. Iterative loop with regression rollback
- **Description:** Each repair is bracketed by checkpoints; a repair that regresses the app is verified-rolled-back and re-verified.
- **Implementation:** `_iterate` captures pre/post-repair checkpoints, invokes `editing`, compares quality snapshots via `policy.regression_between`, calls `_auto_rollback`, re-runs `_run_and_observe`, and stops after `max_auto_rollbacks`.
- **Source files:** `helix/orchestrator/engine.py:711-746`, `helix/orchestrator/engine.py:802-931`, `helix/orchestrator/policy.py:29-65`.
- **Benefits:** autonomous correction cannot leave the application measurably worse.
- **Status:** IMPLEMENTED.

### A12. Capability-scored model router with health and failover
- **Description:** Each structured inference declares graded capability needs; models are ranked with policy weights, exclusions, circuit breakers, and retry/failover chains.
- **Implementation:** `POLICY_WEIGHTS` (quality/balanced/economy), EWMA reliability, `CIRCUIT_STEPS`, per-owner health buckets, `rank`, `invoke`, `exhaustion_report`, spend accounting.
- **Source files:** `helix/llm/router.py:25-416`, `helix/schemas.py:79-145`, `helix/llm/base.py:20-69`.
- **Benefits:** model choice is explainable in the UI; a provider outage degrades quality rather than killing a run.
- **Status:** IMPLEMENTED. **Distinction:** this is model selection, not agent selection.

### A13. AI provider registry and deterministic floor
- **Description:** Six provider adapters and eleven data-driven model cards; an in-process deterministic engine is always available and terminal in every failover chain.
- **Implementation:** `ProviderAdapter` contract; adapters for OpenAI, Anthropic, Google, OpenAI-compatible, Ollama, and Helix local; `models.json` capability vectors; deterministic handlers for requirements, spec, plan, reference, code, repair, and verify tasks.
- **Source files:** `helix/llm/adapters/`, `helix/llm/catalog.py`, `helix/llm/models.json`, `helix/llm/adapters/helix_local.py`, `helix/synthesis/engine.py:431-447`.
- **Benefits:** zero-credential operability and reproducible pipeline behaviour for tests.
- **Status:** IMPLEMENTED.

### A14. Bring-your-own-key credential isolation
- **Description:** Per-principal provider credentials are stored write-only, resolved per owner, never serialized to API/SSE/artifacts, and health buckets are owner-scoped.
- **Implementation:** `SecretRegistry`, `SecretRef`, value-based leak assertion, scrubbed child environments, base-URL validation against SSRF/host overwrite.
- **Source files:** `helix/secrets.py:47-317`, `helix/config.py:330-445`, `helix/api/app.py:558-655`, `helix/agents/base.py:145-194`.
- **Benefits:** one account's key cannot route another account's work or be exfiltrated via `base_url`.
- **Status:** IMPLEMENTED.

### A15. Checkpoints and verified rollback
- **Description:** Git commits or filesystem snapshots bracket modifications; restores are verified against a content manifest; adopted repositories are never hard-reset.
- **Implementation:** `CheckpointManager.checkpoint/rollback`, private git refs for adopted repos, manifest hashing, durable per-run index, `RollbackResult` verification.
- **Source files:** `helix/checkpoints.py:64-622`, `helix/workspace/git.py`, `helix/orchestrator/engine.py:511-566`.
- **Benefits:** rollback is reported successful only when content actually matches the checkpoint.
- **Status:** IMPLEMENTED.

### A16. Cooperative cancellation and crash reconciliation
- **Description:** Cancellation tokens, workspace mutation freeze, teardown hooks, deterministic terminal guard, and startup finalization of non-terminal runs.
- **Implementation:** `CancellationToken`, `MutationFreeze`, `TerminalStateGuard`, `Orchestrator.cancel/request_cancel/shutdown/reconcile`.
- **Source files:** `helix/cancellation.py:62-378`, `helix/orchestrator/engine.py:108-161`, `helix/orchestrator/engine.py:333-442`, `helix/orchestrator/engine.py:1160-1231`.
- **Benefits:** a cancelled run never reports `COMPLETED`; a restart never strands a run in `RUNNING`.
- **Status:** IMPLEMENTED (resume from mid-iteration is not implemented).

### A17. Persistent run store and event history
- **Description:** SQLite schema for projects/runs/events/artifacts with in-place migrations and a named persistence contract.
- **Implementation:** `SqlitePersistence`, `Persistence` protocol, `bus.add_sink(store.record_event)`, artifact retention sweep, ownership resolution.
- **Source files:** `helix/persistence.py:54-654`, `helix/store.py`, `helix/bus.py`.
- **Benefits:** full replayable evidence trail; zero-setup deployment.
- **Status:** IMPLEMENTED (SQLite only; PostgreSQL explicitly refused at startup).

### A18. Authenticated API, SSE, jobs, and dashboard
- **Description:** REST surface with authentication, per-resource authorization, tiered rate limits, governance, SSE streaming with tenant isolation, signed tickets, sandboxed preview, and a vanilla-JS control centre.
- **Implementation:** `api/app.py`, `identity.py`, `authz.py`, `ownership.py`, `ratelimit.py`, `governance.py`, `tickets.py`, `jobs.py`, `frontend/`.
- **Source files:** `helix/api/app.py:1-1412`, `helix/jobs.py:47-304`, `frontend/index.html`, `frontend/js/`.
- **Benefits:** real process, model, file, finding, and decision events are visible live and in history.
- **Status:** IMPLEMENTED (in-process job dispatcher only).

### A19. Workspace jail and guarded commands
- **Description:** Path containment, protected directories, extension/size caps, atomic writes with bounded backups, allowlisted argv commands with scrubbed environments.
- **Implementation:** `Workspace.resolve/write/delete`, `commands.validate/run`, `is_link` junction detection, `max_files_touched` enforcement at mutation time.
- **Source files:** `helix/workspace/fs.py:38-271`, `helix/execution/commands.py:22-285`.
- **Benefits:** generated code cannot escape its workspace or inherit host secrets.
- **Status:** IMPLEMENTED.

### A20. Automated test suite
- **Description:** 35 test files covering policy, routing, workspace, vision, synthesis, API, security, checkpoints, rollback, cancellation, BYOK, and streaming isolation.
- **Source files:** `tests/` (including `test_quality_gate.py`, `test_policy.py`, `test_router.py`, `test_vision.py`, `test_byok.py`, `test_auto_rollback.py`), `tests/conftest.py`, `pytest.ini`.
- **Benefits:** core invariants are regression-tested; tests isolate data/workspace roots unconditionally and disable browser and ambient provider keys.
- **Status:** IMPLEMENTED. The README reports **466 passed, 1 skipped**; the suite was not executed during this documentation task.

### A21. CODRA central lifecycle, evidence reports and two-level fallback
- **Description:** The Orchestrator records every agent assignment (`AgentTaskRecord`), checks task dependencies (`TaskGraph`), supports bounded retry/reassignment and bounded read-only concurrency, and stores Reference / Output / Missing-Piece analysis reports as run artifacts. The model router records explicit Level 1 same-provider and Level 2 cross-provider fallback events with failure category and outcome.
- **Source files:** `helix/orchestrator/tasks.py`, `helix/orchestrator/engine.py` (`_agent`, `assign_capability`, `dispatch_ready`, `execute_task_graph`, `_run_missing_piece`, `_store_report`, `_gate_reasons`), `helix/analysis/`, `helix/agents/missing_piece.py`, `helix/llm/router.py`, `helix/schemas.py`, `helix/api/app.py`, `frontend/js/views.js`, `frontend/index.html`.
- **Tests:** `tests/test_codra_lifecycle.py`, `tests/test_codra_reports.py`, `tests/test_codra_correction.py`, `tests/test_codra_fallback.py`, `tests/test_codra_api.py`.
- **Status:** IMPLEMENTED.

### A22. Failure recovery and evidence completeness
- **Description:** Recovery capabilities (`debugging`, `verification`, `missing_piece_analysis`) may pass a failed `execution` prerequisite only; all other prerequisites remain enforced. Failed runs produce failure-aware Output Analysis and Missing-Piece Analysis reports with explicitly unverified properties and no fabricated browser evidence. Runtime ports are reserved with bounded collision retry; transient health-probe errors are retried; mobile viewport dimensions are recorded; equivalent generated criteria are aggregated with stable IDs.
- **Source files:** `helix/orchestrator/tasks.py`, `helix/orchestrator/engine.py`, `helix/agents/engineering.py`, `helix/analysis/output_report.py`, `helix/analysis/missing_piece.py`, `helix/execution/runner.py`, `helix/schemas.py`.
- **Tests:** `tests/test_codra_reliability.py` (16 tests).
- **Status:** IMPLEMENTED (D3 physical two-process collision not staged; see `CODRA_RELIABILITY_FIX_REPORT.md`).

---

## B. Partially implemented features

| Feature | What exists | What is missing | Source evidence |
| --- | --- | --- | --- |
| Standalone Requirement Document export | Structured `requirements` dict, `ProjectSpec`, `Plan`, Markdown verification report | No single canonical "Requirement Document" file/export | `helix/agents/intelligence.py`, `helix/agents/quality.py:208-243` |
| Dedicated Missing-Piece Analysing Agent | Missing-piece capability distributed across comparator/tester/debugger/editor | No registered agent with that name; no separate correction report artefact | `helix/agents/registry.py:10-17` |
| Dynamic plan-driven agent selection | Agents registered by capability; `Plan.tasks` carry capability keys | No code consumes `run.plan.tasks` to dispatch agents; orchestrator calls a fixed phase sequence | `helix/orchestrator/engine.py:761-931`, `helix/agents/intelligence.py:190-217` |
| Resumable workflows | `reconcile()` finalizes non-terminal runs; job seam accepts run id only | No continuation from a checkpoint mid-iteration | `helix/orchestrator/engine.py:108-161`, `helix/jobs.py:248-292` |
| PostgreSQL persistence | `Persistence` protocol and backend registry | PostgreSQL backend refused at startup; SQLite only | `helix/persistence.py:615-648`, `helix/config.py:249-273` |
| Distributed job queue | `JobDispatcher`/`JobWorker` seam and run-id unit of work | Only `InlineDispatcher` ships | `helix/jobs.py:127-304` |
| Video reference analysis | Image upload and analysis fully implemented | No video decode, frame sampling, or interaction inference | `helix/api/app.py:88`, `helix/api/app.py:924-962`, `helix/observe/vision.py` |

---

## C. Planned / future enhancements

No implementation evidence was found for: video scene/interaction understanding; agent-to-agent negotiation; advanced visual similarity metrics beyond SSIM/palette; a dedicated missing-requirement agent; broader browser-based functional validation; multi-project coordination; benchmarking against single-agent and fixed multi-agent baselines; mid-run resume; PostgreSQL backend; distributed queue deployment.

---

## D. Important distinctions to preserve when presenting this project

1. **Model selection ≠ agent selection.** `helix/llm/router.py` chooses a model; `helix/orchestrator/engine.py` chooses the next agent/phase.
2. **Checkpointing ≠ validation.** `helix/checkpoints.py` preserves/restores state; `helix/observe/compare.py` and `helix/orchestrator/policy.py` judge quality.
3. **Failover ≠ missing-piece analysis.** Failover handles provider errors; findings handle requirement gaps.
4. **Mode A vs Mode B is decided by reference presence**, while the API `mode` field (`autonomous`/`supervised`) controls human approval checkpoints.
5. **The deterministic engine is a real inference backend**, not a mock: grammar parsing, CV analysis, and spec-driven synthesis, used when no credentials are configured and as terminal failover.
