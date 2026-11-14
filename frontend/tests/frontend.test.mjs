// Frontend regression tests, run with:  node --test frontend/tests
//
// The control centre's XSS defence (`esc`, `markdown`) and its credential
// handling (`API`) are security boundaries that previously had no tests at all.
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

// A browser stub where touching persistent storage is a test failure.
function hostileBrowser() {
  const forbid = (what) => () => { throw new Error(`credential persistence attempt: ${what}`); };
  return {
    localStorage: new Proxy({}, { get: forbid('localStorage'), set: forbid('localStorage') }),
    sessionStorage: new Proxy({}, { get: forbid('sessionStorage'), set: forbid('sessionStorage') }),
    document: { querySelector: () => null, querySelectorAll: () => [],
                get cookie() { throw new Error('cookie read'); },
                set cookie(_v) { throw new Error('cookie write'); } },
  };
}

function fakeFetch(handler) {
  const calls = [];
  const fn = async (url, opts = {}) => {
    calls.push({ url: String(url), opts });
    const r = handler(String(url), opts);
    return {
      ok: r.status < 400, status: r.status, statusText: r.statusText || '',
      headers: { get: (h) => (r.headers || {})[h.toLowerCase()] ?? (h.toLowerCase() === 'content-type'
        ? 'application/json' : null) },
      json: async () => r.body, text: async () => JSON.stringify(r.body),
    };
  };
  fn.calls = calls;
  return fn;
}

// --------------------------------------------------------------------------- //
// esc / markdown: the XSS boundary
// --------------------------------------------------------------------------- //
const UI = load('ui.js', hostileBrowser());

test('esc neutralises every HTML-significant character', () => {
  assert.equal(UI.esc(`<img src=x onerror="alert('x')">&`),
    '&lt;img src=x onerror=&quot;alert(&#39;x&#39;)&quot;&gt;&amp;');
  assert.equal(UI.esc(null), '');
  assert.equal(UI.esc(undefined), '');
  assert.equal(UI.esc(0), '0');
});

const PAYLOADS = [
  '<script>alert(1)</script>',
  '"><img src=x onerror=alert(1)>',
  "'><svg/onload=alert(1)>",
  '<iframe src="javascript:alert(1)"></iframe>',
  '[click](javascript:alert(1))',
  '`<script>`',
  '**<b onmouseover=alert(1)>x</b>**',
];

test('markdown never emits a live tag from hostile input', () => {
  for (const p of PAYLOADS) {
    const html = UI.markdown(`# ${p}\n\n${p}\n\n- ${p}\n\n| ${p} |\n| --- |\n| ${p} |\n\n\`\`\`\n${p}\n\`\`\``);
    for (const live of ['<script', '<img', '<svg', '<iframe', 'onerror=', 'onload=']) {
      const stripped = html.replace(/&lt;[^&]*/g, '');       // ignore escaped text
      assert.ok(!stripped.includes(live), `${live} survived in output for payload ${p}`);
    }
    assert.ok(!/<a\s/i.test(html), 'markdown must not create links from model/user text');
  }
});

test('markdown keeps its own structure while escaping content', () => {
  const html = UI.markdown('## Title\n\n- one\n- **two**');
  assert.match(html, /<h3>Title<\/h3>/);
  assert.match(html, /<li>one<\/li>/);
  assert.match(html, /<strong>two<\/strong>/);
});

test('diffHtml escapes every line of a diff', () => {
  const html = UI.diffHtml('+<script>alert(1)</script>\n-"><img src=x>');
  assert.ok(!html.includes('<script'));
  assert.ok(!html.includes('<img'));
});

// --------------------------------------------------------------------------- //
// API: credential handling
// --------------------------------------------------------------------------- //
test('without a token no ticket is ever requested and URLs are plain', async () => {
  const fetch = fakeFetch(() => ({ status: 200, body: {} }));
  const API = load('api.js', { fetch, ...hostileBrowser() });
  assert.equal(await API.streamUrl('run_1'), '/api/stream?run_id=run_1');
  assert.equal(await API.streamUrl(), '/api/stream');
  assert.equal(await API.previewSrc('prj_1'), '/preview/prj_1/');
  assert.equal(API.artifact('art_1'), '/api/artifacts/art_1');
  await API.refreshTickets();
  assert.equal(fetch.calls.length, 0);
});

test('with a token, reads that cannot carry a header use scoped tickets', async () => {
  const TOKEN = 'hlx_abc123.supersecretsecret';
  let n = 0;
  const fetch = fakeFetch((url, opts) => {
    assert.equal(url, '/api/tickets');
    assert.equal(opts.method, 'POST');
    assert.equal(opts.headers['x-helix-token'], TOKEN, 'the token travels only in a header');
    const body = JSON.parse(opts.body);
    n += 1;
    return { status: 200, body: {
      ticket: `tk1.${body.scope}${n}.sig`, expires_in: 300,
      url: body.scope === 'preview' ? `/preview-t/tk1.p${n}.sig/${body.project_id}/` : undefined } };
  });
  const API = load('api.js', { fetch, ...hostileBrowser() });
  API.setToken(TOKEN);

  assert.equal(API.artifact('art_1'), '/api/artifacts/art_1', 'no ticket yet');
  await API.refreshTickets();
  assert.match(API.artifact('art_1'), /^\/api\/artifacts\/art_1\?ticket=tk1\.artifacts\d/);

  assert.match(await API.streamUrl('run_9'), /^\/api\/stream\?run_id=run_9&ticket=tk1\.stream/);
  assert.match(await API.streamUrl(), /^\/api\/stream\?ticket=tk1\.stream/);

  const first = await API.previewSrc('prj_1');
  assert.match(first, /^\/preview-t\/tk1\.p\d+\.sig\/prj_1\/$/);
  assert.equal(await API.previewSrc('prj_1'), first, 'a fresh ticket is reused, not re-minted');

  for (const c of fetch.calls) {
    assert.ok(!c.url.includes(TOKEN), 'the token must never appear in a URL');
  }
});

test('a ticket close to expiry is replaced before it is used', async () => {
  let n = 0;
  const fetch = fakeFetch((_u, opts) => {
    n += 1;
    const body = JSON.parse(opts.body);
    return { status: 200, body: { ticket: `t${n}`, url: `/preview-t/t${n}/${body.project_id}/`,
                                  expires_in: 5 } };       // inside the 20 s safety margin
  });
  const API = load('api.js', { fetch, ...hostileBrowser() });
  API.setToken('hlx_x.y');
  const a = await API.previewSrc('prj_1');
  const b = await API.previewSrc('prj_1');
  assert.notEqual(a, b);
});

test('401 reaches the sign-in hook and marks the error; 429 carries the back-off', async () => {
  const fetch = fakeFetch((url) => url === '/api/me'
    ? { status: 401, body: { error: 'unauthenticated' } }
    : { status: 429, body: { error: 'rate_limited' }, headers: { 'retry-after': '7' } });
  const API = load('api.js', { fetch, ...hostileBrowser() });
  let hooked = 0;
  API.onUnauthenticated(() => { hooked += 1; });
  await assert.rejects(API.me(), (e) => e.unauthenticated === true && e.status === 401);
  assert.equal(hooked, 1);
  await assert.rejects(API.projects(), (e) => e.status === 429 && e.retryAfter === 7);
});

test('setToken trims and never touches browser storage or cookies', () => {
  const API = load('api.js', { fetch: fakeFetch(() => ({ status: 200, body: {} })), ...hostileBrowser() });
  API.setToken('  hlx_padded.value \n');
  assert.equal(API.getToken(), 'hlx_padded.value');
  assert.equal(JSON.stringify(API.authHeaders()), JSON.stringify({ 'x-helix-token': 'hlx_padded.value' }));
  API.setToken('');
  assert.equal(JSON.stringify(API.authHeaders()), '{}');
});

// --------------------------------------------------------------------------- //
// static guarantees about the shipped markup
// --------------------------------------------------------------------------- //
test('the preview iframe is sandboxed without same-origin and sends no referrer', () => {
  const views = read('views.js');
  const tag = views.match(/<iframe[^>]*>/)[0];
  assert.match(tag, /sandbox="allow-scripts"/);
  assert.ok(!tag.includes('allow-same-origin'));
  assert.match(tag, /referrerpolicy="no-referrer"/);
});

test('no script in the control centre persists credentials or opens previews unsafely', () => {
  for (const f of ['api.js', 'app.js', 'ui.js', 'views.js']) {
    const src = read(f).replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
    assert.ok(!/localStorage|sessionStorage|document\.cookie/.test(src), `${f} persists state`);
  }
  assert.match(read('app.js'), /noopener,noreferrer/);
});
