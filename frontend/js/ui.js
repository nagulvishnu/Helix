/* DOM + formatting helpers shared by every view. */
const UI = (() => {
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const clock = (ts) => {
    if (!ts) return '--:--:--';
    const d = new Date(ts * 1000);
    return d.toTimeString().slice(0, 8);
  };
  const ago = (ts) => {
    if (!ts) return '';
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return `${Math.round(s)}s ago`;
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    if (s < 86400) return `${Math.round(s / 3600)}h ago`;
    return `${Math.round(s / 86400)}d ago`;
  };
  const dur = (ms) => (ms == null ? '' : ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(1)}s`);
  const pct = (v) => (v == null ? '—' : `${Math.round(v * 100)}%`);
  const num = (v, d = 2) => (v == null ? '—' : Number(v).toFixed(d));
  const bytes = (n) => (n == null ? '' : n < 1024 ? `${n} B` : n < 1048576
    ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);

  const titleCase = (s) => String(s || '').replace(/[_.-]/g, ' ')
    .replace(/\b\w/g, (c) => c.toUpperCase());

  /** model id → short badge label, deterministic engine flagged separately */
  function modelTag(id) {
    if (!id) return '';
    const local = id.startsWith('helix:');
    return `<span class="tag ${local ? 'det' : 'model'}" title="${esc(id)}">${esc(id)}</span>`;
  }

  const scoreColour = (v) => (v == null ? 'var(--dim)'
    : v >= 0.85 ? 'var(--ok)' : v >= 0.6 ? 'var(--warn)' : 'var(--danger)');

  function bar(value, label, raw) {
    const v = Math.max(0, Math.min(1, value || 0));
    return `<div class="qrow"><span>${esc(label)}</span>
      <span class="bar"><span style="width:${(v * 100).toFixed(1)}%;background:${scoreColour(value)}"></span></span>
      <span class="val">${raw != null ? esc(raw) : pct(value)}</span></div>`;
  }

  function toast(message, kind = '') {
    const host = $('#toasts');
    const el = document.createElement('div');
    el.className = `toast ${kind}`;
    el.textContent = message;
    host.appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; setTimeout(() => el.remove(), 250); }, 5200);
  }

  function diffHtml(diff) {
    if (!diff) return '<span class="dim">no textual diff captured</span>';
    return diff.split('\n').slice(0, 400).map((line) => {
      const cls = line.startsWith('+') && !line.startsWith('+++') ? 'add'
        : line.startsWith('-') && !line.startsWith('---') ? 'del'
        : line.startsWith('@@') ? 'hunk' : '';
      return `<span class="${cls}">${esc(line)}</span>`;
    }).join('\n');
  }

  /** minimal, dependency-free markdown → html for the report tab */
  function markdown(md) {
    const lines = String(md || '').split('\n');
    let html = '', inCode = false, inList = false, inTable = false;
    const inline = (s) => esc(s)
      .replace(/`([^`]+)`/g, '<code class="mono">$1</code>')
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/\*([^*]+)\*/g, '<em>$1</em>');
    for (const raw of lines) {
      const line = raw.replace(/\s+$/, '');
      if (line.startsWith('```')) {
        inCode = !inCode; html += inCode ? '<pre class="diff">' : '</pre>'; continue;
      }
      if (inCode) { html += esc(raw) + '\n'; continue; }
      if (/^\|/.test(line)) {
        const cells = line.split('|').slice(1, -1);
        if (/^[\s|:-]+$/.test(line)) continue;
        if (!inTable) { html += '<table class="data">'; inTable = true;
          html += '<tr>' + cells.map((c) => `<th>${inline(c.trim())}</th>`).join('') + '</tr>'; continue; }
        html += '<tr>' + cells.map((c) => `<td>${inline(c.trim())}</td>`).join('') + '</tr>';
        continue;
      }
      if (inTable) { html += '</table>'; inTable = false; }
      const m = line.match(/^(#{1,6})\s+(.*)$/);
      if (m) {
        if (inList) { html += '</ul>'; inList = false; }
        const lvl = Math.min(m[1].length + 1, 4);
        html += `<h${lvl}>${inline(m[2])}</h${lvl}>`; continue;
      }
      if (/^[-*]\s+/.test(line)) {
        if (!inList) { html += '<ul>'; inList = true; }
        html += `<li>${inline(line.replace(/^[-*]\s+/, ''))}</li>`; continue;
      }
      if (inList) { html += '</ul>'; inList = false; }
      if (!line.trim()) continue;
      html += `<p>${inline(line)}</p>`;
    }
    if (inList) html += '</ul>';
    if (inTable) html += '</table>';
    if (inCode) html += '</pre>';
    return html;
  }

  /** Tiny, safe syntax tint for code blocks.
   *  Tokenise the *raw* source, then escape every piece. Escaping first (the
   *  old order) let the comment/number patterns match inside entities such as
   *  `&#39;`, which then rendered literally (BUG-036). */
  function highlightCode(src) {
    const text = String(src || '');
    const re = /(\/\/[^\n]*|#[^\n]*)|("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)|\b(const|let|var|function|return|if|else|for|while|class|def|import|from|async|await|new|true|false|None|True|False|null|public|private|export|SELECT|INSERT|UPDATE)\b|\b(\d+(?:\.\d+)?)\b/g;
    let out = '', last = 0, m;
    while ((m = re.exec(text)) !== null) {
      out += esc(text.slice(last, m.index));
      const cls = m[1] ? 'c' : m[2] ? 's' : m[3] ? 'k' : 'n';
      out += `<span class="tok-${cls}">${esc(m[0])}</span>`;
      last = re.lastIndex;
    }
    return out + esc(text.slice(last));
  }

  return { esc, $, $$, clock, ago, dur, pct, num, bytes, titleCase, modelTag, scoreColour,
           bar, toast, diffHtml, markdown, highlightCode };
})();
