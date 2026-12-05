# How to Run the Project — Execution Guide & Verification Report

**Project title:** Adaptive Multi-Agent Development Platform (AMASE)
**Repository implementation name:** Helix (`FinalYearProject/`)
**Report date:** 03 December 2026
**Host verified on:** Windows 11, Python 3.13.7, Node v24.19.0, Chromium 153 (Playwright)

---

## 1. What is in the folder

```
FinalYearProject/
├── helix/                       ← the actual software (git repository, branch: main, 2 commits)
│   └── helix/                   ← project root (run all commands from here)
│       ├── helix/               ← Python package: 65 modules, ~15,000 lines
│       │   ├── api/app.py       FastAPI control plane (REST + SSE + preview proxy)
│       │   ├── orchestrator/    engine.py (phase machine) · policy.py (termination) · tasks.py
│       │   ├── agents/          14 capability-keyed agents (intelligence, engineering, runtime, quality)
│       │   ├── llm/             model router, 11 model cards, 6 provider adapters, models.json
│       │   ├── synthesis/       nlu → blueprint → emit (component renderers)
│       │   ├── observe/         vision.py (CV) · browser.py (Playwright) · compare.py (findings)
│       │   ├── execution/       allow-listed commands + supervised app processes
│       │   ├── workspace/       jailed filesystem, git, repo profiling
│       │   └── identity/authz/ratelimit/governance/tickets/secrets/persistence/… (platform layer)
│       ├── frontend/            vanilla-JS control centre (index.html, 4 JS modules, 11 node tests)
│       ├── tests/               39 test files (491 tests: 490 passed, 1 skipped)
│       ├── scripts/             setup.sh (Linux/macOS bootstrap) · demo_run.py (headless E2E driver)
│       ├── data/                SQLite DB, artifacts (screenshots/reports), checkpoints
│       ├── workspaces/          generated project roots (each run creates one)
│       ├── requirements.txt     9 runtime/test dependencies
│       └── README.md            full technical documentation
└── project-guide-submission/    ← documentation submitted to the project guide
        PROJECT_SUMMARY.md · PROJECT_REPORT.md · SYSTEM_ARCHITECTURE.md
        TECHNOLOGY_STACK.md · IMPLEMENTED_FEATURES.md · WORKFLOW_DIAGRAM.md
        PROJECT_GUIDE_PRESENTATION.md · HOW_TO_RUN_PROJECT.md  (this file)
```

---

## 2. Prerequisites

| Requirement | Version / notes |
| --- | --- |
| Python | 3.10+ (verified on **3.13.7**) |
| pip | ships with Python |
| Node.js (optional) | only for the 11 frontend tests (verified on **v24.19.0**) |
| Git | used for run checkpoints (a filesystem snapshot is the automatic fallback) |
| Chromium | installed through Playwright — **no browser install needed by hand** |
| API keys | **none required** — a deterministic built-in engine runs the full loop |

Python dependencies (`requirements.txt`): `fastapi`, `uvicorn[standard]`, `pydantic`, `httpx`, `python-multipart`, `numpy`, `pillow`, `playwright`, `pytest`.

---

## 3. One-time setup

### Windows (PowerShell) — verified

```powershell
cd "C:\Users\Nagul vishnu E\Desktop\FinalYearProject"

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium        # downloads Chromium once (~1 min)

python -c "from helix.observe import browser; print(browser.available(force=True))"
# → (True, 'chromium 153.0.8010.12 ready')
```

> `scripts/setup.sh` is a **bash** script (Linux/macOS or Git Bash/WSL). On Windows run the four commands above directly — they are exactly what the script does.

### Linux / macOS

```bash
cd FinalYearProject
./scripts/setup.sh          # deps + Chromium + system libraries + full test suite
```

---

## 4. Running the project

### 4.1 Validate configuration (no socket opened)

```bash
python -m helix --check-config
```

Verified output:

```
helix: configuration valid
  bind          127.0.0.1:8080
  environment   development
  auth mode     local
  database      sqlite
  rate limits   enabled
  checkpoints   enabled
```

### 4.2 Start the control centre (main way to use the project)

```powershell
# Windows — UTF-8 mode avoids a cp1252 crash on the "▸" startup banner
$env:PYTHONIOENCODING='utf-8'     # or: python -X utf8 -m helix
python -m helix
```

```bash
# Linux / macOS
python3 -m helix
```

Then open **http://127.0.0.1:8080** in a browser.

Verified live behaviour on this machine:

| Check | Result |
| --- | --- |
| `GET /` (control-centre UI) | `200 OK`, 8,643-byte shell |
| `GET /api/live` (liveness) | `200 {"ok":true, …}` |
| `GET /api/health` | `browser.available=true`, `auth_mode=local`, `rate_limits=on`, `sqlite`, 5 projects |

In the UI: **New project → enter a request (optionally upload a reference image) → Start run**, and watch phases stream live over SSE. Provider keys (optional) go under **⚙ Providers**.

Useful flags: `--host`, `--port`, `--reload` (auto-reload during development), `--log-level`, `--check-config`.

### 4.3 Headless end-to-end run (no UI, no API key)

```powershell
$env:PYTHONIOENCODING='utf-8'
python scripts/demo_run.py "Build a dark analytics dashboard with a sidebar, stat cards, a chart and an activity feed"
```

Reference-driven variant:

```powershell
python scripts/demo_run.py "Build a web page for Northwind that matches this design" tests/fixtures/reference_dashboard.png
```

**Verified output (this machine, deterministic engine, 13.4 s):**

```
▸ PHASE OBSERVE (iter 1)   7 components visible · 0 console errors · mobile layout ok
▸ PHASE TEST               15 passed / 0 failed
▸ PHASE COMPARE            similarity 0.98 · 7 matched · 0 missing
▸ PHASE EVALUATE           DECISION complete: quality target met (0.98 ≥ 0.85)
▸ PHASE VERIFY             ★ verdict verified  confidence 0.995
▸ PHASE DONE
◼ RUN completed after 1 iteration(s) in 13.4s
```

Generated files land in `workspaces/<project-slug>/` (`index.html`, `assets/app.js`, `assets/styles.css`, `helix.project.json`, `README.md`), and screenshots/reports land in `data/artifacts/`.

### 4.4 Tests

```powershell
python -m pytest                       # backend suite  → 490 passed, 1 skipped in ~2:31
node --test frontend/tests/frontend.test.mjs   # UI suite → 11 passed, 0 failed
```

*Note:* `pytest.ini` already adds `-q`, so do **not** pass a second `-q` — pytest then suppresses the final summary line.

The single skip is a symlink-escape test that needs OS symlink privileges (absent on standard Windows), not a behavioural gap.

---

## 5. Configuration cheat-sheet

| Variable | Default | Purpose |
| --- | --- | --- |
| `HELIX_HOST` / `HELIX_PORT` | `127.0.0.1` / `8080` | Bind address (loopback-only by default; widening it with `local` auth is refused at boot) |
| `HELIX_ENV` | `development` | `production` forbids anonymous local auth |
| `HELIX_AUTH_MODE` | `local` | `local` · `token` · `oidc` |
| `HELIX_DATA_DIR` / `HELIX_WORKSPACES_DIR` | `data/` / `workspaces/` | Runtime state and project roots |
| `HELIX_DATABASE_URL` | `sqlite:///data/helix.db` | SQLite only in this build |
| `HELIX_ROUTING_POLICY` | `balanced` | `quality` · `balanced` · `economy` |
| `HELIX_BROWSER` | `1` | Real browser observation on/off |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `OPENAI_COMPAT_BASE_URL` | — | Optional: route to real models (otherwise the deterministic engine is used) |

Health endpoints: `/api/live` (liveness), `/api/ready` (readiness/draining), `/api/health` (full platform state).

---

## 6. Troubleshooting

| Symptom | Cause & fix |
| --- | --- |
| `UnicodeEncodeError: 'charmap' codec can't encode character '▸'` when starting | Windows console is cp1252. Run `python -X utf8 -m helix` or set `PYTHONIOENCODING=utf-8`. |
| `playwright install chromium` fails / "browser not found" | Re-run the install; then `python -c "from helix.observe import browser; print(browser.available(force=True))"`. Without a browser set `HELIX_BROWSER=0` — the loop still runs, observation is skipped. |
| Pytest shows no summary line | You passed a second `-q`. Run plain `python -m pytest`. |
| Address already in use | Another Helix instance is on 8080: `python -m helix --port 8081`, or stop the old process. |
| Server refuses to start: "unsafe configuration" | Non-loopback `HELIX_HOST` with `HELIX_AUTH_MODE=local` is deliberately blocked — use `token` or `oidc` before exposing the port. |
| No model keys | Expected: every task routes to `helix:deterministic-engine`. Add keys in **⚙ Providers** or via environment variables. |
| `setup.sh` not found / not executable on Windows | Use the PowerShell commands in section 3 instead. |

---

## 7. Verification summary (all executed on this machine)

| # | Step | Command | Result |
| --- | --- | --- | --- |
| 1 | Dependency check | `import fastapi, playwright, pytest` | OK |
| 2 | Config validation | `python -m helix --check-config` | `configuration valid` |
| 3 | Browser probe | `browser.available(force=True)` | `chromium 153.0.8010.12 ready` |
| 4 | Server start | `python -m helix` | Uvicorn on `http://127.0.0.1:8080` |
| 5 | Liveness / readiness / UI | `GET /api/live`, `/api/health`, `/` | 200 / 200 / 200 |
| 6 | Headless E2E run | `python scripts/demo_run.py "<prompt>"` | `RUN completed` in 13.4 s, similarity 0.98, verdict `verified`, 15/15 tests |
| 7 | Backend test suite | `python -m pytest` | **490 passed, 1 skipped** in 151.8 s |
| 8 | Frontend test suite | `node --test frontend/tests/frontend.test.mjs` | **11 passed, 0 failed** |

**Conclusion:** the project runs from a clean command line with no API keys — install dependencies and Chromium once, start `python -m helix`, and use either the browser control centre or `scripts/demo_run.py` for headless runs. Every number above was produced by actually executing the commands, not read from documentation.
