/* ════════════════════════════════════════════════════════════════════
   CODRA IDE Workspace — vanilla JS frontend
   Handles: file explorer, Monaco Editor, AI assistant, diff review,
   terminal, preview toggle/split, SSE events.
   ════════════════════════════════════════════════════════════════════ */

const IDE = (() => {
  /* ── state ── */
  const state = {
    projectId: null,
    projectName: null,
    mode: "manual", // manual | autonomous
    projects: [],
    files: [],      // {path, bytes, modified, ext}
    openTabs: [],   // [{path, content, language, dirty}]
    activeTab: null,
    editor: null,   // Monaco editor instance
    monaco: null,   // Monaco module
    pendingDiff: null, // {id, changes[]}
    terminalVisible: false,
    previewVisible: false,
    previewSplit: false,
    lastFileChange: 0, // debounce file-change events
    monacoAvailable: false,
    initialized: false,
    apiReady: false,
    projectsLoaded: false,
    selectorPopulated: false,
    fileTreeLoaded: false,
    sseConnected: false,
    wired: {
      toolbar: false, fileExplorer: false, rightPanel: false, aiComposer: false,
      terminal: false, preview: false, resize: false, projects: false, runs: false,
    },
    runId: null,       // autonomous run shown in the Agents panel
    run: null,
    runs: [],
    warnings: [],
  };

  let initPromise = null;
  let initError = null;
  let monacoPromise = null;
  let sse = null;
  let projectSequence = 0;
  let fileSequence = 0;
  let suppressEditorDirty = false;
  let chatBusy = false;

  /* ── DOM refs ── */
  const $ = (id) => document.getElementById(id);
  const $$ = (sel) => document.querySelectorAll(sel);

  /* ── safe element access ── */
  function el(id) {
    const e = $(id);
    if (!e) console.warn(`IDE: element #${id} not found`);
    return e;
  }

  /* ── toast shim ── */
  const toast = (msg, kind = "good") => {
    if (window.toast) { window.toast(msg, kind); return; }
    const host = $('#toasts');
    if (!host) return;
    const div = document.createElement('div');
    div.className = `toast toast-${kind}`;
    div.textContent = msg;
    host.appendChild(div);
    setTimeout(() => div.remove(), 4000);
  };

  /* ── init: one owner, one promise, safe at any call time ── */
  function warn(message) {
    if (!state.warnings.includes(message)) {
      state.warnings.push(message);
      console.warn('IDE:', message);
    }
  }

  async function component(name, fn, optional = false) {
    try {
      return await fn();
    } catch (err) {
      console.error(`IDE ${name} failed:`, err);
      if (!optional) toast(`${name}: ${err.message}`, 'bad');
      warn(`${name}: ${err.message}`);
      return null;
    }
  }

  function init() {
    if (!initPromise) {
      initPromise = initOnce().catch((err) => {
        initError = err;
        state.initialized = false;
        console.error('IDE initialization failed:', err);
        toast('IDE initialization failed: ' + err.message, 'bad');
        throw err;
      });
    }
    return initPromise;
  }

  async function initOnce() {
    /* app.js owns DOM readiness; IDE.init() is called only after domReady() */
    state.apiReady = typeof API !== 'undefined';

    state.wired.toolbar = !!wireToolbar();
    state.wired.fileExplorer = !!wireFileExplorer();
    state.wired.rightPanel = !!wireRightPanel();
    state.wired.aiComposer = !!wireAIComposer();
    state.wired.terminal = !!wireTerminal();
    state.wired.preview = !!wirePreviewOverlay();
    state.wired.resize = !!wireResizeHandles();
    state.wired.projects = !!wireProjectControls();
    state.wired.runs = !!wireRunControls();

    const projects = await component('Projects', loadProjects);
    state.projectsLoaded = projects !== null;
    const select = el('project-select');
    state.selectorPopulated = !!select && select.options.length === state.projects.length;
    if (!state.selectorPopulated) warn('Project selector does not match the loaded project list');

    await component('Models', loadModels, true);
    await component('File tree', () => loadFileTree(), true);
    await component('Monaco', initMonaco, true);

    document.body.setAttribute('data-panel', 'ide');
    state.initialized = true;
    if (state.projectId) connectSSE();
    return getStatus();
  }

  function getStatus() {
    const select = el('project-select');
    return {
      initialized: state.initialized,
      initError: initError ? initError.message : null,
      domReady: document.readyState !== 'loading',
      apiReady: state.apiReady,
      projectsLoaded: state.projectsLoaded,
      projectId: state.projectId,
      selectorPopulated: state.selectorPopulated,
      projectOptionCount: select ? select.options.length : 0,
      wired: { ...state.wired },
      fileExplorerReady: !!el('file-tree'),
      fileTreeLoaded: state.fileTreeLoaded,
      monacoAvailable: state.monacoAvailable,
      monacoInstances: state.editor ? 1 : 0,
      editorReady: !!state.editor,
      aiComposerReady: state.wired.aiComposer,
      previewControlsReady: state.wired.preview,
      previewVisible: state.previewVisible,
      terminalControlsReady: state.wired.terminal,
      terminalVisible: state.terminalVisible,
      sseConnected: state.sseConnected,
      sseInstances: sse ? 1 : 0,
      activeTab: state.activeTab,
      openTabs: state.openTabs.length,
      warnings: [...state.warnings],
    };
  }

  function verify() {
    const status = getStatus();
    const failures = [];
    const checks = {
      apiClient: status.apiReady,
      projectList: status.projectsLoaded,
      projectSelector: status.selectorPopulated,
      toolbar: status.wired.toolbar,
      fileExplorer: status.wired.fileExplorer && status.fileExplorerReady,
      aiComposer: status.wired.aiComposer,
      previewControls: status.wired.preview,
      terminalControls: status.wired.terminal,
      monaco: status.monacoAvailable,
      sse: status.sseConnected,
    };
    const required = ['apiClient', 'projectList', 'projectSelector', 'toolbar',
      'fileExplorer', 'aiComposer', 'previewControls', 'terminalControls'];
    for (const key of required) if (!checks[key]) failures.push(key);
    return {
      ok: failures.length === 0,
      checks,
      failures,
      warnings: status.warnings,
      status,
    };
  }

  /* ── component wiring (idempotent) ── */
  function bind(id, type, handler) {
    const node = el(id);
    if (!node) { warn(`Optional element #${id} missing`); return false; }
    node.addEventListener(type, handler);
    return true;
  }

  function wireToolbar() {
    let count = 0;
    try {
      if (bind('project-select', 'change', (e) => {
        const id = e.target.value;
        if (id) loadProject(id);
      })) count++;
      if (bind('mode-select', 'change', (e) => {
        state.mode = e.target.value;
        updateModeUI();
      })) count++;
      for (const [id, handler] of [
        ['btn-save', saveCurrentFile], ['btn-save-all', saveAllFiles],
        ['btn-run-app', runApp], ['btn-stop-app', stopApp],
        ['btn-preview-toggle', togglePreviewOverlay],
        ['btn-preview-split', togglePreviewSplit], ['btn-terminal', toggleTerminal],
      ]) if (bind(id, 'click', handler)) count++;
    } catch (err) { console.error('IDE toolbar wiring failed:', err); }
    return count > 0;
  }

  function wireFileExplorer() {
    let count = 0;
    try {
      if (bind('btn-new-file', 'click', () => promptCreate('file'))) count++;
      if (bind('btn-new-folder', 'click', () => promptCreate('folder'))) count++;
      if (bind('btn-refresh-tree', 'click', () => loadFileTree())) count++;
      if (bind('file-search', 'input', (e) => filterTree(e.target.value))) count++;
    } catch (err) { console.error('IDE file explorer wiring failed:', err); }
    return count > 0;
  }

  function wireRightPanel() {
    let count = 0;
    try {
      if (bind('right-mode-manual', 'click', () => setRightMode('manual'))) count++;
      if (bind('right-mode-autonomous', 'click', () => setRightMode('autonomous'))) count++;
      if (bind('diff-accept-all', 'click', () => acceptDiff(true))) count++;
      if (bind('btn-review-changes', 'click', reviewCurrentChanges)) count++;
      if (bind('diff-reject-all', 'click', () => rejectDiff(true))) count++;
      const list = el('diff-list');
      if (list) {
        list.addEventListener('click', (e) => {
          const btn = e.target.closest('button');
          if (!btn) return;
          const path = btn.dataset.accept || btn.dataset.reject;
          if (btn.dataset.accept !== undefined) acceptDiff(false, [path]);
          else rejectDiff(false, [path]);
        });
        count++;
      }
    } catch (err) { console.error('IDE right panel wiring failed:', err); }
    return count > 0;
  }

  function wireAIComposer() {
    let count = 0;
    try {
      if (bind('ai-composer', 'submit', (e) => {
        e.preventDefault();
        sendAIMessage();
      })) count++;
      if (bind('ai-prompt', 'keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          sendAIMessage();
        }
      })) count++;
    } catch (err) { console.error('IDE AI composer wiring failed:', err); }
    return count > 0;
  }

  function wireTerminal() {
    let count = 0;
    try {
      if (bind('terminal-input-form', 'submit', (e) => {
        e.preventDefault();
        const inp = el('terminal-input');
        const cmd = inp ? inp.value.trim() : '';
        if (cmd) execTerminal(cmd);
      })) count++;
      if (bind('terminal-btn-collapse', 'click', () => {
        const panel = el('terminal-panel');
        if (panel) panel.style.display = 'none';
        state.terminalVisible = false;
      })) count++;
      if (bind('terminal-btn-clear', 'click', () => {
        const out = el('terminal-output');
        if (out) out.innerHTML = '';
      })) count++;
    } catch (err) { console.error('IDE terminal wiring failed:', err); }
    return count > 0;
  }

  function wirePreviewOverlay() {
    let count = 0;
    try {
      if (bind('btn-preview-close', 'click', () => {
        const overlay = el('preview-overlay');
        if (overlay) overlay.classList.remove('open');
        state.previewVisible = false;
      })) count++;
      if (bind('btn-preview-reload', 'click', reloadPreview)) count++;
      if (bind('btn-preview-fullscreen', 'click', togglePreviewFullscreen)) count++;
      $$('.seg-btn[data-viewport]').forEach((b) => {
        b.addEventListener('click', () => {
          $$('.seg-btn[data-viewport]').forEach((x) => x.classList.toggle('active', x === b));
          setPreviewViewport(b.dataset.viewport);
        });
        count++;
      });
    } catch (err) { console.error('IDE preview overlay wiring failed:', err); }
    return count > 0;
  }

  function wireResizeHandles() {
    let count = 0;
    try {
      if (initResize('ide-resize-left', 'ide-left', 'width')) count++;
      if (initResize('ide-resize-right', 'ide-right', 'width')) count++;
    } catch (err) { console.error('IDE resize handles failed:', err); }
    return count > 0;
  }

  /* ── Monaco Editor initialization (optional, non-fatal, once) ── */
  function initMonaco() {
    if (!monacoPromise) monacoPromise = loadMonaco();
    return monacoPromise;
  }

  async function loadMonaco() {
    /* app.js ensures DOM readiness before IDE.init() */
    if (state.monaco && state.monacoAvailable) return true;
    try {
      if (typeof window.require !== 'function') {
        throw new Error('Monaco Editor loader not available');
      }
      await new Promise((resolve, reject) => {
        const timeout = setTimeout(() => {
          reject(new Error('Monaco Editor initialization timed out'));
        }, 15000);
        window.require(['vs/editor/editor.main'], (monaco) => {
          clearTimeout(timeout);
          if (!state.monaco) state.monaco = monaco;
          state.monacoAvailable = true;
          resolve();
        }, (err) => {
          clearTimeout(timeout);
          reject(err);
        });
      });
      return true;
    } catch (err) {
      state.monacoAvailable = false;
      console.error('Monaco Editor failed to load:', err);
      toast('Monaco Editor failed to load: ' + err.message, 'bad');
      const empty = el('editor-empty');
      const editorDiv = el('monaco-editor');
      if (empty && editorDiv) {
        editorDiv.style.display = 'none';
        empty.style.display = 'flex';
        empty.innerHTML = `
          <div class="empty-icon">⚠</div>
          <p>Editor unavailable</p>
          <p class="muted small">Monaco Editor could not be loaded. File viewing is limited.</p>
        `;
      }
      return false;
    }
  }

  /* ── project loading ── */
  async function loadProjects() {
    const data = await API.projects();
    const list = Array.isArray(data) ? data : (data.projects || []);
    state.projects = list;
    if (state.projectId && !list.some((p) => p.id === state.projectId)) state.projectId = null;
    const select = el('project-select');
    if (!select) return false;
    select.innerHTML = '';
    const query = (state.projectFilter || '').toLowerCase();
    for (const p of list) {
      // The current project always stays selectable, even when filtered out.
      if (query && !String(p.name).toLowerCase().includes(query) && p.id !== state.projectId) continue;
      const o = document.createElement('option');
      o.value = p.id;
      o.textContent = p.name;
      select.appendChild(o);
    }
    if (!state.projectId && list.length) state.projectId = list[0].id;
    if (state.projectId) select.value = state.projectId;
    state.files = [];
    return true;
  }

  function loadProject(id) {
    if (id === state.projectId) return Promise.resolve();
    syncActiveTabFromEditor();
    if (state.openTabs.some((t) => t.dirty)
        && !confirm('You have unsaved changes. Switch project and discard them?')) {
      const select = el('project-select');
      if (select) select.value = state.projectId;
      return Promise.resolve();
    }
    state.openTabs = [];
    state.activeTab = null;
    state.pendingDiff = null;
    state.projectId = id;
    const select = el('project-select');
    if (select) select.value = id;
    projectSequence++;
    const sequence = projectSequence;
    const previous = projectChain;
    projectChain = previous.then(() => loadProjectNow(id, sequence))
      .catch((err) => toast(`Project: ${err.message}`, 'bad'));
    return projectChain;
  }

  let projectChain = Promise.resolve();

  async function loadProjectNow(id, sequence) {
    const proj = await API.project(id);
    if (sequence !== projectSequence) return;
    state.projectName = proj.name;
    const select = el('project-select');
    if (select) select.value = id;
    await loadFileTree(sequence);
    if (sequence !== projectSequence) return;
    await loadRunState(id);
    await loadRunHistory();
    await loadPendingDiffs();
    connectSSE();
    toast(`Project "${proj.name}" loaded`, 'good');
  }

  async function loadRunState(projectId) {
    try {
      const runs = await API.runs(projectId);
      const list = Array.isArray(runs) ? runs : (runs.runs || []);
      const recent = list.slice().sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
      if (recent.length > 0) {
        state.mode = recent[0].mode || 'manual';
        const modeSelect = el('mode-select');
        if (modeSelect) modeSelect.value = state.mode;
        updateRightMode(state.mode);
      }
    } catch (_) {}
  }

  /* Quote-safe escaping for text that may land in attributes. */
  const escq = (t) => String(t ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');

  /* ── projects: create / rename / delete / filter ── */
  function wireProjectControls() {
    let count = 0;
    if (bind('btn-project-new', 'click', createProject)) count++;
    if (bind('btn-project-rename', 'click', renameProject)) count++;
    if (bind('btn-project-delete', 'click', deleteProject)) count++;
    if (bind('project-filter', 'input', (e) => {
      state.projectFilter = e.target.value.trim();
      loadProjectOptions();
    })) count++;
    return count > 0;
  }

  function loadProjectOptions() {
    const select = el('project-select');
    if (!select) return;
    const query = (state.projectFilter || '').toLowerCase();
    select.innerHTML = '';
    for (const p of state.projects) {
      if (query && !String(p.name).toLowerCase().includes(query) && p.id !== state.projectId) continue;
      const o = document.createElement('option');
      o.value = p.id;
      o.textContent = p.name;
      select.appendChild(o);
    }
    if (state.projectId) select.value = state.projectId;
  }

  async function createProject() {
    const name = (prompt('New project name:') || '').trim();
    if (!name) return;
    try {
      const project = await API.createProject({ name });
      state.projectFilter = '';
      const filter = el('project-filter');
      if (filter) filter.value = '';
      await loadProjects();
      await loadProject(project.id);
      toast(`Project "${project.name}" created`, 'good');
    } catch (err) { toast(`Create project: ${err.message}`, 'bad'); }
  }

  async function renameProject() {
    if (!state.projectId) { toast('No project selected.', 'bad'); return; }
    const current = state.projects.find((p) => p.id === state.projectId);
    const name = (prompt('Rename project to:', current ? current.name : '') || '').trim();
    if (!name || (current && name === current.name)) return;
    try {
      await API.renameProject(state.projectId, name);
      state.projectName = name;
      await loadProjects();
      toast('Project renamed', 'good');
    } catch (err) { toast(`Rename project: ${err.message}`, 'bad'); }
  }

  async function deleteProject() {
    if (!state.projectId) { toast('No project selected.', 'bad'); return; }
    const current = state.projects.find((p) => p.id === state.projectId);
    const name = current ? current.name : state.projectId;
    // Destructive: require the name to be typed, not just a click.
    // purge_files is NOT sent: the server keeps the files on disk and removes
    // the project's records (runs, conversations, diffs) only.
    const typed = prompt(`Remove project "${name}" from CODRA? Its runs, conversations and pending `
                         + 'changes are deleted; the files on disk are kept.\n'
                         + 'Type the project name to confirm:');
    if (typed === null) return;
    if (typed.trim() !== name) { toast('Name did not match — nothing was deleted.', 'bad'); return; }
    try {
      await API.deleteProject(state.projectId);
      state.openTabs = [];
      state.activeTab = null;
      state.projectId = null;
      state.runId = null;
      state.run = null;
      await loadProjects();
      if (state.projectId) { const id = state.projectId; state.projectId = null; await loadProject(id); }
      else { renderTabs(); await loadFileTree(); renderRunStatus(); renderRunHistory(); }
      toast(`Project "${name}" removed (files kept on disk)`, 'good');
    } catch (err) { toast(`Delete project: ${err.message}`, 'bad'); }
  }

  /* ── autonomous runs: start / monitor / cancel / history ── */
  const ACTIVE_RUN = ['queued', 'running', 'paused'];

  function wireRunControls() {
    let count = 0;
    const form = el('run-composer');
    if (form) {
      form.addEventListener('submit', (e) => { e.preventDefault(); startRun(); });
      count++;
    }
    const box = el('run-request');
    if (box) {
      box.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); startRun(); }
      });
    }
    const status = el('run-status');
    if (status) {
      status.addEventListener('click', (e) => {
        if (e.target.closest('#run-cancel')) cancelRun();
      });
    }
    const history = el('run-history');
    if (history) {
      history.addEventListener('click', (e) => {
        const row = e.target.closest('[data-run]');
        if (row) selectRun(row.dataset.run);
      });
      count++;
    }
    return count > 0;
  }

  let runStarting = false;
  async function startRun() {
    if (runStarting) return;
    if (!state.projectId) { toast('Create or select a project first.', 'bad'); return; }
    const box = el('run-request');
    const request = (box && box.value || '').trim();
    if (!request) { toast('Describe what the agents should build.', 'bad'); return; }
    if (state.run && ACTIVE_RUN.includes(state.run.status)) {
      toast('A run is already active for this project — cancel it or wait for it to finish.', 'bad');
      return;
    }
    const iterInput = el('run-iterations');
    const maxIterations = Math.min(8, Math.max(1, parseInt(iterInput && iterInput.value, 10) || 3));
    runStarting = true;
    const btn = el('run-start');
    if (btn) btn.disabled = true;
    try {
      const run = await API.createRun(state.projectId, { request, mode: 'autonomous', maxIterations });
      if (box) box.value = '';
      state.runId = run.id;
      state.run = run;
      setRightMode('autonomous');
      renderRunStatus();
      await loadRunHistory();
      toast('Run started', 'good');
    } catch (err) {
      toast(`Start run: ${err.message}`, 'bad');
    } finally {
      runStarting = false;
      if (btn) btn.disabled = false;
    }
  }

  async function cancelRun() {
    if (!state.runId) return;
    if (!confirm('Cancel this run? Work already written stays in the workspace.')) return;
    try {
      await API.cancelRun(state.runId);
      toast('Cancellation requested', 'good');
      await refreshRun(state.runId);
    } catch (err) { toast(`Cancel run: ${err.message}`, 'bad'); }
  }

  async function selectRun(runId) {
    state.runId = runId;
    await refreshRun(runId);
    renderRunHistory();
  }

  async function refreshRun(runId) {
    if (!runId) return;
    try {
      const run = await API.run(runId);
      if (runId !== state.runId) return;
      state.run = run;
      renderRunStatus();
      const i = state.runs.findIndex((r) => r.id === run.id);
      if (i >= 0) { state.runs[i] = { ...state.runs[i], ...run }; renderRunHistory(); }
    } catch (err) { toast(`Run: ${err.message}`, 'bad'); }
  }

  async function loadRunHistory() {
    if (!state.projectId) { state.runs = []; renderRunHistory(); return; }
    try {
      const data = await API.runs(state.projectId);
      const list = Array.isArray(data) ? data : (data.runs || []);
      state.runs = list.slice()
        .sort((a, b) => (b.created_at || b.updated_at || 0) - (a.created_at || a.updated_at || 0))
        .slice(0, 30);
      const active = state.runs.find((r) => ACTIVE_RUN.includes(r.status));
      if (!state.runId || !state.runs.some((r) => r.id === state.runId)) {
        state.runId = active ? active.id : (state.runs[0] ? state.runs[0].id : null);
        state.run = null;
      }
      renderRunHistory();
      if (state.runId) await refreshRun(state.runId); else renderRunStatus();
    } catch (err) { warn(`Run history: ${err.message}`); }
  }

  function vbadge(run) {
    return (typeof Views !== 'undefined' && Views.verificationBadge) ? Views.verificationBadge(run) : '';
  }

  function renderRunStatus() {
    const box = el('run-status');
    if (!box) return;
    const run = state.run;
    if (!run) { box.innerHTML = '<div class="muted small">No run selected.</div>'; return; }
    const active = ACTIVE_RUN.includes(run.status);
    box.innerHTML =
      `<div class="run-line"><span class="pill ${run.status === 'failed' ? 'failed'
        : run.status === 'completed' ? 'passed' : 'skipped'}">${escq(run.status || '')}</span>`
      + `${vbadge(run)}<span class="muted">phase ${escq(run.phase || '—')} · iteration `
      + `${Number(run.iteration) || 0}/${Number(run.max_iterations) || 0}</span>`
      + (active ? '<button type="button" class="btn danger ghost tiny" id="run-cancel">Cancel</button>' : '')
      + '</div>'
      + `<div class="small">${escq(String(run.request || '').slice(0, 300))}</div>`
      + (run.verification_explanation
        ? `<div class="small muted">${escq(run.verification_explanation)}</div>` : '')
      + (run.cancel_reason ? `<div class="small muted">Cancelled: ${escq(run.cancel_reason)}</div>` : '');
  }

  function renderRunHistory() {
    const box = el('run-history');
    if (!box) return;
    if (!state.runs.length) {
      box.innerHTML = '<div class="muted small" style="padding:4px 6px">No runs in this project yet.</div>';
      return;
    }
    box.innerHTML = state.runs.map((r) =>
      `<button type="button" role="listitem" class="run-row ${r.id === state.runId ? 'active' : ''}"
         data-run="${escq(r.id)}" title="${escq(r.request || '')}">
         <span class="req">${escq(String(r.request || r.id).slice(0, 80))}</span>
         <span class="pill ${r.status === 'failed' ? 'failed' : r.status === 'completed' ? 'passed'
           : 'skipped'}">${escq(r.status || '')}</span>${vbadge(r)}</button>`).join('');
  }

  /* Run events from SSE update the panel by refetching the run — state-based,
     debounced, no polling loop. */
  let runRefreshTimer = null;
  function onRunEvent(ev) {
    if (!ev.run_id) return;
    const known = ev.run_id === state.runId || state.runs.some((r) => r.id === ev.run_id);
    if (!known && ev.type !== 'run.finished') return;
    clearTimeout(runRefreshTimer);
    runRefreshTimer = setTimeout(async () => {
      if (ev.run_id === state.runId) await refreshRun(state.runId);
      if (ev.type === 'run.finished') await loadRunHistory();
    }, 250);
  }

  async function loadModels() {
    try {
      const data = await API.models();
      const select = el('model-select');
      if (!select) return;
      select.innerHTML = '';
      for (const m of data.models || []) {
        const o = document.createElement('option');
        o.value = m.id;
        o.textContent = `${m.display_name || m.name || m.id} (${m.provider})`;
        select.appendChild(o);
      }
    } catch (_) {}
  }

  /* ── file explorer ── */
  async function loadFileTree(sequence = projectSequence) {
    if (!state.projectId) return false;
    try {
      const projectId = state.projectId;
      const data = await API.listFiles(projectId);
      if (sequence !== projectSequence || projectId !== state.projectId) return false;
      state.files = data.files || [];
      state.fileTreeLoaded = true;
      renderTree(state.files);
      return true;
    } catch (err) {
      toast(err.message, 'bad');
      return false;
    }
  }

  function renderTree(files) {
    const tree = el('file-tree');
    if (!tree) return;
    tree.innerHTML = '';
    if (!files || files.length === 0) {
      tree.innerHTML = '<div class="tree-empty">No files in project</div>';
      return;
    }
    const root = { path: '', children: [], isFolder: true };
    for (const f of files) {
      const parts = f.path.split('/');
      let node = root;
      for (let i = 0; i < parts.length; i++) {
        const part = parts[i];
        const isLast = i === parts.length - 1;
        let child = node.children.find((c) => c.name === part);
        if (!child) {
          child = { name: part, path: parts.slice(0, i + 1).join('/'), isFolder: !isLast, children: [], data: isLast ? f : null };
          node.children.push(child);
        }
        node = child;
      }
    }

    function renderNode(node, depth) {
      const el = document.createElement('div');
      el.className = `tree-node ${node.isFolder ? 'folder' : 'file'} ${isDirty(node.path) ? 'unsaved' : ''} ${state.activeTab === node.path ? 'active' : ''}`;
      el.setAttribute('role', 'treeitem');
      el.dataset.path = node.path;
      el.innerHTML =
        `<span class="tree-icon">${node.isFolder ? '📁' : iconForExt(node.data ? node.data.ext : '')}</span>`
        + `<span class="tree-name">${escapeHtml(node.name)}</span>`
        + (node.data ? `<span class="tree-badge">${formatBytes(node.data.bytes)}</span>` : '')
        + `<span class="tree-actions">`
        + `<button type="button" class="tree-act" data-op="rename" title="Rename or move" aria-label="Rename ${escapeHtml(node.path)}">✎</button>`
        + (node.isFolder ? '' : `<button type="button" class="tree-act" data-op="copy" title="Duplicate" aria-label="Copy ${escapeHtml(node.path)}">⧉</button>`)
        + `<button type="button" class="tree-act danger" data-op="delete" title="Delete" aria-label="Delete ${escapeHtml(node.path)}">🗑</button>`
        + `</span>`;
      el.querySelector('.tree-actions').addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-op]');
        if (!btn) return;
        e.stopPropagation();
        const op = btn.dataset.op;
        if (op === 'rename') renameFile(node.path);
        else if (op === 'copy') copyFile(node.path);
        else if (op === 'delete') deleteFile(node.path, node.isFolder);
      });
      if (!node.isFolder) {
        el.addEventListener('click', () => openFile(node.path));
        el.addEventListener('dblclick', () => openFile(node.path));
      } else {
        el.addEventListener('click', (e) => {
          e.stopPropagation();
          const ul = el.querySelector('ul');
          if (ul) ul.style.display = ul.style.display === 'none' ? 'block' : 'none';
          else {
            const ul = document.createElement('ul');
            ul.style.marginLeft = '16px';
            for (const c of node.children) ul.appendChild(renderNode(c, depth + 1));
            el.appendChild(ul);
          }
        });
      }
      return el;
    }

    for (const c of root.children) tree.appendChild(renderNode(c, 0));
  }

  function filterTree(query) {
    const q = query.toLowerCase();
    const nodes = $$('.tree-node');
    nodes.forEach((n) => {
      const name = n.querySelector('.tree-name').textContent.toLowerCase();
      n.style.display = name.includes(q) ? 'flex' : 'none';
    });
  }

  async function promptCreate(kind) {
    const name = prompt(`New ${kind} name:`);
    if (!name) return;
    try {
      if (kind === 'folder') {
        await API.mkdir(state.projectId, { path: name, by: 'user' });
      } else {
        await API.writeFile(state.projectId, { path: name, content: '', by: 'user' });
      }
      await loadFileTree();
      toast(`${kind} created`, 'good');
    } catch (err) { toast(err.message, 'bad'); }
  }

  const underPath = (p, base) => p === base || p.startsWith(base + '/');

  async function deleteFile(path, isFolder = false) {
    const dirtyInside = state.openTabs.filter((t) => t.dirty && underPath(t.path, path));
    const msg = isFolder
      ? `Delete the folder "${path}" and everything inside it? This cannot be undone from the editor.`
      : `Delete "${path}"?`;
    if (!confirm(dirtyInside.length
      ? `${msg}\n\n${dirtyInside.length} open file(s) inside have unsaved changes that will be lost.`
      : msg)) return;
    try {
      await API.deleteFile(state.projectId, { path, by: 'user', recursive: !!isFolder });
      for (const t of state.openTabs.filter((t) => underPath(t.path, path))) closeTab(t.path, true);
      await loadFileTree();
      toast(isFolder ? 'Folder deleted' : 'File deleted', 'good');
    } catch (err) { toast(err.message, 'bad'); }
  }

  async function renameFile(oldPath) {
    const input = prompt(`Rename or move "${oldPath}" to:`, oldPath);
    const newPath = input ? input.trim() : '';
    // Same path is a no-op (the server agrees: BUG-009). Case-only renames are
    // sent as-is; the server performs them safely on case-insensitive disks.
    if (!newPath || newPath === oldPath) return;
    if (state.openTabs.some((t) => t.dirty && underPath(t.path, oldPath))
        && !confirm('Open files under this path have unsaved changes. Save them first, or '
          + 'continue and keep editing them under the new name?')) return;
    try {
      await API.renameFile(state.projectId, { from: oldPath, to: newPath, by: 'user' });
      for (const tab of state.openTabs) {
        if (underPath(tab.path, oldPath)) {
          const moved = newPath + tab.path.slice(oldPath.length);
          if (state.activeTab === tab.path) state.activeTab = moved;
          tab.path = moved;
          tab.language = languageForPath(moved);
        }
      }
      renderTabs();
      await loadFileTree();
      toast(`Renamed to ${newPath}`, 'good');
    } catch (err) {
      toast(err.status === 409 ? `"${newPath}" already exists — choose another name` : err.message, 'bad');
    }
  }

  async function copyFile(oldPath) {
    const dot = oldPath.lastIndexOf('.');
    const suggestion = dot > oldPath.lastIndexOf('/') ? `${oldPath.slice(0, dot)}-copy${oldPath.slice(dot)}` : `${oldPath}-copy`;
    const input = prompt(`Copy "${oldPath}" to:`, suggestion);
    const newPath = input ? input.trim() : '';
    if (!newPath || newPath === oldPath) return;
    try {
      await API.copyFile(state.projectId, { from: oldPath, to: newPath, by: 'user' });
      await loadFileTree();
      toast(`Copied to ${newPath}`, 'good');
    } catch (err) {
      toast(err.status === 409 ? `"${newPath}" already exists — choose another name` : err.message, 'bad');
    }
  }

  /* ── file tabs ── */
  function renderTabs() {
    const list = el('tab-list');
    if (!list) return;
    list.innerHTML = '';
    for (const tab of state.openTabs) {
      const tabEl = document.createElement('div');
      tabEl.className = `editor-tab ${tab.path === state.activeTab ? 'active' : ''} ${tab.dirty ? 'modified' : ''}`;
      tabEl.innerHTML =
        `<span class="tab-icon">${iconForExt(tab.path)}</span>`
        + `<span class="tab-name">${escapeHtml(tab.path.split('/').pop())}</span>`
        + `<button class="editor-tab-close" data-close="${escapeHtml(tab.path)}" aria-label="Close ${escapeHtml(tab.path)}">✕</button>`;
      tabEl.addEventListener('click', (e) => {
        if (e.target.classList.contains('editor-tab-close')) {
          e.stopPropagation();
          closeTab(tab.path);
        } else {
          openFile(tab.path);
        }
      });
      list.appendChild(tabEl);
    }
  }

  async function openFile(path) {
    if (state.activeTab === path) return;
    syncActiveTabFromEditor();
    const sequence = ++fileSequence;
    let tab = state.openTabs.find((t) => t.path === path);
    if (!tab) {
      try {
        const data = await API.file(state.projectId, path);
        if (sequence !== fileSequence) return;
        // Binary, oversized or undecodable files arrive without content and
        // with editable:false. They open read-only with the reason shown, so a
        // partial or placeholder buffer can never be saved over the real file.
        const editable = data.editable !== false && typeof data.content === 'string';
        tab = {
          path,
          content: editable ? data.content : `// ${path}\n// ${data.reason || 'This file cannot be edited here.'}\n`,
          language: editable ? languageForPath(path) : 'plaintext',
          dirty: false,
          editable,
          sha256: data.sha256 || null,
          size: data.size,
          reason: data.reason || '',
        };
        state.openTabs.push(tab);
      } catch (err) {
        toast(err.message, 'bad');
        return;
      }
    }
    if (sequence !== fileSequence) return;
    state.activeTab = path;
    renderTabs();
    renderTree(state.files);
    loadEditorContent(tab);
    updateEditorStatus(tab);
  }

  function loadEditorContent(tab) {
    const container = el('editor-container');
    const empty = el('editor-empty');
    const editorDiv = el('monaco-editor');
    if (!container || !editorDiv) return;

    if (!state.monacoAvailable || !state.monaco) {
      empty.style.display = 'flex';
      editorDiv.style.display = 'none';
      empty.innerHTML = `
        <div class="empty-icon">⚠</div>
        <p>Editor unavailable</p>
        <p class="muted small">Monaco Editor failed to load.</p>
      `;
      return;
    }

    empty.style.display = 'none';
    editorDiv.style.display = 'block';

    if (!state.editor) {
      try {
        state.editor = state.monaco.editor.create(editorDiv, {
          value: tab.content,
          language: tab.language,
          theme: 'vs-dark',
          automaticLayout: true,
          minimap: { enabled: true },
          lineNumbers: 'on',
          wordWrap: 'on',
          fontSize: 13,
          fontFamily: 'ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace',
          readOnly: tab.editable === false,
        });
        state.editor.onDidChangeModelContent(() => {
          if (state.activeTab && !suppressEditorDirty) markDirty(state.activeTab, true);
        });
        state.editor.onDidChangeCursorPosition((e) => {
          const pos = e.position;
          const posEl = el('status-position');
          if (posEl) posEl.textContent = `${pos.lineNumber}:${pos.column}`;
        });
      } catch (err) {
        state.editor = null;
        console.error('Monaco editor creation failed:', err);
        toast('Editor creation failed: ' + err.message, 'bad');
        empty.style.display = 'flex';
        editorDiv.style.display = 'none';
      }
    } else {
      try {
        suppressEditorDirty = true;
        state.editor.setValue(tab.content);
        state.editor.updateOptions({ readOnly: tab.editable === false });
        const model = state.editor.getModel();
        if (model && state.monaco.editor.setModelLanguage) {
          state.monaco.editor.setModelLanguage(model, tab.language);
        } else if (model && model.setMode) {
          model.setMode(tab.language);
        }
        state.editor.layout();
      } catch (err) {
        console.error('Monaco editor update failed:', err);
      } finally {
        suppressEditorDirty = false;
      }
    }
  }

  function syncActiveTabFromEditor() {
    if (!state.editor || !state.activeTab) return;
    const tab = state.openTabs.find((t) => t.path === state.activeTab);
    if (tab && tab.editable !== false) tab.content = state.editor.getValue();
  }

  function markDirty(path, dirty) {
    const tab = state.openTabs.find((t) => t.path === path);
    if (tab) {
      tab.dirty = dirty;
      renderTabs();
      renderTree(state.files);
      const indicator = el('unsaved-indicator');
      if (indicator) {
        if (dirty) {
          indicator.style.display = 'inline-flex';
        } else {
          const anyDirty = state.openTabs.some((t) => t.dirty);
          indicator.style.display = anyDirty ? 'inline-flex' : 'none';
        }
      }
    }
  }

  /** Save one tab. Sends the hash the editor loaded; if the file changed on
   *  disk since (an agent run, another tab), the server refuses with 409 and
   *  the user decides — a concurrent change is never silently overwritten. */
  async function saveTab(tab) {
    if (tab.editable === false) {
      toast(`${tab.path} is read-only here: ${tab.reason || 'not an editable text file'}`, 'bad');
      return false;
    }
    const body = { path: tab.path, content: tab.content, by: 'user', iteration: 0 };
    if (tab.sha256) body.expected_sha256 = tab.sha256;
    try {
      const res = await API.writeFile(state.projectId, body);
      tab.sha256 = res && res.sha256 ? res.sha256 : null;
      markDirty(tab.path, false);
      return true;
    } catch (err) {
      if (err.status !== 409) { toast(`Failed to save ${tab.path}: ${err.message}`, 'bad'); return false; }
      const overwrite = confirm(`"${tab.path}" changed on disk after you opened it.\n\n`
        + 'OK: overwrite the file on disk with your version.\n'
        + 'Cancel: keep your edits in the editor without saving (reopen the file to see the disk version).');
      if (!overwrite) { toast(`Not saved: ${tab.path} changed on disk`, 'bad'); return false; }
      try {
        const res = await API.writeFile(state.projectId,
          { path: tab.path, content: tab.content, by: 'user', iteration: 0 });
        tab.sha256 = res && res.sha256 ? res.sha256 : null;
        markDirty(tab.path, false);
        return true;
      } catch (err2) { toast(`Failed to save ${tab.path}: ${err2.message}`, 'bad'); return false; }
    }
  }

  async function saveCurrentFile() {
    if (!state.activeTab || !state.editor) return;
    const tab = state.openTabs.find((t) => t.path === state.activeTab);
    if (!tab) return;
    if (tab.editable !== false) tab.content = state.editor.getValue();
    if (await saveTab(tab)) toast(`Saved ${tab.path}`, 'good');
  }

  async function saveAllFiles() {
    let saved = 0;
    syncActiveTabFromEditor();
    for (const tab of state.openTabs) {
      if (tab.dirty && await saveTab(tab)) saved++;
    }
    if (saved > 0) toast(`Saved ${saved} file(s)`, 'good');
  }

  function closeTab(path, force = false) {
    const closing = state.openTabs.find((t) => t.path === path);
    if (!force && closing && closing.dirty && !confirm(`"${path}" has unsaved changes. Close anyway?`)) return;
    syncActiveTabFromEditor();
    state.openTabs = state.openTabs.filter((t) => t.path !== path);
    if (state.activeTab === path) {
      const next = state.openTabs.length > 0 ? state.openTabs[state.openTabs.length - 1] : null;
      state.activeTab = next ? next.path : null;
    }
    renderTabs();
    renderTree(state.files);
    if (state.activeTab) {
      const next = state.openTabs.find((t) => t.path === state.activeTab);
      if (next) {
        loadEditorContent(next);
        updateEditorStatus(next);
      }
    } else {
      const empty = el('editor-empty');
      const editorDiv = el('monaco-editor');
      if (empty) empty.style.display = 'flex';
      if (editorDiv) editorDiv.style.display = 'none';
    }
  }

  /* ── Monaco editor helpers ── */
  function languageForPath(path) {
    const ext = path.split('.').pop().toLowerCase();
    const map = { html: 'html', css: 'css', js: 'javascript', mjs: 'javascript',
      ts: 'typescript', tsx: 'typescript', jsx: 'javascript', json: 'json',
      md: 'markdown', py: 'python', pyw: 'python', sh: 'shell',
      toml: 'ini', yaml: 'yaml', yml: 'yaml', xml: 'xml', svg: 'xml' };
    return map[ext] || 'plaintext';
  }

  function iconForExt(value) {
    const ext = String(value || '').toLowerCase().split('.').pop();
    const map = { html: '🌐', css: '🎨', js: '📜', mjs: '📜', ts: '📘', tsx: '📘',
      jsx: '📘', json: '{}', md: '📝', py: '🐍', sh: '🔧', toml: '⚙',
      yaml: '📋', yml: '📋', xml: '📄', svg: '🖼', png: '🖼', jpg: '🖼',
      gif: '🖼', webp: '🖼' };
    return map[ext] || '📄';
  }

  function isDirty(path) {
    return state.openTabs.some((t) => t.path === path && t.dirty);
  }

  function updateEditorStatus(tab) {
    const langEl = el('status-language');
    const posEl = el('status-position');
    const modeEl = el('status-mode');
    if (langEl) langEl.textContent = tab.language;
    if (posEl) posEl.textContent = '1:1';
    if (modeEl) modeEl.textContent = state.mode;
  }

  function formatBytes(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  }

  /* ── AI coding assistant ── */
  async function sendAIMessage() {
    const input = el('ai-prompt');
    const message = input ? input.value.trim() : '';
    if (!message) return;
    const filePath = state.activeTab;
    const selection = state.editor ? state.editor.getSelection() : null;
    const selObj = selection ? {
      startLine: selection.startLineNumber,
      endLine: selection.endLineNumber,
      startCol: selection.startColumn,
      endCol: selection.endColumn,
    } : null;
    const contextFiles = state.openTabs.map((t) => t.path);

    if (chatBusy) return;
    if (input) input.value = '';
    appendAIMessage('user', message);
    chatBusy = true;
    const sendBtn = el('ai-btn-send');
    if (sendBtn) { sendBtn.disabled = true; sendBtn.textContent = 'Thinking…'; }
    try {
      const data = await API.aiChat(state.projectId, {
        action: 'assist',
        message,
        file_path: filePath,
        selection: selObj,
        context_files: contextFiles,
        mode: state.mode,
      });
      appendAIMessage('assistant', data.response || '(the model returned an empty answer)',
        { model: data.model, fellBack: data.fell_back, skipped: data.skipped_context });
      if (data.model) {
        const provEl = el('model-provider');
        const nameEl = el('model-name');
        if (provEl) provEl.textContent = data.provider || data.model;
        if (nameEl) nameEl.textContent = data.model;
      }
      // Proposed edits are never applied directly: they arrive as a stored
      // diff set and go through the review panel (accept / reject per file).
      if (data.diff_id && Array.isArray(data.proposed_changes) && data.proposed_changes.length) {
        showDiffSet(data.diff_id, data.proposed_changes);
      }
    } catch (err) {
      // The server distinguishes no model / missing key / auth / rate limit /
      // unavailable model / network; show its explanation, never a fake answer.
      const body = err.body || {};
      const text = body.message || err.detail || err.message;
      const alts = Array.isArray(body.deterministic_alternatives) ? body.deterministic_alternatives : [];
      appendAIMessage('error', text + (alts.length ? '\n\n**What works without a model:**\n'
        + alts.map((a) => `- ${a}`).join('\n') : ''), { code: err.code || body.error });
      if (input && !input.value) input.value = message;   // let the user retry
    } finally {
      chatBusy = false;
      if (sendBtn) { sendBtn.disabled = false; sendBtn.textContent = 'Send'; }
    }
  }

  function appendAIMessage(role, text, meta = {}) {
    const container = el('ai-messages');
    if (!container) return;
    const div = document.createElement('div');
    div.className = `ai-msg ai-${role}`;
    const label = role === 'user' ? 'You' : role === 'error' ? 'CODRA · not answered' : 'CODRA';
    // User text is shown verbatim; model/server text is rendered as markdown
    // by the escaping renderer in ui.js (no raw HTML is ever inserted).
    const body = role === 'user' ? `<div class="ai-text">${escapeHtml(text)}</div>`
      : `<div class="ai-text md">${UI.markdown(text)}</div>`;
    const tags = [];
    if (meta.model) tags.push(escapeHtml(meta.model));
    if (meta.fellBack) tags.push('fallback model');
    if (meta.code) tags.push(escapeHtml(meta.code));
    if (Array.isArray(meta.skipped) && meta.skipped.length) tags.push(`${meta.skipped.length} context file(s) skipped`);
    div.innerHTML = `<span class="ai-label">${label}</span>${body}`
      + (tags.length ? `<div class="ai-meta muted small">${tags.join(' · ')}</div>` : '');
    // Copy buttons on code blocks.
    div.querySelectorAll('pre').forEach((pre) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn ghost tiny copy-code';
      btn.textContent = 'Copy';
      btn.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(pre.innerText.replace(/\nCopy$/, ''));
          btn.textContent = 'Copied';
        } catch (_) { btn.textContent = 'Copy failed'; }
        setTimeout(() => { btn.textContent = 'Copy'; }, 1500);
      });
      pre.style.position = 'relative';
      pre.appendChild(btn);
    });
    container.appendChild(div);
    container.scrollTop = container.scrollHeight;
  }

  /* ── Diff review ── */
  function showDiffSet(diffId, changes) {
    state.pendingDiff = { id: diffId, changes };
    setRightMode('manual');
    renderDiffPanel(changes);
    const diffPanel = el('right-diff-panel');
    if (diffPanel) diffPanel.style.display = 'block';
    toast(`${changes.length} proposed change(s) ready for review`, 'good');
  }

  /** Review the editor's unsaved buffer as a diff before writing it. */
  async function reviewCurrentChanges() {
    syncActiveTabFromEditor();
    const tab = state.openTabs.find((t) => t.path === state.activeTab);
    if (!tab || tab.editable === false) { toast('Open an editable file first', 'bad'); return; }
    await requestDiffReview([{ path: tab.path, new_content: tab.content, action: 'update' }]);
  }

  async function requestDiffReview(changes) {
    try {
      const data = await API.aiDiff(state.projectId, { changes });
      showDiffSet(data.diff_id, data.changes);
    } catch (err) { toast(err.message, 'bad'); }
  }

  /** Restore pending diff sets after a reload or project switch. */
  async function loadPendingDiffs() {
    try {
      const data = await API.listDiffs(state.projectId);
      const latest = (data.diffs || []).slice(-1)[0];
      if (latest && latest.changes.length) showDiffSet(latest.diff_id, latest.changes);
      else {
        state.pendingDiff = null;
        const diffPanel = el('right-diff-panel');
        if (diffPanel) diffPanel.style.display = 'none';
      }
    } catch (_) { /* optional */ }
  }

  function renderDiffPanel(changes) {
    const list = el('diff-list');
    if (!list) return;
    list.innerHTML = '';
    for (const ch of changes) {
      const el = document.createElement('div');
      el.className = `diff-item ${ch.conflict ? 'conflict' : ''}`;
      el.innerHTML =
        `<span class="diff-path">${escapeHtml(ch.path)}</span> <span class="chip">${escapeHtml(ch.action || 'update')}</span>`
        + `<div class="diff-stats">+${ch.added_lines} -${ch.removed_lines} ${ch.conflict ? '⚠ conflict: the file differs from what this change was computed against' : ''}</div>`
        + `<pre class="diff-content diff">${UI.diffHtml ? UI.diffHtml(ch.diff || '') : escapeHtml(ch.diff || '')}</pre>`
        + `<div class="diff-actions">`
        + `<button class="btn ghost tiny" data-accept="${escapeHtml(ch.path)}">Accept</button>`
        + `<button class="btn danger ghost tiny" data-reject="${escapeHtml(ch.path)}">Reject</button>`
        + `</div>`;
       list.appendChild(el);
     }
   }

  async function acceptDiff(all, paths = []) {
    if (!state.pendingDiff) return;
    try {
      const data = await API.acceptDiff(state.projectId, {
        diff_id: state.pendingDiff.id,
        accept_all: all,
        accept_paths: paths,
      });
      toast(`Applied ${data.accepted.length} change(s)`
        + (data.checkpoint_id ? ' · checkpoint saved for rollback' : ''), 'good');
      await loadFileTree();
      for (const path of data.accepted) {
        const tab = state.openTabs.find((t) => t.path === path);
        if (!tab) continue;
        try {
          const fresh = await API.file(state.projectId, path);
          tab.content = fresh.content || '';
          tab.sha256 = fresh.sha256 || null;
          tab.dirty = false;
          if (state.editor && state.activeTab === path) {
            suppressEditorDirty = true;
            try { state.editor.setValue(tab.content); } finally { suppressEditorDirty = false; }
          }
        } catch (_) { closeTab(path, true); }   // deleted by the change
      }
      renderTabs();
      renderTree(state.files);
      await afterDiffDecision(data.remaining);
    } catch (err) {
      if (err.status === 409) {
        toast('Not applied: a file changed after the proposal was made. Review the refreshed diff.', 'bad');
        await loadPendingDiffs();
      } else if (err.status === 404) {
        toast('This proposal is no longer available (already applied, rejected or expired).', 'bad');
        await loadPendingDiffs();
      } else toast(err.message, 'bad');
    }
  }

  async function afterDiffDecision(remaining) {
    if (remaining) { await loadPendingDiffs(); return; }
    state.pendingDiff = null;
    const diffPanel = el('right-diff-panel');
    if (diffPanel) diffPanel.style.display = 'none';
  }

  async function rejectDiff(all, paths = []) {
    if (!state.pendingDiff) return;
    try {
      const data = await API.rejectDiff(state.projectId, {
        diff_id: state.pendingDiff.id,
        reject_all: all,
        reject_paths: paths,
      });
      toast(`Rejected ${data.rejected.length} change(s)`, 'good');
      await afterDiffDecision(data.remaining);
    } catch (err) {
      if (err.status === 404) await loadPendingDiffs();
      toast(err.message, 'bad');
    }
  }

  /* ── Terminal ── */
  async function refreshTerminalStatus() {
    try {
      const st = await API.terminalStatus();
      state.terminalEnabled = !!st.enabled;
      const inp = el('terminal-input');
      if (inp) {
        inp.disabled = !st.enabled;
        inp.placeholder = st.enabled ? 'Run an allowlisted command (not sandboxed)…' : 'Terminal disabled';
      }
      if (!st.enabled && !state.terminalNoticeShown) {
        appendTerminalOutput(`Terminal disabled: ${st.message}`, 'err');
        state.terminalNoticeShown = true;
      } else if (st.enabled && !state.terminalNoticeShown) {
        appendTerminalOutput(`Warning: ${st.message}`, 'err');
        state.terminalNoticeShown = true;
      }
    } catch (_) { /* status is advisory; exec is enforced server-side */ }
  }

  async function execTerminal(command) {
    try {
      const data = await API.terminalExec(state.projectId, { command });
      appendTerminalOutput(`$ ${command}\n${data.output || ''}`, 'out');
      if (data.error) appendTerminalOutput(data.error, 'err');
      if (data.code !== 0) appendTerminalOutput(`exit code: ${data.code}`, 'err');
      const inp = el('terminal-input');
      if (inp) inp.value = '';
    } catch (err) {
      if (err.code === 'terminal_disabled') {
        appendTerminalOutput(`Terminal disabled: ${(err.body && err.body.message) || err.detail}`, 'err');
      } else appendTerminalOutput(`$ ${command}\n${err.detail || err.message}`, 'err');
    }
  }

  function appendTerminalOutput(text, type = 'out') {
    const out = el('terminal-output');
    if (!out) return;
    const div = document.createElement('div');
    div.className = `term-line term-${type}`;
    div.textContent = text;
    out.appendChild(div);
    out.scrollTop = out.scrollHeight;
  }

  function toggleTerminal() {
    state.terminalVisible = !state.terminalVisible;
    const panel = el('terminal-panel');
    if (panel) panel.style.display = state.terminalVisible ? 'flex' : 'none';
    if (state.terminalVisible) refreshTerminalStatus();
  }

  /* ── Preview ── */
  async function runApp() {
    if (!state.projectId) return;
    try {
      const data = await API.runtime(state.projectId, 'start');
      toast(`Application running`, 'good');
      startPreview(data.preview || `/preview/${state.projectId}/`);
    } catch (err) { toast(err.message, 'bad'); }
  }

  async function stopApp() {
    if (!state.projectId) return;
    try {
      await API.runtime(state.projectId, 'stop');
      stopPreview();
      toast('Application stopped', 'good');
    } catch (err) { toast(err.message, 'bad'); }
  }

  async function startPreview(src) {
    const frame = el('preview-frame');
    if (frame) frame.src = API.previewSrc ? (await API.previewSrc(state.projectId)) || src : src;
    const status = el('preview-status');
    if (status) status.textContent = 'Preview running';
  }

  function stopPreview() {
    const frame = el('preview-frame');
    if (frame) frame.src = 'about:blank';
    const status = el('preview-status');
    if (status) status.textContent = 'Preview not running';
  }

  async function reloadPreview() {
    const frame = el('preview-frame');
    if (!frame) return;
    if (API.previewSrc) frame.src = (await API.previewSrc(state.projectId)) || frame.src;
    else frame.src = frame.src;
  }

  function togglePreviewOverlay() {
    const overlay = el('preview-overlay');
    state.previewVisible = !state.previewVisible;
    if (overlay) overlay.classList.toggle('open', state.previewVisible);
    if (state.previewVisible) {
      const frame = el('preview-frame');
      if (frame && !frame.src) startPreview(`/preview/${state.projectId}/`);
    }
  }

  function togglePreviewSplit() {
    state.previewSplit = !state.previewSplit;
    const overlay = el('preview-overlay');
    if (overlay) overlay.classList.toggle('split', state.previewSplit);
    toast(state.previewSplit ? 'Split preview enabled' : 'Split preview disabled', 'good');
  }

  function togglePreviewFullscreen() {
    const body = el('preview-frame-container');
    if (body) body.classList.toggle('preview-fullscreen');
    renderPreviewLayout();
  }

  function setPreviewViewport(vp) {
    const container = el('preview-frame-container');
    if (container) container.setAttribute('data-viewport', vp);
    const frame = el('preview-frame');
    if (!frame) return;
    const sizes = {
      desktop: ['100%', '100%'],
      tablet: ['834px', '1112px'],
      mobile: ['390px', '844px'],
    };
    const size = sizes[vp] || sizes.desktop;
    frame.style.width = size[0];
    frame.style.height = size[1];
  }

  function renderPreviewLayout() {
    const container = el('preview-frame-container');
    const overlay = el('preview-overlay');
    if (overlay && overlay.classList.contains('open')) {
      if (container) { container.style.width = '100%'; container.style.height = '100%'; }
    }
  }

  /* ── Mode switching ── */
  function updateModeUI() {
    const modeEl = el('status-mode');
    if (modeEl) modeEl.textContent = state.mode;
    updateRightMode(state.mode);
    if (state.mode === 'autonomous') {
      const manual = el('right-manual-mode');
      const auto = el('right-autonomous-mode');
      if (manual) manual.style.display = 'none';
      if (auto) auto.style.display = 'block';
    } else {
      const manual = el('right-manual-mode');
      const auto = el('right-autonomous-mode');
      if (manual) manual.style.display = 'block';
      if (auto) auto.style.display = 'none';
    }
    const diffPanel = el('right-diff-panel');
    if (diffPanel) diffPanel.style.display = 'none';
  }

  function setRightMode(mode) {
    state.mode = mode;
    const modeSelect = el('mode-select');
    if (modeSelect) modeSelect.value = mode;
    const btnManual = el('right-mode-manual');
    const btnAuto = el('right-mode-autonomous');
    if (btnManual) btnManual.classList.toggle('active', mode === 'manual');
    if (btnAuto) btnAuto.classList.toggle('active', mode === 'autonomous');
    updateModeUI();
  }

  function updateRightMode(mode) {
    const btnManual = el('right-mode-manual');
    const btnAuto = el('right-mode-autonomous');
    if (btnManual) btnManual.classList.toggle('active', mode === 'manual');
    if (btnAuto) btnAuto.classList.toggle('active', mode === 'autonomous');
    const manual = el('right-manual-mode');
    const auto = el('right-autonomous-mode');
    if (manual) manual.style.display = mode === 'manual' ? 'block' : 'none';
    if (auto) auto.style.display = mode === 'autonomous' ? 'block' : 'none';
  }

  /* ── SSE events ── */
  let sseGeneration = 0;
  let sseRetry = null;

  async function connectSSE() {
    const generation = ++sseGeneration;
    if (sseRetry) { clearTimeout(sseRetry); sseRetry = null; }
    if (sse) {
      sse.onmessage = null;
      sse.onerror = null;
      sse.close();
      sse = null;
    }
    state.sseConnected = false;
    if (!state.projectId || typeof EventSource === 'undefined') return false;
    try {
      const url = API.streamUrl ? await API.streamUrl() : '/api/stream';
      if (generation !== sseGeneration) return false;
      const es = new EventSource(url);
      es.onopen = () => { if (generation === sseGeneration) state.sseConnected = true; };
      es.onmessage = (e) => {
        try {
          const ev = JSON.parse(e.data);
          handleSSEEvent(ev);
        } catch (_) {}
      };
      es.onerror = () => {
        state.sseConnected = false;
        if (generation !== sseGeneration) return;
        es.onmessage = null;
        es.onerror = null;
        es.close();
        if (sse === es) sse = null;
        if (!sseRetry) sseRetry = setTimeout(() => { sseRetry = null; connectSSE(); }, 3000);
      };
      sse = es;
      return true;
    } catch (err) {
      console.error('IDE SSE connection failed:', err);
      warn(`SSE: ${err.message}`);
      return false;
    }
  }

  function handleSSEEvent(ev) {
    const p = ev.payload || {};
    if (p.project_id && p.project_id !== state.projectId) return;
    switch (ev.type) {
      case 'file.changed':
        handleFileChanged(p);
        break;
      case 'agent.started':
      case 'agent.finished':
      case 'agent.lifecycle':
      case 'agent.activity':
        handleAgentActivity({ ...p, status: p.status || ev.type.replace('agent.', '') });
        break;
      case 'ai.response':
        break;
      case 'run.phase':
      case 'run.finished':
      case 'verification.ready':
      case 'checkpoint.raised':
        onRunEvent(ev);
        break;
      case 'terminal.output':
        handleTerminalOutput(p);
        break;
      case 'runtime.started':
      case 'runtime.stopped':
      case 'runtime.failed':
        handleRuntimeEvent({ ...p, type: ev.type });
        break;
    }
  }

  /* External changes (agent runs, accepted diffs, other tabs). Every event is
     honoured — the tree refresh is debounced rather than events dropped — and a
     tab with unsaved edits is never overwritten: its saved hash stays stale so
     the next save gets a 409 and the user decides. */
  function handleFileChanged(ev) {
    const paths = Array.isArray(ev.paths) ? ev.paths : (ev.path ? [ev.path] : []);
    if (state.treeRefresh) clearTimeout(state.treeRefresh);
    state.treeRefresh = setTimeout(() => { state.treeRefresh = null; loadFileTree(); }, 300);
    for (const path of paths) {
      const tab = state.openTabs.find((t) => t.path === path);
      if (!tab || tab.editable === false) continue;
      if (tab.dirty) {
        toast(`"${path}" changed on disk — you have unsaved edits (saving will ask before overwriting)`, 'warn');
        continue;
      }
      API.file(state.projectId, path).then((data) => {
        if (tab.dirty || data.sha256 === tab.sha256) return;
        tab.content = data.content || '';
        tab.sha256 = data.sha256 || null;
        if (state.editor && state.activeTab === path) {
          suppressEditorDirty = true;
          try { state.editor.setValue(tab.content); } finally { suppressEditorDirty = false; }
        }
        if (ev.by !== 'user') toast(`"${path}" updated by ${ev.by || 'an agent'}`, 'good');
      }).catch(() => {
        if (ev.action === 'delete' || ev.action === 'rename') closeTab(path, true);
      });
    }
  }

  function handleAgentActivity(ev) {
    const list = el('agent-list');
    if (!list) return;
    const placeholder = list.querySelector('.agent-placeholder');
    if (placeholder) placeholder.remove();
    const item = document.createElement('div');
    item.className = 'agent-item';
    item.innerHTML =
      `<div class="agent-name">${escapeHtml(ev.agent || 'agent')}</div>`
      + `<div class="agent-status ${ev.status === 'succeeded' ? 'ok' : 'err'}">${ev.status || 'started'} · ${ev.capability || ''}</div>`
      + (ev.detail ? `<div class="agent-detail">${escapeHtml(String(ev.detail).slice(0, 120))}</div>` : '');
    list.prepend(item);
    const countEl = el('agent-count');
    if (countEl) countEl.textContent = (list.children.length).toString();
  }

  function handleTerminalOutput(ev) {
    if (!state.terminalVisible) {
      const panel = el('terminal-panel');
      if (panel) panel.style.display = 'flex';
      state.terminalVisible = true;
    }
    appendTerminalOutput(`[${ev.command}] ${ev.output || ''}`, ev.error ? 'err' : 'out');
    if (ev.code !== undefined && ev.code !== 0) appendTerminalOutput(`exit code: ${ev.code}`, 'err');
  }

  function handleRuntimeEvent(ev) {
    const status = el('preview-status');
    if (ev.type === 'runtime.started') {
      if (status) status.textContent = 'Application starting…';
    } else if (ev.type === 'runtime.stopped') {
      stopPreview();
    }
  }

  /* ── utilities ── */
  /* Escapes quotes too: several callers place file paths (which may contain
     quotes) inside HTML attributes. */
  function escapeHtml(text) {
    return escq(text);
  }

  function initResize(handleId, panelId, dim) {
    const handle = el(handleId);
    const panel = el(panelId);
    if (!handle || !panel) return false;
    let start = 0, startSize = 0;
    handle.addEventListener('mousedown', (e) => {
      e.preventDefault();
      start = e.clientX;
      startSize = panel.getBoundingClientRect()[dim];
      const onMove = (ev) => {
        const delta = ev.clientX - start;
        const newSize = Math.max(200, Math.min(600, startSize + delta));
        panel.style[dim] = newSize + 'px';
      };
      const onUp = () => {
        window.removeEventListener('mousemove', onMove);
        window.removeEventListener('mouseup', onUp);
      };
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
    });
    return true;
  }

  const IDE = { init, ready: () => initPromise, getStatus, verify,
                _test: { state, renderRunStatus, renderRunHistory, loadProjectOptions } };
  window.IDE = IDE;
  return IDE;
})();
