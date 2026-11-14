/* Helix control centre — state, live stream wiring, and interaction handlers. */
(() => {
  const { $, $$, esc, toast, pct, num } = UI;

  const state = {
    projects: [],
    runsIndex: [],
    projectId: null,
    runId: null,
    run: null,
    tab: 'activity',
    evidenceView: 'preview',
    selectedFile: null,
    liveEvents: [],
    models: null,
    health: null,
    reportMd: null,
    previewNonce: Date.now(),
    pendingFiles: [],
    es: null,
    streamGeneration: 0,
    previewSrc: null,
    refreshTimer: null,
  };

  /* ───────────────────────── data loading ───────────────────────── */
  async function loadProjects() {
    state.projects = await API.projects();
    if (!state.projectId && state.projects.length) state.projectId = state.projects[0].id;
    renderRail();
  }

  async function loadRuns() {
    state.runsIndex = await API.runs(state.projectId || undefined);
    renderRail();
  }

  async function loadRun(runId, { silent = false } = {}) {
    if (!runId) return;
    try {
      const run = await API.run(runId);
      state.run = run;
      state.runId = run.id;
      state.projectId = run.project_id;
      // The preview iframe cannot send an auth header either; resolve the URL
      // it should load (a ticketed path under token auth, plain otherwise).
      state.previewSrc = run.preview ? await API.previewSrc(run.project_id).catch(() => null) : null;
      if (run.status === 'completed' || run.status === 'failed') {
        if (state.reportMd === null) {
          try { state.reportMd = await API.report(run.id); } catch (_) { state.reportMd = ''; }
        }
      }
      renderRun();
    } catch (err) {
      if (!silent) toast(`Could not load run: ${err.message}`, 'bad');
    }
  }

  /** debounced refetch — the stream tells us *when*, the REST snapshot is the truth */
  function scheduleRefresh(delay = 260) {
    clearTimeout(state.refreshTimer);
    state.refreshTimer = setTimeout(() => {
      loadRun(state.runId, { silent: true });
      loadRuns().catch(() => {});
    }, delay);
  }

  async function loadMeta() {
    try {
      state.health = await API.health();
      const b = state.health.browser;
      const el = $('#cap-browser');
      el.textContent = b.available ? 'playwright ready' : 'unavailable';
      el.className = `chip ${b.available ? 'ok' : 'bad'}`;
      el.title = b.detail || '';
      $$('.policy-btn').forEach((btn) =>
        btn.classList.toggle('active', btn.dataset.policy === state.health.routing_policy));
    } catch (_) { /* health is best-effort */ }
    try {
      state.models = await API.models();
      const live = (state.models.providers || []).filter((p) => p.available);
      const el = $('#cap-providers');
      el.textContent = `${live.length}/${(state.models.providers || []).length}`;
      el.className = 'chip ' + (live.length > 1 ? 'ok' : 'warn');
      el.title = (state.models.providers || [])
        .map((p) => `${p.provider}: ${p.available ? 'available' : 'no credential'}`).join('\n');
      $('#cap-calls').textContent = state.models.totals ? state.models.totals.calls : 0;
    } catch (_) {}
  }

  /* ───────────────────────── rendering ───────────────────────── */
  function renderRail() {
    $('#project-list').innerHTML = state.projects.length
      ? state.projects.map((p) => Views.projectRow(p, state.projectId)).join('')
      : '<div class="placeholder tiny">No projects yet.</div>';
    const runs = state.runsIndex;
    $('#run-count').textContent = runs.length ? `${runs.length}` : '';
    $('#run-list').innerHTML = runs.length
      ? runs.map((r) => Views.runRow(r, state.runId)).join('')
      : '<div class="placeholder tiny">No runs yet.</div>';
  }

  function renderTicker() {
    const run = state.run;
    const host = $('#run-ticker');
    if (!run) { host.innerHTML = '<span class="ticker-idle">No active run</span>'; return; }
    const act = (run.activities || []).slice(-1)[0];
    const running = run.status === 'running';
    host.innerHTML = `<div class="ticker">
      ${running ? '<span class="dot"></span>' : ''}
      <span class="tag phase">${esc(run.phase)}</span>
      ${act ? `<span><b>${esc(act.agent)}</b></span>
               <span class="muted">${esc(act.summary || act.capability)}</span>` : ''}
      ${act && act.model_id ? UI.modelTag(act.model_id) : ''}
      <span class="req">${esc(run.request)}</span>
    </div>`;
  }

  function renderRun() {
    const run = state.run;
    if (!run) return;
    $('#run-header').innerHTML = Views.runHeader(run);
    const pipe = $('#pipeline');
    pipe.hidden = false;
    pipe.innerHTML = Views.pipeline(run);
    renderTab();
    renderEvidence();
    renderTicker();
    renderRail();
  }

  function renderTab() {
    const run = state.run;
    const host = $('#tab-body');
    if (!run) { host.innerHTML = '<div class="placeholder">Select or start a run.</div>'; return; }
    const fn = Views[state.tab];
    host.innerHTML = fn ? fn(run, state) : '';
  }

  function renderEvidence() {
    $('#evidence-body').innerHTML = Views.evidence(state.run, state);
    $('#quality-bars').innerHTML = Views.qualityBars(state.run);
  }

  /* ───────────────────────── live stream ───────────────────────── */
  async function connectStream() {
    if (state.es) state.es.close();
    const generation = ++state.streamGeneration;
    let url;
    try {
      // Under token/OIDC auth an EventSource cannot send a header, so the URL
      // carries a short-lived, stream-only ticket minted through the API.
      url = await API.streamUrl(state.runId);
    } catch (err) {
      if (!err.unauthenticated) toast(`Live stream unavailable: ${err.message}`, 'bad');
      return;
    }
    if (generation !== state.streamGeneration) return;      // a newer connect superseded us
    const es = new EventSource(url);
    state.es = es;
    state.liveEvents = [];
    es.onmessage = (msg) => {
      let ev;
      try { ev = JSON.parse(msg.data); } catch (_) { return; }
      if (ev.type === 'stream.open') return;
      onEvent(ev);
    };
    es.onerror = () => {
      // A transient drop reconnects by itself. A refusal (expired ticket, 401)
      // closes the source for good, so mint a fresh ticket and reconnect.
      if (es.readyState === EventSource.CLOSED && generation === state.streamGeneration) {
        setTimeout(() => connectStream().catch(() => {}), 1500);
      }
    };
  }

  const HEAVY = new Set([
    'run.phase', 'run.finished', 'run.error', 'agent.finished', 'comparison.ready',
    'tests.completed', 'verification.ready', 'observation.captured', 'finding.raised',
    'finding.resolved', 'finding.regressed', 'repair.applied', 'file.changed',
    'checkpoint.raised', 'checkpoint.answered', 'policy.decision', 'runtime.started',
    'iteration.started', 'spec.ready', 'plan.ready', 'reference.ready', 'requirements.ready',
  ]);

  function onEvent(ev) {
    if (state.runId && ev.run_id && ev.run_id !== state.runId) return;
    state.liveEvents.push(ev);
    if (state.liveEvents.length > 400) state.liveEvents.splice(0, 100);

    if (ev.type === 'project.created') { loadProjects().catch(() => {}); }
    if (ev.type === 'model.call.succeeded' || ev.type === 'model.call.failed') {
      const el = $('#cap-calls');
      el.textContent = String((parseInt(el.textContent, 10) || 0) + 1);
    }
    if (ev.type === 'model.failover') {
      toast(`Failover: ${ev.payload.failed} → ${ev.payload.next} (${ev.payload.reason})`, 'bad');
    }
    if (ev.type === 'checkpoint.raised') toast('Approval required — see the run header.', '');
    if (ev.type === 'run.finished') {
      state.reportMd = null;
      toast(`Run ${ev.payload.status} — ${ev.payload.verdict || ev.payload.phase} `
            + `after ${ev.payload.iterations} iteration(s) in ${ev.payload.duration_s}s`,
            ev.payload.status === 'completed' ? 'good' : 'bad');
    }
    if (ev.type === 'runtime.started' || ev.type === 'file.changed') {
      state.previewNonce = Date.now();
    }

    if (HEAVY.has(ev.type)) scheduleRefresh();
    else if (state.tab === 'activity') renderTab();
    renderTicker();
  }

  /* ───────────────────────── interactions ───────────────────────── */
  function wireTabs() {
    $('#tabs').addEventListener('click', (e) => {
      const tab = e.target.closest('.tab');
      if (!tab) return;
      $$('.tab').forEach((t) => t.classList.toggle('active', t === tab));
      state.tab = tab.dataset.tab;
      renderTab();
    });

    $('.evidence-head .seg').addEventListener('click', (e) => {
      const btn = e.target.closest('.seg-btn');
      if (!btn) return;
      $$('.seg-btn').forEach((b) => b.classList.toggle('active', b === btn));
      state.evidenceView = btn.dataset.view;
      renderEvidence();
    });

    $('#btn-reload-preview').addEventListener('click', () => {
      state.previewNonce = Date.now();
      renderEvidence();
    });
    $('#btn-open-preview').addEventListener('click', () => {
      // noopener: generated code must never get a handle back to this window.
      if (state.run && state.run.preview) {
        window.open(state.previewSrc || state.run.preview, '_blank', 'noopener,noreferrer');
      } else toast('No running application to open.', 'bad');
    });
  }

  function wireRail() {
    $('#project-list').addEventListener('click', async (e) => {
      const row = e.target.closest('[data-project]');
      if (!row) return;
      state.projectId = row.dataset.project;
      await loadRuns();
      const first = state.runsIndex[0];
      if (first) selectRun(first.id);
      else { state.run = null; state.runId = null; renderRail(); }
    });
    $('#run-list').addEventListener('click', (e) => {
      const row = e.target.closest('[data-run]');
      if (row) selectRun(row.dataset.run);
    });
  }

  async function selectRun(runId) {
    state.runId = runId;
    state.reportMd = null;
    state.selectedFile = null;
    await loadRun(runId);
    connectStream();
  }

  function wireRunHeader() {
    $('#run-header').addEventListener('click', async (e) => {
      if (e.target.id === 'btn-new-run-2') return openRunModal();
      if (e.target.id === 'btn-cancel') {
        try { await API.cancelRun(state.runId); toast('Cancellation requested.'); }
        catch (err) { toast(err.message, 'bad'); }
        return;
      }
      const answer = e.target.closest('[data-answer]');
      if (answer) {
        const cp = e.target.closest('[data-checkpoint]');
        try {
          await API.answer(state.runId, cp.dataset.checkpoint, answer.dataset.answer);
          toast(`Checkpoint answered: ${answer.dataset.answer}`, 'good');
          scheduleRefresh(100);
        } catch (err) { toast(err.message, 'bad'); }
      }
    });

    $('#tab-body').addEventListener('click', (e) => {
      const row = e.target.closest('[data-file]');
      if (row) { state.selectedFile = row.dataset.file; renderTab(); }
    });

    $('#evidence-body').addEventListener('click', async (e) => {
      if (e.target.id === 'btn-start-app') {
        try {
          await API.runtime(state.projectId, 'start');
          toast('Application started.', 'good');
          state.previewNonce = Date.now();
          scheduleRefresh(100);
        } catch (err) { toast(err.message, 'bad'); }
      }
    });
  }

  function wirePolicy() {
    $$('.policy-btn').forEach((btn) => btn.addEventListener('click', async () => {
      try {
        await API.setPolicy(btn.dataset.policy);
        $$('.policy-btn').forEach((b) => b.classList.toggle('active', b === btn));
        toast(`Routing policy: ${btn.dataset.policy}`, 'good');
        loadMeta();
      } catch (err) { toast(err.message, 'bad'); }
    }));
  }

  /* ─────────────────── new run modal ─────────────────── */
  function openRunModal() {
    const sel = $('#run-project');
    sel.innerHTML = state.projects.map((p) =>
      `<option value="${esc(p.id)}" ${p.id === state.projectId ? 'selected' : ''}>${esc(p.name)}</option>`
    ).join('') + '<option value="__new__">＋ New project…</option>';
    $('#run-modal').showModal();
  }

  function wireRunModal() {
    $('#btn-new-run').addEventListener('click', openRunModal);
    $('#btn-browse').addEventListener('click', () => $('#run-files').click());
    $('#run-files').addEventListener('change', (e) => addFiles(Array.from(e.target.files)));

    const dz = $('#dropzone');
    ['dragenter', 'dragover'].forEach((t) => dz.addEventListener(t, (e) => {
      e.preventDefault(); dz.classList.add('hover');
    }));
    ['dragleave', 'drop'].forEach((t) => dz.addEventListener(t, (e) => {
      e.preventDefault(); dz.classList.remove('hover');
    }));
    dz.addEventListener('drop', (e) => addFiles(Array.from(e.dataTransfer.files)
      .filter((f) => f.type.startsWith('image/'))));

    $('#run-form').addEventListener('submit', async (e) => {
      const submitter = e.submitter;
      if (submitter && submitter.value === 'cancel') return;
      e.preventDefault();
      const request = $('#run-request').value.trim();
      if (!request) { toast('Describe what should be built.', 'bad'); return; }
      let projectId = $('#run-project').value;
      const btn = $('#btn-start-run');
      btn.disabled = true;
      try {
        if (projectId === '__new__' || !projectId) {
          const name = request.split(/[.,\n]/)[0].slice(0, 48) || 'New project';
          const project = await API.createProject({ name });
          await loadProjects();
          projectId = project.id;
        }
        const summary = await API.createRun(projectId, {
          request, mode: $('#run-mode').value,
          maxIterations: parseInt($('#run-iterations').value, 10) || 4,
          files: state.pendingFiles,
        });
        $('#run-modal').close();
        state.pendingFiles = []; $('#thumbs').innerHTML = ''; $('#run-request').value = '';
        state.projectId = projectId;
        await loadRuns();
        await selectRun(summary.id);
        toast('Build started.', 'good');
      } catch (err) {
        toast(`Could not start: ${err.message}`, 'bad');
      } finally { btn.disabled = false; }
    });

    $('#btn-new-project').addEventListener('click', async () => {
      const name = prompt('Project name');
      if (!name) return;
      try {
        const p = await API.createProject({ name });
        await loadProjects();
        state.projectId = p.id;
        await loadRuns();
        toast(`Project “${p.name}” created in workspaces/${p.slug}`, 'good');
      } catch (err) { toast(err.message, 'bad'); }
    });
  }

  function addFiles(files) {
    state.pendingFiles = state.pendingFiles.concat(files).slice(0, 4);
    $('#thumbs').innerHTML = '';
    state.pendingFiles.forEach((f) => {
      const img = document.createElement('img');
      img.src = URL.createObjectURL(f);
      img.title = f.name;
      $('#thumbs').appendChild(img);
    });
  }

  /* ─────────────────── providers / routing modal ─────────────────── */
  const CAPS = ['text', 'coding', 'reasoning', 'vision', 'tool_use', 'structured_output',
                'long_context', 'planning', 'analysis', 'agentic'];

  async function openSettings() {
    await loadMeta();
    const providers = await API.providers();
    $('#provider-editor').innerHTML = providers.map((p) => {
      const builtin = p.provider === 'helix_local';
      const own = String(p.credential_ref || '').startsWith('principal:');
      const status = builtin ? 'built-in · no credential required'
        : p.available
          ? `${own ? 'your key' : 'platform key'} ${esc(p.credential || 'configured')}`
          : p.kind === 'local' ? 'endpoint not reachable' : 'no key — add yours below';
      return `
      <div class="provider-row" data-provider="${esc(p.provider)}">
        <div class="name"><b>${esc(p.provider)}</b>
          <small>${esc(p.kind)} · ${p.models.length} model(s)</small>
          <small class="${p.available ? '' : 'dim'}">${status}</small></div>
        ${builtin
          ? '<div class="muted small" style="grid-column: span 3">Deterministic engine — always '
            + 'available, and the last resort in every failover chain.</div>'
          : `<input type="password" placeholder="Your API key (write-only)" data-key>
             <input type="text" placeholder="base URL (optional)" data-url>
             <button class="btn tiny" data-save>Save</button>
             ${own ? '<button class="btn tiny" data-remove>Remove</button>' : ''}`}
      </div>`;
    }).join('');

    $('#model-table').innerHTML = `<table class="data">
      <tr><th>model</th><th>provider</th><th>ctx</th><th>$ in/out</th><th>reliability</th><th>state</th></tr>
      ${(state.models.models || []).map((m) => `<tr>
        <td><b>${esc(m.display_name)}</b><div class="mono tiny dim">${esc(m.id)}</div></td>
        <td>${esc(m.provider)}</td><td class="mono tiny">${(m.context_tokens / 1000).toFixed(0)}k</td>
        <td class="mono tiny">${num(m.cost_in_per_mtok)}/${num(m.cost_out_per_mtok)}</td>
        <td class="mono tiny">${pct(m.health?.reliability ?? 1)}${m.health?.last_error
          ? ` · <span style="color:var(--danger)">${esc(m.health.last_error_kind || 'error')}</span>` : ''}</td>
        <td>${m.available ? '<span class="pill passed">available</span>'
                          : '<span class="pill skipped">inactive</span>'}</td></tr>`).join('')}
    </table>`;

    $('#sim-controls').innerHTML = CAPS.map((c) => `<label>${esc(c)}
      <input type="range" min="0" max="1" step="0.05" value="${['coding', 'reasoning'].includes(c) ? 0.8 : 0}" data-cap="${esc(c)}"></label>`).join('')
      + `<label>policy<select id="sim-policy">
          <option value="">(current)</option><option>quality</option><option>balanced</option><option>economy</option>
        </select></label>`;
    runSimulation();
    $('#settings-modal').showModal();
  }

  async function runSimulation() {
    const needs = {};
    $$('#sim-controls input[data-cap]').forEach((inp) => {
      const v = parseFloat(inp.value);
      if (v > 0) needs[inp.dataset.cap] = v;
    });
    const prefer = $('#sim-policy').value || null;
    try {
      const d = await API.simulate({ needs, prefer, label: 'simulation' });
      $('#sim-result').innerHTML = `
        <div><b>${d.chosen ? esc(d.chosen) : 'no eligible model'}</b>
          ${d.provider ? `<span class="tag">${esc(d.provider)}</span>` : ''}</div>
        <div class="muted small" style="margin:4px 0">${esc(d.rationale)}</div>
        <div class="mono tiny dim">fallback chain: ${esc((d.chain || []).join(' → '))}</div>
        <table class="data" style="margin-top:6px"><tr><th>candidate</th><th>score</th></tr>
        ${Object.entries(d.scores || {}).sort((a, b) => b[1] - a[1]).map(([k, v]) =>
          `<tr><td class="mono tiny">${esc(k)}</td><td>
            <span class="bar" style="display:inline-block;width:140px;vertical-align:middle">
              <span style="width:${Math.min(100, v * 100)}%"></span></span> ${num(v, 3)}</td></tr>`).join('')}
        </table>
        ${Object.keys(d.excluded || {}).length ? `<details style="margin-top:6px">
          <summary class="small muted">excluded (${Object.keys(d.excluded).length})</summary>
          <table class="data">${Object.entries(d.excluded).map(([k, v]) =>
            `<tr><td class="mono tiny">${esc(k)}</td><td class="dim">${esc(v)}</td></tr>`).join('')}</table>
          </details>` : ''}`;
    } catch (err) {
      $('#sim-result').innerHTML = `<span class="pill failed">${esc(err.message)}</span>`;
    }
  }

  function wireSettings() {
    $('#btn-settings').addEventListener('click', () => openSettings().catch((e) => toast(e.message, 'bad')));
    $('#btn-close-settings').addEventListener('click', () => $('#settings-modal').close());
    $('#settings-modal').addEventListener('input', (e) => {
      if (e.target.matches('#sim-controls input, #sim-policy')) runSimulation();
    });
    $('#settings-modal').addEventListener('change', (e) => {
      if (e.target.id === 'sim-policy') runSimulation();
    });
    $('#provider-editor').addEventListener('click', async (e) => {
      const removeBtn = e.target.closest('[data-remove]');
      if (removeBtn) {
        const provider = removeBtn.closest('[data-provider]').dataset.provider;
        try {
          await API.clearCredential(provider);
          toast(`${provider}: your key removed`, 'good');
          openSettings();
        } catch (err) { toast(err.message, 'bad'); }
        return;
      }
      const btn = e.target.closest('[data-save]');
      if (!btn) return;
      const row = btn.closest('[data-provider]');
      const api_key = row.querySelector('[data-key]').value.trim();
      const base_url = row.querySelector('[data-url]').value.trim();
      if (!api_key && !base_url) { toast('Nothing to save.', 'bad'); return; }
      try {
        const res = await API.setCredential(row.dataset.provider,
          { api_key: api_key || undefined, base_url: base_url || undefined });
        toast(`${res.provider}: ${res.available ? 'available' : 'saved, still unavailable'}`,
              res.available ? 'good' : '');
        row.querySelector('[data-key]').value = '';
        openSettings();
      } catch (err) { toast(err.message, 'bad'); }
    });
  }

  /* ───────────────────────── boot ───────────────────────── */
  /* ───────────────────────── sign-in ───────────────────────── */
  let signInPromise = null;

  /** Ask for a token and resolve once the server accepts it. One prompt at a time. */
  function signIn(message = '') {
    if (signInPromise) return signInPromise;
    const dlg = $('#auth-modal');
    const input = $('#auth-token');
    const errEl = $('#auth-error');
    errEl.textContent = message;
    signInPromise = new Promise((resolve) => {
      const form = $('#auth-form');
      const submit = async (e) => {
        e.preventDefault();
        API.setToken(input.value);
        input.value = '';
        try {
          await API.me();
          await API.refreshTickets();
          form.removeEventListener('submit', submit);
          dlg.close();
          signInPromise = null;
          resolve();
        } catch (err) {
          API.setToken('');
          errEl.textContent = err.unauthenticated
            ? 'That token was not accepted.' : `Could not sign in: ${err.message}`;
        }
      };
      form.addEventListener('submit', submit);
      // Not dismissible with Escape: nothing works until a credential is accepted.
      dlg.addEventListener('cancel', (e) => e.preventDefault());
      dlg.showModal();
      input.focus();
    });
    return signInPromise;
  }

  async function ensureSignedIn() {
    API.onUnauthenticated(() => {
      // A token that stops working (revoked, expired) sends the user back here.
      if (!signInPromise) {
        signIn('Your session is no longer valid. Please sign in again.')
          .then(() => boot2()).catch(() => {});
      }
    });
    try {
      await API.me();
    } catch (err) {
      if (!err.unauthenticated) throw err;
      await signIn();
    }
    await API.refreshTickets().catch(() => {});
    // Tickets are short-lived by design; keep the one used for images fresh.
    setInterval(() => API.refreshTickets().catch(() => {}), 3 * 60 * 1000);
  }

  async function boot2() {
    await loadMeta();
    await loadProjects();
    await loadRuns();
    if (state.runId) await selectRun(state.runId); else connectStream();
  }

  async function boot() {
    wireTabs(); wireRail(); wireRunHeader(); wirePolicy(); wireRunModal(); wireSettings();
    $('#btn-new-run-2')?.addEventListener('click', openRunModal);
    await ensureSignedIn();
    await loadMeta();
    await loadProjects();
    await loadRuns();
    const latest = state.runsIndex[0];
    if (latest) await selectRun(latest.id);
    else connectStream();
    setInterval(loadMeta, 30000);
  }

  boot().catch((err) => toast(`Startup failed: ${err.message}`, 'bad'));
})();
