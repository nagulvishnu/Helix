# Helix

**An AI-native, multi-agent software engineering platform.** Helix takes a request —
optionally with a screenshot or mockup — and runs a closed engineering loop until the
software it builds actually works and actually looks right:

```
understand → analyse references → plan → select model → build → execute
   → observe in a real browser → analyse → compare expected vs actual
      → identify what is missing or wrong → repair → retest → verify
```

It is not a chat wrapper and not a code generator. Every number the UI shows comes from
something that really happened: a process that was started, a page that was loaded in
Chromium, a screenshot that was taken, a DOM that was measured, a test that ran, a
finding that was repaired and re-observed.

---

## Why it is built this way

| Problem | Helix's answer |
| --- | --- |
| "LLM wrote code, nobody knows if it works" | The orchestrator **runs** the app, **looks** at it with Playwright and compares the observation with the specification. |
| "The screenshot was just inspiration" | `helix/observe/vision.py` turns a reference image into measured regions (corridor-detected sidebars, ragged-top-edge charts, rhythmic table rows) that become **spec components with provenance**. |
| "Image diff says 73 % similar" | The comparator emits typed, actionable findings — `missing_component`, `layout_mismatch`, `hierarchy_mismatch`, `color_mismatch`, `accessibility_issue`, `responsive_issue`, `console_error`, … — each with evidence and a fix directive. |
| "Agent loops forever" | A single pure policy function picks exactly one of `complete`, `iterate`, `checkpoint`, `stop_budget`, `stop_no_progress`, `stop_unfixable`, `stop_regression` or `fail`, with explicit quality, progress, attempt and budget thresholds. |
| "It reports success anyway" | A separate completion gate (`Orchestrator._gate_reasons`) refuses `COMPLETED` unless **every** signal is green and the policy itself said `complete`. |
| "It only works with one vendor" | Capability request → router → model card → provider adapter → API. Cloud, OpenAI-compatible and local endpoints are peers; a deterministic local engine is the always-present floor. |
| "It is only safe on my laptop" | Three authentication modes, per-resource authorization, tiered rate limits, per-principal governance and a boot-time refusal of any unsafe posture. |

---

## Quick start

```bash
./scripts/setup.sh            # dependencies + Chromium + test suite
python3 -m helix              # control centre on http://127.0.0.1:8080
```

Requires **Python 3.11 or newer** (declared in `pyproject.toml`; the test suite is run on
3.11). `requirements.txt` lists the supported lower bounds and `requirements.lock.txt` a
known-good set of exact versions. Without Chromium for Playwright, runs still complete but
are reported as `PARTIALLY_VERIFIED` (rendering is not verified) — see *The completion gate*.

The control plane binds **loopback only** by default. It performs file reads, starts and
stops OS processes, holds provider credentials and proxies the preview — widening the bind
address is a deliberate act (`HELIX_HOST`), and doing so with the development `local` auth
mode is refused at startup rather than warned about.

No API keys are required. With no credentials configured, every routed task resolves to
the built-in **deterministic engine** (`helix:deterministic-engine`) and the full loop
still runs end to end. Add **your own** keys in the UI (**⚙ Providers**) — they are stored
per account and used only for your runs — or via environment variables
(`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `OPENAI_COMPAT_BASE_URL`,
Ollama on localhost) to route work to real models.

Configuration can be validated without opening a socket:

```bash
python3 -m helix --check-config
```

Headless runs, no browser UI needed:

```bash
python3 scripts/demo_run.py "Build a dark analytics dashboard with a sidebar, stat cards, a chart and an activity feed"
python3 scripts/demo_run.py "Build a web page for Northwind that matches this design" tests/fixtures/reference_dashboard.png
```

**Reference inputs:** PNG, JPEG, WebP and GIF images are supported. Video references are
**not implemented** — there is no decoding or frame-extraction path, and uploads with a
non-image media type are refused with HTTP 415 rather than being silently ignored.

---

## CODRA evidence and orchestration additions

The platform now produces three typed, storable evidence reports per run: a
**Reference Analysis Report** (stable requirement IDs with evidence), a **Generated Output
Analysis Report** (rebuilt from fresh Playwright/test evidence every iteration) and a
**Missing-Piece Analysis Report** (requirement-by-requirement verdicts with correction
recommendations). A dedicated `Missing-Piece Analysing Agent` is registered under the
`missing_piece_analysis` capability; it only analyses and recommends — the Orchestrator
owns all file changes and correction dispatch. Agent execution is recorded centrally on
the run (`agent_tasks`, `corrections`), model routing records explicit Level 1
same-provider and Level 2 cross-provider fallback events (`routing_log[].fallbacks`), and
the dashboard exposes these under **Evidence Reports**, **Agents & Routing** and
**Corrections**. API routes: `/api/runs/{id}/reports`, `/api/runs/{id}/agents`,
`/api/runs/{id}/corrections`, `/api/runs/{id}/routing`.

Failure recovery: `debugging`, `verification` and `missing_piece_analysis` are explicit
recovery capabilities — they may proceed past a failed `execution` task because they
diagnose and record that failure, while ordinary agents keep their prerequisites.
A failed runtime still produces a failure-aware Output Analysis Report and a
Missing-Piece Analysis Report; unobserved properties are listed, never invented.
Runtime ports are reserved with bounded collision retry and transient health-probe
errors are retried within the existing startup budget. Mobile viewport dimensions are
recorded when a mobile probe ran, and equivalent generated criteria are aggregated
without losing their stable IDs.

---

## The loop in practice

A real reference-driven run (`demo_run.py`, deterministic engine only, no keys):

```
▸ PHASE REFERENCE_ANALYSIS   sidebar 0.67 · navbar 0.82 · stat_cards 0.92 · chart 0.93 · table 0.85 · footer 0.74
▸ PHASE ARCHITECTURE         8 components (4 from requirement, 4 from reference), light theme, accent #834bf1
▸ PHASE IMPLEMENT            5 files written
▸ PHASE RUN                  serving on port 8600 (http 200 in 1 ms)
▸ PHASE OBSERVE              8 components visible · 0 console errors · mobile layout ok
▸ PHASE TEST                 14 passed / 0 failed
▸ PHASE COMPARE              similarity 0.84 · 8 matched · 0 missing · 6 findings raised
▸ PHASE REPAIR               6 repairs applied across 1 file
▸ ...                        similarity 0.88, all contrast findings resolved
⇒ DECISION complete          quality target met: similarity 0.88 ≥ 0.85, tests passing, no majors
★ VERDICT verified           confidence 0.96
```

---

## Architecture

```
frontend/ (vanilla JS control centre, SSE, sandboxed preview iframe)
        │  REST + /api/stream + /preview/…   (token header, or short-lived scoped ticket)
helix/api/app.py          request context: authenticate → own → authorize → rate limit → govern
        │
  helix/identity.py       local · hashed API tokens · OIDC (HS256 shared secret or JWKS)
  helix/tickets.py        signed, expiring, single-purpose read tickets
  helix/authz.py          permissions × roles × resource ownership (404, never 403)
  helix/ownership.py      project → run → artifact lineage
  helix/ratelimit.py      tiered token buckets per client
  helix/governance.py     per-principal concurrency and budget rails
        │
helix/orchestrator/       engine.py — persistent RunState, phase machine, checkpoints
                          policy.py — bounded, explainable termination
  helix/cancellation.py   cooperative cancel tokens; one terminal transition per run
  helix/checkpoints.py    git commits + filesystem snapshots, verified rollback
        │
helix/agents/             14 capability-keyed agents
helix/llm/                router.py (scoring, health, circuit breakers, failover)
                          adapters/ (openai family · anthropic · google · ollama · deterministic)
helix/synthesis/          nlu → blueprint → emit (component renderers + surgical editors)
helix/workspace/          jailed filesystem + repo profiling (adopts existing projects)
helix/execution/          allow-listed commands + supervised app processes
helix/observe/            vision.py (CV) · browser.py (Playwright) · compare.py (findings)
        │
  helix/persistence.py    SQLite backend behind a store interface; schema migrated in place
  helix/store.py          projects, runs, events, artifacts
  helix/bus.py            thread-safe event fan-out → SSE + persisted history
  helix/secrets.py        credential store + scrubbed child environments
  helix/health.py         liveness, readiness, draining
  helix/observability.py  request ids, structured logs, redaction
```

### Agents

Agents are organised by **capability**, not by headcount. `helix/agents/registry.py` maps
capability → agent, so adding a capability never changes the orchestrator:

| Group | Capabilities |
| --- | --- |
| Intelligence | `requirements`, `reference_analysis`, `architecture`, `planning`, `repo_intelligence` |
| Engineering | `coding`, `editing`, `debugging` |
| Runtime | `execution`, `browser_observation`, `testing` |
| Quality | `visual_analysis`, `comparison`, `missing_piece_analysis`, `verification` |

### Model selection

`CapabilityRequest(needs={coding: 0.9, structured_output: 0.85}, hard=[vision], min_context_tokens=…)`
is scored against every catalogue entry:

```
score = w_fit·fit + w_reliability·health + w_cost·price + w_latency·speed + w_context·headroom
```

with policy weights (`quality` / `balanced` / `economy`), hard-capability and context
exclusions, EWMA reliability and per-model circuit breakers. A request is a **floor**:
a modest need never over-provisions an expensive model. Routing is **per credential
owner**: a model is a candidate only if the caller — or the installation — has a usable
credential for its provider, so one account's key never routes another account's work.
Every decision stores the full ranking, each exclusion reason and each attempt, and the UI
shows it (**Models** tab, plus a live routing simulator under ⚙ Providers).

Failover covers auth, quota, rate limit, timeout, outage, network, malformed response and
unsupported capability. Retryable kinds retry the same model once; terminal kinds move down
the chain. The task context (messages *and* structured payload) is carried unchanged, and
`model.failover` events surface in the UI. When an account's provider hits its limit the
chain continues with the next provider using the *same* caller's credentials; when nothing
is left, the run receives a `model.exhausted` event with a written explanation — which
providers were tried, which have no credential for this account, and what to add — rather
than a bare failure.

### Reference-driven development

`vision.analyse_image` measures: background mode, k-means palette and accent, typography
rhythm, and region hypotheses with evidence strings, e.g.

```
sidebar  0.67  "content-free vertical corridor at x=104px with content on both sides;
                the left column carries content across 31 % of the page height"
chart    0.93  "ragged top edge across the band (σ 0.20 of band height) over 78 % of the
                width — plotted data, not text rows"
table    0.85  "6 evenly repeating horizontal rows with 8.6 aligned text runs each"
```

Those hypotheses become `ComponentSpec(source="reference", evidence=…)` entries merged with
the text requirement — the reference owns visual identity, the text owns intent and naming.
Negation in the requirement text is clause-bounded, so "I don't want a hero. Add a navbar"
excludes the hero and keeps the navbar.

### Observation and comparison

Each iteration loads the running app in Chromium at desktop **and** mobile, capturing a
screenshot artifact, per-component geometry and computed styles, console errors, failed
requests, load timing, horizontal overflow, and an alpha-composited WCAG contrast audit
(all offenders, deduped per selector — reporting only the worst one turns repair into
whack-a-mole). Comparison scores
`0.45·structural + 0.20·layout + 0.12·palette + 0.23·content` and raises findings with
identity `(kind, component, title)`, so they can be tracked across iterations:
`open → fixing → resolved`, and `resolved → regressed` if they come back.

The layout channel is dominated by pixel similarity against the reference, and its finding
escalates with the margin — `minor` below SSIM 0.55, `major` below 0.40, `blocker` below
0.25 — so a render that does not look like the reference cannot be reported as complete.
Page-level divergence is repairable: the planner tightens the band of the render that
differs most (top, middle or bottom of the 3×3 cell map) instead of leaving the finding
open and unactionable.

---

## Security and operations

### Authentication

`HELIX_AUTH_MODE` selects *how a caller proves who they are*; it never selects what they
may do.

| Mode | Behaviour |
| --- | --- |
| `local` (default) | Development only. An anonymous caller is the local operator — and startup **fails** if the bind address is not loopback. |
| `token` | Long-lived API tokens, stored as PBKDF2/SHA-256 hashes with a per-token salt, compared in constant time. |
| `oidc` | Provider-neutral bearer JWTs: HS256 with a shared secret, or RS256 verified against a JWKS endpoint (cached, refetched on unknown `kid`). |

The control centre sets no cookies and writes no credentials to browser storage, so no
ambient authority exists for another site to abuse. Where a browser must load something
without running script — the SSE stream, a screenshot, the preview iframe — the UI mints a
**ticket** instead: HMAC-SHA256 over a payload naming exactly one scope (`stream`,
`artifacts`, `preview:<project>`), with a 90 s / 300 s / 900 s TTL. A ticket establishes
*who*, never *what*: ownership is still checked on every request. Set `HELIX_TICKET_SECRET`
for multi-process deployments, otherwise the key is per-process and tickets die on restart.
A ticket minted with an API token records that token's id and is re-checked on every use, so
revoking or disabling the token invalidates its outstanding tickets immediately.

### Bring your own key

Every principal can bring its own provider credentials. `POST
/api/me/providers/{provider}/credentials` stores a key **owned by the caller**; it is used
only for that caller's runs, is never readable back (the API returns a masked fingerprint
such as `sk-…3456`), and falls back to an installation-wide platform key only when the
caller has not supplied one. Keys are persisted to `data/user_secrets.json` (0600, outside
any served directory) so they survive a restart, and they are included in the
value-based leak scan that guards SSE, the event log and artifacts. Re-pointing an existing
key at a different `base_url` requires re-supplying the key, so a stored credential can
never be redirected to another host. Managing the *shared* platform credential remains an
admin action (`POST /api/providers/{provider}/credentials`).

### Authorization

`helix/authz.py` answers one question — is this principal allowed to perform this action on
*that* resource — with an explicit `Permission` vocabulary (`project:read`, `run:cancel`,
`workspace:write`, `execution:control`, `credential:manage`, `rollback:perform`, `admin`, …)
checked against ownership of the resource. A resource the caller may not see returns the
**same** 404 body as one that does not exist, so no endpoint becomes an existence oracle;
platform-level permission failures (which name no resource) return 403.

### Rate limits and governance

Two independent systems. Rate limits are per-client token buckets across eight tiers, so a
caller cannot spend one budget to bypass another: reads 600/min, writes 120/min, run
creation 10/5 min, project creation 20/h, browser sessions 20/min, model calls 120/min,
upload bytes 64 MB/5 min, failed credentials 20/min. Governance is per-principal and holds
even in autonomous mode: 3 concurrent runs, 1 per project, 2 browser sessions, 160 model
calls and 10 iterations per run, 900 s execution, 12 MB per uploaded file, and a daily
model spend cap per account (`HELIX_GOV_DAILY_SPEND_USD`, default $5; `0` disables it).
Spend is metered per credential owner and reported by `/api/usage`, so a bring-your-own-key
caller can see exactly what their key cost today.

### Cancellation, checkpoints and rollback

Cancellation is cooperative and idempotent, and always wins a race against completion: a
run cancelled mid-verification is `CANCELLED`, never `COMPLETED`. Checkpoints are git
commits plus filesystem snapshots (the snapshot path is the fallback, so a missing or broken
git can never stop a run). A repair that makes the application measurably worse — it stopped
serving, tests started failing, blocking findings rose, or similarity fell by more than
`HELIX_REGRESSION_SCORE_DROP` — is rolled back and re-verified. Adopted user repositories
are checkpointed but never rewritten.

### What generated code can and cannot do

* The preview runs in an iframe with `sandbox="allow-scripts"` and no same-origin, and both
  the preview and the control UI send a CSP with `frame-ancestors` — generated script cannot
  reach the control plane's DOM or APIs.
* Generated app processes get a scrubbed environment, never the host's: provider keys,
  tokens and connection strings are stripped.
* Commands run from an allowlist as argv lists with `shell=False`; shell binaries are
  refused unless `HELIX_ALLOW_SHELL=1`; a path-form binary is rejected unless it is the
  system interpreter, a tool on `PATH`, or the project's own `node_modules/.bin`.
* The workspace jail rejects traversal, absolute paths and symlink escapes, enforces the
  extension and size caps and the per-run file budget (`max_files_touched`), and keeps
  bounded backups on every overwrite and delete.
* Credentials live in `data/secrets.json` / `data/user_secrets.json` or the environment and
  are never serialised to the frontend — only `configured` and a masked fingerprint. Both
  files are **encrypted at rest** (Fernet: AES-128-CBC + HMAC-SHA256, `cryptography`
  package). The key comes from `HELIX_SECRET_KEY` when set (recommended: it is then never on
  disk), otherwise from a generated `data/secret.key` (0600) — in that case anyone who can
  read the whole data directory can decrypt, so back up `data/secret.key` together with the
  stores and keep the directory private. Stores from earlier releases are re-encrypted in
  place on first use. A store that cannot be decrypted (lost key, tampering) is never
  overwritten: lookups treat it as empty and writes fail with `503
  credential_store_unavailable`. `python -m helix --check-config` reports the state. Every bus event and persisted event
  is redacted. A provider `base_url` must be a public http(s) host: every spelling of a
  loopback, private, link-local or cloud-metadata address (decimal, hex, octal, short forms,
  IPv4-mapped IPv6) is refused, as is a hostname that resolves to one. Requests to a
  user-supplied base URL resolve the name once, refuse non-public answers and connect to that
  checked address (no DNS-rebinding window, no redirects), and provider error bodies are never
  echoed — only a provider's JSON `error.message`.
* The observation browser keeps Chromium's sandbox on (it is disabled only when running as
  root, where Chromium cannot sandbox, or with `HELIX_BROWSER_NO_SANDBOX=1`) and can reach
  loopback only: generated pages cannot call the internet or the LAN.

### Terminal security

The IDE terminal is **disabled by default** and `POST /api/projects/{id}/terminal/exec`
answers `503 terminal_disabled`. CODRA has no verified OS-level sandbox for commands typed in
a browser, and an allowlist plus a working-directory check is not one, so it does not run
them. Everything else in the IDE (files, diffs, AI chat, runs, preview) works without it;
`GET /api/terminal/status` returns the reason shown in the UI.

A single local operator may opt in with `HELIX_TERMINAL=host`. This is accepted only with
`local` auth on a loopback bind, and is refused in `token`/`oidc` deployments. It is an
**unsandboxed host shell**: commands run as your user with the command allowlist, a
working directory that must resolve inside the project, a scrubbed environment (no provider
keys or tokens), a 30-second timeout and process-group cleanup. It can still read any file
your account can read. Do not enable it on a shared machine.

### Host and origin checks

Every request must name this server in its `Host` header (loopback names, plus anything in
`HELIX_ALLOWED_HOSTS`); anything else gets `421`, which defeats DNS rebinding. State-changing
API requests (`POST`/`PUT`/`PATCH`/`DELETE`) with a foreign `Origin`, `Origin: null`, or
`Sec-Fetch-Site: cross-site` get `403`, so a page on another site (or a sandboxed preview)
cannot drive the API with the user's local session. Add extra trusted origins with
`HELIX_ALLOWED_ORIGINS`.

### The completion gate

The full gate requires **all** of: the policy's last decision was `complete`; the verifier's
verdict is `verified` or `partial`; the latest test report has zero failures; the runtime is
healthy; no blocker/major finding is open; and no critical requirement is unresolved. The
gate is a pure predicate over the run's evidence, so it can be tested arm by arm;
`tests/test_quality_gate.py` does that for every refusal.

Every finished run also carries a `verification_state` and an explanation:

| State | Meaning | Run status |
| --- | --- | --- |
| `VERIFIED` | Full gate passed with a rendered-page (browser) observation and a `verified` verdict | `completed` |
| `PARTIALLY_VERIFIED` | Every check that could run passed, but some evidence was unavailable — typically no browser, so rendering was checked only by static source analysis | `completed` |
| `FAILED` | Real negative evidence: failing tests, unhealthy runtime, open blocker/major findings, or requirements missing/incorrect | `failed` |
| `BLOCKED` | No verification evidence could be gathered at all | `failed` |

A missing browser on its own never produces `FAILED`. Without a browser, a component found
in the source is `UNVERIFIABLE`, never `MISSING`; a component absent from the source is still
`MISSING`.

### Persistence, readiness and shutdown

State lives in SQLite. Access goes through a store interface designed for a server backend,
but **this build ships the SQLite implementation only**: a `postgres://` `HELIX_DATABASE_URL`
is rejected at startup with an explicit "not implemented" error rather than silently falling
back. The schema is migrated in place, so an existing database is upgraded rather than
discarded. `/api/live` is liveness, `/api/ready` is readiness (cheap, no expensive probes,
and it flips to draining immediately during shutdown). Graceful shutdown stops accepting
connections, cancels or finalises every non-terminal run, and closes browsers and the
database — so a restart never strands a run in `RUNNING`.

### Safety and human control

* Supervised mode raises approval checkpoints (plan approval, iteration-limit extension) that block the loop until answered.
* Budgets: iterations, wall clock, model calls, files touched, repair attempts per finding.
* Every phase transition, agent call, model decision, file change, finding and policy decision is published to `/api/stream` and persisted, so a run can be replayed and audited.

---

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `HELIX_HOST` / `HELIX_PORT` | `127.0.0.1` / `8080` | Bind address. Non-loopback with `local` auth is refused. |
| `HELIX_ENV` | `development` | `production` forbids anonymous `local` auth outright. |
| `HELIX_DATA_DIR` / `HELIX_WORKSPACES_DIR` | `data/` / `workspaces/` | Runtime state and project roots. |
| `HELIX_DATABASE_URL` | `sqlite:///…/helix.db` | Persistence backend (SQLite only in this build). |
| `HELIX_AUTH_MODE` | `local` | `local`, `token`, `oidc`. |
| `HELIX_OIDC_{ISSUER,AUDIENCE,JWKS_URL,SHARED_SECRET,ROLE_CLAIM}` | — | OIDC verification. |
| `HELIX_TICKET_SECRET` | per-process | Ticket signing key (set it for multi-process). |
| `HELIX_TRUST_PROXY_HEADERS` | `0` | Honour `X-Forwarded-For` (only behind a trusted proxy). |
| `HELIX_RATE_LIMIT`, `HELIX_RL_*` | on | Per-tier rate limits. |
| `HELIX_GOV_*` | see above | Per-principal concurrency and budgets. |
| `HELIX_GOV_DAILY_SPEND_USD` | `5.0` | Per-account model spend ceiling per UTC day (`0` disables). |
| `HELIX_GIT_CHECKPOINTS`, `HELIX_AUTO_ROLLBACK`, `HELIX_REGRESSION_SCORE_DROP` | on, on, `0.05` | Checkpoint and rollback behaviour. |
| `HELIX_SHUTDOWN_{GRACE_S,CANCEL_RUNS,STOP_RUNTIMES}` | `20`, on, on | Graceful shutdown. |
| `HELIX_ALLOW_SHELL` | `0` | Permit `sh`/`bash`/`powershell`/`cmd`. |
| `HELIX_SECRET_KEY` | — | Key (or passphrase) for credential encryption at rest; default: generated `data/secret.key`. |
| `HELIX_TERMINAL` | `disabled` | `host` = unsandboxed IDE terminal for a single local operator (see *Terminal security*). |
| `HELIX_ALLOWED_HOSTS` | — | Extra `Host` names accepted besides loopback (e.g. a reverse-proxy name). |
| `HELIX_ALLOWED_ORIGINS` | — | Extra origins allowed to make state-changing API calls. |
| `HELIX_BROWSER` | `1` | Real browser observation. |
| `HELIX_BROWSER_NO_SANDBOX` | `0` | Launch Chromium with `--no-sandbox` (only where it cannot sandbox). |
| `HELIX_DEMO_USE_REAL_DATA` | `0` | Let `scripts/demo_run.py` use the real data directory (default: a temp dir). |
| `HELIX_ROUTING_POLICY` | `balanced` | `quality`, `balanced`, `economy`. |

---

## Tests

```bash
python3 -m pytest                    # backend suite: no network, no real browser
npm test                             # frontend unit tests (node --test)
npx playwright test --workers=1      # IDE browser checks (needs Chromium; starts the server)
```

Last verified run (2026-12-05, CPython 3.11.2, Linux): **678 passed, 0 skipped** backend;
**20/20** frontend. Playwright was not run in that environment (Chromium could not be
downloaded). Symlink tests are skipped on Windows hosts without symlink privileges.
`tests/test_repair_regressions.py` and `tests/test_repair_ai_chat.py` hold the regression
tests for the repaired defects; the AI-chat tests use **stub providers** (no real model).
`.github/workflows/ci.yml` (Linux and Windows, Python 3.11 and 3.12) is provided but has
**not yet been executed**; treat it as untested until its first green run.

| Area | Files | Covers |
| --- | --- | --- |
| Completion gate | `test_quality_gate.py` | Every refusal arm of the gate, and the one shape of evidence that allows `COMPLETED` |
| Policy | `test_policy.py`, `test_production2.py` | Every termination path, budget checkpoints, "runtime down may never be reported as success" |
| Routing | `test_router.py` | Capability fit, policy weighting, hard/context exclusions, retry vs failover, circuit breakers, tolerant JSON |
| Auth & authz | `test_auth.py`, `test_auth_hardening.py` | Token hashing, constant-time verify, ownership lineage, anonymous refusal, unsafe-boot refusal, 404-not-403 |
| Tickets | `test_tickets.py` | Scope confinement, expiry, tampered signatures, preview/stream/artifact scoping |
| Rate limits & governance | `test_ratelimit.py`, `test_governance_wiring.py` | Tier isolation, 429 not 500, per-project run exclusion, stream caps |
| Cancellation | `test_cancellation.py`, `test_cancel_races.py`, `test_browser_isolation.py` | Idempotence, cancel-wins races, subprocess kill, per-session browser isolation |
| Checkpoints & rollback | `test_checkpoints.py`, `test_rollback_safety.py`, `test_auto_rollback.py`, `test_git_runner.py` | Snapshot/commit/restore, adopted-repo safety, verified rollback, automatic rollback on regression |
| Workspace | `test_workspace.py`, `test_security_regressions.py` | Traversal, absolute paths, protected dirs, size caps, backups, checkpoint escapes |
| Synthesis | `test_pipeline.py`, `test_stacks.py` | Requirements → spec → markup, provenance, WCAG-AA defaults, stack detection |
| Vision / observation | `test_vision.py` | CV regression against the committed `reference_dashboard.png` fixture — regions, confidence floors, evidence strings |
| API & platform | `test_api.py`, `test_platform.py`, `test_persistence_contract.py`, `test_project_deletion.py` | REST contracts, guards (400/413/415/404), credential non-disclosure, migrations, lifecycle, deletion |
| Security | `test_security.py`, `test_body_limits.py`, `test_child_env.py`, `test_hardening.py` | CSP, sandbox, upload caps, scrubbed child env, shell refusal |
| Bring your own key | `test_byok.py` | Owner-scoped credentials, persistence across restart, per-user routing and circuit isolation, cross-provider failover on quota, spend cap, exhaustion message |
| Streaming & ops | `test_stream_isolation.py`, `test_readiness_shutdown.py`, `test_jobs_seam.py` | SSE per-principal isolation, draining, graceful shutdown, job seam |

`scripts/demo_run.py` is the headless end-to-end driver. It uses a temporary data directory
unless `HELIX_DEMO_USE_REAL_DATA=1`.

---

## HTTP surface

Every route except `/api/live`, `/api/health`, `/api/ready`, the OpenAPI docs and the static
shell requires authentication; every project/run/artifact route additionally checks
ownership.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/live` | Liveness (no dependencies, no detail) |
| `GET` | `/api/ready` | Readiness, including draining during shutdown |
| `GET` | `/api/health` | Platform state: browser, budgets, projects, active runs |
| `GET` | `/api/me` · `/api/usage` | Caller identity and budget consumption |
| `GET` | `/api/agents` | Capability registry |
| `GET` | `/api/models` | Catalogue, health, last routing decisions |
| `POST` | `/api/models/policy` · `/api/models/simulate` | Routing policy, and "who would win and why" |
| `GET` | `/api/providers` | Configured providers (masked fingerprints only) |
| `POST` | `/api/providers/{provider}/credentials` | Write-only credential store |
| `GET/POST/DELETE` | `/api/credentials` · `/api/credentials/{token_id}` | Issue, list and revoke API tokens |
| `POST/DELETE` | `/api/me/providers/{provider}/credentials` | Store or remove **your own** provider key (bring your own key) |
| `GET/POST` | `/api/projects` | List and create projects |
| `GET/DELETE` | `/api/projects/{project_id}` | Inspect or delete a project |
| `GET` | `/api/projects/{project_id}/file` | Read a whole file with its sha256; binary/oversized files are `editable: false` with no content |
| `POST/DELETE` | `/api/projects/{project_id}/file` | Write (with optional `expected_sha256`, 409 when stale) or delete (`recursive` for folders) |
| `POST` | `/api/projects/{project_id}/file/{rename,copy,mkdir}` | Byte-preserving rename/copy (409 if the target exists), create folder |
| `GET` | `/api/projects/{project_id}/files` | Bounded file tree |
| `POST` | `/api/projects/{project_id}/ai/chat` | IDE assistant; `503 no_model_available` without an external model, classified provider errors otherwise |
| `GET/POST` | `/api/projects/{project_id}/ai/diff` | List / create review-before-apply diff sets |
| `POST` | `/api/projects/{project_id}/ai/diff/{accept,reject}` | Apply (hash-checked, checkpointed, single-use) or discard proposed changes |
| `GET` | `/api/terminal/status` | Whether the terminal is enabled, and why not |
| `POST` | `/api/projects/{project_id}/terminal/{exec,stop}` | Terminal (disabled by default, see *Terminal security*) |
| `GET/POST/PATCH/DELETE` | `/api/projects/{project_id}/conversations` · `/api/conversations/{id}[/messages]` | Project conversations |
| `POST` | `/api/projects/{project_id}/runtime/{action}` | start · restart · stop the app process |
| `GET` | `/api/projects/{project_id}/checkpoints` | Project checkpoint index |
| `GET` | `/api/runs` | Run history |
| `POST` | `/api/projects/{project_id}/runs` | Start a run (multipart: request, mode, max_iterations, reference images) |
| `GET` | `/api/runs/{run_id}` · `/…/report` · `/…/events` | Full run state, markdown report, persisted events |
| `POST` | `/api/runs/{run_id}/cancel` | Cooperative cancellation |
| `POST` | `/api/runs/{run_id}/checkpoints/{checkpoint_id}` | Answer an approval checkpoint |
| `GET` | `/api/runs/{run_id}/checkpoints` | Per-run checkpoints |
| `POST` | `/api/runs/{run_id}/rollback/{checkpoint_id}` | Verified rollback to a checkpoint |
| `GET` | `/api/stream?run_id=` | SSE: every agent, model, file, test, finding and decision |
| `GET` | `/api/artifacts/{artifact_id}` | Screenshots, references, reports |
| `POST` | `/api/tickets` | Mint a scoped read ticket |
| `GET` | `/preview/{project_id}/{path}` | Proxied preview of the generated application |
| `GET` | `/preview-t/{ticket}/{project_id}/{path}` | Same, authenticated by ticket (used by the iframe) |
| `GET` | `/static/{js,monaco}/…` · `/static/styles.css` · `/` | Control-centre shell assets only (public by design; every API call still needs a principal) |

---

## Extending

* **New provider** — subclass `ProviderAdapter` (or `OpenAICompatibleAdapter`), register it in `ModelRouter.adapters`, add cards to `helix/llm/models.json`. Nothing above the adapter changes.
* **New agent capability** — implement `Agent`, add it to `AGENTS`; it is routed by capability.
* **New component type** — add a renderer to `helix/synthesis/emit.py` and a detector signature to `helix/observe/vision.py`; the comparator and repair planner pick it up automatically.
* **New finding kind** — add it to `FindingKind`, raise it in `compare.py`, and teach `repair.plan` an op for it.
* **New permission or rate tier** — add it to `authz.Permission` (and the role table) or `config.RateLimitSettings`; the API decorators pick it up without touching the orchestrator.