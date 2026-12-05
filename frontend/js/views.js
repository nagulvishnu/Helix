/* Pure render functions: (run, state) -> HTML string. No fetching happens here. */
const Views = (() => {
  const { $, esc, clock, ago, dur, pct, num, bytes, titleCase, modelTag, bar, diffHtml, markdown } = UI;

  const PHASES = [
    ['intake', 'Intake'], ['reference_analysis', 'Reference'], ['requirements', 'Requirements'],
    ['architecture', 'Architecture'], ['planning', 'Plan'], ['implement', 'Build'],
    ['run', 'Run'], ['observe', 'Observe'], ['test', 'Test'], ['compare', 'Compare'],
    ['evaluate', 'Evaluate'], ['repair', 'Repair'], ['verify', 'Verify'], ['report', 'Report'],
  ];

  /* ─────────────────────────── rail ─────────────────────────── */
  function projectRow(p, activeId) {
    return `<div class="rail-item ${p.id === activeId ? 'active' : ''}" data-project="${esc(p.id)}">
      <div class="title">${esc(p.name)} ${p.running ? '<span class="chip ok">live</span>' : ''}</div>
      <div class="sub"><span class="mono">${esc(p.slug)}</span>${p.adopted ? '<span>adopted</span>' : ''}</div>
    </div>`;
  }

  function runRow(r, activeId) {
    const score = r.score != null ? pct(r.score) : '—';
    return `<div class="rail-item ${r.id === activeId ? 'active' : ''}" data-run="${esc(r.id)}">
      <div class="title">
        <span class="status-badge status-${esc(r.status)}">${esc(r.status)}</span>
      </div>
      <div class="sub" style="margin-top:4px"><span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%;color:var(--muted)">${esc(r.request.slice(0, 64))}</span></div>
      <div class="sub"><span>it ${r.iteration}/${r.max_iterations}</span><span>sim ${score}</span>
        <span>${esc(ago(r.updated_at))}</span></div>
    </div>`;
  }

  /* Verification state of a finished run (VERIFIED / PARTIALLY_VERIFIED /
     FAILED / BLOCKED). A "completed" run without full evidence must never look
     fully verified, so the state is shown wherever the status is. */
  const VSTATE = { VERIFIED: ['passed', 'Verified'],
                   PARTIALLY_VERIFIED: ['major', 'Partially verified'],
                   FAILED: ['failed', 'Verification failed'],
                   BLOCKED: ['failed', 'Verification blocked'] };
  function verificationBadge(run) {
    if (!run || !run.verification_state) return '';
    const [cls, label] = VSTATE[run.verification_state] || ['skipped', run.verification_state];
    return `<span class="pill ${cls} vstate" data-vstate="${esc(run.verification_state)}"
      title="${esc(run.verification_explanation || '')}">${esc(label)}</span>`;
  }
  function verificationNote(run) {
    if (!run || !run.verification_state) return '';
    return `<div class="card vstate-note"><h3>${verificationBadge(run)}</h3>
      <div class="muted small">${esc(run.verification_explanation || '')}</div></div>`;
  }

  /* ─────────────────────── run header + pipeline ─────────────────────── */
  function runHeader(run) {
    const s = run.summary || {};
    const ref = (run.reference_artifacts || []).length;
    const cp = (run.checkpoints || []).find((c) => !c.answered);
    const verdict = run.verification
      ? `<b>${esc(run.verification.verdict)}</b> (${pct(run.verification.confidence)})` : '—';
    return `
      <div class="run-title">
        <div class="req">${esc(run.request)}</div>
        <span class="status-badge status-${esc(run.status)}">${esc(run.status)}</span>
        ${verificationBadge(run)}
        ${run.status === 'running'
          ? '<button class="btn danger tiny" id="btn-cancel">Stop</button>' : ''}
      </div>
      <div class="run-meta">
        <span><b>project</b> ${esc(run.project ? run.project.name : '—')}</span>
        <span><b>mode</b> ${esc(run.mode)}</span>
        <span><b>iteration</b> ${run.iteration}/${run.max_iterations}</span>
        <span><b>references</b> ${ref}</span>
        <span><b>components</b> ${(run.spec && run.spec.pages && run.spec.pages[0]
          ? run.spec.pages[0].components.length : 0)}</span>
        <span><b>files</b> ${s.files_changed ?? 0}</span>
        <span><b>model calls</b> ${run.model_calls ?? 0}</span>
        <span><b>tests</b> ${s.tests ? `${s.tests.passed}✓ ${s.tests.failed}✗` : '—'}</span>
        <span><b>open findings</b> ${s.open_findings ?? 0}</span>
        <span><b>verdict</b> ${verdict}</span>
        <span><b>runtime</b> ${run.runtime && run.runtime.running
          ? `<span class="chip ok">${esc(run.runtime.health)} :${run.runtime.port}</span>`
          : '<span class="chip">stopped</span>'}</span>
      </div>
      ${cp ? checkpointBanner(cp) : ''}
      ${(run.errors || []).length
        ? `<div class="checkpoint" style="border-color:#4a2630;background:rgba(255,107,107,.07)">
            <div class="q">Run error</div>
            ${run.errors.map((e) => `<div class="mono">${esc(e.stage)} · ${esc(e.error)}</div>`).join('')}
           </div>` : ''}`;
  }

  function checkpointBanner(cp) {
    return `<div class="checkpoint" data-checkpoint="${esc(cp.id)}">
      <div class="q">⏸ ${esc(cp.question)}</div>
      <div class="mono dim small" style="margin-bottom:8px">${esc(cp.kind)}</div>
      <div class="row">${cp.options.map((o) =>
        `<button class="btn ${o === 'approve' || o === 'continue' ? 'primary' : 'ghost'} tiny"
          data-answer="${esc(o)}">${esc(titleCase(o))}</button>`).join('')}</div>
    </div>`;
  }

  function pipeline(run) {
    const order = PHASES.map(([k]) => k);
    const seen = new Set((run.timeline || []).map((t) => t.phase));
    const idx = order.indexOf(run.phase);
    return PHASES.map(([key, label], i) => {
      let cls = '';
      if (run.phase === key && run.status === 'running') cls = 'active';
      else if (seen.has(key) || (idx >= 0 && i < idx) || run.status === 'completed') cls = 'done';
      if (run.phase === 'failed' && i === idx) cls = 'failed';
      return `<div class="phase ${cls}"><span class="pid">${String(i + 1).padStart(2, '0')}</span>${esc(label)}</div>`;
    }).join('');
  }

  /* ───────────────────────── tab: activity ───────────────────────── */
  function activity(run, state) {
    const acts = (run.activities || []).slice().reverse();
    const live = state.liveEvents.slice(-40).reverse();
    if (!acts.length && !live.length) return '<div class="placeholder">No agent activity yet.</div>';
    const rows = acts.map((a) => {
      const route = a.routing;
      const chain = route && route.chain && route.chain.length > 1
        ? `<span class="tag" title="failover chain">chain: ${esc(route.chain.join(' → '))}</span>` : '';
      const fell = route && route.fell_back ? '<span class="tag fail">failover</span>' : '';
      return `<div class="act ${esc(a.status)}">
        <span class="when">${clock(a.at)}</span>
        <div>
          <div><span class="who">${esc(a.agent)}</span>
            <span class="what">— ${esc(a.summary || a.capability)}</span></div>
          <div class="tagline">
            <span class="tag phase">${esc(a.phase)}</span>
            <span class="tag">iter ${a.iteration}</span>
            ${a.model_id ? modelTag(a.model_id) : ''}
            ${a.provider ? `<span class="tag">${esc(a.provider)}</span>` : ''}
            ${chain}${fell}
            ${route && route.rationale
              ? `<span class="tag" title="${esc(route.rationale)}">why?</span>` : ''}
          </div>
        </div>
        <span class="when">${esc(dur(a.duration_ms))}</span>
      </div>`;
    }).join('');
    const feed = live.map((e) => `<div class="act">
        <span class="when">${clock(e.ts)}</span>
        <div><span class="mono" style="color:var(--accent)">${esc(e.type)}</span>
          <span class="what"> ${esc(summariseEvent(e))}</span></div>
        <span></span></div>`).join('');
    return `<h3>Agent executions <span class="chip">${acts.length}</span></h3>
      <div class="stream">${rows}</div>
      <h3 style="margin-top:18px">Raw platform events <span class="chip">live</span></h3>
      <div class="stream">${feed || '<div class="placeholder">waiting…</div>'}</div>`;
  }

  function summariseEvent(e) {
    const p = e.payload || {};
    switch (e.type) {
      case 'routing.decided': return `${p.task || p.label || ''} → ${p.chosen || p.model} (${p.provider})`;
      case 'model.call.started':
        return `${p.model} · ${p.task || ''}${p.attempt > 1 ? ` · retry ${p.attempt}` : ''}${p.failover ? ' · failover' : ''}`;
      case 'model.call.succeeded':
        return `${p.model} · ${p.task || ''} in ${num(p.latency_s, 2)}s`
          + (p.tokens_in ? ` · ${p.tokens_in}/${p.tokens_out} tok` : '')
          + (p.deterministic ? ' · deterministic' : '');
      case 'model.call.failed': return `${p.model}: ${p.error_kind} — ${p.message || ''}`;
      case 'model.failover': return `${p.failed} → ${p.next} (${p.reason})`;
      case 'model.failover.recovered': return `recovered on ${p.model} after ${p.previous}`;
      case 'checkpoint.raised': return `${p.checkpoint?.kind || ''} — ${p.checkpoint?.question || ''}`;
      case 'checkpoint.answered': return `${p.answer}`;
      case 'plan.ready': return `${(p.plan?.tasks || []).length} task(s) · ${p.plan?.strategy || ''}`;
      case 'spec.ready': return `${p.spec?.title || ''} · ${(p.spec?.pages?.[0]?.components || []).length} component(s)`;
      case 'run.finished': return `${p.status} after ${p.iterations} iteration(s) in ${p.duration_s}s`;
      case 'verification.ready': return `${p.verdict} (${num(p.confidence, 2)})`;
      case 'runtime.started': return `port ${p.port} · ${p.detail || ''}`;
      case 'reference.ready': return `${p.layout || ''} · ${p.components || ''} region(s)`;
      case 'file.changed': return `${p.action} ${p.path} (+${p.added_lines}/-${p.removed_lines})`;
      case 'finding.raised': return `${p.finding?.severity}: ${p.finding?.title}`;
      case 'finding.resolved': return `resolved: ${p.finding?.title}`;
      case 'finding.regressed': return `regressed: ${p.finding?.title}`;
      case 'policy.decision': return `${p.decision}: ${p.reason}`;
      case 'run.phase': return `${p.phase} — ${p.note || ''}`;
      case 'tests.completed': return `${p.passed}✓ ${p.failed}✗`;
      case 'comparison.ready': return `similarity ${num(p.report?.overall_score)}`;
      case 'observation.captured':
        return `iter ${p.iteration} · ${(p.components || []).length} component(s) · `
          + `${p.console_errors || 0} console error(s) · ${p.load_ms || 0}ms`;
      case 'repair.applied':
        return `${(p.edits || []).length} edit(s) on ${(p.files || []).join(', ')} — ${p.rationale || ''}`;
      default: {
        const bits = Object.entries(p).slice(0, 3)
          .map(([k, v]) => `${k}=${typeof v === 'object' ? '…' : String(v).slice(0, 48)}`);
        return bits.join(' ');
      }
    }
  }

  /* ───────────────────────── tab: plan & spec ───────────────────────── */
  function plan(run) {
    const out = [];
    if (run.requirements && Object.keys(run.requirements).length) {
      const r = run.requirements;
      out.push(`<div class="card"><h3>Understood requirement</h3>
        <dl class="kv">
          <dt>domain</dt><dd>${esc(r.domain || '—')}</dd>
          <dt>intent</dt><dd>${esc(r.intent || '—')}</dd>
          <dt>audience</dt><dd>${esc(r.audience || '—')}</dd>
          <dt>components asked for</dt><dd>${esc((r.components || []).join(', ') || '—')}</dd>
          <dt>features</dt><dd>${esc((r.features || []).join(', ') || '—')}</dd>
          <dt>constraints</dt><dd>${esc((r.constraints || []).join(', ') || '—')}</dd>
          <dt>ambiguities</dt><dd>${esc((r.ambiguities || []).join(' · ') || 'none')}</dd>
        </dl></div>`);
    }
    (run.reference_specs || []).forEach((ref, i) => {
      out.push(`<div class="card"><h3>Reference analysis ${i + 1}
          <span class="chip">${esc(ref.analyzer)}</span>
          <span class="chip">confidence ${pct(ref.confidence)}</span></h3>
        <dl class="kv">
          <dt>size</dt><dd>${ref.width}×${ref.height}</dd>
          <dt>layout</dt><dd>${esc(ref.layout)}</dd>
          <dt>mode / accent</dt><dd>${esc(ref.mode)} · <span class="mono">${esc(ref.accent || '—')}</span></dd>
          <dt>palette</dt><dd>${(ref.palette || []).map((c) =>
            `<span class="chip" style="background:${esc(c)};color:transparent">${esc(c)}</span>
             <span class="mono tiny">${esc(c)}</span>`).join(' ')}</dd>
          <dt>density</dt><dd>${esc(ref.density)}</dd>
          <dt>typography</dt><dd class="mono tiny">${esc(JSON.stringify(ref.typography || {}))}</dd>
        </dl>
        <table class="data" style="margin-top:8px">
          <tr><th>region</th><th>confidence</th><th>bbox</th><th>evidence</th></tr>
          ${(ref.components || []).map((c) => `<tr>
            <td><b>${esc(c.type)}</b> <span class="dim">${esc(c.region)}</span></td>
            <td>${pct(c.confidence)}</td>
            <td class="mono tiny">${esc(JSON.stringify(c.props?.bbox || []))}</td>
            <td class="dim">${esc(c.evidence || '')}</td></tr>`).join('')}
        </table>
        ${(ref.notes || []).length ? `<div class="dim small" style="margin-top:6px">${esc(ref.notes.join(' · '))}</div>` : ''}
      </div>`);
    });
    if (run.spec) {
      const page = (run.spec.pages || [])[0] || { components: [] };
      const t = run.spec.theme || {};
      out.push(`<div class="card"><h3>Composed specification</h3>
        <dl class="kv">
          <dt>name / title</dt><dd>${esc(run.spec.name)} · ${esc(run.spec.title)}</dd>
          <dt>kind / domain</dt><dd>${esc(run.spec.kind)} · ${esc(run.spec.domain)}</dd>
          <dt>summary</dt><dd>${esc(run.spec.summary)}</dd>
          <dt>theme</dt><dd>${esc(t.mode)} · accent <span class="mono">${esc(t.accent)}</span>
            · ${esc(t.density)} · radius ${t.radius_px}px</dd>
          <dt>features</dt><dd>${esc((run.spec.features || []).join(', '))}</dd>
        </dl>
        <table class="data" style="margin-top:8px">
          <tr><th>#</th><th>component</th><th>region</th><th>source</th><th>evidence</th></tr>
          ${page.components.map((c, i) => `<tr><td class="dim">${i + 1}</td>
            <td><b>${esc(c.type)}</b>${c.title ? ` <span class="dim">${esc(c.title)}</span>` : ''}</td>
            <td>${esc(c.region)}</td>
            <td><span class="pill ${c.source === 'reference' ? 'info' : 'minor'}">${esc(c.source)}</span></td>
            <td class="dim">${esc(c.evidence || '')}</td></tr>`).join('')}
        </table></div>`);
    }
    if (run.plan) {
      out.push(`<div class="card"><h3>Execution plan</h3>
        <dl class="kv"><dt>goal</dt><dd>${esc(run.plan.goal)}</dd>
          <dt>strategy</dt><dd>${esc(run.plan.strategy)}</dd></dl>
        <table class="data" style="margin-top:8px">
          <tr><th>task</th><th>capability</th><th>state</th><th>result</th></tr>
          ${(run.plan.tasks || []).map((t) => `<tr>
            <td>${esc(t.title)}<div class="dim tiny">${esc(t.detail || '')}</div></td>
            <td class="mono tiny">${esc(t.capability)}</td>
            <td><span class="pill ${t.state === 'done' ? 'resolved' : t.state === 'failed' ? 'failed' : 'minor'}">${esc(t.state)}</span></td>
            <td class="dim">${esc(t.result_summary || '')}</td></tr>`).join('')}
        </table>
        ${(run.plan.acceptance_criteria || []).length ? `<h4 style="margin-top:10px">Acceptance criteria</h4>
          <ul class="small muted">${run.plan.acceptance_criteria.map((c) => `<li>${esc(c)}</li>`).join('')}</ul>` : ''}
        ${(run.plan.risks || []).length ? `<h4>Risks</h4>
          <ul class="small muted">${run.plan.risks.map((c) => `<li>${esc(c)}</li>`).join('')}</ul>` : ''}
      </div>`);
    }
    return out.join('') || '<div class="placeholder">Planning has not produced output yet.</div>';
  }

  /* ───────────────────────── tab: findings ───────────────────────── */
  function findings(run) {
    const list = (run.findings || []).slice().sort((a, b) => {
      const rank = { blocker: 0, major: 1, minor: 2, info: 3 };
      const open = (f) => (['open', 'regressed', 'fixing'].includes(f.status) ? 0 : 1);
      return open(a) - open(b) || rank[a.severity] - rank[b.severity] || a.iteration - b.iteration;
    });
    if (!list.length) return '<div class="placeholder">No findings raised. Nothing is known to be wrong.</div>';
    const open = list.filter((f) => ['open', 'regressed', 'fixing'].includes(f.status)).length;
    return `<h3>${list.length} finding(s) · ${open} open</h3>` + list.map((f) => `
      <div class="finding ${f.status === 'resolved' ? 'resolved' : ''}">
        <div class="head">
          <span class="pill ${esc(f.severity)}">${esc(f.severity)}</span>
          <span class="pill ${esc(f.status)}">${esc(f.status)}</span>
          <span class="title">${esc(f.title)}</span>
          <span class="tag">${esc(f.kind)}</span>
          ${f.component ? `<span class="tag">${esc(f.component)}</span>` : ''}
          <span class="tag">iter ${f.iteration}${f.attempts ? ` · ${f.attempts} attempt(s)` : ''}</span>
        </div>
        ${f.detail ? `<div class="detail">${esc(f.detail)}</div>` : ''}
        ${f.expected != null || f.actual != null ? `<div class="detail mono tiny">
          expected: ${esc(JSON.stringify(f.expected))} · actual: ${esc(JSON.stringify(f.actual))}</div>` : ''}
        ${Object.keys(f.evidence || {}).length ? `<div class="detail mono tiny">evidence: ${esc(JSON.stringify(f.evidence))}</div>` : ''}
        ${f.fix_directive ? `<div class="fix">↳ ${esc(f.fix_directive)}</div>` : ''}
      </div>`).join('');
  }

  /* ───────────────────────── tab: files & diffs ───────────────────────── */
  function files(run, state) {
    const changes = run.changes || [];
    if (!changes.length) return '<div class="placeholder">No files have been written yet.</div>';
    const latest = new Map();
    changes.forEach((c) => latest.set(c.path, c));
    const paths = Array.from(latest.keys()).sort();
    const sel = state.selectedFile && latest.has(state.selectedFile) ? state.selectedFile : paths[0];
    const history = changes.filter((c) => c.path === sel).reverse();
    return `<div class="split">
      <div>
        <h3>Changed files <span class="chip">${paths.length}</span></h3>
        ${paths.map((p) => {
          const c = latest.get(p);
          return `<div class="file-row ${p === sel ? 'active' : ''}" data-file="${esc(p)}">
            <span class="path">${esc(p)}</span>
            <span class="tiny" style="color:var(--ok)">+${c.added_lines}</span>
            <span class="tiny" style="color:var(--danger)">-${c.removed_lines}</span></div>`;
        }).join('')}
      </div>
      <div>
        <h3>${esc(sel)} <span class="chip">${history.length} revision(s)</span></h3>
        ${history.map((c) => `<div class="card">
          <div class="run-meta" style="margin:0 0 8px">
            <span><b>${esc(c.action)}</b></span><span>by ${esc(c.by)}</span>
            <span>iteration ${c.iteration}</span><span>${esc(bytes(c.bytes_after))}</span>
            <span>${esc(clock(c.at))}</span>
          </div>
          <pre class="diff">${diffHtml(c.diff)}</pre></div>`).join('')}
      </div></div>`;
  }

  /* ───────────────────────── tab: observation ───────────────────────── */
  function observation(run) {
    const obs = (run.observations || []).slice().reverse();
    if (!obs.length) return '<div class="placeholder">The browser observer has not captured the app yet.</div>';
    return obs.slice(0, 4).map((o) => {
      const a11y = o.a11y || {};
      const offenders = a11y.contrast_offenders || [];
      return `<div class="card">
        <h3>${esc(o.viewport)} ${o.width}×${o.height} · iteration ${o.iteration}
          <span class="chip">${esc(o.title || 'untitled')}</span>
          <span class="chip">${o.load_time_ms}ms</span></h3>
        ${o.error ? `<div class="pill failed">${esc(o.error)}</div>` : ''}
        <dl class="kv">
          <dt>components present</dt><dd>${(o.components_present || []).map((c) =>
            `<span class="tag">${esc(c)}</span>`).join(' ') || '—'}</dd>
          <dt>DOM nodes measured</dt><dd>${(o.nodes || []).length}</dd>
          <dt>palette</dt><dd>${(o.palette || []).map((c) =>
            `<span class="mono tiny" style="border-left:9px solid ${esc(c)};padding-left:4px">${esc(c)}</span>`).join(' ')}</dd>
          <dt>console errors</dt><dd>${(o.console_errors || []).length
            ? `<span class="pill failed">${o.console_errors.length}</span> <span class="mono tiny">${esc(o.console_errors.join(' | '))}</span>`
            : '<span class="pill passed">none</span>'}</dd>
          <dt>network failures</dt><dd>${(o.network_failures || []).length || 'none'}</dd>
          <dt>horizontal overflow</dt><dd>${o.scroll_overflow_x
            ? '<span class="pill failed">yes</span>' : '<span class="pill passed">no</span>'}</dd>
          <dt>worst contrast</dt><dd>${a11y.worst_contrast != null
            ? `${num(a11y.worst_contrast)}:1 on <span class="mono">${esc(a11y.worst_contrast_selector || '?')}</span>` : '—'}</dd>
          <dt>images without alt</dt><dd>${a11y.images_without_alt ?? '—'}</dd>
        </dl>
        ${offenders.length ? `<table class="data" style="margin-top:8px">
          <tr><th>selector</th><th>contrast</th><th>foreground</th><th>background</th></tr>
          ${offenders.map((x) => `<tr><td class="mono">${esc(x.selector)}</td>
            <td style="color:${x.ratio < 4.5 ? 'var(--danger)' : 'var(--ok)'}">${num(x.ratio)}:1</td>
            <td class="mono tiny">${esc(x.fg)}</td>
            <td class="mono tiny">${esc(x.bg)}</td></tr>`).join('')}</table>` : ''}
        ${(o.nodes || []).length ? `<details style="margin-top:8px"><summary class="small muted">Measured geometry</summary>
          <table class="data"><tr><th>component</th><th>tag</th><th>x,y</th><th>w×h</th><th>visible</th><th>colour</th></tr>
          ${o.nodes.slice(0, 40).map((n) => `<tr><td>${esc(n.component || '')}</td><td class="mono tiny">${esc(n.tag)}</td>
            <td class="mono tiny">${Math.round(n.x)},${Math.round(n.y)}</td>
            <td class="mono tiny">${Math.round(n.w)}×${Math.round(n.h)}</td>
            <td>${n.visible ? '✓' : '✗'}</td>
            <td class="mono tiny">${esc(n.color)} / ${esc(n.background)}</td></tr>`).join('')}
          </table></details>` : ''}
      </div>`;
    }).join('');
  }

  /* ───────────────────────── tab: tests ───────────────────────── */
  function tests(run) {
    const reports = (run.tests || []).slice().reverse();
    if (!reports.length) return '<div class="placeholder">No test run yet.</div>';
    return reports.map((t) => `<div class="card">
      <h3>${esc(t.suite)} · iteration ${t.iteration}
        <span class="pill passed">${t.passed} passed</span>
        ${t.failed ? `<span class="pill failed">${t.failed} failed</span>` : ''}
        ${t.skipped ? `<span class="pill skipped">${t.skipped} skipped</span>` : ''}
        <span class="chip">${esc(dur(t.duration_ms))}</span></h3>
      ${t.command ? `<div class="mono tiny dim">$ ${esc(t.command)}</div>` : ''}
      <table class="data" style="margin-top:8px">
        <tr><th>test</th><th>kind</th><th>status</th><th>message</th><th>time</th></tr>
        ${(t.cases || []).map((c) => `<tr>
          <td>${esc(c.name)}</td><td class="mono tiny">${esc(c.kind)}</td>
          <td><span class="pill ${esc(c.status)}">${esc(c.status)}</span></td>
          <td class="dim">${esc(c.message || '')}</td><td class="mono tiny">${esc(dur(c.duration_ms))}</td>
        </tr>`).join('')}
      </table>
      ${t.raw_tail ? `<details style="margin-top:8px"><summary class="small muted">Runner output</summary>
        <pre class="diff">${esc(t.raw_tail)}</pre></details>` : ''}
    </div>`).join('');
  }

  /* ───────────────────────── tab: model routing ───────────────────────── */
  function models(run, state) {
    const log = (run.routing_log || []).slice().reverse();
    const cat = state.models || {};
    const rows = (cat.models || []).map((m) => {
      const h = m.health || {};
      const openCircuit = (h.circuit_open_until || 0) * 1000 > Date.now();
      return `<tr>
        <td><b>${esc(m.display_name)}</b><div class="mono tiny dim">${esc(m.id)}</div></td>
        <td>${esc(m.provider)}<div class="tiny dim">${m.local ? 'local' : 'cloud'}</div></td>
        <td>${m.available ? '<span class="pill passed">available</span>'
                          : '<span class="pill skipped">no credential</span>'}
            ${openCircuit ? '<span class="pill failed">circuit open</span>' : ''}</td>
        <td class="mono tiny">${(m.context_tokens / 1000).toFixed(0)}k</td>
        <td class="mono tiny">$${num(m.cost_in_per_mtok)}/$${num(m.cost_out_per_mtok)}</td>
        <td class="mono tiny">${h.calls || 0} calls · ${pct(h.reliability ?? 1)} ok</td>
        <td class="tiny">${Object.entries(m.capabilities || {})
          .sort((a, b) => b[1] - a[1]).slice(0, 4)
          .map(([k, v]) => `<span class="tag">${esc(k)} ${num(v, 2)}</span>`).join(' ')}</td>
      </tr>`;
    }).join('');

    const decisions = log.map((d) => `<div class="card">
      <h3>${esc(d.task_label)} → ${d.chosen ? modelTag(d.chosen) : '<span class="pill failed">no model</span>'}
        ${d.fell_back ? '<span class="pill failed">failover used</span>' : ''}</h3>
      <div class="small muted">${esc(d.rationale)}</div>
      <div class="run-meta"><span><b>chain</b> ${esc((d.chain || []).join(' → '))}</span></div>
      ${Object.keys(d.scores || {}).length ? `<table class="data" style="margin-top:6px">
        <tr><th>candidate</th><th>score</th></tr>
        ${Object.entries(d.scores).sort((a, b) => b[1] - a[1]).map(([k, v]) =>
          `<tr><td class="mono tiny">${esc(k)}</td><td>
            <span class="bar" style="display:inline-block;width:120px;vertical-align:middle">
              <span style="width:${Math.min(100, v * 100)}%"></span></span> ${num(v, 3)}</td></tr>`).join('')}
      </table>` : ''}
      ${Object.keys(d.excluded || {}).length ? `<details style="margin-top:6px">
        <summary class="small muted">Excluded (${Object.keys(d.excluded).length})</summary>
        <table class="data">${Object.entries(d.excluded).map(([k, v]) =>
          `<tr><td class="mono tiny">${esc(k)}</td><td class="dim">${esc(v)}</td></tr>`).join('')}</table></details>` : ''}
      ${(d.attempts || []).length ? `<table class="data" style="margin-top:6px">
        <tr><th>attempt</th><th>outcome</th><th>detail</th></tr>
        ${d.attempts.map((a) => `<tr><td class="mono tiny">${esc(a.model_id || a.model || '')}</td>
          <td>${a.ok ? '<span class="pill passed">ok</span>' : `<span class="pill failed">${esc(a.kind || 'failed')}</span>`}</td>
          <td class="dim tiny">${esc(a.error || a.detail || '')}</td></tr>`).join('')}</table>` : ''}
    </div>`).join('');

    return `<div class="card"><h3>Catalogue</h3>
        <div class="muted small">Policy <b>${esc(cat.policy || '—')}</b> ·
          ${cat.totals ? `${cat.totals.calls} call(s) · $${num(cat.totals.cost_usd, 4)} spent` : ''}</div>
        <table class="data" style="margin-top:8px">
          <tr><th>model</th><th>provider</th><th>status</th><th>context</th><th>$/Mtok</th><th>health</th><th>top capabilities</th></tr>
          ${rows}</table></div>
      <h3>Routing decisions this run <span class="chip">${log.length}</span></h3>
      ${decisions || '<div class="placeholder">No routing decisions yet.</div>'}`;
  }

  /* ───────────────────────── tab: report ───────────────────────── */
  function report(run, state) {
    const v = run.verification;
    const head = verificationNote(run) + (v ? `<div class="card">
      <h3>Verification: <span class="pill ${v.verdict === 'verified' ? 'passed'
        : v.verdict === 'failed' ? 'failed' : 'major'}">${esc(v.verdict)}</span>
        <span class="chip">confidence ${pct(v.confidence)}</span></h3>
      <div class="muted small">${esc(v.summary)}</div>
      <table class="data" style="margin-top:8px">
        <tr><th>criterion</th><th>status</th><th>evidence</th></tr>
        ${(v.criteria || []).map((c) => {
          const raw = c.status != null ? String(c.status) : (c.met ? 'pass' : 'fail');
          const ok = ['pass', 'passed', 'met', 'true', 'ok'].includes(raw.toLowerCase());
          const unknown = ['unknown', 'skipped', 'n/a'].includes(raw.toLowerCase());
          return `<tr><td>${esc(c.name || c.criterion || '')}</td>
            <td><span class="pill ${ok ? 'passed' : unknown ? 'skipped' : 'failed'}">${esc(raw)}</span></td>
            <td class="dim">${esc(c.detail || c.evidence || '')}</td></tr>`;
        }).join('')}
      </table>
      ${v.recommendation ? `<div class="fix" style="margin-top:8px">↳ ${esc(v.recommendation)}</div>` : ''}
    </div>` : '');
    const body = state.reportMd
      ? `<div class="card">${markdown(state.reportMd)}</div>`
      : '<div class="placeholder">The markdown report is generated at the end of a run.</div>';
    return head + body;
  }

  /* ───────────────────────── evidence panel ───────────────────────── */
  function evidence(run, state) {
    if (!run) return '<div class="placeholder">The running application will appear here.</div>';
    const shots = (run.artifacts || []).filter((a) => a.kind === 'screenshot');
    const refs = (run.artifacts || []).filter((a) => a.kind === 'reference');

    if (state.evidenceView === 'preview') {
      if (!run.preview) {
        return `<div class="placeholder">The application is not running.
          <div style="margin-top:10px"><button class="btn tiny" id="btn-start-app">Start app</button></div></div>`;
      }
      return `<div class="frame-wrap">
        <iframe src="${esc(state.previewSrc || run.preview)}?t=${state.previewNonce}" title="Application preview" sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe>
      </div>`;
    }

    if (state.evidenceView === 'compare') {
      const cmp = (run.comparisons || []).slice(-1)[0];
      if (!cmp) return '<div class="placeholder">No comparison has been computed yet.</div>';
      const ref = cmp.reference_artifact || (refs[0] && refs[0].id);
      const act = cmp.actual_artifact || (shots.length && shots[shots.length - 1].id);
      return `
        <div class="compare-grid">
          <div class="shot">${ref ? `<img src="${API.artifact(ref)}" alt="reference">` : ''}
            <div class="cap"><span>reference</span></div></div>
          <div class="shot">${act ? `<img src="${API.artifact(act)}" alt="actual">` : ''}
            <div class="cap"><span>actual · iter ${cmp.iteration}</span></div></div>
        </div>
        <div class="card" style="margin-top:10px">
          <h3>Structured comparison</h3>
          <div class="muted small">${esc(cmp.summary)}</div>
          <dl class="kv" style="margin-top:8px">
            <dt>matched</dt><dd>${(cmp.matched || []).map((m) => `<span class="tag">${esc(m)}</span>`).join(' ') || '—'}</dd>
            <dt>missing</dt><dd>${(cmp.missing || []).map((m) => `<span class="tag fail">${esc(m)}</span>`).join(' ') || 'none'}</dd>
            <dt>unexpected</dt><dd>${(cmp.extra || []).map((m) => `<span class="tag">${esc(m)}</span>`).join(' ') || 'none'}</dd>
          </dl>
          ${bar(cmp.structural_score, 'structural')}
          ${bar(cmp.layout_score, 'layout')}
          ${bar(cmp.palette_score, 'palette')}
          ${bar(cmp.content_score, 'content')}
        </div>`;
    }

    const all = [...refs, ...shots];
    if (!all.length) return '<div class="placeholder">No screenshots captured yet.</div>';
    return all.slice().reverse().map((a) => `<div class="shot">
      <img src="${API.artifact(a.id)}" alt="${esc(a.filename)}" loading="lazy">
      <div class="cap"><span>${esc(a.kind)} · ${esc(a.meta?.viewport || '')} ${esc(a.filename)}</span>
        <span>${esc(bytes(a.bytes))}</span></div></div>`).join('');
  }

  function qualityBars(run) {
    if (!run) return '';
    const cmp = (run.comparisons || []).slice(-1)[0];
    const t = (run.tests || []).slice(-1)[0];
    const v = run.verification;
    const hist = run.quality_history || [];
    const spark = hist.length > 1
      ? `<div class="qrow"><span>history</span><span class="mono tiny">${hist.map((h) =>
          `${h.iteration}:${num(h.overall, 2)}`).join(' → ')}</span><span></span></div>` : '';
    return [
      bar(cmp ? cmp.overall_score : null, 'similarity'),
      bar(t ? (t.passed + t.failed ? t.passed / (t.passed + t.failed) : 1) : null, 'tests',
        t ? `${t.passed}/${t.passed + t.failed}` : '—'),
      bar(v ? v.confidence : null, 'confidence'),
      spark,
    ].join('');
  }

  /* ─────────────────── CODRA evidence and orchestration ─────────────── */
  function reports(run, state) {
    const ref = run.reference_report;
    const out = run.output_report;
    const missing = (run.missing_piece_reports || []);
    const latest = missing.length ? missing[missing.length - 1] : null;
    const reqRows = (ref && ref.requirements || []).map((r) =>
      `<tr><td class="mono tiny">${esc(r.id)}</td><td>${esc(r.category)}</td>
       <td>${esc(r.source)}</td><td>${esc(r.subject)}</td><td>${num(r.confidence, 2)}</td>
       <td>${esc(r.description)}</td></tr>`).join('');
    const assRows = (latest && latest.assessments || []).map((a) =>
      `<tr><td class="mono tiny">${esc(a.requirement_id)}</td>
       <td><span class="chip ${a.status === 'SATISFIED' ? 'ok' : 'bad'}">${esc(a.status)}</span></td>
       <td>${esc(a.severity)}</td><td>${num(a.confidence, 2)}</td>
       <td>${esc(a.difference || '—')}</td><td>${esc(a.recommended_correction || '—')}</td></tr>`).join('');
    const artifacts = Object.entries(run.report_artifacts || {})
      .map(([k, v]) => `<li><b>${esc(k)}</b> — <span class="mono tiny">${esc(v)}</span></li>`).join('');
    return `
      <div class="card"><h3>Reference Analysis Report</h3>
        ${ref ? `<p>${esc(ref.overall_description || '—')}</p>
          <p class="muted small">${esc(ref.id)} · ${(ref.requirements || []).length} tracked requirement(s)
          · analyzer ${esc(ref.analyzer)} · confidence ${num(ref.confidence, 2)}</p>
          <table><thead><tr><th>ID</th><th>Category</th><th>Source</th><th>Subject</th>
          <th>Conf.</th><th>Requirement</th></tr></thead><tbody>${reqRows}</tbody></table>`
          : '<p class="muted">No reference report has been generated yet.</p>'}
      </div>
      <div class="card"><h3>Generated Output Analysis Report</h3>
        ${out ? `<p class="small">Runtime <b>${esc(out.runtime && out.runtime.health)}</b>
          · ${(out.components || []).length} DOM component(s)
          · ${(out.console_errors || []).length} console error(s)
          · ${out.tests ? `${out.tests.passed}✓ ${out.tests.failed}✗` : 'no tests'}</p>
          <p class="muted small">${esc(out.id)} · iteration ${out.iteration}
          · screenshots ${(out.screenshots || []).length}</p>
          <p class="muted small">Unverified: ${esc((out.unverified_properties || []).join(', '))}</p>`
          : '<p class="muted">No output report has been generated yet.</p>'}
      </div>
      <div class="card"><h3>Missing-Piece Analysis Report</h3>
        ${latest ? `<p class="small">${esc(latest.id)} · method ${esc(latest.method)}
          · ${(latest.assessments || []).length} assessment(s)</p>
          <table><thead><tr><th>Requirement</th><th>Status</th><th>Severity</th><th>Conf.</th>
          <th>Difference</th><th>Recommended correction</th></tr></thead>
          <tbody>${assRows}</tbody></table>`
          : '<p class="muted">No missing-piece analysis has run yet.</p>'}
      </div>
      <div class="card"><h3>Report artifacts</h3><ul>${artifacts || '<li class="muted">none</li>'}</ul></div>`;
  }

  function agents(run, state) {
    const rows = (run.agent_tasks || []).map((t) =>
      `<tr><td class="mono tiny">${esc(t.id)}</td><td>${esc(t.capability)}</td>
       <td>${esc(t.agent)}</td><td><span class="chip">${esc(t.status)}</span></td>
       <td>${t.attempts || 0}/${t.max_attempts || 1}</td>
       <td>${esc(t.dependencies || [])}</td><td>${dur(t.duration_ms || 0)}</td>
       <td>${esc(t.error || t.result_summary || '')}</td></tr>`).join('');
    const fb = [];
    for (const d of (run.routing_log || [])) {
      for (const f of (d.fallbacks || [])) {
        fb.push(`<li><b>${esc(f.level)}</b>: ${esc(f.from_provider)}/${esc(f.from_model)}
          (${esc(f.failure_category)}) → ${esc(f.to_provider)}/${esc(f.to_model)}
          — ${esc(f.result)}</li>`);
      }
    }
    return `<div class="card"><h3>Orchestrator agent lifecycle</h3>
        <table><thead><tr><th>Task</th><th>Capability</th><th>Agent</th><th>Status</th>
        <th>Attempts</th><th>Dependencies</th><th>Duration</th><th>Detail</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="8" class="muted">No agent has been dispatched yet.</td></tr>'}</tbody></table>
      </div>
      <div class="card"><h3>Model routing and fallback history</h3>
        <p class="small">${(run.routing_log || []).length} routing decision(s)</p>
        <ul>${fb.join('') || '<li class="muted">No fallback was required.</li>'}</ul>
      </div>`;
  }

  function corrections(run, state) {
    const rows = (run.corrections || []).map((c) =>
      `<tr><td class="mono tiny">${esc(c.requirement_id)}</td><td>${c.iteration}</td>
       <td>${esc(c.capability)}</td><td>${esc(c.agent)}</td>
       <td><span class="chip ${c.accepted ? 'ok' : ''}">${esc(c.status)}</span></td>
       <td>${esc(c.reason || '')}</td></tr>`).join('');
    return `<div class="card"><h3>Targeted correction assignments</h3>
      <p class="muted small">Each assignment is produced by the Missing-Piece Analysing Agent
      and dispatched by the Orchestrator with only the relevant requirement evidence.</p>
      <table><thead><tr><th>Requirement</th><th>Iteration</th><th>Capability</th><th>Agent</th>
      <th>Status</th><th>Reason</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="6" class="muted">No corrections have been assigned.</td></tr>'}</tbody></table>
    </div>`;
  }

  /* ─────────────── CODRA workspace: sidebar, chat, preview ─────────────── */
  const VIEWPORTS = { desktop: [1440, 900], tablet: [834, 1112], mobile: [390, 844] };
  const STATES = { queued: 'skipped', running: 'passed', paused: 'major', waiting: 'major',
                   completed: 'passed', failed: 'failed', cancelled: 'skipped', idle: 'skipped' };

  function statePill(run) {
    const s = !run ? 'idle'
      : (run.status === 'paused' || run.phase === 'awaiting_approval') ? 'waiting'
        : run.status || 'idle';
    const label = s === 'idle' ? 'No run' : titleCase(s);
    const extra = run && run.iteration ? ` · iter ${run.iteration}/${run.max_iterations}` : '';
    return `<span class="pill ${STATES[s] || 'skipped'}">${esc(label)}${esc(extra)}</span>`
      + (run && run.status !== 'running' ? verificationBadge(run) : '');
  }

  function projectRows(projects, state) {
    if (!projects.length) return `<div class="placeholder">No projects yet. Create one to begin.</div>`;
    return projects.map((p) => `<div class="project-row ${p.id === state.projectId ? 'active' : ''}"
        data-project="${esc(p.id)}" tabindex="0" title="${esc(p.name)}">
        <span class="name">${esc(p.name)}</span>
        <span class="sub">${esc(ago(p.updated_at))}</span>
        <span class="row-actions">
          <button class="icon-btn tiny" data-project-rename="${esc(p.id)}" title="Rename" aria-label="Rename project">✎</button>
          <button class="icon-btn tiny" data-project-delete="${esc(p.id)}" title="Delete" aria-label="Delete project">×</button>
        </span></div>`).join('');
  }

  function conversationRows(convs, state) {
    if (!convs.length) return `<div class="placeholder">No conversations in this project yet.
      Send a message to start one.</div>`;
    const query = (state.search || '').toLowerCase();
    const filtered = query ? convs.filter((c) => c.title.toLowerCase().includes(query)
      || (c.messages || []).some((m) => m.content.toLowerCase().includes(query))) : convs;
    if (!filtered.length) return `<div class="placeholder">No conversations match “${esc(state.search)}”.</div>`;
    let lastDay = '', html = '';
    for (const c of filtered) {
      const day = new Date(c.created_at * 1000).toDateString();
      if (day !== lastDay) { html += `<div class="date-group">${esc(day)}</div>`; lastDay = day; }
      html += `<div class="conversation-row ${c.id === state.conversationId ? 'active' : ''}"
        data-conversation="${esc(c.id)}" tabindex="0" title="${esc(c.title)}">
        <span class="name">${esc(c.title)}</span>
        <span class="sub">${esc(ago(c.updated_at))}</span>
        <span class="row-actions">
          <button class="icon-btn tiny" data-conv-rename="${esc(c.id)}" title="Rename" aria-label="Rename conversation">✎</button>
          <button class="icon-btn tiny" data-conv-delete="${esc(c.id)}" title="Delete" aria-label="Delete conversation">×</button>
        </span></div>`;
    }
    return html;
  }

  function chatHead(state) {
    const run = state.run;
    const p = state.project;
    const conv = state.conversation;
    const pending = (run && run.checkpoints || []).find((c) => !c.answered);
    return `<div class="title">${esc(conv ? conv.title : 'New conversation')}
      <div class="muted tiny">${esc(p ? p.name : 'No project selected')}</div></div>
      ${statePill(run)}
      ${run && run.status === 'running' ? '<button class="btn danger tiny" id="btn-cancel">Stop</button>' : ''}
      ${pending ? `<button class="btn tiny" data-answer="approve" data-checkpoint="${esc(pending.id)}">Approve</button>
        <button class="btn ghost tiny" data-answer="reject" data-checkpoint="${esc(pending.id)}">Reject</button>` : ''}`;
  }

  function chatMessages(state) {
    if (state.loadingMessages) return '<div class="skeleton" style="width:70%"></div>'
      + '<div class="skeleton" style="width:45%"></div><div class="skeleton" style="width:80%"></div>';
    const msgs = state.conversation ? (state.conversation.messages || []) : [];
    if (!msgs.length) {
      const starter = [
        'Build a dark analytics dashboard with a sidebar and a revenue chart',
        'Create a landing page for a fictional product with a hero and pricing',
        'Build a task manager with filters and a recent activity feed',
      ];
      return `<div class="welcome"><div class="logo" aria-hidden="true">⬡</div>
        <h1>What should CODRA build?</h1>
        <p class="muted">Describe the software you need. Attach a screenshot or mockup if you have one —
        CODRA will analyse it, coordinate specialist agents, build the application and verify the result.</p>
        <div class="suggestions">${starter.map((s) =>
          `<button class="suggestion" data-suggest="${esc(s)}">${esc(s)}</button>`).join('')}</div></div>`;
    }
    const visible = state.showAllMessages ? msgs : msgs.slice(-200);
    const earlier = msgs.length > 200 && !state.showAllMessages
      ? `<button class="btn ghost tiny" id="btn-earlier">Show ${msgs.length - 200} earlier messages</button>` : '';
    return earlier + visible.map((m) => {
      const who = m.role === 'user' ? 'you' : 'CODRA';
      const body = m.role === 'user' ? esc(m.content) : markdown(m.content);
      return `<div class="msg ${m.role === 'user' ? 'user' : 'codra'}">
        <div class="avatar">${m.role === 'user' ? 'U' : 'C'}</div>
        <div class="bubble">${body}<div class="meta">${esc(who)} · ${esc(clock(m.at))}${m.run_id ? ` · run ${esc(m.run_id)}` : ''}</div></div>
      </div>`;
    }).join('');
  }

  function activityList(state) {
    const tasks = state.run ? (state.run.agent_tasks || []) : [];
    $('#activity-count').textContent = String(tasks.length);
    $('#activity-title').textContent = `Agent activity · ${tasks.length} task(s)`;
    if (!tasks.length) return '<div class="placeholder">No agent activity yet.</div>';
    return tasks.slice().reverse().map((t) => `<div class="act-row">
      <span title="${esc(t.capability)}">${esc(t.agent || t.capability)}</span>
      <span>${esc(t.result_summary || t.error || t.status)}</span>
      <span class="mono tiny">${esc(t.status)} · ${t.attempts || 0}× · ${dur(t.duration_ms || 0)}</span>
    </div>`).join('');
  }

  function preview(run, state) {
    const vp = state.viewport || 'desktop';
    const [w, h] = VIEWPORTS[vp] || VIEWPORTS.desktop;
    const scale = state.previewScale || 0.3;
    const iframe = `<iframe src="${esc(state.previewSrc || (run && run.preview))}?t=${state.previewNonce}"
      title="Application preview" sandbox="allow-scripts" referrerpolicy="no-referrer"
      style="width:${w}px;height:${h}px;transform:scale(${scale})"></iframe>`;
    if (run && run.preview) {
      return `<div class="frame-wrap ${state.stalePreview ? 'stale' : ''}"
        style="height:${Math.round(h * scale) + 20}px">${iframe}</div>`;
    }
    if (state.lastGood && state.lastGood.artifact) {
      return `<div class="version-chip">Last verified output — run ${esc(state.lastGood.run_id)},
        iteration ${state.lastGood.iteration} · current run has no live preview</div>
        <div class="frame-wrap"><img src="${API.artifact(state.lastGood.artifact)}"
          alt="Last verified application" style="max-width:100%"></div>`;
    }
    if (!run) return '<div class="placeholder">Start a build to see the generated application here.</div>';
    return `<div class="placeholder">${run.status === 'failed'
      ? 'Application execution failed. See the Errors tab for evidence.'
      : 'Application is starting…'}</div>`;
  }

  function inspect(run, state) {
    const tab = state.inspectTab || 'preview';
    if (tab === 'preview') return preview(run, state);
    if (!run) return '<div class="placeholder">Select a run to inspect its output.</div>';
    if (tab === 'files') {
      const files = (run.changes || []).map((c) => `<div class="act-row"><span>${esc(c.path)}</span>
        <span>${esc(c.action)} +${c.added_lines || 0}/-${c.removed_lines || 0}</span>
        <span class="mono tiny">${dur(0)}</span></div>`).join('');
      return files || '<div class="placeholder">No generated files recorded yet.</div>';
    }
    if (tab === 'shots') {
      const shots = (run.artifacts || []).filter((a) => a.kind === 'screenshot');
      return shots.length ? shots.slice().reverse().map((a) => `<div class="shot">
        <img src="${API.artifact(a.id)}" alt="${esc(a.filename)}" loading="lazy">
        <div class="cap"><span>${esc(a.meta?.viewport || '')} · ${esc(a.filename)}</span></div></div>`).join('')
        : '<div class="placeholder">No screenshots captured for this run.</div>';
    }
    if (tab === 'reports') {
      const out = run.output_report;
      const ref = run.reference_report;
      const v = run.verification;
      return `<div class="card"><h3>Reference analysis</h3>
        <p class="muted small">${esc(ref ? `${ref.requirements.length} requirement(s) · ${ref.analyzer}` : 'not generated')}</p></div>
        <div class="card"><h3>Output analysis</h3>
        <p class="muted small">${esc(out ? `runtime ${out.runtime.health} · ${out.screenshots.length} screenshot(s)` : 'not generated')}</p></div>
        ${verificationNote(run)}
        <div class="card"><h3>Verification: ${esc(v ? v.verdict : 'pending')}</h3>
        ${state.reportMd ? markdown(state.reportMd) : '<p class="muted">No verification report yet.</p>'}</div>`;
    }
    if (tab === 'missing') {
      const rep = (run.missing_piece_reports || []).slice(-1)[0];
      if (!rep) return '<div class="placeholder">No missing-piece analysis yet.</div>';
      return `<div class="muted small">${esc(rep.id)} · ${esc(rep.method)}
        · original ${rep.original_requirement_count} / assessed ${rep.aggregated_requirement_count}</div>
        <table class="data"><tr><th>requirement</th><th>status</th><th>why</th><th>capability</th></tr>
        ${(rep.assessments || []).map((a) => `<tr><td class="mono tiny">${esc(a.requirement_id)}</td>
          <td><span class="pill ${a.status === 'SATISFIED' ? 'passed' : 'failed'}">${esc(a.status)}</span></td>
          <td>${esc(a.difference || '')}</td><td>${esc(a.recommended_capability || '')}</td></tr>`).join('')}</table>`;
    }
    const errs = [
      ...(run.errors || []).map((e) => `${e.stage || ''}: ${e.error || ''}`),
      ...(run.runtime && run.runtime.log_tail || []),
      ...((run.output_report && run.output_report.console_errors) || []),
    ];
    return errs.length ? `<div class="card"><h3>Runtime errors</h3>
      <pre class="diff">${esc(errs.join('\n'))}</pre></div>`
      : '<div class="placeholder">No runtime errors recorded.</div>';
  }

  return { projectRow, runRow, runHeader, pipeline, activity, plan, findings, files,
           observation, tests, models, report, evidence, qualityBars, PHASES,
           reports, agents, corrections, statePill, projectRows, conversationRows,
           chatHead, chatMessages, activityList, preview, inspect, verificationBadge };
})();
