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
      terminal: false, preview: false, resize: false,
    },
    warnings: [],
  };

  let initPromise = null;
  let initError = null;
  let monacoPromise = null;
  let sse = null;
  let projectSequence = 0;
  let fileSequence = 0;
  let suppressEditorDirty = false;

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
    const select = el('project-select');
    if (!select) return false;
    select.innerHTML = '';
    for (const p of list) {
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
      el.innerHTML =
        `<span class="tree-icon">${node.isFolder ? '📁' : iconForExt(node.data ? node.data.ext : '')}</span>`
        + `<span class="tree-name">${escapeHtml(node.name)}</span>`
        + (node.data ? `<span class="tree-badge">${formatBytes(node.data.bytes)}</span>` : '');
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

  async function deleteFile(path) {
    if (!confirm(`Delete "${path}"?`)) return;
    try {
      await API.deleteFile(state.projectId, { path, by: 'user' });
      await loadFileTree();
      closeTab(path);
      toast('File deleted', 'good');
    } catch (err) { toast(err.message, 'bad'); }
  }

  async function renameFile(oldPath) {
    const newPath = prompt(`Rename "${oldPath}" to:`, oldPath);
    if (!newPath || newPath === oldPath) return;
    try {
      await API.renameFile(state.projectId, { from: oldPath, to: newPath, by: 'user' });
      await loadFileTree();
      if (state.activeTab === oldPath) {
        const tab = state.openTabs.find((t) => t.path === oldPath);
        if (tab) tab.path = newPath;
        state.activeTab = newPath;
        renderTabs();
        openFile(newPath);
      }
      toast('File renamed', 'good');
    } catch (err) { toast(err.message, 'bad'); }
  }

  async function copyFile(oldPath) {
    const newPath = prompt(`Copy "${oldPath}" to:`, oldPath);
    if (!newPath || newPath === oldPath) return;
    try {
      await API.copyFile(state.projectId, { from: oldPath, to: newPath, by: 'user' });
      await loadFileTree();
      toast('File copied', 'good');
    } catch (err) { toast(err.message, 'bad'); }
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
        + `<button class="editor-tab-close" data-close="${escapeHtml(tab.path)}" aria-label="Close ${tab.path}">✕</button>`;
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
        tab = {
          path,
          content: data.content || '',
          language: languageForPath(path),
          dirty: false,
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
    if (tab) tab.content = state.editor.getValue();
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

  async function saveCurrentFile() {
    if (!state.activeTab || !state.editor) return;
    const tab = state.openTabs.find((t) => t.path === state.activeTab);
    if (!tab) return;
    tab.content = state.editor.getValue();
    try {
      await API.writeFile(state.projectId, {
        path: tab.path,
        content: tab.content,
        by: 'user',
        iteration: 0,
      });
      markDirty(tab.path, false);
      toast(`Saved ${tab.path}`, 'good');
    } catch (err) { toast(err.message, 'bad'); }
  }

  async function saveAllFiles() {
    let saved = 0;
    if (state.editor) {
      const tab = state.openTabs.find((t) => t.path === state.activeTab);
      if (tab) { tab.content = state.editor.getValue(); }
    }
    for (const tab of state.openTabs) {
      if (tab.dirty) {
        try {
          await API.writeFile(state.projectId, {
            path: tab.path,
            content: tab.content,
            by: 'user',
            iteration: 0,
          });
          markDirty(tab.path, false);
          saved++;
        } catch (err) { toast(`Failed to save ${tab.path}: ${err.message}`, 'bad'); }
      }
    }
    if (saved > 0) toast(`Saved ${saved} file(s)`, 'good');
  }

  function closeTab(path) {
    const closing = state.openTabs.find((t) => t.path === path);
    if (closing && closing.dirty && !confirm(`"${path}" has unsaved changes. Close anyway?`)) return;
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

    if (input) input.value = '';
    appendAIMessage('user', message);

    try {
      const data = await API.aiChat(state.projectId, {
        action: 'assist',
        message,
        file_path: filePath,
        selection: selObj,
        context_files: contextFiles,
        mode: state.mode,
      });
      appendAIMessage('assistant', data.response || '(no response)');
      if (data.model) {
        const provEl = el('model-provider');
        const nameEl = el('model-name');
        if (provEl) provEl.textContent = data.model;
        if (nameEl) nameEl.textContent = data.model;
      }
    } catch (err) { toast(err.message, 'bad'); }
  }

  function appendAIMessage(role, text) {
    const container = el('ai-messages');
    if (!container) return;
    const div = document.createElement('div');
    div.className = `ai-msg ai-${role}`;
    div.innerHTML = `<span class="ai-label">${role === 'user' ? 'You' : 'CODRA'}</span>${escapeHtml(text)}`;
    container.appendChild(div);
    container.scrollTop = container.scrollHeight;
  }

  /* ── Diff review ── */
  async function requestDiffReview(changes) {
    try {
      const data = await API.aiDiff(state.projectId, { changes });
      state.pendingDiff = { id: data.diff_id, changes: data.changes };
      setRightMode('manual');
      renderDiffPanel(data.changes);
      const diffPanel = el('right-diff-panel');
      if (diffPanel) diffPanel.style.display = 'block';
      toast(`${data.changes.length} change(s) ready for review`, 'good');
    } catch (err) { toast(err.message, 'bad'); }
  }

  function renderDiffPanel(changes) {
    const list = el('diff-list');
    if (!list) return;
    list.innerHTML = '';
    for (const ch of changes) {
      const el = document.createElement('div');
      el.className = `diff-item ${ch.conflict ? 'conflict' : ''}`;
      el.innerHTML =
        `<span class="diff-path">${escapeHtml(ch.path)}</span>`
        + `<div class="diff-stats">+${ch.added_lines} -${ch.removed_lines} ${ch.conflict ? '⚠ conflict' : ''}</div>`
        + `<pre class="diff-content">${escapeHtml(ch.diff || '')}</pre>`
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
      toast(`Accepted ${data.accepted.length} change(s)`, 'good');
      await loadFileTree();
      if (state.activeTab && data.accepted.includes(state.activeTab)) {
        const tab = state.openTabs.find((t) => t.path === state.activeTab);
        if (tab) {
          const data2 = await API.file(state.projectId, state.activeTab);
          tab.content = data2.content;
          tab.dirty = false;
          if (state.editor) state.editor.setValue(tab.content);
          renderTabs();
          renderTree(state.files);
        }
      }
      state.pendingDiff = null;
      const diffPanel = el('right-diff-panel');
      if (diffPanel) diffPanel.style.display = 'none';
    } catch (err) { toast(err.message, 'bad'); }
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
      state.pendingDiff = null;
      const diffPanel = el('right-diff-panel');
      if (diffPanel) diffPanel.style.display = 'none';
    } catch (err) { toast(err.message, 'bad'); }
  }

  /* ── Terminal ── */
  async function execTerminal(command) {
    try {
      const data = await API.terminalExec(state.projectId, { command });
      appendTerminalOutput(`$ ${command}\n${data.output}`, data.error ? 'err' : 'out');
      if (data.code !== 0) appendTerminalOutput(`exit code: ${data.code}`, 'err');
      const inp = el('terminal-input');
      if (inp) inp.value = '';
    } catch (err) { toast(err.message, 'bad'); }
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

  function handleFileChanged(ev) {
    const now = Date.now();
    if (now - state.lastFileChange < 500) return;
    state.lastFileChange = now;

    const { path, action, by } = ev;
    if (by === 'user') return;

    loadFileTree();

    if (state.activeTab === path && state.editor) {
      const tab = state.openTabs.find((t) => t.path === path);
      if (tab && !tab.dirty) {
        API.file(state.projectId, path).then((data) => {
          tab.content = data.content;
          state.editor.setValue(data.content);
          toast(`File "${path}" updated by ${by || 'agent'}`, 'good');
        }).catch(_ => {});
      } else if (tab && tab.dirty) {
        toast(`File "${path}" changed externally — you have unsaved local edits`, 'warn');
      }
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
  function escapeHtml(text) {
    const d = document.createElement('div');
    d.textContent = text;
    return d.innerHTML;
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

  const IDE = { init, ready: () => initPromise, getStatus, verify };
  window.IDE = IDE;
  return IDE;
})();
