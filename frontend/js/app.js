/* CODRA AI development workspace — projects, conversations, live agents and preview.
   All displayed state comes from the existing REST/SSE backend; nothing is simulated. */
(() => {
  const { $, $$, esc, toast, num, pct } = UI;

  function domReady() {
    if (document.readyState !== 'loading') return Promise.resolve();
    return new Promise((resolve) => {
      document.addEventListener('DOMContentLoaded', resolve, { once: true });
    });
  }

  function safe(label, fn) {
    try { return fn(); }
    catch (err) {
      console.error(`CODRA ${label} failed:`, err);
      try { toast(`${label}: ${err.message}`, 'bad'); } catch (_) {}
      return null;
    }
  }

  async function safeStep(label, fn, optional = false) {
    try { return await fn(); }
    catch (err) {
      console.error(`CODRA ${label} failed:`, err);
      if (!optional) { try { toast(`${label}: ${err.message}`, 'bad'); } catch (_) {} }
      return null;
    }
  }

  const state = {
    projects: [], projectId: null, project: null,
    conversations: [], conversationId: null, conversation: null,
    runsIndex: [], runId: null, run: null,
    pendingFiles: [], objectUrls: [],
    sending: false, search: '', showAllMessages: false, loadingMessages: false,
    liveEvents: [], seenEvents: new Set(), es: null, streamGeneration: 0,
    viewport: 'desktop', previewScale: 0.3, previewNonce: Date.now(), previewSrc: null,
    inspectTab: 'preview', lastGood: null, stalePreview: false,
    reportMd: null, models: null, health: null,
    panel: 'chat', sidebarCollapsed: false,
    sideW: 264, previewW: 440,
    apiReady: false, ideReady: false, initialized: false, bootError: null,
    wiring: {},
  };

  /* ------------------------------------------------------------------ data */
  async function loadProjects() {
    state.projects = await API.projects();
    if (!state.projects.some((p) => p.id === state.projectId)) {
      state.projectId = state.projects.length ? state.projects[0].id : null;
    }
    if (state.projectId) {
      try { state.project = await API.project(state.projectId); }
      catch (_) { state.project = null; }
    } else state.project = null;
  }

  async function loadConversations() {
    if (!state.projectId) { state.conversations = []; state.conversation = null; return; }
    state.loadingMessages = true;
    try {
      state.conversations = await API.conversations(state.projectId);
    } catch (err) { toast(err.message, 'bad'); state.conversations = []; }
    state.loadingMessages = false;
    const keep = state.conversations.find((c) => c.id === state.conversationId);
    const chosen = keep || state.conversations[0];
    if (chosen) await selectConversation(chosen.id, { refreshList: false });
    else { state.conversation = null; state.conversationId = null; setRun(null); renderAll(); }
  }

  async function selectConversation(id, { refreshList = true } = {}) {
    state.conversationId = id;
    state.loadingMessages = true;
    state.showAllMessages = false;
    renderChat();
    try { state.conversation = await API.conversation(id); }
    catch (err) { toast(err.message, 'bad'); state.conversation = null; }
    state.loadingMessages = false;
    renderChat();
    if (refreshList) await loadConversationsListOnly();
    state.runsIndex = await API.runs(state.projectId).catch(() => []);
    // A conversation keeps its own run history; prefer the most recent one.
    const linked = state.runsIndex.find((r) => r.conversation_id === id);
    if (linked) await loadRun(linked.id, { connect: true });
    else { setRun(null); renderAll(); }
    closeMobilePanels();
  }

  async function loadConversationsListOnly() {
    if (!state.projectId) return;
    state.conversations = await API.conversations(state.projectId).catch(() => []);
  }

  async function setRun(runId) {
    if (!runId) { state.run = null; state.runId = null; state.reportMd = null; return; }
    try {
      state.run = await API.run(runId);
      state.runId = runId;
      state.reportMd = null;
      if (['completed', 'failed', 'cancelled'].includes(state.run.status)) {
        state.reportMd = await API.report(runId).catch(() => '');
      }
      // Remember the last healthy output so a failed iteration cannot destroy it.
      if (state.run.status === 'completed' && state.run.runtime &&
          state.run.runtime.health === 'healthy') {
        const shot = (state.run.artifacts || []).filter((a) => a.kind === 'screenshot').pop();
        if (shot) state.lastGood = { run_id: runId, iteration: state.run.iteration,
                                     artifact: shot.id };
      }
    } catch (err) { toast(err.message, 'bad'); state.run = null; }
  }

  async function findLastGoodArtifact(currentId) {
    for (const row of state.runsIndex.filter((r) => r.status === 'completed'
      && r.id !== currentId).slice(0, 5)) {
      try {
        const r = await API.run(row.id);
        const shot = (r.artifacts || []).filter((a) => a.kind === 'screenshot').pop();
        if (shot) {
          state.lastGood = { run_id: r.id, iteration: r.iteration, artifact: shot.id };
          return;
        }
      } catch (_) { /* ownership or retention removed it; keep looking */ }
    }
  }

  async function loadRun(runId, { connect = false } = {}) {
    await setRun(runId);
    if (state.run && !state.run.preview && !state.lastGood) {
      await findLastGoodArtifact(runId);
    }
    try { state.previewSrc = state.run && state.run.preview
      ? await API.previewSrc(state.projectId) : null; }
    catch (_) { state.previewSrc = null; }
    renderAll();
    if (connect) connectStream(runId);
  }

  /* ---------------------------------------------------------------- stream */
  function connectStream(runId) {
    if (state.es) { state.es.onerror = null; state.es.close(); state.es = null; }
    const generation = ++state.streamGeneration;
    API.streamUrl(runId).then((url) => {
      if (generation !== state.streamGeneration) return;
      const es = new EventSource(url);
      state.es = es;
      es.onmessage = (msg) => {
        let ev;
        try { ev = JSON.parse(msg.data); } catch (_) { return; }
        if (ev.type === 'stream.open') return;
        onEvent(ev);
      };
      es.onerror = () => {
        if (es.readyState === EventSource.CLOSED && generation === state.streamGeneration) {
          setTimeout(() => connectStream(runId).catch(() => {}), 1500);
        }
      };
    }).catch(() => {});
  }

  function eventMessage(ev) {
    const p = ev.payload || {};
    const n = (v) => (v == null ? '—' : String(v));
    switch (ev.type) {
      case 'reference.report_ready':
        return `Reference analysis completed — ${n(p.requirements)} requirement(s) extracted.`;
      case 'requirements.ready':
        return `Requirements extracted — ${n((p.requirements || {}).domain)} · `
          + `${n((p.requirements || {}).components?.length)} component(s).`;
      case 'spec.ready':
        return `Product specification composed — ${n(p.spec?.title)}.`;
      case 'plan.ready':
        return `Development plan generated — ${n(p.plan?.tasks?.length)} task(s).`;
      case 'agent.finished':
        return p.status === 'succeeded'
          ? `${p.agent} completed — ${n(p.summary)}`
          : `${p.agent} failed — ${n(p.error || p.summary)}`;
      case 'runtime.started':
        return `Application execution started on port ${n(p.port)}.`;
      case 'runtime.failed':
        return `Application execution failed — ${n(p.detail)}`;
      case 'observation.captured':
        return `Browser observation completed — ${n(p.components?.length)} component(s) visible, `
          + `${n(p.console_errors)} console error(s).`;
      case 'comparison.ready':
        return `Output compared with requirements — similarity ${num(p.report?.overall_score)}, `
          + `${n(p.report?.missing?.length)} missing component(s).`;
      case 'missing_piece.ready':
        return `Missing-piece analysis completed — ${n(p.unresolved)} unresolved requirement(s).`;
      case 'repair.applied':
        return `Targeted corrections applied — ${n(p.edits?.length)} edit(s) across `
          + `${n(p.files?.length)} file(s).`;
      case 'verification.ready':
        return `Verification completed — verdict ${n(p.report?.verdict)}, `
          + `confidence ${pct(p.report?.confidence)}.`;
      case 'run.finished':
        return `Run ${n(p.status)} after ${n(p.iterations)} iteration(s) in ${n(p.duration_s)}s`
          + (p.verification_state ? ` — ${String(p.verification_state).replace('_', ' ').toLowerCase()}.` : '.');
      case 'run.error':
        return `Run error at phase ${n(p.phase)} — ${n(p.error)}`;
      default: return null;
    }
  }

  async function onEvent(ev) {
    if (state.runId && ev.run_id && ev.run_id !== state.runId) return;
    const key = `${ev.type}:${ev.run_id || ''}:${ev.payload?.activity_id || ''}:${state.liveEvents.length}`;
    state.liveEvents.push(ev);
    if (state.liveEvents.length > 500) state.liveEvents.splice(0, 100);
    if (!state.seenEvents.has(ev.type + (ev.payload?.activity_id || '') + (ev.payload?.iteration || ''))) {
      state.seenEvents.add(ev.type + (ev.payload?.activity_id || '') + (ev.payload?.iteration || ''));
      const text = eventMessage(ev);
      if (text && state.conversationId) {
        try {
          await API.addMessage(state.conversationId, 'assistant', text,
                               { run_id: ev.run_id, event: ev.type });
          await loadConversationsListOnly();
        } catch (_) { /* the run still proceeds if history cannot be written */ }
      }
    }
    if (['run.phase', 'run.finished', 'agent.finished', 'comparison.ready',
         'missing_piece.ready', 'verification.ready', 'runtime.started', 'runtime.failed',
         'checkpoint.raised'].includes(ev.type)) {
      scheduleRefresh();
    }
    if (ev.type === 'runtime.started' || ev.type === 'file.changed') {
      state.previewNonce = Date.now();
    }
    if (ev.type === 'checkpoint.raised') toast('Approval required — see the conversation header.');
    if (ev.type === 'run.finished') {
      const vs = ev.payload.verification_state;
      toast(`Run ${ev.payload.status} — ${vs ? vs.replace('_', ' ').toLowerCase()
                                              : (ev.payload.verdict || ev.payload.phase)}`,
            ev.payload.status !== 'completed' ? 'bad' : (vs === 'PARTIALLY_VERIFIED' ? '' : 'good'));
    }
    renderActivity();
  }

  let refreshTimer = null;
  function scheduleRefresh(delay = 300) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(async () => {
      if (state.runId) await loadRun(state.runId, { connect: false });
      if (state.conversationId) {
        state.conversation = await API.conversation(state.conversationId)
          .catch(() => state.conversation);
      }
      if (state.projectId) state.project = await API.project(state.projectId).catch(() => state.project);
      renderAll();
    }, delay);
  }

  /* --------------------------------------------------------------- render */
  function renderAll() {
    safe('sidebar render', renderSidebar);
    safe('chat render', renderChat);
    safe('activity render', renderActivity);
    safe('preview render', renderPreview);
    safe('status render', renderStatus);
    safe('composer validation', validateComposer);
  }

  function renderSidebar() {
    if (!$('#project-count') || !$('#project-list')) return;
    $('#project-count').textContent = String(state.projects.length);
    $('#chat-count').textContent = String(state.conversations.length);
    $('#project-list').innerHTML = Views.projectRows(state.projects, state);
    $('#conversation-list').innerHTML = Views.conversationRows(state.conversations, state);
    $('#side-foot').textContent = state.project
      ? `${state.project.name} · ${state.runsIndex.length} run(s)` : 'Workspace ready';
    $('#sidebar').classList.toggle('collapsed', state.sidebarCollapsed);
  }

  function nearBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight < 120; }

  function renderChat() {
    const host = $('#chat-messages');
    if (!host || !$('#chat-head')) return;
    const stick = nearBottom(host);
    $('#chat-head').innerHTML = Views.chatHead(state);
    host.innerHTML = Views.chatMessages(state);
    enhanceCode(host);
    if (stick) host.scrollTop = host.scrollHeight;
  }

  function enhanceCode(host) {
    host.querySelectorAll('pre').forEach((pre) => {
      const code = pre.textContent || '';
      pre.innerHTML = UI.highlightCode(code);
      const btn = document.createElement('button');
      btn.className = 'btn ghost tiny copy';
      btn.textContent = 'Copy';
      btn.addEventListener('click', async () => {
        try {
          if (navigator.clipboard) await navigator.clipboard.writeText(code);
          else {
            const ta = document.createElement('textarea');
            ta.value = code; document.body.appendChild(ta); ta.select();
            document.execCommand('copy'); ta.remove();
          }
          toast('Code copied.', 'good');
        } catch (_) { toast('Could not copy code.', 'bad'); }
      });
      pre.appendChild(btn);
    });
  }

  function renderActivity() {
    const host = $('#activity-body');
    if (host) host.innerHTML = Views.activityList(state);
  }

  function renderPreview() {
    const wrap = $('#inspect-body');
    if (!wrap || !$('#preview-foot')) return;
    const [vw] = ({ desktop: [1440], tablet: [834], mobile: [390] })[state.viewport] || [1440];
    const available = wrap.clientWidth || 420;
    state.previewScale = Math.min(1, Math.max(0.22, (available - 24) / vw));
    const stick = nearBottom(wrap);
    wrap.innerHTML = Views.inspect(state.run, state);
    if (stick) wrap.scrollTop = 0;
    const cmp = state.run && state.run.latest_comparison;
    $('#preview-foot').innerHTML = state.run
      ? `run ${esc(state.run.id)} · iteration ${state.run.iteration}/${state.run.max_iterations}`
        + ` · viewport ${esc(state.viewport)} ${vw}px`
        + (cmp ? ` · similarity ${num(cmp.overall_score)}` : '')
      : 'No active run';
    state.stalePreview = false;
  }

  function renderStatus() {
    if (!$('#cap-status')) return;
    $('#cap-status').textContent = state.run ? state.run.status : 'idle';
    $('#cap-status').className = 'chip ' + (state.run && state.run.status === 'failed' ? 'bad'
      : state.run && state.run.status === 'completed' ? 'ok' : '');
    $('#cap-browser').textContent = state.health && state.health.browser
      ? (state.health.browser.available ? 'browser ready' : 'browser off') : 'browser —';
    $('#cap-calls').textContent = state.models && state.models.totals
      ? `${state.models.totals.calls} calls` : '0 calls';
  }

  /* ----------------------------------------------------------- composer */
  function clearAttachments() {
    state.objectUrls.forEach((u) => URL.revokeObjectURL(u));
    state.objectUrls = []; state.pendingFiles = [];
    $('#attach-preview').innerHTML = '';
  }

  function addFiles(files) {
    for (const f of files.slice(0, 8 - state.pendingFiles.length)) {
      if (!f.type.startsWith('image/')) continue;
      const url = URL.createObjectURL(f);
      state.objectUrls.push(url);
      state.pendingFiles.push(f);
      const wrap = document.createElement('div');
      wrap.className = 'thumb';
      const img = document.createElement('img'); img.src = url; img.title = f.name;
      const rm = document.createElement('button');
      rm.className = 'icon-btn tiny'; rm.textContent = '×'; rm.title = `Remove ${f.name}`;
      rm.addEventListener('click', () => {
        URL.revokeObjectURL(url);
        state.objectUrls = state.objectUrls.filter((u) => u !== url);
        state.pendingFiles = state.pendingFiles.filter((x) => x !== f);
        wrap.remove();
      });
      wrap.append(img, rm);
      $('#attach-preview').appendChild(wrap);
    }
    validateComposer();
  }

  function runActive() {
    return state.run && ['queued', 'running', 'paused'].includes(state.run.status);
  }

  function validateComposer() {
    if (!$('#prompt-input') || !$('#send-btn')) return;
    const text = $('#prompt-input').value.trim();
    $('#send-btn').disabled = !text || state.sending || runActive();
    $('#send-btn').title = runActive() ? 'Wait for the current run to finish'
      : 'Send (Enter)';
  }

  async function send(text) {
    if (!text.trim() || state.sending) return;
    if (runActive()) { toast('The current run is still active — wait for it to finish.', 'bad'); return; }
    if (!state.projectId) { toast('Create or select a project first.', 'bad'); return; }
    state.sending = true;
    $('#composer').classList.add('busy');
    validateComposer();
    try {
      if (!state.conversationId) {
        const conv = await API.createConversation(state.projectId,
          text.split(/[.,\n]/)[0].slice(0, 60) || 'New conversation');
        state.conversationId = conv.id;
        state.conversation = conv;
        await loadConversationsListOnly();
      }
      await API.addMessage(state.conversationId, 'user', text);
      const summary = await API.createRun(state.projectId, {
        request: text,
        mode: 'autonomous',
        maxIterations: parseInt($('#run-iterations').value, 10) || 4,
        conversationId: state.conversationId,
        files: state.pendingFiles,
      });
      clearAttachments();
      $('#prompt-input').value = '';
      state.runsIndex = await API.runs(state.projectId).catch(() => state.runsIndex);
      await loadConversationsListOnly();
      await selectConversation(state.conversationId, { refreshList: false });
    } catch (err) {
      toast(`Could not send: ${err.message}`, 'bad');
    } finally {
      state.sending = false;
      $('#composer').classList.remove('busy');
      validateComposer();
    }
  }

  /* ------------------------------------------------------------- dialogs */
  function confirmAction(title, message) {
    $('#confirm-title').textContent = title;
    $('#confirm-message').textContent = message;
    const dlg = $('#confirm-modal');
    return new Promise((resolve) => {
      const done = (value) => {
        $('#confirm-ok').removeEventListener('click', ok);
        $('#confirm-cancel').removeEventListener('click', cancel);
        dlg.removeEventListener('cancel', cancel);
        dlg.close(); resolve(value);
      };
      const ok = () => done(true);
      const cancel = (e) => { if (e) e.preventDefault(); done(false); };
      $('#confirm-ok').addEventListener('click', ok);
      $('#confirm-cancel').addEventListener('click', cancel);
      dlg.addEventListener('cancel', cancel);
      dlg.showModal();
    });
  }

  async function createProject(name, prompt) {
    const project = await API.createProject({ name });
    state.projectId = project.id;
    await loadProjects();
    state.conversations = []; state.conversation = null; state.conversationId = null;
    setRun(null);
    if (prompt) await send(prompt);
    else { await loadConversations(); renderAll(); }
    toast(`Project “${project.name}” created.`, 'good');
  }

  /* --------------------------------------------------------------- wiring */
  function wireTop() {
    $('#btn-drawer').addEventListener('click', () => {
      state.sidebarCollapsed = !state.sidebarCollapsed;
      document.body.dataset.panel = state.sidebarCollapsed ? 'chat' : 'sidebar';
      renderSidebar();
    });
    $$('.mobile-tab').forEach((btn) => btn.addEventListener('click', () => {
      document.body.dataset.panel = btn.dataset.panel;
      state.panel = btn.dataset.panel;
      $$('.mobile-tab').forEach((b) => b.classList.toggle('active', b === btn));
      if (btn.dataset.panel === 'preview') renderPreview();
    }));
    $$('.policy-btn').forEach((btn) => btn.addEventListener('click', async () => {
      try {
        await API.setPolicy(btn.dataset.policy);
        $$('.policy-btn').forEach((b) => b.classList.toggle('active', b === btn));
        toast(`Routing policy: ${btn.dataset.policy}`, 'good');
        await loadMeta();
      } catch (err) { toast(err.message, 'bad'); }
    }));
    $('#btn-new-project').addEventListener('click', () => {
      $('#project-form').reset(); $('#project-modal').showModal(); $('#project-name').focus();
    });
    $('#project-form').addEventListener('submit', async (e) => {
      const submitter = e.submitter;
      if (submitter && submitter.value === 'cancel') return;
      e.preventDefault();
      const name = $('#project-name').value.trim();
      const prompt = $('#project-prompt').value.trim();
      if (!name) return;
      try { $('#project-modal').close(); await createProject(name, prompt); }
      catch (err) { toast(err.message, 'bad'); }
    });
  }

  function wireSidebar() {
    $('#history-search').addEventListener('input', (e) => {
      state.search = e.target.value.trim();
      renderSidebar();
    });
    $('#btn-new-chat').addEventListener('click', async () => {
      if (!state.projectId) { toast('Create a project first.', 'bad'); return; }
      try {
        const conv = await API.createConversation(state.projectId, 'New conversation');
        state.conversations = [conv, ...state.conversations.filter((c) => c.id !== conv.id)];
        state.conversation = conv;
        renderSidebar();
        await selectConversation(conv.id, { refreshList: false });
      } catch (err) { toast(err.message, 'bad'); }
    });
    $('#project-list').addEventListener('click', async (e) => {
      const rename = e.target.closest('[data-project-rename]');
      const del = e.target.closest('[data-project-delete]');
      const row = e.target.closest('[data-project]');
      if (!row) return;
      const id = row.dataset.project;
      if (rename) {
        const p = state.projects.find((x) => x.id === id);
        const name = prompt('Project name', p ? p.name : '');
        if (!name) return;
        try { await API.renameProject(id, name); await loadProjects(); renderAll(); }
        catch (err) { toast(err.message, 'bad'); }
        return;
      }
      if (del) {
        const p = state.projects.find((x) => x.id === id);
        if (!await confirmAction('Delete project', `Delete “${p ? p.name : id}” and its conversations? Runs and artifacts remain in the database.`)) return;
        try {
          await API.deleteProject(id);
          await loadProjects();
          state.conversationId = null; state.conversation = null;
          await loadConversations(); renderAll(); toast('Project deleted.', 'good');
        } catch (err) { toast(err.message, 'bad'); }
        return;
      }
      if (id !== state.projectId) {
        state.projectId = id;
        state.conversationId = null; state.conversation = null;
        setRun(null);
        clearAttachments();
        await loadProjects();
        await loadConversations();
        state.runsIndex = await API.runs(id).catch(() => []);
        renderAll();
      }
    });
    $('#conversation-list').addEventListener('click', async (e) => {
      const rename = e.target.closest('[data-conv-rename]');
      const del = e.target.closest('[data-conv-delete]');
      const row = e.target.closest('[data-conversation]');
      if (!row) return;
      const id = row.dataset.conversation;
      if (rename) {
        const c = state.conversations.find((x) => x.id === id);
        const title = prompt('Conversation title', c ? c.title : '');
        if (!title) return;
        try { await API.renameConversation(id, title); await loadConversationsListOnly(); renderAll(); }
        catch (err) { toast(err.message, 'bad'); }
        return;
      }
      if (del) {
        if (!await confirmAction('Delete conversation', 'Delete this conversation and its messages?')) return;
        try {
          await API.deleteConversation(id);
          if (state.conversationId === id) {
            state.conversationId = null; state.conversation = null; setRun(null);
          }
          await loadConversations(); renderAll(); toast('Conversation deleted.', 'good');
        } catch (err) { toast(err.message, 'bad'); }
        return;
      }
      await selectConversation(id);
      renderAll();
    });
  }

  function wireChat() {
    $('#prompt-input').addEventListener('input', () => {
      $('#prompt-input').style.height = 'auto';
      $('#prompt-input').style.height = Math.min(180, $('#prompt-input').scrollHeight) + 'px';
      validateComposer();
    });
    $('#prompt-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); $('#composer').requestSubmit(); }
    });
    $('#composer').addEventListener('submit', (e) => {
      e.preventDefault();
      send($('#prompt-input').value);
    });
    $('#btn-attach').addEventListener('click', () => $('#attach-input').click());
    $('#attach-input').addEventListener('change', (e) => {
      addFiles(Array.from(e.target.files || [])); e.target.value = '';
    });
    $('#chat-messages').addEventListener('click', (e) => {
      const sug = e.target.closest('[data-suggest]');
      if (sug) { $('#prompt-input').value = sug.dataset.suggest; validateComposer(); $('#prompt-input').focus(); return; }
      if (e.target.id === 'btn-earlier') { state.showAllMessages = true; renderChat(); }
    });
    $('#chat-head').addEventListener('click', async (e) => {
      if (e.target.id === 'btn-cancel' && state.runId) {
        try { await API.cancelRun(state.runId); toast('Cancellation requested.'); }
        catch (err) { toast(err.message, 'bad'); }
        return;
      }
      const answer = e.target.closest('[data-answer]');
      if (answer && state.runId) {
        try {
          await API.answer(state.runId, answer.dataset.checkpoint, answer.dataset.answer);
          toast(`Checkpoint answered: ${answer.dataset.answer}`, 'good');
          scheduleRefresh(100);
        } catch (err) { toast(err.message, 'bad'); }
      }
    });
  }

  function wirePreview() {
    if (window.IDE) return false;
    $$('.seg-btn[data-viewport]').forEach((btn) => btn.addEventListener('click', () => {
      state.viewport = btn.dataset.viewport;
      $$('.seg-btn[data-viewport]').forEach((b) => b.classList.toggle('active', b === btn));
      renderPreview();
    }));
    $('#btn-reload-preview').addEventListener('click', () => {
      state.previewNonce = Date.now(); renderPreview();
    });
    $('#btn-fullscreen').addEventListener('click', () => {
      const body = $('#inspect-body');
      body.classList.toggle('preview-fullscreen');
      renderPreview();
    });
    $('#btn-open-preview').addEventListener('click', () => {
      // noopener: generated code must never receive a handle back to this window.
      if (state.run && state.run.preview) {
        window.open(state.previewSrc || state.run.preview, '_blank', 'noopener,noreferrer');
      } else toast('No running application to open.', 'bad');
    });
    $('#inspect-tabs').addEventListener('click', (e) => {
      const tab = e.target.closest('[data-inspect]');
      if (!tab) return;
      state.inspectTab = tab.dataset.inspect;
      $$('.inspect-tab').forEach((b) => b.classList.toggle('active', b === tab));
      renderPreview();
    });
  }

  function wireResize() {
    const attach = (handle, key, cssVar, min, max) => {
      handle.addEventListener('pointerdown', (e) => {
        handle.setPointerCapture(e.pointerId);
        const startX = e.clientX, start = state[key];
        const move = (ev) => {
          const delta = ev.clientX - startX;
          state[key] = Math.max(min, Math.min(max, start + delta));
          document.documentElement.style.setProperty(cssVar, `${state[key]}px`);
          renderPreview();
        };
        const up = () => {
          handle.removeEventListener('pointermove', move);
          handle.removeEventListener('pointerup', up);
        };
        handle.addEventListener('pointermove', move);
        handle.addEventListener('pointerup', up);
      });
    };
    attach($('#sidebar-resize'), 'sideW', '--side-w', 200, 480);
    attach($('#preview-resize'), 'previewW', '--preview-w', 280, 720);
  }

  /* ------------------------------------------------- settings / sign-in */
  const CAPS = ['text', 'coding', 'reasoning', 'vision', 'tool_use', 'structured_output',
                'long_context', 'planning', 'analysis', 'agentic'];

  async function loadMeta() {
    try {
      state.health = await API.health();
      const b = state.health.browser;
      const cap = $('#cap-browser');
      if (cap) cap.textContent = b.available ? 'browser ready' : 'browser off';
      $$('.policy-btn').forEach((btn) =>
        btn.classList.toggle('active', btn.dataset.policy === state.health.routing_policy));
    } catch (_) {}
    try {
      state.models = await API.models();
      const calls = $('#cap-calls');
      if (calls) calls.textContent = state.models.totals
        ? `${state.models.totals.calls} calls` : '0 calls';
    } catch (_) {}
  }

  async function openSettings() {
    if (!$('#settings-modal') || !$('#provider-editor') || !$('#model-table')
        || !$('#sim-controls') || !$('#sim-result')) {
      toast('Settings dialog is unavailable in this layout.', 'bad');
      return;
    }
    await loadMeta();
    const providers = await API.providers();
    $('#provider-editor').innerHTML = providers.map((p) => {
      const builtin = p.provider === 'helix_local';
      const own = String(p.credential_ref || '').startsWith('principal:');
      const status = builtin ? 'built-in · no credential required'
        : p.available ? `${own ? 'your key' : 'platform key'} ${esc(p.credential || 'configured')}`
          : p.kind === 'local' ? 'endpoint not reachable' : 'no key — add yours below';
      return `<div class="provider-row" data-provider="${esc(p.provider)}">
        <div class="name"><b>${esc(p.provider)}</b><small>${esc(p.kind)} · ${p.models.length} model(s)</small>
          <small class="${p.available ? '' : 'dim'}">${status}</small></div>
        ${builtin ? '<div class="muted small">Deterministic engine — always available.</div>'
          : `<input type="password" placeholder="Your API key (write-only)" data-key>
             <input type="text" placeholder="base URL (optional)" data-url>
             <button class="btn tiny" data-save>Save</button>
             ${own ? '<button class="btn tiny" data-remove>Remove</button>' : ''}`}</div>`;
    }).join('');
    $('#model-table').innerHTML = `<table class="data"><tr><th>model</th><th>provider</th>
      <th>ctx</th><th>reliability</th><th>state</th></tr>
      ${(state.models && state.models.models || []).map((m) => `<tr>
        <td><b>${esc(m.display_name)}</b><div class="mono tiny dim">${esc(m.id)}</div></td>
        <td>${esc(m.provider)}</td><td class="mono tiny">${(m.context_tokens / 1000).toFixed(0)}k</td>
        <td class="mono tiny">${pct(m.health?.reliability ?? 1)}</td>
        <td>${m.available ? '<span class="pill passed">available</span>'
                          : '<span class="pill skipped">inactive</span>'}</td></tr>`).join('')}</table>`;
    $('#sim-controls').innerHTML = CAPS.map((c) => `<label>${esc(c)}
      <input type="range" min="0" max="1" step="0.05" value="${['coding', 'reasoning'].includes(c) ? 0.8 : 0}" data-cap="${esc(c)}"></label>`).join('')
      + `<label>policy<select id="sim-policy"><option value="">(current)</option>
        <option>quality</option><option>balanced</option><option>economy</option></select></label>`;
    runSimulation();
    $('#settings-modal').showModal();
  }

  async function runSimulation() {
    if (!$('#sim-controls') || !$('#sim-policy') || !$('#sim-result')) return;
    const needs = {};
    $$('#sim-controls input[data-cap]').forEach((inp) => {
      const v = parseFloat(inp.value); if (v > 0) needs[inp.dataset.cap] = v;
    });
    try {
      const d = await API.simulate({ needs, prefer: $('#sim-policy').value || null,
                                     label: 'simulation' });
      $('#sim-result').innerHTML = `<div><b>${esc(d.chosen || 'no eligible model')}</b>
        ${d.provider ? `<span class="tag">${esc(d.provider)}</span>` : ''}</div>
        <div class="muted small">${esc(d.rationale)}</div>
        <div class="mono tiny dim">fallback chain: ${esc((d.chain || []).join(' → '))}</div>`;
    } catch (err) { $('#sim-result').innerHTML = `<span class="pill failed">${esc(err.message)}</span>`; }
  }

  function wireSettings() {
    $('#btn-settings').addEventListener('click', () =>
      openSettings().catch((e) => toast(e.message, 'bad')));
    $('#btn-close-settings').addEventListener('click', () => $('#settings-modal').close());
    $('#settings-modal').addEventListener('input', (e) => {
      if (e.target.matches('#sim-controls input, #sim-policy')) runSimulation();
    });
    $('#provider-editor').addEventListener('click', async (e) => {
      const row = e.target.closest('[data-provider]');
      if (!row) return;
      const remove = e.target.closest('[data-remove]');
      if (remove) {
        try { await API.clearCredential(row.dataset.provider); toast('Key removed.', 'good'); openSettings(); }
        catch (err) { toast(err.message, 'bad'); }
        return;
      }
      const save = e.target.closest('[data-save]');
      if (!save) return;
      const api_key = row.querySelector('[data-key]').value.trim();
      const base_url = row.querySelector('[data-url]').value.trim();
      if (!api_key && !base_url) return;
      try {
        const res = await API.setCredential(row.dataset.provider,
          { api_key: api_key || undefined, base_url: base_url || undefined });
        toast(`${res.provider}: ${res.available ? 'available' : 'saved'}`, res.available ? 'good' : '');
        openSettings();
      } catch (err) { toast(err.message, 'bad'); }
    });
  }

  let signInPromise = null;
  function signIn(message = '') {
    if (signInPromise) return signInPromise;
    const dlg = $('#auth-modal'), input = $('#auth-token'), errEl = $('#auth-error');
    if (!dlg || !input || !errEl || !$('#auth-form')) {
      throw new Error('Sign-in dialog is unavailable in this layout');
    }
    errEl.textContent = message;
    signInPromise = new Promise((resolve) => {
      const form = $('#auth-form');
      const submit = async (e) => {
        e.preventDefault();
        API.setToken(input.value); input.value = '';
        try {
          await API.me(); await API.refreshTickets();
          form.removeEventListener('submit', submit);
          dlg.close(); signInPromise = null; resolve();
        } catch (err) {
          API.setToken('');
          errEl.textContent = err.unauthenticated ? 'That token was not accepted.'
            : `Could not sign in: ${err.message}`;
        }
      };
      form.addEventListener('submit', submit);
      dlg.addEventListener('cancel', (e) => e.preventDefault(), { once: true });
      dlg.showModal(); input.focus();
    });
    return signInPromise;
  }

  async function ensureSignedIn() {
    API.onUnauthenticated(() => {
      if (!signInPromise) signIn('Your session is no longer valid. Please sign in again.')
        .then(() => bootData()).catch(() => {});
    });
    try { await API.me(); }
    catch (err) { if (!err.unauthenticated) throw err; await signIn(); }
    await API.refreshTickets().catch(() => {});
    setInterval(() => API.refreshTickets().catch(() => {}), 3 * 60 * 1000);
  }

  function closeMobilePanels() {
    if (window.innerWidth <= 980) document.body.dataset.panel = 'chat';
  }

  async function bootData() {
    await safeStep('metadata', loadMeta, true);
    await safeStep('project list', loadProjects);
    state.runsIndex = state.projectId
      ? await API.runs(state.projectId).catch(() => []) : [];
    await safeStep('conversations', loadConversations, true);
    renderAll();
    const active = state.runsIndex.find((r) => r.status === 'running' || r.status === 'queued');
    if (active) connectStream(active.id);
  }

  const booted = (async function boot() {
    await domReady();
    window.toast = toast;

    for (const [root, label, fn] of [
      ['btn-drawer', 'top bar', wireTop],
      ['project-list', 'sidebar', wireSidebar],
      ['prompt-input', 'chat', wireChat],
      ['inspect-tabs', 'control preview', wirePreview],
      ['sidebar-resize', 'resize', wireResize],
      ['btn-settings', 'settings', wireSettings],
    ]) {
      state.wiring[label] = $(root) ? !!safe(`${label} wiring`, fn) : false;
    }

    document.body.dataset.panel = 'chat';
    validateComposer();

    state.apiReady = await safeStep('session', ensureSignedIn) !== null;
    await bootData();

    const ideStatus = await IDE.init();
    const verification = IDE.verify();
    if (!verification.ok) {
      const message = `IDE initialization incomplete: ${verification.failures.join(', ')}`;
      state.bootError = message;
      console.error(message, verification);
      toast(`${message}. See console for details.`, 'bad');
      throw new Error(message);
    }

    state.ideReady = true;
    state.initialized = true;
    setInterval(() => safeStep('metadata refresh', loadMeta, true), 30000);
    return { ideStatus, verification };
  })();

  window.CODRA = { boot: booted, state, domReady };
  booted.catch((err) => {
    if (!state.bootError) {
      state.bootError = err.message;
      console.error('CODRA startup failed:', err);
      toast(`Startup failed: ${err.message}`, 'bad');
    }
  });
})();
