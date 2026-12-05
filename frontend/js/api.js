/* Thin typed-ish wrapper over the Helix REST surface. Same-origin only. */
const API = (() => {
  /* Authentication is header-based only: no cookies, no ambient browser
     authority. The operator pastes a token once per session; it is kept in
     memory only (never localStorage, never a cookie) so an XSS in this
     document cannot exfiltrate a long-lived credential from storage, and a
     token for another origin is never sent. */
  let _token = '';
  const setToken = (t) => { _token = (t || '').trim(); };
  const getToken = () => _token;
  const authHeaders = () => (_token ? { 'x-helix-token': _token } : {});

  /* Anything a browser loads without running script (EventSource, <img>,
     <iframe>) cannot carry that header. For those reads the server mints a
     short-lived, single-purpose *ticket* through the authenticated API; the
     ticket goes in the URL of exactly that read and nowhere else. Without a
     token (local development) none of this is needed and plain URLs are used. */
  const tickets = { artifacts: null, preview: {} };
  const SKEW_MS = 20000;
  let _onUnauthenticated = null;
  const onUnauthenticated = (fn) => { _onUnauthenticated = fn; };

  async function req(path, opts = {}) {
    const headers = Object.assign({}, authHeaders(), opts.headers || {});
    const res = await fetch(path, Object.assign({}, opts, { headers }));
    if (!res.ok) {
      let detail = res.statusText;
      let body = null;
      try {
        body = await res.json();
        const d = body && body.detail;
        // Structured errors carry {error, message}; FastAPI's carry {detail}.
        detail = (d && typeof d === 'object' ? (d.message || d.error || JSON.stringify(d)) : d)
          || body.message || JSON.stringify(body);
      } catch (_) {}
      const err = new Error(`${res.status} ${detail}`);
      err.status = res.status;
      err.body = body;
      err.code = body ? (body.error || (body.detail && body.detail.error) || null) : null;
      err.detail = detail;
      // Structured, actionable signals: a 401 means "supply a credential",
      // a 429 carries the server's own back-off hint.
      if (res.status === 429) {
        const ra = res.headers.get('retry-after');
        err.retryAfter = ra ? parseInt(ra, 10) : undefined;
      }
      if (res.status === 401) {
        err.unauthenticated = true;
        if (_onUnauthenticated) _onUnauthenticated(err);
      }
      throw err;
    }
    const ct = res.headers.get('content-type') || '';
    return ct.includes('application/json') ? res.json() : res.text();
  }
  const json = (path, body, method = 'POST') => req(path, {
    method, headers: { 'content-type': 'application/json' }, body: JSON.stringify(body || {}),
  });

  const fresh = (t) => t && t.expiresAt - Date.now() > SKEW_MS;
  async function mint(scope, projectId) {
    const r = await json('/api/tickets', { scope, project_id: projectId });
    return { ticket: r.ticket, url: r.url, expiresAt: Date.now() + r.expires_in * 1000 };
  }

  /** (Re)mint what the page needs to render images; call after sign-in and on a timer. */
  async function refreshTickets() {
    if (!_token) { tickets.artifacts = null; return; }
    tickets.artifacts = await mint('artifacts');
  }

  async function streamUrl(runId) {
    const base = runId ? `/api/stream?run_id=${encodeURIComponent(runId)}` : '/api/stream';
    if (!_token) return base;
    const t = await mint('stream');
    return `${base}${runId ? '&' : '?'}ticket=${encodeURIComponent(t.ticket)}`;
  }

  async function previewSrc(projectId) {
    if (!projectId) return null;
    if (!_token) return `/preview/${projectId}/`;
    let t = tickets.preview[projectId];
    if (!fresh(t)) { t = await mint('preview', projectId); tickets.preview[projectId] = t; }
    return t.url;
  }

  function artifact(id) {
    const t = tickets.artifacts;
    return `/api/artifacts/${id}` + (_token && t ? `?ticket=${encodeURIComponent(t.ticket)}` : '');
  }

  return {
    setToken, getToken, authHeaders, onUnauthenticated, refreshTickets, streamUrl, previewSrc,

    health:        () => req('/api/health'),
    live:          () => req('/api/live'),
    ready:         () => req('/api/ready'),
    me:            () => req('/api/me'),
    usage:         () => req('/api/usage'),
    agents:        () => req('/api/agents'),
    models:        () => req('/api/models'),
    providers:     () => req('/api/providers'),
    setPolicy:     (policy) => json('/api/models/policy', { policy }),
    simulate:      (payload) => json('/api/models/simulate', payload),
    // Bring your own key: the caller's own credential, never the shared platform one.
    setCredential: (provider, body) => json(`/api/me/providers/${provider}/credentials`, body),
    clearCredential: (provider) => req(`/api/me/providers/${provider}/credentials`,
                                        { method: 'DELETE' }),

    projects:      () => req('/api/projects'),
    project:       (id) => req(`/api/projects/${id}`),
    createProject: (body) => json('/api/projects', body),
    renameProject: (id, name) => json(`/api/projects/${id}`, { name }, 'PATCH'),
    deleteProject: (id) => req(`/api/projects/${id}`, { method: 'DELETE' }),
    file:          (id, path) => req(`/api/projects/${id}/file?path=${encodeURIComponent(path)}`),
    runtime:       (id, action) => json(`/api/projects/${id}/runtime/${action}`),
    checkpoints:   (id) => req(`/api/projects/${id}/checkpoints`),

    runs:          (projectId) => req('/api/runs' + (projectId ? `?project_id=${projectId}` : '')),
    run:           (id) => req(`/api/runs/${id}`),
    cancelRun:     (id) => json(`/api/runs/${id}/cancel`),
    answer:        (runId, cpId, answer, note) =>
                      json(`/api/runs/${runId}/checkpoints/${cpId}`, { answer, note }),
    report:        (id) => req(`/api/runs/${id}/report`),
    runCheckpoints:(id) => req(`/api/runs/${id}/checkpoints`),
    rollback:      (runId, cpId, reason) =>
                      json(`/api/runs/${runId}/rollback/${cpId}`, { reason }),

    createRun(projectId, { request, mode, maxIterations, files, conversationId }) {
      const fd = new FormData();
      fd.append('request', request);
      fd.append('mode', mode);
      fd.append('max_iterations', String(maxIterations));
      if (conversationId) fd.append('conversation_id', conversationId);
      (files || []).forEach((f) => fd.append('references', f, f.name));
      return req(`/api/projects/${projectId}/runs`, { method: 'POST', body: fd });
    },

    conversations:        (projectId) => req(`/api/projects/${projectId}/conversations`),
    createConversation:   (projectId, title) =>
                            json(`/api/projects/${projectId}/conversations`, { title }),
    conversation:         (id) => req(`/api/conversations/${id}`),
    renameConversation:   (id, title) =>
                            json(`/api/conversations/${id}`, { title }, 'PATCH'),
    deleteConversation:   (id) => req(`/api/conversations/${id}`, { method: 'DELETE' }),
    addMessage:           (id, role, content, meta) =>
                            json(`/api/conversations/${id}/messages`, { role, content, meta }),

    artifact,

    /* ── IDE workspace file operations ── */
    listFiles:    (id) => req(`/api/projects/${id}/files`),
    writeFile:    (id, body) => json(`/api/projects/${id}/file`, body),
    deleteFile:   (id, body) => req(`/api/projects/${id}/file`, { method: 'DELETE', body: JSON.stringify(body || {}), headers: { 'content-type': 'application/json' } }),
    renameFile:   (id, body) => json(`/api/projects/${id}/file/rename`, body),
    copyFile:     (id, body) => json(`/api/projects/${id}/file/copy`, body),
    mkdir:        (id, body) => json(`/api/projects/${id}/file/mkdir`, body),

    /* ── AI coding assistant ── */
    aiChat:       (id, body) => json(`/api/projects/${id}/ai/chat`, body),
    aiDiff:       (id, body) => json(`/api/projects/${id}/ai/diff`, body),
    acceptDiff:   (id, body) => json(`/api/projects/${id}/ai/diff/accept`, body),
    rejectDiff:   (id, body) => json(`/api/projects/${id}/ai/diff/reject`, body),

    /* ── Integrated terminal ── */
    terminalStatus: () => req('/api/terminal/status'),
    terminalExec: (id, body) => json(`/api/projects/${id}/terminal/exec`, body),
    listDiffs:    (id) => req(`/api/projects/${id}/ai/diff`),
    terminalStop: (id, body) => json(`/api/projects/${id}/terminal/stop`, body || {}),

    /* ── SSE / preview ticket helpers ── */
    getToken,
    streamUrl,
    previewSrc,
  };
})();
