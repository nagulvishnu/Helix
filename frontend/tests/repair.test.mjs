// Regression tests for the CODRA repair (run with: node --test frontend/tests)
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const here = dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(join(here, '..', 'js', name), 'utf8');
function load(file, globals = {}) {
  const ctx = vm.createContext({ console, setTimeout, clearTimeout, URLSearchParams, ...globals });
  const name = file.startsWith('api') ? 'API' : 'UI';
  return vm.runInContext(`${read(file)}\n;${name}`, ctx);
}
const UI = load('ui.js', { document: { querySelector: () => null, querySelectorAll: () => [] } });

// Strip the tint spans; what remains must be exactly the escaped source.
const untint = (html) => html.replace(/<span class="tok-[a-z]">|<\/span>/g, '');

test('BUG-036: highlightCode never splits an HTML entity', () => {
  const src = `const s = 'it\\'s'; # 39 <b>"x"</b> & 42`;
  const html = UI.highlightCode(src);
  assert.equal(untint(html), UI.esc(src));
  assert.ok(!/&<span|&#<span|&#3<span/.test(html), html);
  assert.ok(!/<b>/.test(html), 'no live tag');
});

test('BUG-036: apostrophes and quotes survive inside comments and strings', () => {
  for (const src of [`// don't break`, `x = "a'b"`, `# it's 3 o'clock`, `print('&amp;')`]) {
    assert.equal(untint(UI.highlightCode(src)), UI.esc(src), src);
  }
});

function fakeFetch(handler) {
  return async (url, opts = {}) => {
    const r = handler(String(url), opts);
    return {
      ok: r.status < 400, status: r.status, statusText: r.statusText || '',
      headers: { get: (h) => (h.toLowerCase() === 'content-type' ? 'application/json' : null) },
      json: async () => r.body, text: async () => JSON.stringify(r.body),
    };
  };
}

test('structured errors expose code, body and a readable message (no [object Object])', async () => {
  const API = load('api.js', {
    fetch: fakeFetch(() => ({ status: 503, body: { ok: false, error: 'no_model_available',
      message: 'No external AI model is available.', deterministic_alternatives: ['a'] } })),
  });
  await assert.rejects(API.aiChat('prj_x', { message: 'hi' }), (err) => {
    assert.equal(err.status, 503);
    assert.equal(err.code, 'no_model_available');
    assert.equal(err.body.deterministic_alternatives.length, 1);
    assert.match(err.message, /No external AI model/);
    return true;
  });
  const API2 = load('api.js', {
    fetch: fakeFetch(() => ({ status: 409, body: { detail: { error: 'stale', message: 'changed on disk' } } })),
  });
  await assert.rejects(API2.writeFile('prj_x', { path: 'a' }), (err) => {
    assert.equal(err.code, 'stale');
    assert.match(err.message, /changed on disk/);
    assert.ok(!/object Object/.test(err.message));
    return true;
  });
});

test('IDE never renders chat or file text as raw HTML', () => {
  const src = read('ide.js');
  // Model output goes through UI.markdown (escaping); user text through escapeHtml.
  assert.match(src, /UI\.markdown\(text\)/);
  assert.match(src, /escapeHtml\(text\)/);
  // The save path sends the loaded hash for optimistic concurrency.
  assert.match(src, /expected_sha256/);
  // Non-editable documents open read-only.
  assert.match(src, /readOnly: tab\.editable === false/);
});

test('IDE file operations are reachable from the tree (BUG-013)', () => {
  const src = read('ide.js');
  for (const op of ['rename', 'copy', 'delete']) {
    assert.match(src, new RegExp(`data-op="${op}"`), op);
  }
  assert.match(src, /renameFile\(node\.path\)/);
  assert.match(src, /deleteFile\(node\.path, node\.isFolder\)/);
  assert.match(src, /showDiffSet\(data\.diff_id/);
});

test('verification state is shown and a partially verified run never looks verified', () => {
  const ctx = vm.createContext({ console, setTimeout, clearTimeout, URLSearchParams, UI,
                                 API: { artifact: (id) => `/api/artifacts/${id}` } });
  const Views = vm.runInContext(`${read('views.js')}\n;Views`, ctx);
  const run = { status: 'completed', phase: 'done', iteration: 1, max_iterations: 2,
                verification_state: 'PARTIALLY_VERIFIED',
                verification_explanation: 'no browser <observation>' };
  const pill = Views.verificationBadge(run);
  assert.match(pill, /data-vstate="PARTIALLY_VERIFIED"/);
  assert.match(pill, /Partially verified/);
  assert.ok(!/>Verified</.test(pill));
  assert.ok(!pill.includes('<observation>'), 'explanation is escaped');
  assert.match(Views.statePill(run), /Partially verified/);
  assert.match(Views.report(run, {}), /no browser &lt;observation&gt;/);
  assert.equal(Views.verificationBadge({ status: 'running' }), '');
  assert.match(Views.verificationBadge({ verification_state: 'VERIFIED' }), /pill passed/);
  assert.match(Views.verificationBadge({ verification_state: 'BLOCKED' }), /pill failed/);
});

/* ── IDE: project controls, autonomous runs, preview sandbox ── */
function fakeDom() {
  const nodes = new Map();
  const make = (id) => ({
    id, innerHTML: '', value: '', disabled: false, options: [], dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    appendChild(o) { this.options.push(o); return o; },
    addEventListener() {}, setAttribute() {}, querySelector: () => null,
    set innerHTMLReset(v) { this.options = []; },
  });
  const ids = ['project-select', 'project-filter', 'run-status', 'run-history', 'run-request',
               'run-iterations', 'run-start', 'run-composer', 'toasts'];
  for (const id of ids) nodes.set(id, make(id));
  const select = nodes.get('project-select');
  Object.defineProperty(select, 'innerHTML', { get: () => '', set: () => { select.options = []; } });
  return {
    nodes,
    document: {
      readyState: 'complete',
      getElementById: (id) => nodes.get(id) || null,
      querySelector: () => null, querySelectorAll: () => [],
      createElement: () => ({ value: '', textContent: '', style: {}, classList: { add() {} } }),
      body: { setAttribute() {}, dataset: {} },
    },
  };
}

function loadIDE() {
  const dom = fakeDom();
  const ctx = vm.createContext({ console, setTimeout, clearTimeout, URLSearchParams,
    document: dom.document, window: {}, UI, toast: () => {}, confirm: () => true, prompt: () => null });
  ctx.Views = vm.runInContext(`${read('views.js')}\n;Views`, ctx);
  const IDE = vm.runInContext(`${read('ide.js')}\n;IDE`, ctx);
  return { IDE, dom };
}

test('index.html exposes project and run controls; preview iframe has no allow-same-origin', () => {
  const html = readFileSync(join(here, '..', 'index.html'), 'utf8');
  for (const id of ['btn-project-new', 'btn-project-rename', 'btn-project-delete', 'project-filter',
                    'run-composer', 'run-request', 'run-start', 'run-status', 'run-history']) {
    assert.match(html, new RegExp(`id="${id}"`), id);
  }
  const frame = html.match(/<iframe[^>]*id="preview-frame"[^>]*>/)[0];
  assert.ok(!/allow-same-origin/.test(frame), frame);
  assert.match(frame, /referrerpolicy="no-referrer"/);
});

test('run panel escapes run text and offers cancel only while active', () => {
  const { IDE, dom } = loadIDE();
  const t = IDE._test;
  const evil = '"><img src=x onerror=alert(1)>';
  t.state.run = { id: 'run_1', status: 'running', phase: 'code', iteration: 1, max_iterations: 3,
                  request: evil };
  t.renderRunStatus();
  const html = dom.nodes.get('run-status').innerHTML;
  assert.ok(!html.includes('<img'), html);
  assert.match(html, /id="run-cancel"/);
  t.state.run = { ...t.state.run, status: 'completed', verification_state: 'PARTIALLY_VERIFIED',
                  verification_explanation: 'no browser' };
  t.renderRunStatus();
  const done = dom.nodes.get('run-status').innerHTML;
  assert.ok(!/id="run-cancel"/.test(done));
  assert.match(done, /Partially verified/);

  t.state.runs = [{ id: 'run_"x', status: 'failed', request: evil, verification_state: 'FAILED' }];
  t.renderRunHistory();
  const hist = dom.nodes.get('run-history').innerHTML;
  assert.ok(!hist.includes('<img'), hist);
  assert.match(hist, /title="&quot;&gt;&lt;img src=x onerror=alert\(1\)&gt;"/);
  assert.match(hist, /data-run="run_&quot;x"/);
});

test('project filter narrows the selector but keeps the current project', () => {
  const { IDE, dom } = loadIDE();
  const t = IDE._test;
  t.state.projects = [{ id: 'a', name: 'Alpha shop' }, { id: 'b', name: 'Beta blog' },
                      { id: 'c', name: 'Gamma' }];
  t.state.projectId = 'c';
  t.state.projectFilter = 'blog';
  t.loadProjectOptions();
  const values = dom.nodes.get('project-select').options.map((o) => o.value);
  assert.deepEqual(values, ['b', 'c']);
});
