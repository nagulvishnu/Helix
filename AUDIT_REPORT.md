# Helix — Full Audit Report

> **Historical document — superseded.** This audit describes the codebase as it
> stood on 3 October 2026 (56 files, 9,513 lines, 97 tests). Most of the critical
> and high findings below have since been fixed: authentication and authorization,
> loopback binding, credential-overwrite protection, the completion gate, the
> preview sandbox, thread-safe event delivery, scrubbed child environments and
> unconditional test isolation all now exist, with tests. The current state is
> documented in `README.md`; treat this file as a record of what was wrong then,
> not as a description of the project today.

**Project:** Helix — AI-native, multi-agent software engineering platform
**Audited:** 3 October 2026
**Scope:** entire repository at `Desktop\FinalYearProject` (56 Python files / 9,513 lines + ~1,150 lines vanilla JS frontend + 97-test suite)
**Method:** full source review of every module, execution of the test suite, static-analysis artifact review (pyright), and live in-process verification of exploitability claims (injection proofs, allowlist probes, isolation probes). No files outside this report were modified.

---

## 1. Executive summary

**Verdict: strong local engineering, unsafe as a networked service, and one core product promise is not enforced by code.**

Helix is a genuinely well-crafted codebase. Its security *boundaries* (path jail, shell-less subprocesses, credential redaction, input validation) are unusually good for a project this size, its termination policy and model router are pure, explainable, and well tested, and its observation/compare pipeline is real CV, not vibes. 97/97 tests pass.

But the audit found **3 critical and 12 high severity issues**, concentrated in three systemic failures:

1. **The control plane has no authentication and binds `0.0.0.0` by default.** Every feature — file read/write, process start/stop, credential store, SSE stream, preview proxy — is anonymously reachable from the network. This turns good local controls into remote primitives (API-key exfiltration via `base_url` overwrite, SSRF, arbitrary workspace read, host code execution via project runtime).
2. **The platform's headline promise — "never report success unless the evidence supports it" — is not enforced at the point where it matters.** The engine's final `COMPLETED`/`FAILED` status is derived solely from a verifier verdict and ignores the policy's own refusals; the deterministic verifier permits `COMPLETED` **with failing tests**, and the policy's `fail` branch ("refusing to report success for an application that does not run") is unreachable dead code.
3. **Generated applications are served same-origin into an unsandboxed iframe, and generated HTML/CSS contains verified injection sinks.** Model/reference-controlled strings reach `href` attributes, CSS custom properties, and CSS comments unescaped — chaining directly into full control-UI takeover.

### Scorecard

| Area | Rating | Summary |
|---|---|---|
| Security — local boundaries | **A-** | Path jail, no `shell=True`/`eval`/`pickle`, credential redaction, atomic writes: genuinely solid |
| Security — network posture | **F** | No auth, `0.0.0.0`, credential overwrite, no CSP, SSRF/read primitives |
| Correctness — core promise | **D+** | Final status ignores policy; `wontfix` laundering; repair dedup under-delivers; unreachable `fail` |
| Correctness — NLU/synthesis | **C** | Negation window deletes requested components; stack misdetection; regex HTML surgery corrupts nested docs |
| Code quality | **B** | Excellent docstrings/layering; hotspots: `emit.py` (1,176 L), `_drive` (160 L), `_apply_edits` (130 L), 12-return `policy.evaluate` |
| Concurrency | **C-** | Orphaned agent threads after timeout, cross-thread `asyncio.Queue` push, blocking calls on the event loop, no per-project run lock |
| Testing | **B-** | 97 passing, high-quality router/policy/workspace tests; **zero** tests for `browser.py`, `runner.py`, all adapters, all agents, frontend JS, escaping |
| Static analysis | **B-** | pyright: 19 errors / 54 files, 0 warnings (artifacts committed) |
| Docs / repo hygiene | **C+** | README drift (81→97 tests, wrong line counts, 6→9 test files); **not a git repo**, no `.gitignore`, runtime DB checked in |

### Findings by severity

| Severity | Count | Headlines |
|---|---|---|
| **CRITICAL** | 3 | No auth + `0.0.0.0`; credential overwrite → key exfil/SSRF; COMPLETED-with-failing-tests + unsandboxed preview iframe |
| **HIGH** | 12 | XSS in generated HTML, CSS injection via theme, `wontfix` laundering, repair-dedup collapse, NLU negation bug, command allowlist is not a sandbox, host env leak, no crash recovery, orphaned threads, bus thread-unsafety, blocking event loop, conftest conditional isolation |
| **MEDIUM** | ~30 | Unauthenticated file read/SSE leak, upload DoS, CSRF, dead policy tail, unenforced budgets, wrong health (404 = ok), double-counted SSIM, loop stalls, a11y failures, unbounded rendering |
| **LOW / INFO** | ~40 | Fingerprint over-disclosure, dead code, duplication, magic thresholds, README drift (see §7–8) |

---

## 2. CRITICAL findings

### C1 — No authentication anywhere; API binds all interfaces by default
- `helix/config.py:47` — `host: str = os.environ.get("HELIX_HOST", "0.0.0.0")`; `helix/__main__.py:13,20` passes it to `uvicorn.run`.
- `helix/api/app.py` contains **zero** auth dependencies, tokens, sessions, or middleware guards (grep-verified: no `Depends`, no `Authorization` handling anywhere in the package). The only middleware (`app.py:39-59`) sets request-id/security-headers.
- Anonymous reachability: read any workspace file (`app.py:249`), delete projects (`app.py:241`), start/stop OS processes (`app.py:261`), trigger paid LLM runs (`app.py:292`), read/overwrite provider credentials (`app.py:186`), stream all cross-project events (`app.py:365`), browse every running app via `/preview` (`app.py:408`).

**Impact:** total control-plane compromise from any network-reachable host, with no preconditions. **Exploitable as-is: YES.**
**Fix:** authenticate every route (including `/preview`, `/api/stream`, `/static`); default `HELIX_HOST=127.0.0.1`.

### C2 — Unauthenticated credential overwrite → API-key exfiltration + SSRF
Chain (all steps anonymous):
1. `app.py:186-195` `POST /api/providers/{p}/credentials` → `config.py:122-131`: omitting `api_key` **preserves the stored secret** while `base_url` is replaced. No scheme/host allowlist.
2. Adapters then send the real key to the attacker URL — `llm/adapters/openai_family.py:94-99` (`Authorization: Bearer …`), `anthropic.py:48-53` (`x-api-key`), `google.py:51-52` (`x-goog-api-key`).
3. Response read-back: adapters embed `r.text[:300]` in `ProviderError` → `router.py:94` → exposed at `GET /api/models` (`app.py:140`) and via SSE.
4. Blind SSRF without any run: `GET /api/providers` (`app.py:178-183`) triggers `httpx.get(base_url + "/models")` against the attacker-chosen host.

**Impact:** theft of all provider keys + prompt contents; loopback/metadata SSRF with 300-char read-back. **Exploitable as-is: YES.**
**Fix:** validate/allowlist `base_url` (scheme + host); never echo upstream response bodies into health/errors.

### C3 — Run reported COMPLETED while tests fail; policy `fail` path is dead code
- `helix/orchestrator/engine.py:306-307`:
  ```python
  run.status = (RunStatus.COMPLETED if run.verification and
                run.verification.verdict in ("verified", "partial") else RunStatus.FAILED)
  ```
  The loop can exit on `stop_budget` / `stop_no_progress` / `stop_unfixable` (`engine.py:297-299`), then the **only** gate on final status is the verifier verdict — the policy's refusals are never re-checked, and the last policy decision is not even stored on `RunState`.
- `helix/synthesis/engine.py:335-346` (deterministic verifier): failing tests only reduce `confidence`; they never force `failed` (only blockers or runtime-down do). Worked example: 5 passed / 5 failed, similarity 0.70, runtime healthy → `confidence = 0.34 + 0.26×0.5 + 0.30×0.7 + 0.10 = 0.78 ≥ 0.6` → `partial` → **COMPLETED with 5 failing tests.** Verified by computation against source.
- Model path is equally weak: `agents/quality.py:168` validates only that `verdict ∈ (verified, partial, failed)` — a cloud model may answer `"verified"` with failing tests.
- `helix/orchestrator/policy.py:105-107` — the celebrated branch *"refusing to report success for an application that does not run"* is **unreachable**: line 89-93 already returns `iterate` for any non-healthy runtime, line 103 catches every healthy case (verified by control-flow reading). `stop_blocked` (`policy.py:14-15`) is likewise never returned.

**Impact:** the product's central guarantee is not enforced by code; runs can be `COMPLETED` with red signals. **Exploitable as-is: YES (happens naturally).**
**Fix:** hard-gate final status on the last policy decision + `tests.failed == 0` + `runtime.health == "healthy"`; delete the dead policy tail and assert every `Decision` branch in tests.

### C4 (CH) — Model-generated app runs same-origin in an unsandboxed iframe
- `api/app.py:408-427` serves LLM-authored HTML/JS at the control-centre origin (`/preview/{id}/…`), with `X-Frame-Options: SAMEORIGIN` (`app.py:426`) — explicitly permitting the control centre to frame it.
- `frontend/js/views.js:480`: `<iframe src="${esc(run.preview)}?t=…" title="Application preview">` — **no `sandbox`, no `referrerpolicy`**. No CSP exists anywhere.

**Impact:** any script in generated output executes at the control origin → `parent.document` injection → full takeover of the control UI and every (unauthenticated) API.
**Fix:** `sandbox="allow-scripts"` (+ separate origin or `Content-Security-Policy: frame-src`), CSP with `frame-ancestors` on the UI.

---

## 3. HIGH findings

### Security

| # | Location | Finding |
|---|---|---|
| H-S1 | `workspace/fs.py:79-84`, `app.py:249-258` | **Jail-internal arbitrary file read, unauthenticated.** `read()` applies no protected-dir or extension filter (those exist only in `for_write`, `fs.py:61-66`) → `.git/config`, `.env`, `id_rsa`, `.helix/backups/*` readable inside any adopted repo. Path traversal itself is correctly blocked. Error text reflected in 404s (path disclosure). |
| H-S2 | `execution/commands.py:20-86` | **Command allowlist is not a sandbox.** Includes `python`, `node`, `npx`, `sh`, `bash` (every ACE primitive); shell gate **off by default** (`config.py:53`: `HELIX_ALLOW_SHELL` defaults `"1"`); `sh`/`bash` are *required* in `-c <script>` form (`commands.py:83`); `FORBIDDEN_FRAGMENTS` is a bypassable substring denylist; match is on `Path.name/.stem`, not resolved absolute path. **Probed live:** `validate()` allowed `python -c "import os; os.system(...)"`, `sh -c id`, `C:\temp\python.exe -c pass`, `python.com -c pass`, `npx.cmd --yes evil-package`. Mitigation: no HTTP endpoint accepts a command string, and every subprocess is argv-list/`shell=False`. Real path: hostile `package.json` scripts via `workspace/repo.py:61-93` → arbitrary code with full host access. Docstring "Agents never get a raw shell" is false in substance. |
| H-S3 | `execution/runner.py:56-60`, `commands.py:111-115` | **Host environment leaked to generated apps.** `{**os.environ, …}` with only 5 provider vars scrubbed — `GH_TOKEN`, `DATABASE_URL`, cloud creds, `HELIX_*` all inherited by project processes started via `runtime/start`. |
| H-S4 | `api/app.py:271-272` etc. (unauth file read is H-S1; this row: transport) | **Cleartext credential submission.** Raw `api_key` accepted over plain HTTP on `0.0.0.0` — any LAN/on-path observer captures keys typed into the Providers UI. |

### Core engine / concurrency

| # | Location | Finding |
|---|---|---|
| H-E1 | `orchestrator/engine.py` (no reconciliation path), `store.py:101-111` | **No crash recovery.** `RunState` is write-through only; nothing at startup reloads/finalizes runs → after crash/shutdown, runs stay `RUNNING`/`PAUSED` forever. Graceful shutdown cancels the drive task; `except Exception` (`engine.py:315`) misses `CancelledError`, so `finally` persists status `RUNNING`. No API to force-finalize. |
| H-E2 | `engine.py:115-116` | **Timed-out agents keep running.** `wait_for(to_thread(agent.run…), 600)` cancels the wrapper, not the thread: the orphan continues appending to `run.findings/changes/model_calls`, writing workspace files, publishing events — breaking the "one agent at a time" invariant that is the only guard on unsynchronized `RunState`. |
| H-E3 | `agents/engineering.py:219-225`, `schemas.py:545`, `policy.py:32-46` | **`wontfix` laundering.** The *model's* `unhandled_findings` list drives `attempts += 1` → at 3, `status = "wontfix"` — `open_findings()` excludes it → a blocker silently stops blocking completion, and `stop_unfixable` can never fire for it. A model-proposed list acts as a human approval. |
| H-E4 | `bus.py:56` | **Cross-thread `asyncio.Queue.put_nowait`** from agent threads (comment claims it is safe; it isn't). Consequences: SSE stalls up to the 15 s keep-alive during long agent calls, and a race with the `wait_for(queue.get())` cancellation can raise `InvalidStateError` *inside `publish`* → into `_set_phase` → run failure. Fix: `loop.call_soon_threadsafe`. |
| H-E5 | `api/app.py:271-272, 139-193, 233, 253` | **Blocking work on the event loop:** runtime `ensure()` + `wait_healthy(25 s)`, live provider HTTP probes (1–1.5 s), and `Workspace()` construction (runs `git init` subprocess) all execute synchronously inside `async` endpoints → intermittent full-server freezes exactly when a run is active. |
| H-E6 | `api/app.py:292-314`, `runner.py:177-200` | **No mutual exclusion between concurrent runs of the same project** — unlimited runs share one workspace root and one runtime slot → interleaved writes, restarted servers, false test results. |

### Synthesis / observation

| # | Location | Finding |
|---|---|---|
| H-N1 | `synthesis/emit.py:607, 624, 990, 601` | **Attribute-context XSS in every generated app — verified.** Text nodes use `e()` correctly, but `href="#{l.lower()}"`, `href="#{str(label).lower()}"`, `/* {spec.title} */`, `data-helix-component="{cmp.type}"` interpolate raw. Proven: `props.links = ['"><img src=x onerror=alert(1)>']` produces live injected markup. Zero escaping tests exist. Chains into C4. |
| H-N2 | `schemas.py:170-179`, `emit.py:81-104`, `blueprint.py:62-70` | **Theme strings → CSS injection — verified.** `ThemeSpec.background/surface/text/accent/font_stack` are plain `str` with no pattern validation; `theme_css()` interpolates raw. Proven: `font_stack = "Inter; } body{background:url(//evil.example/x)} /*"` closes `:root` and injects arbitrary CSS. Same gap for `reference["palette"]` entries. |
| H-N3 | `synthesis/engine.py:283-291` | **Repair dedup collapses all contrast edits into one.** Dedup key `(op, component_type, tag, tokens)` excludes `fg/bg/selector`, which contrast edits only carry → verified: 3 contrast findings → 1 edit, `handled_findings` over-reports, f2/f3 stay `open` with `attempts=0` forever (one fix per iteration). |
| H-N4 | `synthesis/nlu.py:176, 204` | **Negation window crosses clause boundaries.** 40-char lookback ignores sentence splits — verified: `"I don't want a hero. Add a navbar"` → excludes **both** `navbar` and `hero`. Components the user explicitly requested are silently never built, and acceptance criteria are generated from the shrunken list. |
| H-N5 | `synthesis/nlu.py:232-234` | **`detect_stack` uses raw substring matching** (while `_find_terms` in the same module does word-boundary matching) — verified: `"expression parser in node"` → `node-express`; `"reaction-time trainer"` → `react-vite`. Wrong stack scaffolds the entire project. |
| H-N6 | `observe/browser.py:215` | **`page.evaluate(EXTRACT_JS)` has no timeout.** A generated page with `setTimeout(() => { while(true){} })` hangs observation until the 600 s orchestrator timeout; `asyncio.to_thread` is uncancellable → Playwright/Chromium orphaned per iteration (generator abandoned mid-`yield`, `finally: browser.close()` never runs). |
| H-T1 | `tests/conftest.py:14-15` | **Conditional test isolation.** `os.environ.setdefault` means pre-exported `HELIX_DATA_DIR`/`HELIX_WORKSPACES_DIR` make the suite run against the **real** data root — where `test_production.py:56-60` performs `artifact_retention_sweep(max_age_days=-1, max_bytes=0)` (deletes every artifact) and `test_api.py:69` writes a credential into the live store. Should be unconditional assignment. |

---

## 4. MEDIUM findings (condensed)

### Security / API
| Location | Finding |
|---|---|
| `api/app.py:365-385` | SSE stream unauthenticated; **omitting `run_id` streams every project's events** (repo trees, run prompts, test output, other clients' URL paths). Per-connection queues in an unbounded `_subscribers` set → connection-exhaustion DoS. |
| `api/app.py:408-427` | Preview proxy republishes loopback-bound services (`runner.py:160-175` deliberately binds `127.0.0.1`) to the whole network unauthenticated; `upstream.content` buffers whole bodies (no size cap). No classic SSRF (host/port fixed; verified). |
| `api/app.py:301-310` | Uploads: 12 MB cap enforced **after** full-body read (memory DoS); type check trusts client `Content-Type`; no magic-byte sniffing; `references` list unbounded; suffix/media-type derived from attacker filename (`store.py:175-180`). |
| `api/app.py` (whole) | No CSRF tokens; no CORS middleware (accidentally blocks JSON reads) but simple `POST /api/projects/{id}/runs` multipart is CORS-simple → drive-by run-start/cancel possible. |
| `config.py:87-92` | `secrets.json` write-then-chmod race (file briefly umask-permissive); `chmod` is a no-op on Windows; failure swallowed; file lives inside the source tree with no `.gitignore`. Latent (file currently absent). |
| `api/app.py:52-54` | No CSP / `frame-ancestors` / XFO on the control UI → clickjacking. No rate limiting. |

### Correctness / engine
| Location | Finding |
|---|---|
| `policy.py:103-107` | Dead tail: redundant `healthy → complete` gate makes `fail` unreachable; `stop_blocked` declared but never returned (detail in C3). |
| `config.py:39` | `max_files_touched` budget defined, **never enforced anywhere** (grep-verified). |
| `agents/base.py:121-122` + `engine.py:200,237,267` | Model-call budget exhaustion fails the *agent*, not the run; engine ignores `planning/testing/editing/execution` failures → loop burns iterations doing nothing. |
| `engine.py:220` | Wall-clock checked only per iteration; one iteration can hold ~10 × 600 s agent timeouts + 900 s checkpoint wait vs `max_wall_clock_s = 900`. |
| `llm/base.py:39-62`, `router.py:263-274` | Failover classification (`FAILOVER`, `should_failover`) is **dead code** — router fails over on every error class; `fell_back` set `True` even when no failover occurred; `total_calls/total_cost` updated outside the lock. |
| `api/app.py:295, 311, 172` | No Pydantic request models: bad `mode`/`prefer`/`max_iterations` → `ValidationError` → **HTTP 500 instead of 400** (`engine.py:46` masks this with `# type: ignore`). |
| `policy.py:29-30` | Policy may read **stale evidence**: `run.tests[-1]` regardless of iteration; if the tester raised, the previous iteration's passing report satisfies `tests_ok` against broken code. |
| `agents/engineering.py:223` vs `config.py:39` vs `policy.py:34` | Repair-attempt limit hard-coded `3` at two of three sites; the setting controls only one. |
| `workspace/git.py` | Advertised commit-per-iteration checkpoints/rollback are **not wired in** (all functions have no callers) — regression path can only ask the editor to try again. |
| `engine.py:244-251, 443` | Phase/status inconsistencies: `phase=FAILED` persisted while `status=RUNNING`; duplicate FAILED timeline rows; `Phase.BUILD` never set; `Phase.REPORT` unobservable; no transition validation. |
| `store.py:101-111`, `engine.py:105,122,128` | Full `RunState` JSON serialize + SQLite write synchronously on the loop ~10×/iteration (grows with diffs/observations) → loop stall grows monotonically. `redact()` re-reads `secrets.json` from disk per string per event (`config.py:97-100`, `bus.py:103`). |
| `runner.py:179-200` | `RuntimeManager` global lock held across spawn + 25 s health wait → unrelated projects serialize; `free_port` bind-then-release TOCTOU. |

### Synthesis / observe
| Location | Finding |
|---|---|
| `nlu.py:267` + `blueprint.py:79-86` + `compare.py:36-42` | **Provenance falsified at one join:** preset-invented components are labelled `source="requirement", confidence=0.9` with evidence "stated requirement", and severity escalates on source → a component the user never mentioned becomes a **blocker** when missing. |
| `browser.py:232` + `runner.py:90` | HTTP status recorded but never consumed; health is `status < 500` → **404 passes**; a JSON/error page with ≥3 text nodes sails through every observation gate. |
| `quality.py:85-110`, `compare.py:246,258,265,204` | Finding identity keyed on **dynamic titles** → ratio/count changes reset attempts (`stop_unfixable` unreachable, `resolved↔regressed` oscillation); all console errors share one title so N distinct errors collapse into one never-updated row. |
| `compare.py:188-198` vs `281-282` | SSIM penalised **twice** in the layout score (term + penalty), and both geometry- and SSIM-derived findings counted → 0.24 penalty for one defect class. |
| `emit.py:1152-1157, 1146-1148` | **Regex HTML surgery corrupts nested same-tag documents** (verified: orphan close tag left behind); `doc.replace('<body class="', …)` silently no-ops on classless `<body>` (adopted projects) → sidebar inserted but never activated. |
| `compare.py:32` | `REGION_RULES["footer"]` is `lambda n, vp: True` — a no-op despite the rule table implying position is checked. |

### Frontend
| Location | Finding |
|---|---|
| `views.js:199, 333, 480, 514` | Wrong encoder for context: HTML-escaper used in CSS declaration context (`style="background:${esc(c)}"` — `;`/`url()` pass through); `${API.artifact(id)}` completely unescaped (safe only because ids are server-minted). |
| `app.js:452-457` | Routing simulator fires a real `POST /api/models/simulate` **per slider pixel** (no debounce); `setInterval(loadMeta, 30000)` never cleared. |
| `app.js:135-137, 114-125` | Every debounced refresh **destroys and recreates the preview iframe** → the observed app reloads mid-run; `renderTab()`/`renderTicker()` full `innerHTML` replacement per SSE event (scroll/details state lost). |
| `app.js:153, 59, 73, 83, 226` | Silent failure modes: `es.onerror = () => {}`, bare `catch (_) {}`, unhandled rejection in click handler; no global error/unhandledrejection handler. |
| `index.html:66-75`, `app.js:194-206` | A11y: tabs have `role=tablist/tab` but no `aria-selected`/`aria-controls`, no `tabpanel` role, click-only; segmented controls use class-only state; icon-only buttons unnamed. |
| `styles.css:11, 27-36, 57` | **The control centre fails the AA bar it enforces on generated apps:** `--dim: #5f6b7d` = 3.60:1 on `--bg` (needs 4.5), used at 0.72 rem; `body{overflow:hidden}` blocks page zoom-scroll; no `prefers-reduced-motion` anywhere. |
| `views.js:95, 375`, `ui.js:68-108` | Unbounded rendering: all activities/test cases rendered with no cap; `markdown()` has no length limit (other paths cap at 40/400/400 lines). |
| `app.js:398-443` vs `views.js:413-436` | Model-catalogue table and routing score-bar markup built twice (simulator vs routing tab). |

---

## 5. Static analysis (pyright)

Two committed artifacts (`pyright_out.json`, `pr.json` — UTF-16 JSON, pyright 1.1.414, 54 files, ~6–9 s):

| | `pyright_out.json` | `pr.json` |
|---|---|---|
| Errors | 19 | 19 |
| Warnings | 0 | 0 |

- Top rules: `reportArgumentType` (13), `reportAttributeAccessIssue` (3), `reportOptionalMemberAccess` (3).
- Hotspots: `blueprint.py` (4–5), `schemas.py` (4), `test_policy.py` (3–4), `engineering.py`, `vision.py`, `router.py`, `compare.py`.
- Most telling: `router.py:174-176` reads `.display_name`/`.provider` on `Optional` values — exactly the kind of `None` dereference that fails at runtime; `engineering.py:254` passes `str` where `Region` Literal is required (the vocabulary-typing gap is real, see §7).
- Note: both artifacts reference an older path (`workspace-01a0fb3d-…`), so they are stale snapshots; a fresh run would need pyright installed (not in `requirements.txt`). The masking `type: ignore[arg-type]` at `engine.py:46` is precisely what a type run should flag, not silence.

---

## 6. Test suite assessment

**Result: 97 passed in 21.6 s (Windows), exit 0.** 97 collected, no skips/xfails/sleeps/absolute paths.

**Well covered (behavioral, not smoke):**
- `test_router.py` (15) — best in suite: fake adapters assert chain ordering, exclusion reasons, context preservation across failover, retry-vs-auth policy, circuit breakers, tolerant JSON.
- `test_policy.py` (12) — all terminal paths + reason strings.
- `test_workspace.py` (10) — parametrized traversal, absolute-path containment, protected dirs, size caps, backups.
- `test_vision.py` (13) — committed PNG fixture with per-region confidence floors, bbox geometry, WCAG reference values.
- `test_pipeline.py` (16) — provenance, exact finding-set equality, WCAG-AA computed from real generated CSS.
- `test_api.py` (14) — contracts, guards (400/413/415/404), credential non-disclosure with a concrete secret.
- `test_production(2).py` — real 4-thread bus ordering, artifact caps, store/router hardening.

**Thin or absent:**

| Module | LOC | Coverage |
|---|---|---|
| `observe/browser.py` | 374 | **0** (`HELIX_BROWSER=0` in conftest) |
| `llm/adapters/*` (incl. `helix_local`) | 380 | **0** |
| `agents/*` | ~1,190 | **0** (only `registry.describe()` via API test) |
| `execution/runner.py` | 216 | **0** |
| `workspace/git.py` | 153 | **0** |
| `orchestrator/engine.py` `_drive` | 160 L method | **1** method tested (`_merge_findings`); no crash/cancel/checkpoint/timeout tests |
| `synthesis/emit.py` escaping/surgery | 1,176 | **none adversarial** — no XSS test (H-N1 live), no token-injection test (H-N2 live), no test of the surgical editors |
| HTTP: `/api/stream`, `/report`, `/cancel`, `/checkpoints`, `/runtime` | — | **0** |
| Frontend JS (`esc`, `markdown`, views) | ~1,150 | **0** — the UI's only XSS defense is untested |

**Fragility:** conditional env isolation (**H-T1**), `tempfile.mkdtemp` never cleaned, module-scoped `TestClient`, global router policy mutated without `try/finally`, order-coupled `store_mod._local` teardown, three duplicated run-builder factories (no shared conftest fixture), weak assertions (`test_api.py:88` tautology `== [] or isinstance(..., list)`; `test_policy.py:85-86` `or out.reason` always-true; `test_production.py:40` "on_new_thread" never spawns a thread).

**Tooling:** no coverage measurement (`pytest-cov` absent), **no CI** (no `.github/`, `tox.ini`, `Makefile`, `pyproject.toml`).

---

## 7. Cross-cutting code quality

**Strengths:** unusually good *why*-docstrings (`schemas.py:542-545`, `router.py:1-7`); clean layering (agents → router → adapters; policy pure; store isolated; bus as sole cross-cutting channel); consistent naming (`invoke_model`, `as_region`, `open_findings`); typing present throughout.

**Worst offenders:**
| Location | Issue |
|---|---|
| `synthesis/emit.py` (1,176 L) | God module: 40+ renderers + CSS theme + chart SVG + 4 stack scaffolds + README + regex HTML surgery. Weakest section by defect density: lines 1119-1176. Split into `render/`, `css/`, `scaffold/`, `surgery/`. |
| `engine.py:172-332` `_drive` (160 L) | Linear script with inline policy/checkpoint handling, three nested branches; "phase machine" is really goto-style branching with no transition validation. |
| `engineering.py:236-365` `_apply_edits` (130 L) | 7 operation types mutating HTML/CSS/JS/spec in one loop, per-edit `except Exception`. |
| `policy.py:28-107` `evaluate` | 12 order-sensitive return sites — proven hazardous by its own dead tail; convert to table-driven with one test per branch. |
| `runtime.py:92-189` `TesterAgent.execute` | 3 evidence sources in one method. |

**Duplication:** finding-ledger merge ×2 with *different rules* (`engine.py:131-149` regression-flip vs `quality.py:85-113` resolve/reopen — only the first is tested); file-change publish ×3; WCAG contrast math ×3 (Python ×2 + JS) — all three verified correct but drift-prone; catalogue/score-bar markup ×2 in JS; run-builder ×3 in tests.

**Typing/validation inconsistency:** strict Pydantic at the store boundary, one-line lambda validators at the model boundary, `type: ignore` at the HTTP boundary; vocabulary `Literal`s exist but `Finding.kind`/`ComponentSpec.type` are plain `str` (`schemas.py:351, 150`) — model-supplied kinds flow unchecked into the ledger (pyright's 13 `reportArgumentType` errors are the symptom).

**Dead code / drift:** `ArchitectAgent.uses_model = True` but never invokes a model; `intelligence.py:160` builds an unused `payload`; `git.py` checkpoint/rollback unwired; `FAILOVER` classification dead; `max_files_touched` decorative; `Phase.BUILD` unreachable; `write_bytes()` (`fs.py:144`) unreferenced.

---

## 8. Repository hygiene & documentation drift

| Item | Status |
|---|---|
| Git | **Not a repository** — no history, no blame, no rollback, despite `workspace/git.py` promising checkpoint discipline for *generated* code |
| `.gitignore` | **Missing** — `data/helix.db` (+WAL/SHM, 299 KB), artifacts, `__pycache__`, `.pytest_cache`, pyright JSON artifacts all sit unignored in the tree |
| README claims | "81 tests, ~3 s" → actual **97 tests, ~21 s**; test table documents 6 files → repo has 9; architecture line-count claims stale (`emit.py` stated 1,028 vs actual 1,176, etc.) |
| `pr.json` / `pyright_out.json` | Stale artifacts from a different workspace path, checked in as binary (UTF-16) at the project root |
| CI / lint / formatters | None configured (no ruff/black/mypy/CI workflow) |
| `.sudo_as_admin_successful` | Stray OS artifact at repo root |
| Secrets | `data/secrets.json` currently absent (good); no key material found in source |
| Runtime state in tree | `data/helix.db` (live SQLite, 12:00 today), `workspaces/demo-*` generated apps, `data/artifacts/*` |

---

## 9. What is done well (credit where due)

1. **Workspace jail is sound** — `(root/rel).resolve()` + `relative_to` defeats `..`, leading `/`, and symlink escape; tested (`test_workspace.py:24-40`). Protected dirs, extension allowlist, size caps, atomic `os.replace` writes, bounded backups.
2. **No shell anywhere** — every subprocess is an argv list with `shell=False`; no `eval`/`exec`/`pickle`/`os.system` in the entire repo (grep-verified).
3. **Credential hygiene at rest and in motion** — masked fingerprints only, write-only password field in the UI, no browser persistence (grep: no localStorage/cookies), redaction of known keys from every bus event *and* the SQLite events table, provider vars stripped from child envs, non-disclosure regression test with a real secret.
4. **Explainable termination policy** — pure function, human-readable reason on every decision, dedicated 12-test file.
5. **Router transparency & tests** — every decision stores the full ranking, score breakdown, exclusion reasons and attempts; circuit-breaker staging (`{2:45s, 3:120s, 5:600s}`) monotonic and tested; no division-by-zero anywhere; health records scalar (no unbounded growth).
6. **Zero-credential operability** — `helix_local.py` is a real deterministic adapter, terminal in every failover chain; the full loop runs with no keys (proven: suite passes with ambient keys stripped).
7. **Findings have identity and evidence** — every `Finding` carries `fix_directive` + structured `evidence`; ledger tracks `open → fixing → resolved → regressed`; comparator weights sum to 1.0 (verified).
8. **Real CV with a committed fixture** — `vision.py` regression-tested against a checked-in screenshot with per-region confidence floors; WCAG math verified correct in all three implementations.
9. **Frontend escaping discipline** — every enumerated `${…}` in `views.js`/`app.js` reaches `innerHTML` escaped, numeric, or literal; `esc()` handles all five characters; `markdown()` escapes before formatting; toasts via `textContent`.
10. **Failure containment** — per-agent `except` so no agent can kill the orchestrator; 600 s agent wall-clock; Playwright `page_session` closes browsers in `finally`; process-tree kill with escalation (`taskkill /T`/`killpg`).
11. **Security regression tests exist at all** — traversal, credential leakage, size caps, shell gate, nosniff: the team is security-conscious at the code level, which makes the *network* gap (C1) all the more conspicuous.

---

## 10. Remediation roadmap

**Phase 0 — before any network exposure (do first):**
1. **C1** — authentication on every route (including `/preview`, `/api/stream`, `/static`); default `HELIX_HOST=127.0.0.1`.
2. **C2** — allowlist/validate `base_url`; stop echoing upstream response bodies into health/events.
3. **C4** — `sandbox` the preview iframe + CSP (`frame-ancestors`, `default-src`).

**Phase 1 — core promise & injection (product integrity):**
4. **C3** — gate final status on last policy decision + `tests.failed == 0` + `runtime.health == "healthy"`; delete dead policy tail; one test per `Decision` branch.
5. **H-E3** — `wontfix` may never remove blocker/major findings from `open_findings()` (require human approval).
6. **H-N1/H-N2** — validate `ThemeSpec` (hex pattern, `font_stack` charset), escape attribute/CSS contexts in `emit.py`; add **hostile-input escaping tests**.
7. **H-N3** — add `fg/bg/selector` to repair dedup key; only mark findings handled whose edit survived.
8. **H-N4/H-N5** — clause-bounded negation; word-boundary stack matching.

**Phase 2 — safety & concurrency:**
9. **H-S2/H-S3** — resolve binaries via `shutil.which` to absolute paths, drop `sh`/`bash`/`-c`/`npx` from the allowlist, delete the substring denylist, sandbox project processes (filtered env at minimum), fix `HELIX_ALLOW_SHELL` default.
10. **H-E1/H-E2** — startup reconciliation of non-terminal runs; cooperative cancellation/heartbeat instead of `wait_for(to_thread(...))`.
11. **H-E4/H-E5/H-E6** — `call_soon_threadsafe` for the bus; move `ensure`/probes/`Workspace()` off the loop; per-project run lock.
12. **H-T1** — unconditional env assignment in `conftest.py`.

**Phase 3 — hardening:** read-side filters on `read()`; upload caps before buffering; SSE auth + `run_id` scoping; title-stable finding keys; status ≥ 400 → finding; wire git checkpoints or remove the claim; wire `max_files_touched`; Pydantic request models (kill the 500s); pyright to 0 errors; coverage tooling + CI; `.gitignore` + actual git; refresh README numbers.

---

## 11. Methodology & limitations

- **Read:** all 56 Python files, 5 frontend files, 9 test files, README, requirements, pytest.ini, both pyright artifacts.
- **Executed:** full test suite (`97 passed`, exit 0), pyright artifacts parsed, targeted in-process proofs (CSS/HTML injection, command-allowlist probes, negation/stack NLU cases, repair-dedup collapse, conftest isolation behavior), flow computations for the verifier verdict, control-flow reading of `policy.evaluate`.
- **Not covered:** runtime penetration testing against a live deployment (no external host available); dependency CVE scanning (`pip-audit` not run); performance/load testing; the `demo_run.py` end-to-end browser path was not executed end-to-end in this audit (browser module is excluded from the test suite by design).
- Line numbers refer to files as they exist on disk at audit time.


opencode -s ses_efa18d33cffex4CAS6KsIeQGug