# CODRA — Post-Implementation End-to-End Verification and Reliability Audit

**Audit date:** 2026-12-03
**Scope:** real execution of the existing repository after the CODRA evolution; no source code was modified for verification.
**Verdict summary:** The original audit (sections 1–13) found the healthy path working and a confirmed failure-path defect. **Post-fix verification (section 14) confirms D1, D2, D4 and D5 are fixed and D3 is improved with bounded collision retry.** Live provider verification remains blocked because no credential is configured.

**Status key**

| Status | Meaning |
| --- | --- |
| **PASS** | Directly verified by execution or inspection of produced artefacts. |
| **FAIL** | Directly disproved by execution. |
| **PARTIAL** | Only part of the claimed behaviour was verified. |
| **BLOCKED** | Verification could not be performed without violating the stated constraints. |

---

## 1. Environment and test configuration

| Item | Observed value |
| --- | --- |
| Host | Windows laptop, 16 GB RAM, RTX 3050 Laptop GPU (as specified) |
| Python | 3.13.7 |
| Control plane | `HELIX_HOST=127.0.0.1`, port 8080, auth mode `local` (loopback only) |
| Persistence | SQLite (`sqlite:///…/helix.db`), in-place migrations |
| Routing policy | `balanced`; 11 model cards, 6 provider adapters |
| Budgets | 6 iterations, 900 s wall-clock, 160 model calls, 400 files; governance 3 concurrent runs, 10 iterations max, $5/day |
| Browser | Playwright Chromium 153.0.8010.12 ready (`browser.available()` probe) |
| Shell | `HELIX_ALLOW_SHELL=0` (disabled) |
| Credentials | **None configured**: all six providers report `configured=False`, no provider API keys in environment |
| Isolation | End-to-end run used temporary `HELIX_DATA_DIR` / `HELIX_WORKSPACES_DIR`; one run, `max_iterations=2`, browser enabled |
| Reference | `tests/fixtures/reference_dashboard.png` (1440×900, 74,907 bytes) |
| Test suite | `pytest -ra`: 490 passed, 1 skipped; frontend `node --test`: 11 passed |

No paid or live provider call was made. No credential value was printed, logged, or written to a report.

---

## 2. Agent orchestration results

| Verification | Status | Evidence |
| --- | --- | --- |
| All 15 agents registered | **PASS** | Runtime `len(registry.AGENTS) == 15`; capabilities: `architecture`, `browser_observation`, `coding`, `comparison`, `debugging`, `editing`, `execution`, `missing_piece_analysis`, `planning`, `reference_analysis`, `repo_intelligence`, `requirements`, `testing`, `verification`, `visual_analysis`. |
| Registry metadata discoverable | **PASS** | `/api/agents` exposes `capability`, `name`, `description`, `uses_model`, `input_contract`, `output_contract`, `dependencies`, `mutates_workspace`; Missing-Piece agent declares `mutates_workspace=False` and dependencies `reference_analysis`, `browser_observation`. |
| Orchestrator authoritative controller | **PASS** | Cross-run invocation guard refused an agent invoked in a different run's scope (`RuntimeError: may not be invoked outside run different_run's orchestration`). Every successful task record carries `run_id`, agent name, status, attempts, duration. |
| TaskGraph dependency enforcement | **PASS (unit)** | With `coding → editing` declared, ready set was `['coding']`; after marking `coding` succeeded, ready set was `['editing']`. |
| Agent results return to Orchestrator | **PASS** | Real run produced 20 `AgentTaskRecord`s; their results populated `run.requirements`, `run.spec`, `run.plan`, `run.changes`, observations, comparisons, findings, reports and `run.verification`; all persisted through `store.get_run`. |
| Attempts/retries/artifacts accurate | **PASS** | Successful tasks: 1 attempt, 0 retries; coding recorded 5 file artifacts; Missing-Piece agent recorded 1 report artifact per invocation; retry/reassignment verified in `test_codra_lifecycle.py` (2 attempts, `reassigned_from='fail'`). |
| Failed agents retried/reassigned safely | **PARTIAL** | Retry + reassignment verified with scripted agents. In the real failure run, `execution` was retried (1 retry) but `debugging` and `verification` were **blocked** — see Defect D1. |
| No agent bypasses orchestration | **PASS** | Scope guard test plus absence of any agent self-dispatch code path. |
| Missing-Piece agent in real lifecycle | **PASS** | Invoked twice in the end-to-end run (4–5 ms each), produced two report artifacts and two `missing_piece.ready` events; edits to files were performed only by the `editing` agent. |
| Every registered agent reachable in intended workflow | **FAIL** | `debugging` is registered but was **not** reached in the healthy run (no failure), and was **skipped** in the failed run because of the prerequisite guard. See Defect D1. |

---

## 3. Live provider verification results

| Verification | Status | Evidence |
| --- | --- | --- |
| Provider authentication | **BLOCKED** | No API key configured for `openai`, `anthropic`, `google`, `openai_compat`, `openrouter`; no Ollama endpoint. Live auth cannot be tested without new credentials, which the brief forbids. |
| Actual inference / response parsing | **BLOCKED (live)** / **PASS (mocked)** | Live: blocked. Mocked: `test_codra_fallback.py` exercises real `router.invoke` with scripted adapters; all provider tests pass. |
| Capability matching / modality / context / tool constraints | **PASS (logic)** | `test_codra_fallback.py` verifies vision-only, tool-use and long-context exclusions; real run routed all six tasks to `helix:deterministic-engine` with `needs_vision` only on `reference.interpret` (deterministic engine has vision capability 0.55). |
| Same-provider fallback (Level 1) | **PARTIAL** | Verified with mocked providers (`level='same_provider'`, correct failure category and outcome). Live: blocked. |
| Cross-provider fallback (Level 2) | **PARTIAL** | Verified with mocked providers (`level='cross_provider'` after provider exhaustion). Live: blocked. |
| Context preservation during fallback | **PASS (mocked)** | Request payload and messages unchanged after a fallback; `from_model` recorded. |
| Rate-limit / timeout / invalid credentials / quota handling | **PASS (mocked)** / **BLOCKED (live)** | Scripted `rate_limit`, `timeout`, `auth`, `quota`, `bad_response` outcomes all traverse the intended retry/failover path. |
| Billing restriction handling | **BLOCKED** | No configured billing account to test; daily spend cap logic is unit-tested only. |
| Accurate routing history | **PASS** | Real run: 6 routing decisions, 6 model calls, 0 fallback events; each decision has task label, chosen model/provider, scores and rationale; the UI **Agents & Routing** tab reads `run.routing_log[].fallbacks`. |

**Explicit separation:** mocked results are from deterministic unit tests; none of the above live items were claimed as passed. With no usable credential, live verification is **blocked by design**, not failed.

---

## 4. Reference analysis accuracy

| Verification | Status | Evidence |
| --- | --- | --- |
| Layout and geometry measured | **PASS** | Report contains 7 region measurements with bounding boxes: sidebar `[0,0,104,450]`, navbar `[104,12,720,18]`, two stat-card bands, chart `[104,137,720,223]`, table `[104,258,720,359]`, footer `[104,421,720,426]` (coordinates in the 720px downscaled image; converting ×2 matches the 1440×900 source). |
| Visible components identified | **PASS** | Detected `sidebar`, `navbar`, `stat_cards`, `chart`, `table`, `footer`. Manual inspection of the fixture confirms all six; no spurious component was reported (the source uses a table, not an activity feed). |
| Colours and typography extracted | **PASS (colour)** / **PARTIAL (typography)** | Palette `#ffffff, #f3f5fa, #834bf1, #fdfdfe, #b1aeca`; accent `#834bf1` matches the purple brand/chart bars in the image. Typography reported `line_gap_px=15, estimated_base_font_px=9.3`; the visible body text is closer to 13–16 px, so the estimate is conservative/low. |
| Explicit vs inferred distinguished | **PASS** | 32 requirements split into `explicit=4`, `reference=11`, `visual=5`, `inferred=12` with separate fields and evidence sources. |
| Confidence and evidence | **PASS** | Each region has confidence plus an evidence string (e.g. "ragged top edge across the band", "content-free vertical corridor"). |
| Stable requirement IDs | **PASS** | Two independent builds of the report produced identical IDs; all 32 IDs unique. |
| Readable report + structured data | **PASS** | Markdown artifact `art_6836a180add9` plus typed `ReferenceAnalysisReport` on the run. |

**Manual comparison result:** the report is accurate at component/palette/layout level. Minor inaccuracies: the stat-card row was segmented twice (two `stat_cards` hypotheses) and the font-size estimate is low. These are recorded as accuracy notes, not defects requiring code changes for this audit.

**Video:** **BLOCKED / unsupported by design** — no decoding path exists; non-image uploads are refused with HTTP 415. This was not attempted as a live check because no video fixture or decoder exists.

---

## 5. Generated output analysis accuracy

| Verification | Status | Evidence |
| --- | --- | --- |
| Built from real browser observation | **PASS** | `OutputAnalysisReport` rebuilt each iteration after Playwright observation; iteration 1 desktop screenshot `art_088ae150e478`, iteration 2 `art_4089b973ffb9` (different artifacts). |
| Desktop viewport | **PASS** | 1440×900 recorded; desktop screenshot visually shows sidebar, four stat cards, line chart, 10-row table, activity feed, footer. |
| Mobile viewport | **PARTIAL** | Mobile screenshot artifact `art_5ad056d43ada` captured; `responsive.ok=True`, `issues=[]`. However `report.viewports` contains only the desktop entry — mobile dimensions are not recorded as structured data (see Defect D5). |
| Component detection | **PASS** | 7 components detected: `navbar`, `sidebar`, `stat_cards`, `chart`, `table`, `activity_feed`, `footer` — matches the screenshot. |
| Geometry and computed styles | **PASS** | Nodes carry x/y/w/h and computed `color`, `background`, `font_size`, `font_weight`, `z`; sampled navbar and sidebar styles shown in run state. |
| Console/network errors | **PASS** | Both lists empty, consistent with the screenshot and interaction tests. |
| Interaction behaviour | **PASS** | 7 interaction/smoke tests passed (load, no JS errors, table sort, theme toggle, keyboard focus, progressive enhancement). |
| Accessibility findings | **PASS** | `a11y` contains contrast offenders, unlabelled inputs, broken images, landmark/lang/heading data and the mobile responsive result. |
| Unverified properties | **PASS** | Explicitly lists font family, border/shadow/radius, animation behaviour; these were not asserted as satisfied. |
| Fresh evidence, not stale | **PASS** | Two distinct output report IDs (`…1`, `…2`) and two distinct screenshot sets; `report_artifacts` keys `output:iter:1` and `output:iter:2` differ. |

---

## 6. Missing-piece detection accuracy

| Verification | Status | Evidence |
| --- | --- | --- |
| Stable requirement IDs matched | **PASS** | Two reports reference the same requirement IDs from `ReferenceAnalysisReport`; accent requirement `req_d441948b4b03` tracked in both findings and corrections. |
| Genuinely missing components found | **PARTIAL** | No component was classified `MISSING` in this run because all six reference components rendered. The comparator independently raised a `layout_mismatch` blocker (`ssim` divergence). Missing-component detection was verified in `test_codra_reports.py`/`test_codra_correction.py`, not in this live run. |
| Partial/incorrect implementations found | **PASS** | Accent colour `PARTIALLY_SATISFIED`, severity `major`, confidence 0.85, ΔRGB ≈107 from `#834bf1` to nearest rendered `#837f94`/`#7c7991`; visually consistent with the generated purple. |
| Functional/visual gaps | **PASS** | `search_filter` and `sorting` marked `UNVERIFIABLE` because no interaction test covered them; functional entity requirements also `UNVERIFIABLE` rather than assumed satisfied. |
| Unverified vs missing distinguished | **PASS** | `UNVERIFIABLE` items were not converted into file-changing findings; only `PARTIALLY_SATISFIED` produced a correction. |
| Evidence, severity, confidence | **PASS** | Every assessment carries expected/actual, evidence list, severity, confidence, difference and correction acceptance criteria. |
| Suitable correction capabilities | **PASS** | Accent → `editing`; unmeasured interaction → `coding`; LLM/render quality → `verification`; runtime → `debugging` (in unit test). |
| No false satisfaction | **PASS** | 18 requirements remained `UNVERIFIABLE` and 1 `PARTIALLY_SATISFIED`; nothing was marked `SATISFIED` without a measurement. |
| Structured report | **PASS** | Two `MissingPieceReport` artifacts (`art_05328e866a5b`, `art_76ed08634123`), method `deterministic`, summaries `13 SATISFIED / 1 PARTIAL / 18 UNVERIFIABLE`. |

---

## 7. Correction-loop results

| Verification | Status | Evidence |
| --- | --- | --- |
| Full sequence executed | **PASS** | Events observed: `reference.report_ready` → `spec.ready` / `plan.ready` → `model.call.succeeded` → `observation.captured` → `output.report_ready` → `missing_piece.ready` → `repair.applied` → fresh observation → second `missing_piece.ready` → `verification.ready` → `run.finished`. |
| Corrections targeted | **PASS** | Two `CorrectionAssignment` records, both for the accent requirement, capability `editing`; no broad regeneration. |
| Already-satisfied work not repeated | **PASS (single run)** | `coding` executed once; only the unsatisfied accent requirement was corrected; 13 satisfied requirements produced no corrections. |
| File modifications checkpointed | **PASS** | Workspace checkpoints: `baseline`, `pre-repair`, `post-repair`, `verified`; `file.changed` events published. |
| Regressions trigger rollback | **PARTIAL** | No regression occurred in this run (`rollbacks=0`, `auto_rollbacks=0`). Verified by automated test `tests/test_auto_rollback.py::test_a_repair_that_breaks_the_app_is_rolled_back_then_the_loop_recovers` (and 4 sibling tests) — all passed. |
| Execution limits enforced | **PASS** | `policy=stop_budget`, reason `Iteration budget exhausted (2/2) with 2 finding(s) still open`. |
| Completion gate refuses false success | **PASS** | Final status `FAILED`; gate reasons `policy=stop_budget`, `verdict=failed`, `open_blockers=1/majors=1`. Verification verdict `failed`, confidence 0.93 — the gate did not accept a high-confidence self-report. |
| Correction success re-verified | **PASS (honest negative)** | Accent remained partial after repair; both corrections have `accepted=False`. No false acceptance recorded. |

---

## 8. Security and credential isolation

| Verification | Status | Evidence |
| --- | --- | --- |
| No secrets exposed | **PASS** | No provider credential is configured; no key material appeared in run state, events, report artifacts or console output. `assert_no_secrets` remains on the SSE/event sinks. |
| Per-principal isolation | **PASS** | `test_codra_api.py::test_reports_are_hidden_from_other_principals`: non-admin token receives 404 for another owner's `/reports` endpoints; admin token receives 200. `test_byok.py` passes. |
| Local bind and auth posture | **PASS** | `127.0.0.1`, `local` auth; remote anonymous access refused by `authenticate`; tickets remain short-lived scoped reads. |
| Existing protections retained | **PASS** | 23 targeted tests (`test_codra_api.py`, `test_byok.py`, `test_auto_rollback.py`) all passed; full suite 490 passed, 1 skipped. |
| Credential update/delete paths | **PARTIAL (no live credential)** | Routes exist and are unit-tested; no real key was available to exercise create/update/delete end to end. |

---

## 9. Resource and stability observations

- End-to-end run duration: **18.8 s** for 2 iterations with real Chromium observation (desktop + mobile per iteration).
- Browser sessions were sequential, governed by browser slots; no uncontrolled parallelism was introduced; the test suite runs with `HELIX_BROWSER=0` and `pytest -q` default serial execution.
- One run, one workspace, `max_iterations=2`; wall-clock/iteration budgets enforced.
- No recursive repository scans or unbounded image loops were added; CV downscales to 720 px and samples 20,000 pixels for k-means.
- No leftover Chromium or `http.server` process remained after cleanup (one earlier leftover was caused by the verification script aborting before `shutdown()`, not by product code).
- One transient `RemoteProtocolError` health probe occurred when a leftover server occupied port 8600; after cleanup the full loop ran cleanly. This is an environmental/stability observation worth guarding against in the product (port TOCTOU).

---

## 10. Confirmed defects

### D1 — Runtime failure blocks the agents needed to recover (`FAIL`, high severity)
- **Source:** `helix/orchestrator/tasks.py:88-99` (`CRITICAL` frozenset includes `execution`; `prerequisites_met()`); `helix/orchestrator/engine.py:607` and `:698` (`_agent`/`assign_capability` prerequisite gate); `helix/orchestrator/engine.py:1112` (`_iterate()` calls `_agent(run, "debugging", ...)`).
- **Reproduction:** script an `execution` agent returning `AgentResult(ok=False, error="simulated health probe failure")`; create a run with `max_iterations=1`; start it.
- **Expected:** `debugging` diagnoses the failure; `verification` runs and records `failed`; the gate explains the refusal with that evidence.
- **Actual:** `debugging` and `verification` are recorded `status=skipped`, `error="prerequisite agent failed"`, `attempts=0`; `run.verification is None`; gate reasons are `policy=none, verdict=none, tests_failed=none, runtime=unhealthy`. Also reproduced live when the health probe returned `RemoteProtocolError`.
- **Impact:** a registered agent (`debugging`) is effectively unreachable when it is needed; the failure path has no diagnosis and no verification evidence.

### D2 — No Output/Missing-Piece report is produced when the runtime is unhealthy (`FAIL`, high severity)
- **Source:** `helix/orchestrator/engine.py:822` (`_run_and_observe()` returns early when `rt.ok` is false, before the Output Analysis Report build at ~line 834); `helix/orchestrator/engine.py:1103-1120` (`_iterate()` skips `_run_missing_piece()` on the runtime-failure branch).
- **Reproduction:** same as D1.
- **Expected:** an Output Analysis Report recording runtime failure and `unverified_properties`, followed by a Missing-Piece Analysis Report marking requirements `UNVERIFIABLE`.
- **Actual:** `run.output_report is None`, `run.missing_piece_reports == []`, `run.corrections == []`. The dashboard has no evidence explaining what happened.

### D3 — Runtime port allocation is vulnerable to a stale listener (`PARTIAL`, medium severity)
- **Source:** `helix/execution/runner.py::free_port()` binds then releases before `AppProcess.start()`; `wait_healthy()` uses short-lived `httpx.get`.
- **Reproduction:** leave a process listening on the allocated port (8600) and start a run; health probe returns `RemoteProtocolError` and `RuntimeAgent` fails.
- **Expected:** a busy port is detected and another free port is chosen atomically.
- **Actual:** the run fails until the stale listener is removed; cleanup resolved it in this audit.

### D4 — Missing-Piece report emits a large unverifiable tail (`PARTIAL`, low severity)
- **Source:** `helix/analysis/missing_piece.py::_assess()` returns `UNVERIFIABLE` for every generated acceptance-criterion requirement with no dedicated measurement.
- **Observed:** 18 of 32 requirements are `UNVERIFIABLE`, most repeated `criterion` entries. This is conservative and correct, but it makes the report noisy and cannot drive correction. Not a false-success defect.

### D5 — Mobile viewport dimensions absent from Output Analysis Report (`PARTIAL`, low severity)
- **Source:** `helix/analysis/output_report.py`: `report.viewports = {"desktop": {...}}`.
- **Observed:** mobile screenshot artifact and `responsive` result are present, but no structured mobile width/height. PARTIAL against the "desktop and mobile viewports" check.

---

## 11. Partially verified capabilities

- Live provider behaviour (all items): mocked only — no credential available.
- Same-provider and cross-provider fallback: algorithm and recording verified with mocks, not live.
- Rollback on regression: verified by automated tests only, not triggered in the live run.
- Safe concurrency (`dispatch_ready` with `max_parallel=2`): unit-verified; the main loop deliberately uses deterministic ordering.
- "No unnecessary repetition": verified for a single 2-iteration run; not stress-tested across many iterations.
- Mobile geometry: screenshot and responsive verdict verified; structured mobile dimensions absent.
- Credential create/update/delete: routes and isolation tests verified; no real credential exercised.

---

## 12. Blocked verification items

- Live provider authentication, inference, quota/billing, real rate-limit and real timeout behaviour — **no usable credential**, and the brief forbids triggering paid usage.
- Live same-provider/cross-provider fallback — requires at least two configured providers with usable credentials.
- Video reference analysis — **unsupported** by design; no decoder or video fixture.
- PostgreSQL backend and distributed job queue — not present in this build.
- Long-duration stability (more than 2 iterations, many runs) — deliberately bounded to protect the laptop environment.

---

## 13. Recommended next fixes

1. **Fix D1:** exempt recovery capabilities from the critical-prerequisite gate. `debugging` and `verification` must remain dispatchable when `execution` fails; treat an upstream failure as a reason to *invoke* them, not to skip them. Location: `helix/orchestrator/tasks.py::TaskGraph.prerequisites_met` and `engine.py::_agent`.
2. **Fix D2:** build the Output Analysis Report on the runtime-failure path too (with `health=unhealthy`, empty observations and explicit `unverified_properties`), then invoke the Missing-Piece agent so requirements are recorded as `UNVERIFIABLE` with a report artifact. Location: `helix/orchestrator/engine.py::_run_and_observe` and `_iterate`.
3. **Fix D3:** resolve/bind the runtime port atomically (keep the bound socket until the child is launched, or re-check and retry) and treat `RemoteProtocolError` as a transient health probe result rather than an immediate failure.
4. **Fix D5:** record mobile width/height in `OutputAnalysisReport.viewports` from `VIEWPORTS["mobile"]` when a mobile probe result exists.
5. **Reduce D4 noise:** de-duplicate generated acceptance-criterion requirements or aggregate them into a single criterion assessment per reference.
6. Add regression tests for the two high-severity defects: (a) failed execution must produce a debugging result, a failed verification and a complete evidence report; (b) runtime-failure runs must still store output and missing-piece reports.
7. When the user is willing to configure free-tier keys, run the live provider checklist in a separate, explicitly authorised session and record it separately from mocked results; never in ordinary CI.

---

## 14. Post-fix verification (2026-12-03, after remediation)

All five findings were fixed in the existing source and re-verified. Full detail is in `CODRA_RELIABILITY_FIX_REPORT.md`.

| Finding | Post-fix status | Direct evidence |
| --- | --- | --- |
| D1 recovery blocking | **PASS** | Scenario B: `execution` failed (1 attempt, 1 retry), `debugging` and `verification` **succeeded**, verification verdict `failed`; ordinary agents remain blocked and are recorded `status='blocked'`. 16 new regression tests pass. |
| D2 missing failure evidence | **PASS** | Scenario B: failure-aware Output Analysis Report (`health=unhealthy`, error + log evidence, 0 screenshots/components/styles) and Missing-Piece Analysis Report (32 `UNVERIFIABLE` + 1 `INCORRECT` runtime blocker), both persisted and retrievable through ownership-checked APIs. |
| D3 port/probe race | **PARTIAL → improved** | `reserve_port()` + bounded 8-attempt collision retry and transient-probe backoff added; unit tests cover collision, retry, transient `RemoteProtocolError` and process cleanup. A physical two-process collision was not staged; Scenario B simulated the failure. |
| D4 duplicate criteria | **PASS** | Exact-equivalent generated criteria are aggregated with original/aggregated counts and all stable IDs retained; independent requirements stay separate; `UNVERIFIABLE` verdicts unchanged (unit tests). |
| D5 mobile dimensions | **PASS** | Scenario A: `viewports = {desktop: 1440×900, mobile: 390×844}`; no mobile entry when no probe ran (unit tests). |

**Integration Scenario A (healthy, real browser):** 20 agent tasks succeeded; reference report 32 requirements; fresh desktop/mobile screenshots; two output and two missing-piece reports; gate refused completion on unresolved findings with the 2-iteration budget. Existing functionality intact. 32.9 s.

**Integration Scenario B (runtime failure, simulated port collision injected by the verification driver):** failed execution → debugging → failure-aware output report → missing-piece report → verification (`failed`) → `policy=fail`; gate reasons `policy=fail, verdict=failed, runtime=unhealthy, open_blockers=2, unresolved_critical_requirements=1`. No false success. 8.4 s.

**Suite:** 506 passed, 1 skipped; frontend 11 passed. No credential was configured or exposed; no paid call made. Playwright used one worker per observation; no orphaned processes or listening sockets remained.

**Remaining limits:** live provider verification still blocked; D4 aggregation not triggered in these two integration runs (criteria were not exact duplicates); video, mid-run resume, PostgreSQL and distributed queue remain unsupported.

---

## Final conclusion

On the healthy path, CODRA behaves as one integrated platform: reference analysis, orchestration, real browser observation, requirement-by-requirement comparison, targeted correction, fresh re-verification and a strict completion gate are all connected and produce inspectable evidence. The Missing-Piece agent genuinely participates in the run lifecycle, and the router history matches actual model calls.

The failure path was **not reliable at audit time** (Defects D1–D2). The subsequent fix cycle implemented and verified the corrections recorded in section 14 below; the earlier findings remain as the historical audit record. Live provider behaviour remains unverified because no credential is configured.


