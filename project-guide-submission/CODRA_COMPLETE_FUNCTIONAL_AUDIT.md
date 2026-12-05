# CODRA Complete Functional, Integration, and Reliability Audit

Date: 2026-12-04
Scope: `C:\Users\Nagul vishnu E\Desktop\FinalYearProject` (existing uncommitted work preserved; no framework migration, no schema changes).

---

## A. Executive summary

CODRA's deterministic backend is genuinely functional: a real headless run created files on disk, started and served an application, captured browser observations and screenshots, ran 12 live tests, produced evidence reports, and finished in `completed` after two iterations. The IDE shell also works for project switching, explorer create/refresh, Monaco open/edit/save, terminal toggling, preview toggling, and one-shot AI answers.

The main problem is **integration between the two UIs that coexist in this checkout**: `app.js`/`views.js` implement project CRUD, conversations, run launching, markdown chat and diff workflows against DOM IDs that do not exist in the served `index.html`; `ide.js` is the mounted UI and does not mount those workflows. Several previously "green" checks were passing on presence/state assertions rather than real workflows.

Nine confirmed defects were fixed in this audit (Run/Stop client call, model labels, editor tab data loss, file icons/language, SSE auth+payload+reconnect, preview split/viewport/preview ticket, mobile overflow/hit-testing, diff panel rendering, and a credential-exfiltration path in BYOK `base_url` handling). Backend: **542 passed, 1 skipped**. Playwright (`--workers=1`): **81 passed**. All audit projects were deleted afterwards; no real user files were modified.

Readiness: **PARTIALLY FUNCTIONAL** — core deterministic pipeline is real and reliable, but several advertised IDE workflows are unmounted or currently reachable only through the API.

---

## B. Feature-by-feature audit table

| Feature | Status | Evidence / limitation |
|---|---|---|
| Startup, health, auth/session | PASS | `python -m helix` bound `127.0.0.1:8080`, no startup exception; `/api/health` `ok=true`; local principal resolved; project list and 11-model catalogue loaded. |
| Frontend assets, CSP, Monaco assets | PASS | `/` 200; CSP header present (`frame-ancestors 'self'`, `object-src 'none'`, `base-uri 'self'`); no unexpected 404/500 on initial load; local Monaco assets load and editor initializes. |
| Browser console cleanliness | PARTIAL | No JS errors in focused runs; two transient `net::ERR_CONNECTION_RESET` console entries appeared during one full suite (SSE stream torn down during navigation). No critical JS error reproduced. |
| SSE connect/status | PARTIAL | `IDE.getStatus().sseConnected=true` after boot; ticket URL and payload-level event parsing now implemented. Reconnect and authenticated-token mode not end-to-end verified. |
| Project switch / persistence | PARTIAL | Switch works and project data persists in SQLite/API. UI project selection is session-only (reload resets to first project); no create/rename/delete controls in served IDE (API exists; legacy handlers unwired). |
| Conversations | PARTIAL | Backend and tests exist (`test_codra_conversations.py`); no conversation list/new/load/rename/delete UI in served IDE. Cross-project isolation verified by backend tests, not by browser. |
| File explorer | PARTIAL | List, folders, new file/folder via `prompt()`, refresh and search work. Delete/rename/copy functions exist in `ide.js` but are not wired to any control; no client-side path validation (server-side validation is real). |
| Filesystem security | PARTIAL | Resolved-path containment, symlink/junction skipping in walks, denylist on reads, and ownership checks confirmed in code/backend tests. OS-level isolation does not exist; concurrent symlink swap (TOCTOU) not mitigated. |
| Monaco editor | PARTIAL | Opens files, multiple tabs, dirty flags, Save/Save All and language selection work after this audit's fixes. Closing a dirty tab prompts; project switching warns before discarding. Tab-close-all/context-attachment buttons remain unwired. |
| Manual AI coding assistant | PARTIAL | One-shot prompt/answer with file+selection+context reaches backend and displays response. No markdown/code-copy/Enter-to-send in IDE chat; diff generation UI is unreachable; proposed changes are not produced by `/ai/chat`. |
| Diff review | PARTIAL | Backend `ai/diff`, accept/reject and conflict detection are implemented. No UI path calls `requestDiffReview()`; when invoked from console, diff text now renders. |
| Autonomous multi-agent run | PARTIAL | Real headless deterministic run passed end to end (files, runtime, browser observation, tests, reports, correction iteration). No UI control to start an autonomous run in the served IDE; plan-driven task graph and recommended-capability dispatch are not used by the driver (code-verified). |
| Verification / evidence reports | PASS | Run report endpoint returns UTF-8 markdown (prior fix), 404/422 handled; report content with `❗` preserved; `tests/test_report_encoding.py` passes. |
| Checkpoints / rollback | PARTIAL | Implemented and backend-tested; no browser UI action in served IDE. Snapshot verification samples 400 entries (manifest allows 4000). |
| Terminal | PARTIAL | Toggle/collapse/responsive state verified in browser; API executes allowlisted commands in a project-scoped cwd. No OS-level sandbox; `python -c`/`node -e` can execute arbitrary code as the server user; `cwd.startswith(project_root)` allows sibling-prefix paths. |
| Preview | PARTIAL | Toggle, split, viewport sizing and reload now change the actual iframe. Authenticated ticket URL generation added; generated-app preview was not exercised end to end in this browser audit. |
| Provider/model configuration | PARTIAL | 11 models listed; deterministic fallback demonstrably used and labelled; BYOK store/scoping tested. Cloud adapters, BYOK with real keys, validity preflight, dynamic discovery and DNS-rebinding resistance: NOT VERIFIED. |
| Provider fallback truthfulness | PARTIAL | Explicit two-level fallback and exhaustion explanation exist; fallback can exclude the deterministic model from the attempted chain (`max_models=4`); exhaustion text can misstate cause when all providers are configured. |
| Responsive usability | PARTIAL | 1440×900 and 834×1112 clean. At 390×844 horizontal overflow fixed and buttons reachable after CSS fix; three-panel stack requires vertical scrolling and is cramped. |
| Security posture | PARTIAL | Strong application-level controls (see E); several documented guarantees exceed what is actually enforced (see E/G). |

---

## C. Actual workflows tested

1. **Startup/health:** started via `python -m helix` after `PYTHONIOENCODING=utf-8`; root page, `/api/health`, `/api/models`, `/api/projects`, project list, CSP header, Monaco assets all inspected. No unexpected 404/500 on first load.
2. **Model selector:** before fix rendered 11 options all reading `undefined (provider)`; after fix all options carry real `display_name`.
3. **Project + file workflow:** created a dedicated `AUDIT-*` project via API, reloaded, selected it in `#project-select`, clicked **New file** twice (native `prompt()`), opened both files, typed into Monaco, switched tabs, confirmed dirty flags and buffer retention, then deleted the project via API (status 200).
4. **Run/Stop:** captured outgoing `/api/projects/{id}/runtime/{start,stop}` requests; before fix produced toast `API.runtimeControl is not a function`; after fix both requests fire.
5. **Terminal:** repeated open/close/collapse cycles across 1440×900, 834×1112, 390×844; single listener per control; state matches DOM (`flex`/`none`).
6. **Preview:** toggle open/close; split mode and tablet/mobile viewport buttons now measurably resize the iframe (834px verified); modal overlay blocks topbar controls by design.
7. **Mobile layout:** measured `documentElement.scrollWidth=734` with `innerWidth=390` before fix (body `overflow:hidden` hid the overflow and the right panel); after fix `scrollWidth<=innerWidth+1`, topbar buttons hit-test correctly, AI composer reachable by scrolling.
8. **SSE:** `sseConnected=true` after boot; a file written by `by:"agent"` appeared in the explorer after the fix to event-payload parsing (toast not consistently observed, so full event delivery is marked PARTIAL).
9. **Autonomous deterministic run:** `python scripts/demo_run.py "Build a small responsive task list webpage ..."` with `HELIX_DATA_DIR`/`HELIX_WORKSPACES_DIR` redirected to temp. Real workspace contained `index.html`, `assets/app.js` (8421 B), `assets/styles.css` (15742 B), `README.md`, `helix.project.json`, `.gitignore`. Events showed 5 visible components, 0 console errors, mobile layout OK, 12 passed / 0 failed tests, similarity 0.97, one repair iteration, verdict `verified`, `RUN completed after 2 iterations in 18.7s`. One minor open contrast finding remained (honestly reported by the run).

---

## D. Defects discovered, root causes, fixes, regression tests

| # | Defect / root cause | Fix | Files | Regression test |
|---|---|---|---|---|
| 1 | Run/Stop called non-existent `API.runtimeControl`; API exposes `runtime`. | Use `API.runtime`. | `frontend/js/ide.js` | `Run and Stop call the runtime API` |
| 2 | Model dropdown used `m.name`; API sends `display_name`. | `m.display_name || m.name || m.id`. | `frontend/js/ide.js` | `model selector shows real display names` |
| 3 | `setValue()` on tab switch fired `onDidChangeModelContent`, marking the new tab dirty; old tab's buffer was never synced, so edits were lost; closing active tab re-opened itself via early return; project switch kept stale tabs and could write buffer to wrong project. | `suppressEditorDirty` flag, `syncActiveTabFromEditor()`, direct reload of next tab, dirty-confirm on close/switch, clear tabs on switch. | `frontend/js/ide.js` | `tab switching preserves edits and dirty flags` |
| 4 | Server returns `ext` with leading dot; `iconForExt` keyed bare names; `toml` language absent from local Monaco bundle. | Normalize extension; map `toml`→`ini`. | `frontend/js/ide.js` | Manual probe (generic 📄 → 📜 before/after) |
| 5 | IDE SSE used `?token=` (server expects signed ticket for query auth) and read event fields at top level instead of `payload`; no reconnect; `sseConnected=true` set before open. | Export `streamUrl`/`previewSrc`; async ticket URL; `onopen` truthful status; generation-guarded 3s retry; payload normalization and real event types. | `frontend/js/api.js`, `frontend/js/ide.js` | Manual SSE probe (status true); backend stream-isolation tests |
| 6 | Preview iframe used unauthenticated URL; split toggled a class with no CSS; viewport buttons had no effect; diff panel was hidden by `setRightMode` and showed no diff. | Ticket URLs, real split CSS, actual iframe sizing, correct panel ordering, rendered diff text. | `frontend/js/ide.js`, `frontend/js/api.js`, `frontend/styles.css` | `preview split and viewport modes change the actual frame` |
| 7 | Mobile: fixed-width topbar overflowed to 734px and was covered by workspace; `body overflow:hidden` hid right panel below fold. | Auto-height wrapping topbar, scrollable body, stacked panels with bounded heights. | `frontend/styles.css` | `mobile layout has no horizontal overflow and keeps controls reachable` |
| 8 | **Security:** principal `base_url` was used even without an own key, so a caller could send the shared platform key to a chosen host; deleting a key left its `base_url` behind. | Use principal endpoint only with principal key; clear base_url on key deletion; refuse base_url without own key. | `helix/secrets.py` | `test_base_url_without_an_own_key_cannot_redirect_the_platform_credential` |
| 9 | Earlier terminal-toggle failures: test asserted second click keeps terminal open and clicked collapse button behind the modal preview overlay. Tests corrected to assert open→close→open and close overlay first; one listener verified. | Test-only correction plus `terminalVisible`/`previewVisible` status exposure. | `tests/ide-playwright.spec.js`, `frontend/js/ide.js` | `terminal opens and closes`, `no duplicate event listeners`, `IDE remains functional after all panels toggled`, responsive terminal test |

No assertions were weakened to obtain green results; the two incorrect terminal assertions were replaced with stronger ones (exact listener counts, state polling, four-click cycles).

---

## E. Security findings

**Confirmed controls (code evidence):** hashed/constant-time API tokens and JWT checks (`helix/identity.py:171–229, 359–453`); fail-closed ownership and identical 404 for absent/forbidden (`helix/authz.py:76–100`, `api/app.py:345–357`); per-event SSE tenant isolation (`helix/streaming.py:45–67`); tiered rate limits and ASGI body caps including chunked uploads (`helix/ratelimit.py`, `api/limits.py:41–96`); upload mime/magic/size/filename validation (`api/app.py:1471–1574`); resolved-path containment with symlink/junction skipping (`helix/workspace/fs.py:106–155`); artifact IDs sanitized before glob (`helix/persistence.py:532–539`); masked secret refs, atomic 0600-store attempts, child env allowlist and SSE leak assertion (`helix/secrets.py`, `api/app.py:1828–1838`); control-plane CSP and opaque-origin sandboxed preview iframe (`api/app.py:279–285, 1917–1966`); HMAC scope-bound expiring tickets (`helix/tickets.py`); command allowlist, shell disabled by default, process-tree termination (`helix/execution/commands.py`).

**Fixed:** platform-credential redirect via principal `base_url` (see D8).

**Unverified / not enforced:**
- There is **no OS-level isolation** (no container, chroot, seccomp, uid separation) for terminal/generated processes. `python -c`/`node -e` can read any file the server user can read. Allowlist + project-root scoping must not be described as a sandbox.
- DNS rebinding on `base_url`: host/IP validated at write time only, re-resolved at call time; plain `http://` accepted. NOT VERIFIED / not fixed.
- Startup refusal is enforced in `python -m helix`, not in the ASGI startup handler; direct `uvicorn helix.api.app:app` can serve invalid production config.
- `_pending_diffs` is a single process-global slot per project, writable by any principal with `WORKSPACE_READ`; cross-principal clobber possible.
- `governance.check_upload` accumulates bytes but never compares to a cap (actual enforcement is the rate limiter).
- Workspace path checks are not O_NOFOLLOW/dirfd-based; concurrent symlink swaps are not closed.
- Windows file mode `0600` is not meaningful; secret-file permissions not verified here.
- Single-process assumptions: in-memory counters, token store and ticket secret diverge under multi-worker deployment.

---

## F. Test results (actual commands and counts)

| Command | Result |
|---|---|
| `python -m pytest -o addopts="" -q` | **542 passed, 1 skipped in 187.40s** (includes new BYOK base_url regression and report-encoding tests) |
| `npx playwright test --workers=1` | **81 passed in 1.9m**, desktop/tablet/mobile projects (final run) |
| `npx playwright test --workers=1 -g "Functional workflow regressions"` | 15 tests: 12 passed / 3 failed before the split-test sequence fix; then preview-only 3 passed; final full run 81 passed |
| `python scripts/demo_run.py "Build a small responsive task list webpage ..."` (temp data/workspaces) | exit 0; 2 iterations in 18.7s; 12 passed / 0 failed; similarity 0.97; verdict verified; one open minor finding |
| `GET /api/runs/run_8b551c77b156/report` (previous audit, re-covered by backend suite) | 200, `text/markdown; charset=utf-8`, UTF-8 `❗` preserved |
| Live mobile probe | `scrollWidth 734 → <=391`; topbar hit-tests corrected |
| Live SSE probe | `sseConnected=true`; agent write appeared in explorer |

One earlier full Playwright run had 9 failures caused by the first mobile CSS iteration (topbar overflowing a fixed 52px header); corrected and re-verified. One flaky model-selector assertion was fixed with `expect.poll`. Two transient `net::ERR_CONNECTION_RESET` console entries were observed in the final run and are recorded, not hidden.

---

## G. Remaining limitations

1. No create/rename/delete project UI in the served IDE; API and legacy handlers exist but are unmounted.
2. No conversations UI (new/load/rename/delete/search/markdown/code-copy) in the served IDE; backend is implemented and tested.
3. No autonomous run launch UI in the served IDE; run creation is API/legacy-only.
4. Diff review UI is unreachable from normal interaction; backend accepts/returns real diffs.
5. IDE chat lacks markdown rendering, code copy and Enter-to-send; Shift+Enter/attachments are legacy-only.
6. Plan-driven `TaskGraph` and `recommended_capability` correction dispatch are not executed by the driver; hosted-model verification can still emit `VERIFIED` while blockers remain open.
7. Dynamic model discovery is absent; cloud credential validity is never preflighted; deterministic fallback can be truncated from the chain; exhaustion messaging can misstate cause.
8. External providers (OpenAI, Anthropic, Google, OpenAI-compatible, Ollama), live BYOK with real keys, provider timeouts, rate limits and fallback under real errors: **NOT VERIFIED** (no credentials/services authorized).
9. Terminal is allowlist-scoped, not OS-isolated; `cwd.startswith()` prefix bug; arbitrary code via `-c`/`-e` is possible.
10. DNS-rebinding SSRF on `base_url`, direct-uvicorn production config, cross-principal pending-diff slot, inert upload accumulator, symlink TOCTOU, multi-worker assumptions: unfixed (see E).
11. Checkpoint snapshot verification samples 400 entries; generated output preview not exercised end to end in this browser audit; SSE reconnect/authenticated mode not verified.
12. `AUDIT-*` projects created during testing were deleted; temp run artifacts remain only under the OS temp directory used for isolation.

---

## H. Manual testing instructions

```powershell
cd "C:\Users\Nagul vishnu E\Desktop\FinalYearProject"
$env:PYTHONIOENCODING='utf-8'
python -m helix
# open http://127.0.0.1:8080
```

Browser steps requiring human judgment:
1. Project select: switch between two projects; confirm explorer and tabs reset (a confirm dialog appears if a tab is dirty).
2. Explorer: `+` → create `demo.js`; refresh; open it; type text; open another file; switch back; confirm typed text and dirty dot survive; Save; reopen.
3. Terminal: `›_ Terminal` → open, close, open, collapse; repeat at 1440×900, 834×1112, 390×844; try `node --version` and a forbidden command.
4. Preview: `↔ Split` first, then `👁 Preview`; click Tablet/Mobile; close with `✕`; reload with `⟳`.
5. AI assistant: open a file, ask “explain this file”; note answer is plain text (no markdown/code-copy) and no proposed-changes panel appears.
6. Headless autonomous run in an isolated directory:
   ```powershell
   $env:HELIX_DATA_DIR='C:\Users\NAGULV~1\AppData\Local\Temp\opencode\audit-run\data'
   $env:HELIX_WORKSPACES_DIR='C:\Users\NAGULV~1\AppData\Local\Temp\opencode\audit-run\workspaces'
   python scripts/demo_run.py "Build a small responsive task list webpage with an input, add button, task list, complete and delete actions"
   ```
7. Checkpoints/rollback and cloud-provider BYOK require a human with credentials; do not use production keys on this loopback development instance.

---

## I. Final readiness assessment

**PARTIALLY FUNCTIONAL.**

The deterministic autonomous pipeline, backend API, persistence, security controls at the application layer, Monaco editing core, terminal toggling and responsive shell are demonstrably working with real evidence. However, several user-facing workflows advertised by the legacy UI are not mounted in the served IDE, the terminal is not OS-isolated, external model integrations are unverified, and multiple documented guarantees exceed enforced behavior. This is suitable for a controlled demonstration of the deterministic loop and IDE shell, **not** for production use.
