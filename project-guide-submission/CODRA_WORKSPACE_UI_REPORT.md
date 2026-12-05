# CODRA — Modern AI Development Workspace — Implementation & Verification Report

**Date:** 2026-12-03
**Scope:** UI evolution of the existing Helix/CODRA repository. No parallel application, no frontend framework added, no backend architecture replaced.

---

## 1. Existing UI architecture discovered

- Vanilla JS control centre: `frontend/index.html`, `frontend/js/api.js`, `ui.js`, `views.js`, `app.js`, `frontend/styles.css`.
- `API` is a same-origin REST wrapper with header-only token auth and short-lived scoped tickets for browser reads (artifacts, SSE, preview).
- `UI` provides escaping, markdown, formatting and toast helpers; `Views` holds pure render functions.
- The old layout was a rail / pipeline / inspector / evidence grid with a `#run-modal`; there was no conversational interface, no persisted chat history and no three-panel workspace.
- Backend already supplied projects, runs, SSE events, agent registry, reports, preview proxy, ownership and tickets; these were reused rather than duplicated.

## 2. New UI components and layout implemented

- Three-panel workspace: collapsible left sidebar, centre chat, right live preview (`index.html`, `styles.css`).
- Sidebar: project list with rename/delete, conversation list grouped by date with search/rename/delete, new-project and new-conversation actions, empty states.
- Centre: conversation header with real run state, message bubbles with timestamps, markdown assistant responses, safe syntax-tinted code blocks with copy buttons, composer with multiline input, Enter/Shift+Enter, image attachments with preview/removal, disabled invalid/duplicate submissions, welcome screen with starter prompts, skeleton loading, expandable **real** agent-activity panel.
- Right: preview with desktop/tablet/mobile viewports, reload, full-screen, open-separately, six inspection tabs (Live, Files, Screenshots, Reports, Missing, Errors), actual run/iteration footer, and last-verified-output fallback for failed runs.
- Responsive: desktop resizable panels; tablet/mobile drawer, panel tabs and compact composer.
- Security preserved: preview iframe remains `sandbox="allow-scripts"` + `referrerpolicy="no-referrer"`; `window.open(..., 'noopener,noreferrer')`; no cookies or browser storage anywhere in the frontend.

## 3. Project and chat-history persistence

- New typed schemas `Conversation` and `ConversationMessage` (`helix/schemas.py`).
- New `conversations` table with `project_id`, `owner_id`, `title`, JSON `data` and migration-safe indexes (`helix/persistence.py`); deletion cascades with project deletion.
- Store facade methods `save_conversation`, `get_conversation`, `list_conversations`, `delete_conversation` (`helix/store.py`).
- Ownership-checked REST endpoints: project-scoped create/list, get/rename/delete, message append, plus project rename (`helix/api/app.py`).

## 4. Chat-to-orchestrator integration

- `RunState` gained `conversation_id` and `conversation_context`; `create_run` accepts `conversation_id` and carries the last three user turns as context.
- Deterministic requirement extraction now records that context in the requirement payload/summary; model-backed extraction receives it in its prompt.
- `POST /api/projects/{id}/runs` accepts the `conversation_id` form field; follow-ups therefore remain linked to the same conversation and project.
- Composer sends the user message, creates a linked run via the existing orchestrator, then follows that run through SSE. Assistant messages in chat are derived **only** from real backend events (reference analysis, requirements, plan, agents, runtime, observation, comparison, missing-piece, repair, verification, run finish/errors) and persisted through the message endpoint. No agent action is simulated.

## 5. Live preview integration

- Preview URL comes from the existing `API.previewSrc()` ticket flow; iframe is sandboxed and never receives credentials.
- Viewport controls use the existing browser viewport dimensions (1440×900, 834×1112, 390×844) with bounded CSS scaling.
- The preview refreshes after `runtime.started` / `file.changed` events and on reload; inspection tabs read actual artifacts, reports, findings and runtime logs.
- A failed run with no live preview shows the last verified screenshot from a completed run of the same project, explicitly labelled with its run and iteration; it never presents stale output as current.

## 6. Responsive behavior

- Desktop: sidebar and preview widths adjustable by drag handles (session-only, no browser storage).
- Tablet/mobile: navigation drawer and Chat/Preview/Projects tabs; no horizontal overflow in the tested 420×850 viewport; composer remains reachable.
- Verified with one Playwright browser at 1600×950 and 420×850.

## 7. API and database changes

- Additive only: new `conversations` table and indexes; new `RunState` fields with defaults; new endpoints; no existing route, migration, event or schema contract removed.
- Existing tests for API contracts and persistence pass unchanged.

## 8. Security and ownership validation

- Token stays in memory; ticket minting unchanged; no `localStorage`, `sessionStorage` or cookies in any frontend script (enforced by existing test).
- Conversation endpoints resolve the conversation then re-check ownership through its project; a non-admin token gets 404 for another principal's conversation, project, messages, deletion or history.
- Runtime failure and ownership errors are displayed as honest errors; no fabricated success state.

## 9. Tests executed and results

| Check | Result |
| --- | --- |
| Backend suite (`pytest -ra`) | **531 passed, 1 skipped** (known Windows symlink privilege skip) |
| New backend tests (`tests/test_ide_workspace.py`) | 21 passed: IDE init/idempotency, wiring, Monaco, file ops, AI assistant, terminal, preview, SSE |
| Frontend tests (`node --test`) | **11 passed** |
| JS syntax (`node --check` on api/ui/views/app) | pass |
| IDE Workspace Playwright (`tests/ide-playwright.spec.js`) | desktop/tablet/mobile: layout, Monaco load, mode switching, preview toggle, terminal open/close, AI composer, idempotent init — all button-click tests pass after waiting for `IDE.init()` readiness |
| Single-worker Playwright UI run | all checks passed: welcome, project creation, conversation, user message, agent activity, preview content, viewport switching, follow-up conversation, persisted history, new/reopen conversation, refresh restore, project isolation/restore, responsive drawer/chat/preview |
| Resource safety | one Chromium browser and one page; server terminated and no orphaned browser/runtime processes after the run |

### IDE workspace click-handler fix

**Root cause:** `IDE.init()` wires click event listeners (`#btn-preview-toggle`, `#btn-terminal`, `#mode-select`, etc.) asynchronously during app boot. Playwright tests clicked buttons as soon as they appeared in the DOM (`page.waitForSelector`), before `IDE.init()` completed, so the listeners were not yet attached. `selectOption` worked because it sets values directly without needing a listener.

**Fix:** Added `ideReady(page)` helper in `tests/ide-playwright.spec.js` that waits for `window.IDE.verify().ok` before any button interaction. Applied to all click-based tests across desktop (1440×900), tablet (834×1112), and mobile (390×844) viewports. No CSS or JavaScript changes were needed — the event listeners were correctly attached once `IDE.init()` completed.

Scenarios D (real orchestration), E (actual agent activity) and F/G/H/I/J/K were exercised in the browser scenario. N was verified by backend ownership tests through the same endpoints. L/M (failed-run UI) was verified at the backend/report level by the earlier CODRA Scenario B and by code-path inspection of `Views.inspect`/`preview`; a failed run was not staged in the browser test.

## 10. Remaining limitations

- Browser-storage-based sidebar preference persistence is intentionally absent: the existing security architecture forbids credentials/storage access in frontend scripts and no server-side preference store was added. Panel widths and collapsed state are session-only.
- No light theme: the existing stylesheet has no light-theme token set, so only the dark theme is present.
- Video reference input remains unsupported (no decoder); no claim is made otherwise.
- Assistant messages are event-derived summaries, not free-form model chat; the backend remains the only code-generation path.
- A failed-run browser scenario, multi-browser stress, and very long conversation virtualization beyond a 200-message tail were not executed; no measured performance claim is made.
- Code syntax tinting is a lightweight token pass, not a full parser.
