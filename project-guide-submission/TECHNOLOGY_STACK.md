# Technology Stack

**Project:** Adaptive Multi-Agent Development Platform (AMASE) — implemented as Helix.
Every entry below was identified in the repository (manifests, imports, or source). No technology is listed on assumption.

---

## 1. Declared runtime and test dependencies (`requirements.txt`)

| Technology | Purpose | Actual Usage | Justification |
| --- | --- | --- | --- |
| Python 3 (3.13 bytecode present in caches) | Implementation language for the whole backend | All modules under `helix/`, `scripts/demo_run.py`, `tools/pyright_report.py` | Type hints, async/await, dataclasses, Pydantic v2 models |
| FastAPI `>=0.115` | HTTP API framework | `helix/api/app.py` — REST routes, middleware, multipart uploads, SSE, OpenAPI in development only | Thin, typed route definitions; async support; automatic docs |
| Uvicorn `[standard]` `>=0.30` | ASGI server | `helix/__main__.py`, `scripts/setup.sh`, `scripts/demo_run.py` | Production-grade async serving with loopback default bind |
| Pydantic `>=2.7` | Schema and validation library | `helix/schemas.py` (all contracts), API payloads, persistence serialization | Single shared vocabulary across agents, orchestrator, store, and UI |
| httpx `>=0.27` | HTTP client | LLM provider adapters, preview reverse proxy, runtime health probes | Sync and async clients; streaming proxy with bounded buffering |
| python-multipart `>=0.0.9` | Multipart form parsing | `create_run` endpoint for prompt, mode, iterations, reference images | Required by FastAPI for file uploads |
| NumPy `>=1.26` | Numerical computation | `helix/observe/vision.py` — masks, profiles, k-means, SSIM, colour maths | Efficient image-array operations without a heavy CV framework |
| Pillow `>=10.3` | Image decoding/resizing | `helix/observe/vision.py` — `Image.open`, LAN/BILINEAR resize, screenshots | Reliable decoding of PNG/JPEG/WebP/GIF references |
| Playwright `>=1.44` | Browser automation | `helix/observe/browser.py` — Chromium sessions, screenshots, DOM extraction, interaction tests | Real rendered evidence rather than static inspection |
| pytest `>=8.0` | Test runner | `tests/`, `pytest.ini`, `tests/conftest.py` | Behavioural tests with strict markers and isolated environment |

---

## 2. Platform and infrastructure used from the standard environment

| Technology | Purpose | Actual Usage | Justification |
| --- | --- | --- | --- |
| SQLite (via `sqlite3`) | Persistent store | `helix/persistence.py`, `helix/store.py`; schema in `SCHEMA_TABLES`; WAL, migrations, `data/helix.db` | Zero-setup default; named transaction boundaries; in-place upgrades |
| Git | Checkpoint and history backend | `helix/workspace/git.py`, `helix/checkpoints.py` — allowlisted git runner, private `refs/helix/` commits | Forward-only restorable points without rewriting user history |
| Server-Sent Events (SSE) | Live event delivery | `/api/stream`, `helix/bus.py`, `streaming.py`, `frontend/js/app.js` | One-way streaming fits live run observability without WebSocket complexity |
| FastAPI StaticFiles | Frontend hosting | `app.mount("/static", ...)` and `/` in `api/app.py` | No separate frontend server required |
| `asyncio` + worker threads | Concurrency model | `orchestrator/engine.py`, `jobs.py`, `agents/base.py` | Non-blocking API; agents with hard timeouts run off the event loop |
| `threading.Event` / `RLock` | Cooperative cancellation and locking | `helix/cancellation.py`, `checkpoints.py`, `persistence.py`, `jobs.py` | Cancellation must be observable across threads and tasks |
| `uuid`, `time`, `json`, `hmac`, `hashlib` | Identifiers, timestamps, signing, hashing | `schemas.py`, `tickets.py`, `identity.py`, `checkpoints.py` | Standard library; no extra dependency |
| `subprocess` with `shell=False` | Guarded process execution | `execution/commands.py`, `execution/runner.py`, `workspace/git.py` | argv lists only; process-tree termination |
| OS environment variables | Configuration | `helix/config.py` (`HELIX_*` settings) | Deployment configuration without editing code |

---

## 3. AI providers and model catalogue

| Technology / provider | Purpose | Actual Usage | Justification |
| --- | --- | --- | --- |
| OpenAI-compatible API | Hosted inference | `helix/llm/adapters/openai_family.py` (`OpenAIAdapter`, `GenericCompatibleAdapter`) | Broad ecosystem support incl. vLLM, Groq, Together, OpenRouter |
| Anthropic Messages API | Hosted inference | `helix/llm/adapters/anthropic.py` | Claude model family support |
| Google Generative AI API | Hosted inference | `helix/llm/adapters/google.py` | Gemini model family support |
| Ollama | Local inference | `helix/llm/adapters/openai_family.py` (`OllamaAdapter`) | Zero-cost local models on localhost |
| Helix Deterministic Engine | Always-available inference backend | `helix/llm/adapters/helix_local.py`, `helix/synthesis/` | Real grammar/CV/synthesis engine; terminal failover; zero credentials |
| Model catalogue (`models.json`) | Data-driven capability vectors | `helix/llm/catalog.py` — 11 model cards | Adding a model is a JSON edit; no platform code change |
| Capability-scored router | Model selection | `helix/llm/router.py` — `POLICY_WEIGHTS`, `rank`, `invoke`, circuit breakers | Explainable, auditable routing distinct from agent selection |

**Model cards present:** GPT-4.1, GPT-4.1 mini, o4-mini, Claude Sonnet 4.5, Claude Haiku 4.5, Gemini 2.5 Pro, Gemini 2.5 Flash, Qwen2.5 Coder (compatible endpoint), Llama 3.1 (Ollama), LLaVA (Ollama), Helix Deterministic Engine.

---

## 4. Frontend technologies

| Technology | Purpose | Actual Usage | Justification |
| --- | --- | --- | --- |
| HTML5 | Dashboard structure | `frontend/index.html` | Semantic panels, dialogs, tabs, dropzone |
| CSS3 | Dashboard styling | `frontend/styles.css` | Theme tokens, responsive layout, evidence panes |
| Vanilla JavaScript (ES modules via plain scripts) | Dashboard behaviour | `frontend/js/api.js`, `ui.js`, `views.js`, `app.js` | No build step; small dependency-free control plane |
| Sandboxed iframe | Generated-app preview | `frontend/js/views.js`, `api/app.py` `PREVIEW_CSP` | Generated script cannot reach control-origin DOM or APIs |
| Node.js test runner | Frontend tests | `frontend/tests/frontend.test.mjs` | README reports 11 control-centre tests |

---

## 5. Security and operations mechanisms

| Technology / mechanism | Purpose | Actual Usage | Justification |
| --- | --- | --- | --- |
| Local anonymous, hashed API tokens, OIDC | Authentication modes | `helix/identity.py`, `helix/config.py` | Local development plus token/RS256-HS256 bearer deployments |
| PBKDF2/SHA-256 with per-token salt | Token storage | `helix/identity.py` | Constant-time verification; no plaintext at rest |
| OIDC HS256 shared secret / RS256 JWKS | External identity | `helix/identity.py` | Provider-neutral verification without committing to a vendor |
| HMAC-SHA256 signed tickets | Browser-only reads | `helix/tickets.py`, `api/app.py` | Short-lived, single-scope access for stream/artifact/preview |
| Permissions × roles × ownership | Authorization | `helix/authz.py`, `helix/ownership.py` | Resource failures rendered as 404 to prevent existence oracles |
| Token-bucket rate limits | Eight independent tiers | `helix/ratelimit.py`, `config.RateLimitSettings` | Cheap reads generous; expensive work scarce |
| Governance counters | Per-principal ceilings | `helix/governance.py` | Hard limits hold even in autonomous mode |
| Credential allowlist for child processes | Secret containment | `helix/secrets.py::scrubbed_env` | An allowlist cannot leak a secret it was never told about |
| Value-based leak assertion | Outbound containment | `secrets.assert_no_secrets`, SSE and event sinks | Blocks raw credentials even on new code paths |
| CSP, `X-Frame-Options`, `nosniff` | Browser hardening | `api/app.py` middleware and preview proxy | Limits injection and clickjacking surface |
| Structured logs + redaction | Observability | `helix/observability.py` | Request ids and credential scrubbing |

---

## 6. Documentation and tooling present in the repository

| Technology | Purpose | Actual Usage | Justification |
| --- | --- | --- | --- |
| Markdown | Documentation | `README.md`, `AUDIT_REPORT.md`, this submission folder | Plain-text, guide-friendly |
| Mermaid | Workflow and architecture diagrams | `WORKFLOW_DIAGRAM.md`, `SYSTEM_ARCHITECTURE.md` | Renderable in GitHub/CommonMark-aware viewers |
| pyright report artifact | Static analysis record | `tools/pyright_report.py`, committed JSON artifacts (historical) | Historical analysis evidence; not a configured CI step |
| `scripts/setup.sh` | Environment setup | Installs dependencies, Chromium, test suite | One-command onboarding |
| `scripts/demo_run.py` | Headless end-to-end driver | Starts a real server and real browser for demos | Reproducible demonstration of both modes |

---

## 7. Technologies explicitly NOT present

To avoid overclaiming, the following are **not** in this build:

- No PostgreSQL or other external database server (the URL scheme is refused at startup).
- No Redis, RabbitMQ, Celery, or other broker (job dispatcher is in-process).
- No React/Vue/Angular frontend build pipeline for the control centre (the dashboard is vanilla JS; generated apps may be React/Vite scaffolds, which is a different thing).
- No Docker/Kubernetes configuration, no CI workflow.
- No scikit-learn/OpenCV/TensorFlow/PyTorch for vision (NumPy + Pillow implementations only).
- No video decoding or processing library.
- No dedicated "multi-agent framework" library; orchestration is custom code.
