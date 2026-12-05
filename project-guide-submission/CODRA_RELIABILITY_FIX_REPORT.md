# CODRA — Reliability Fix Implementation Report

**Date:** 2026-12-03
**Scope:** fixes for audit defects D1, D2, D3, D5 and D4; no architectural redesign, no removal of existing functionality, no security or completion-gate weakening.
**Verification:** 506 backend tests pass, 1 skipped; 11 frontend tests pass. Integration scenarios A (healthy) and B (runtime failure) executed with a real reference image and the deterministic engine.

---

## 1. Root cause of each defect

| Defect | Root cause |
| --- | --- |
| **D1** | `TaskGraph.prerequisites_met()` treated `execution` as a critical prerequisite for *every* downstream capability. Debugging and verification were therefore blocked by the very failure they exist to diagnose/record. |
| **D2** | `Orchestrator._run_and_observe()` returned immediately when the execution agent failed, before the Output Analysis Report build; `_iterate()` then skipped `missing_piece_analysis` on the same branch. No failure evidence was persisted. |
| **D3** | `free_port()` bound and immediately released a socket (TOCTOU race); `wait_healthy()` could report a transient `RemoteProtocolError` as the final verdict; a stale listener on the chosen port caused immediate failure. |
| **D5** | `build_output_report()` populated `viewports` with a desktop entry only; the mobile screenshot/responsive result had no structured dimensions. |
| **D4** | Every generated acceptance criterion became its own `UNVERIFIABLE` assessment, producing many semantically identical rows. |

## 2. Files modified

- `helix/orchestrator/tasks.py` — explicit recovery dependency semantics, `prerequisite_status()`, `blocked` as a terminal ledger state.
- `helix/orchestrator/engine.py` — recovery-aware dispatch, structured failure diagnostics, failure-aware report persistence, failure-path missing-piece invocation and honest policy decision.
- `helix/agents/engineering.py` — `DebuggerAgent` consumes and returns structured runtime evidence.
- `helix/analysis/output_report.py` — failure-aware report builder, mobile viewport metadata, explicit unverified list.
- `helix/analysis/missing_piece.py` — duplicate-criterion aggregation with traceability.
- `helix/schemas.py` — backward-compatible fields: `OutputAnalysisReport.failure`, `MissingPieceReport.original_requirement_count`, `aggregated_requirement_count`, `aggregated_requirement_ids`.
- `helix/execution/runner.py` — `reserve_port()`, `MAX_PORT_ATTEMPTS`, transient probe retry/backoff, address-in-use detection, bounded collision retry.
- `README.md`, `project-guide-submission/CODRA_VERIFICATION_REPORT.md`, `project-guide-submission/IMPLEMENTED_FEATURES.md` — documentation.

## 3. Exact behavioural changes

1. **Recovery prerequisites:** `RECOVERY_BYPASS` declares that `debugging`, `verification` and `missing_piece_analysis` may pass a failed `execution` prerequisite only. All other prerequisites still apply; ordinary agents remain blocked. Blocked tasks are recorded as `status='blocked'` with a reason, distinct from `failed` and `skipped`.
2. **Failure diagnostics:** `debugging` now receives `runtime_error`, `runtime_status`, `log_tail`, `artifacts` and an evidence string, and returns `data` with diagnoses, evidence and runtime payload.
3. **Failure evidence:** a failed runtime builds an Output Analysis Report with `health='unhealthy'`, the execution error, process/log/artifact evidence and an explicit list of unobservable properties. No screenshots, geometry, styles or console results are fabricated. The Missing-Piece agent then produces a report where all requirements are `UNVERIFIABLE` (or `INCORRECT` for the runtime blocker), persisted as artifacts and published through `output.report_ready` / `missing_piece.ready`.
4. **Honest terminal decision:** the failure path sets `last_policy_decision='fail'` with the actual runtime error; the existing completion gate records `policy=fail`, `verdict=failed`, `runtime=unhealthy`, blockers and unresolved critical requirements.
5. **Ports/probes:** ports are reserved via a still-open socket, closed immediately before child launch; address-in-use is detected from process logs/probe detail and retried up to 8 times with distinct ports. Transient httpx connection errors are retried with bounded exponential backoff inside the existing 25 s startup timeout; the final reason distinguishes transient errors, HTTP status and process exit.
6. **Viewport metadata:** mobile width/height come from `observe.browser.VIEWPORTS` only when a mobile probe/artifact exists; otherwise no mobile entry is created.
7. **Aggregation:** only semantically identical generated `criterion` requirements (normalised lowercase/whitespace) are collapsed; original and aggregated counts plus all original IDs are recorded, and the verdict stays `UNVERIFIABLE`.

## 4. Tests added

`tests/test_codra_reliability.py` (16 tests):

- D1: failed execution does not block debugging/verification; failure stays in ledger; recovery bypasses only execution; ordinary agents remain blocked and marked `blocked`; debugging receives structured evidence.
- D2: runtime failure produces failure-aware output + missing-piece reports with no fabricated evidence; API retrieval honours ownership.
- D3: port reservation collision/release; bounded retry on address-in-use; transient probe errors retried; process termination cleans up.
- D5: desktop dimensions preserved; mobile dimensions present when probed; no fabricated mobile metadata.
- D4: equivalent criteria aggregated with stable IDs; independent requirements separate; `UNVERIFIABLE` preserved.

## 5. Existing tests passed

Full suite: **506 passed, 1 skipped** (the known Windows symlink-privilege skip). Frontend: **11 passed**. Targeted security/BYOK/rollback/integration suites all pass.

## 6. Healthy execution results (Scenario A — actual execution)

Reference image → Reference Analysis (32 requirements) → Requirements → Architecture → Planning → Coding → Execution (healthy, HTTP 200) → Browser Observation → Output Analysis → Missing-Piece Analysis → Editing → fresh Observation → second Output/Missing-Piece report → Verification.

- 20 agent tasks, all `succeeded`; coding executed once.
- Output report: desktop **1440×900** and mobile **390×844** viewports, 2 screenshot artifacts, healthy runtime.
- Two Missing-Piece reports; gate refused completion because 2 findings remained open with a 2-iteration budget (`policy=stop_budget`, `verdict=failed`) — the same honest refusal as before the fix.
- No existing functionality regressed.

## 7. Runtime-failure execution results (Scenario B — actual execution)

Same reference and pipeline, with a simulated execution failure (port collision) injected **in the verification driver only**.

- Agent tasks: `execution` **failed** (1 attempt, 1 retry), `debugging` **succeeded** twice, `missing_piece_analysis` **succeeded** twice, `verification` **succeeded** with `verdict='failed'`.
- Failure-aware Output Analysis Report: `health=unhealthy`, execution error and log evidence, **0 screenshots, 0 components, 0 styles, 0 console/network errors**, explicit unverified list.
- Missing-Piece reports: 32 `UNVERIFIABLE` + 1 `INCORRECT` runtime blocker; no requirement falsely satisfied.
- Terminal decision: `policy=fail`, reason `Application never became healthy: simulated port collision: address already in use`; gate reasons include `policy=fail`, `verdict=failed`, `runtime=unhealthy`, `open_blockers=2`, `unresolved_critical_requirements=1`.

## 8. Report-generation results

Reports are stored as artifacts (`reference`, `output`, `missing_piece`) and indexed by iteration; `/api/runs/{id}/reports`, `/reports/{kind}`, `/agents`, `/corrections`, `/routing` return actual stored state with ownership checks. Failure reports are reachable through the same endpoints (verified in a dedicated regression test with admin and non-admin tokens).

## 9. Security and resource checks

- No provider credential configured; no paid call made; no secret printed.
- Local loopback bind, auth/authorization and value-based leak checks unchanged.
- One browser worker per observation; Scenario A took 32.9 s for 2 iterations, Scenario B 8.4 s with no browser session. No orphaned Chromium/`http.server` processes or listening sockets remained after shutdown.
- Port retry bounded to 8 attempts; health retries bounded by the existing 25 s startup timeout; no unbounded loops added.

## 10. Remaining limitations

- D4 aggregation did not trigger in the two integration runs because their generated criteria were not exact duplicates; it is demonstrated by the dedicated unit tests.
- Live provider fallback/auth/quota verification remains blocked (no configured credential); all provider results here are mocked or deterministic-engine results.
- Real port collision was simulated through a failing execution agent and exercised at unit level via `AppProcess` monkeypatching; a physical two-process collision was not staged on the laptop.
- Video references remain unsupported; mid-run resume, PostgreSQL and a distributed queue remain future enhancements.
- CODRA still ends with `FAILED` when a 2-iteration budget cannot resolve visual divergence — this is an honest evidence-based decision, not a defect.
