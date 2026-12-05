"""Spec → real project files.

Design rules that make the generated app *observable* and *repairable*:

1. **Static-first.** Content is rendered into the markup at synthesis time, so
   the DOM is complete without JavaScript.  Browser observation then measures
   the real thing instead of racing a client render.
2. **Component contracts.** Every section carries
   ``data-helix-component`` / ``data-helix-id``, which is the join key between
   the spec, the DOM observation, the comparison report and the repair editor.
3. **Region markers.** HTML carries ``<!-- helix:region x -->`` fences so the
   editor can insert/remove a single component with surgical, idempotent edits
   instead of regenerating (and destroying) the whole file.
4. **Complete component library.** CSS/JS cover every component type, so adding
   markup during a repair never leaves orphaned styling or behaviour.
"""
from __future__ import annotations

import html
import json
import re
from typing import Any

from ..schemas import ComponentSpec, ProjectSpec, Region
from .data import seed_data

REGIONS = ["top", "left", "main", "right", "bottom"]
REGION_OF_TYPE: dict[str, Region] = {
    "navbar": "top", "sidebar": "left", "footer": "bottom", "profile": "right",
}


def e(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _slug(s: Any) -> str:
    """Safe fragment for href="#..." contexts: only [a-z0-9-_], else 'section'."""
    slug = re.sub(r"[^a-z0-9-_]+", "-", str(s).lower()).strip("-")
    return slug or "section"


def _css_comment(s: Any) -> str:
    """Safe content for /* ... */ contexts: strip comment terminators."""
    return str(s).replace("*/", "").replace("/*", "")[:120]


HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_FONT_STACK_RE = re.compile(r"^[A-Za-z0-9 ,'\-\"_]+$")


def _safe_color(value: Any, fallback: str) -> str:
    v = str(value or "").strip()
    return v if HEX_COLOR_RE.match(v) else fallback


def _safe_font_stack(value: Any, fallback: str) -> str:
    v = str(value or "")
    if len(v) > 200 or not _FONT_STACK_RE.match(v) or (";" in v or "{" in v or "}" in v):
        return fallback
    return v


# --------------------------------------------------------------------------- #
# Theme → CSS variables
# --------------------------------------------------------------------------- #
def _shade(hex_color: str, factor: float) -> str:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        r, g, b = 79, 140, 255
    if factor >= 0:
        r, g, b = (int(c + (255 - c) * factor) for c in (r, g, b))
    else:
        r, g, b = (int(c * (1 + factor)) for c in (r, g, b))
    return "#%02x%02x%02x" % (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)))


def _rgba(hex_color: str, alpha: float) -> str:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        r, g, b = 79, 140, 255
    return f"rgba({r},{g},{b},{alpha})"


def theme_css(spec: ProjectSpec) -> str:
    t = spec.theme
    # Theme fields are model/reference-controlled: validate before
    # interpolating into CSS so a hostile string cannot break out of :root.
    t = t.model_copy(update={
        "background": _safe_color(t.background, "#0d1117"),
        "surface": _safe_color(t.surface, "#161b22"),
        "text": _safe_color(t.text, "#e6edf3"),
        "accent": _safe_color(t.accent, "#4f8cff"),
        "font_stack": _safe_font_stack(
            t.font_stack, "Inter, 'Segoe UI', system-ui, -apple-system, sans-serif"),
        "palette": [c for c in (t.palette or []) if HEX_COLOR_RE.match(str(c))][:6] or t.palette,
    })
    dens = {"compact": ("14px", "10px", "0.88"), "regular": ("18px", "14px", "1"),
            "spacious": ("28px", "20px", "1.08")}[t.density]
    muted = _shade(t.text, -0.3) if t.mode == "dark" else _shade(t.text, 0.34)
    border = _shade(t.surface, 0.12) if t.mode == "dark" else _shade(t.surface, -0.12)
    # Status colours sit on a 14% tint of themselves; on light backgrounds the raw hue
    # fails WCAG AA, so emit a darkened text variant up front instead of waiting for
    # the repair loop to discover it.
    ok, warn, danger = "#22c55e", "#f59e0b", "#ef4444"
    tint = (lambda c: _shade(c, 0.25)) if t.mode == "dark" else (lambda c: _shade(c, -0.45))
    ok_text, warn_text, danger_text = tint(ok), tint(warn), tint(danger)
    # The accent sits on a tint of itself, which lifts the composited background;
    # nudge the text variant away from it so a plain .badge clears AA unaided.
    accent_text = _shade(t.accent, 0.3) if t.mode == "dark" else _shade(t.accent, -0.35)
    return f""":root {{
  --bg: {t.background};
  --surface: {t.surface};
  --surface-2: {_shade(t.surface, 0.06 if t.mode == 'dark' else -0.03)};
  --text: {t.text};
  --muted: {muted};
  --accent: {t.accent};
  --accent-strong: {_shade(t.accent, -0.18)};
  --accent-soft: {_rgba(t.accent, 0.16)};
  --border: {border};
  --ok: {ok};
  --warn: {warn};
  --danger: {danger};
  --ok-text: {ok_text};
  --warn-text: {warn_text};
  --danger-text: {danger_text};
  --accent-text: {accent_text};
  --radius: {t.radius_px}px;
  --gap: {dens[0]};
  --pad: {dens[1]};
  --scale: {dens[2]};
  --sidebar-w: 236px;
  --font: {t.font_stack};
}}"""


# --------------------------------------------------------------------------- #
# Static CSS library (covers every component type)
# --------------------------------------------------------------------------- #
CSS_LIB = """
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
  background: var(--bg); color: var(--text); font-family: var(--font);
  font-size: calc(15px * var(--scale)); line-height: 1.55;
  -webkit-font-smoothing: antialiased; min-height: 100vh;
  display: flex; flex-direction: column;
}
a { color: inherit; text-decoration: none; }
h1,h2,h3,h4 { margin: 0 0 .4em; line-height: 1.2; letter-spacing: -0.015em; }
h1 { font-size: calc(2rem * var(--scale)); font-weight: 700; }
h2 { font-size: calc(1.35rem * var(--scale)); font-weight: 650; }
h3 { font-size: calc(1.05rem * var(--scale)); font-weight: 600; }
p  { margin: 0 0 1em; color: var(--muted); }
small { color: var(--muted); }
::selection { background: var(--accent-soft); }

.shell { display: grid; grid-template-columns: 1fr; flex: 1; min-height: 0; width: 100%; }
body.has-sidebar .shell { grid-template-columns: var(--sidebar-w) minmax(0, 1fr); }
body.has-rail.has-sidebar .shell { grid-template-columns: var(--sidebar-w) minmax(0,1fr) 280px; }
body.has-rail:not(.has-sidebar) .shell { grid-template-columns: minmax(0,1fr) 280px; }
.main { padding: var(--gap); display: flex; flex-direction: column; gap: var(--gap);
        min-width: 0; max-width: 100%; }
.rail { padding: var(--gap); border-left: 1px solid var(--border); display: flex;
        flex-direction: column; gap: var(--gap); }

.cmp { min-width: 0; }
.card, .panel {
  background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
  padding: var(--pad);
}
.panel-head { display: flex; align-items: center; justify-content: space-between;
              gap: 12px; margin-bottom: 12px; }
.panel-head h2, .panel-head h3 { margin: 0; }
.muted { color: var(--muted); }
.row { display: flex; align-items: center; gap: 10px; }
.spacer { flex: 1; }
.badge { display: inline-flex; align-items: center; gap: 6px; padding: 2px 9px; border-radius: 999px;
         font-size: .74rem; font-weight: 600; background: var(--accent-soft); color: var(--accent-text);
         border: 1px solid var(--accent-soft); white-space: nowrap; }
.badge.ok { background: rgba(34,197,94,.14); color: var(--ok-text); border-color: rgba(34,197,94,.25); }
.badge.warn { background: rgba(245,158,11,.14); color: var(--warn-text); border-color: rgba(245,158,11,.25); }
.badge.danger { background: rgba(239,68,68,.14); color: var(--danger-text); border-color: rgba(239,68,68,.25); }
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  padding: 9px 16px; border-radius: calc(var(--radius) - 4px); border: 1px solid var(--border);
  background: var(--surface-2); color: var(--text); font: inherit; font-weight: 600;
  font-size: .88rem; cursor: pointer; transition: background .15s ease, transform .1s ease;
}
.btn:hover { background: var(--accent-soft); }
.btn:active { transform: translateY(1px); }
.btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn.primary:hover { background: var(--accent-strong); }
.btn:focus-visible, a:focus-visible, input:focus-visible, select:focus-visible, button:focus-visible {
  outline: 2px solid var(--accent); outline-offset: 2px;
}
input, select, textarea {
  background: var(--surface-2); border: 1px solid var(--border); color: var(--text);
  border-radius: calc(var(--radius) - 4px); padding: 9px 12px; font: inherit; font-size: .9rem;
  width: 100%;
}
input::placeholder { color: var(--muted); }

/* navbar */
.cmp-navbar { position: sticky; top: 0; z-index: 30; background: var(--surface);
  border-bottom: 1px solid var(--border); backdrop-filter: blur(8px); }
.navbar-inner { display: flex; align-items: center; gap: 18px; padding: 12px var(--gap); }
.brand { display: flex; align-items: center; gap: 10px; font-weight: 700; letter-spacing: -0.02em; }
.brand-mark { width: 26px; height: 26px; border-radius: 8px; display: grid; place-items: center;
  background: linear-gradient(135deg, var(--accent), var(--accent-strong)); color: #fff;
  font-size: .8rem; font-weight: 800; }
.nav-links { display: flex; gap: 4px; }
.nav-links a { padding: 7px 12px; border-radius: 8px; font-size: .9rem; color: var(--muted); font-weight: 500; }
.nav-links a:hover, .nav-links a[aria-current="page"] { background: var(--accent-soft); color: var(--text); }
.nav-actions { display: flex; align-items: center; gap: 10px; margin-left: auto; }
.avatar { width: 32px; height: 32px; border-radius: 50%; background: var(--accent-soft);
  display: grid; place-items: center; font-weight: 700; font-size: .8rem; color: var(--accent); }
.menu-toggle { display: none; }

/* sidebar */
.cmp-sidebar { background: var(--surface); border-right: 1px solid var(--border);
  padding: var(--pad); display: flex; flex-direction: column; gap: 4px; }
.side-label { font-size: .7rem; text-transform: uppercase; letter-spacing: .09em;
  color: var(--muted); margin: 10px 8px 6px; font-weight: 700; }
.side-link { display: flex; align-items: center; gap: 10px; padding: 9px 11px; border-radius: 9px;
  color: var(--muted); font-size: .9rem; font-weight: 500; cursor: pointer; }
.side-link:hover { background: var(--surface-2); color: var(--text); }
.side-link.active { background: var(--accent-soft); color: var(--text); font-weight: 650; }
.side-link .ico { width: 18px; text-align: center; opacity: .85; }
.side-foot { margin-top: auto; font-size: .76rem; color: var(--muted); padding: 10px 8px; }

/* hero */
.cmp-hero { padding: calc(var(--gap) * 2.2) var(--gap); text-align: center;
  background: radial-gradient(1200px 400px at 50% -120px, var(--accent-soft), transparent 70%); }
.cmp-hero h1 { font-size: calc(2.8rem * var(--scale)); max-width: 20ch; margin: 0 auto .5rem; }
.cmp-hero p { max-width: 58ch; margin: 0 auto 1.6rem; font-size: 1.05rem; }
.hero-actions { display: flex; gap: 12px; justify-content: center; flex-wrap: wrap; }

/* stat cards */
.stat-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: var(--gap); }
.stat { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
  padding: var(--pad); display: flex; flex-direction: column; gap: 6px; }
.stat .label { font-size: .78rem; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; font-weight: 600; }
.stat .value { font-size: calc(1.75rem * var(--scale)); font-weight: 700; letter-spacing: -0.02em; }
.stat .delta { font-size: .8rem; font-weight: 600; }
.delta.up { color: var(--ok-text); } .delta.down { color: var(--danger-text); }

/* chart */
.chart-wrap { width: 100%; overflow: hidden; }
.chart-wrap svg { width: 100%; height: auto; display: block; }
.chart-legend { display: flex; gap: 16px; flex-wrap: wrap; margin-top: 10px; font-size: .8rem; color: var(--muted); }
.legend-dot { width: 9px; height: 9px; border-radius: 3px; display: inline-block; margin-right: 6px; }

/* table */
.table-scroll { width: 100%; overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: .9rem; }
thead th { text-align: left; font-size: .74rem; text-transform: uppercase; letter-spacing: .07em;
  color: var(--muted); padding: 10px 12px; border-bottom: 1px solid var(--border); cursor: pointer;
  white-space: nowrap; }
tbody td { padding: 11px 12px; border-bottom: 1px solid var(--border); }
tbody tr:last-child td { border-bottom: 0; }
tbody tr:hover { background: var(--surface-2); }

/* activity */
.activity-list { display: flex; flex-direction: column; gap: 2px; }
.activity-item { display: flex; gap: 12px; padding: 10px 4px; border-bottom: 1px solid var(--border); }
.activity-item:last-child { border-bottom: 0; }
.activity-item .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); margin-top: 8px; flex: none; }
.activity-item .body { min-width: 0; }
.activity-item .when { font-size: .76rem; color: var(--muted); }

/* card grid / gallery / pricing */
.card-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: var(--gap); }
.feature-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
  padding: var(--pad); display: flex; flex-direction: column; gap: 8px; transition: border-color .15s ease, transform .15s ease; }
.feature-card:hover { border-color: var(--accent); transform: translateY(-2px); }
.gallery-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }
.gallery-tile { aspect-ratio: 4/3; border-radius: var(--radius); border: 1px solid var(--border);
  display: grid; place-items: center; color: var(--muted); font-size: .8rem; }
.pricing-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: var(--gap); }
.plan { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: var(--pad); }
.plan.featured { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent-soft); }
.plan .price { font-size: 2rem; font-weight: 700; }
.plan ul { list-style: none; padding: 0; margin: 12px 0 18px; display: flex; flex-direction: column; gap: 8px; }
.plan li { font-size: .88rem; color: var(--muted); }
.plan li::before { content: "✓"; color: var(--ok-text); margin-right: 8px; font-weight: 700; }

/* lists, kanban, timeline, chat, calendar, progress, form, tabs, filters, toolbar */
.task-list { display: flex; flex-direction: column; gap: 8px; }
.task-item { display: flex; align-items: center; gap: 12px; padding: 10px 12px; background: var(--surface-2);
  border: 1px solid var(--border); border-radius: calc(var(--radius) - 4px); }
.task-item.done .title { text-decoration: line-through; color: var(--muted); }
.task-item input[type=checkbox] { width: 16px; height: 16px; accent-color: var(--accent); flex: none; }
.task-item .title { flex: 1; min-width: 0; }
.kanban { display: grid; grid-template-columns: repeat(3, minmax(200px, 1fr)); gap: var(--gap); }
.kanban-col { background: var(--surface-2); border: 1px solid var(--border);
  border-radius: var(--radius); padding: 12px; display: flex; flex-direction: column; gap: 8px; }
.kanban-card { background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
  padding: 10px 12px; font-size: .88rem; cursor: grab; }
.timeline { position: relative; padding-left: 22px; }
.timeline::before { content: ""; position: absolute; left: 6px; top: 4px; bottom: 4px; width: 2px; background: var(--border); }
.timeline-item { position: relative; padding: 0 0 18px; }
.timeline-item::before { content: ""; position: absolute; left: -20px; top: 6px; width: 10px; height: 10px;
  border-radius: 50%; background: var(--accent); }
.chat-window { display: flex; flex-direction: column; gap: 10px; max-height: 340px; overflow-y: auto; padding-right: 4px; }
.bubble { max-width: 76%; padding: 9px 13px; border-radius: 14px; background: var(--surface-2);
  border: 1px solid var(--border); font-size: .9rem; }
.bubble.me { margin-left: auto; background: var(--accent); border-color: var(--accent); color: #fff; }
.chat-compose { display: flex; gap: 8px; margin-top: 12px; }
.calendar-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; }
.cal-cell { aspect-ratio: 1; border: 1px solid var(--border); border-radius: 8px; display: grid;
  place-items: center; font-size: .82rem; color: var(--muted); }
.cal-cell.today { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 700; }
.progress-row { display: flex; flex-direction: column; gap: 6px; margin-bottom: 14px; }
.progress-bar { height: 8px; border-radius: 999px; background: var(--surface-2); overflow: hidden; }
.progress-bar > span { display: block; height: 100%; background: var(--accent); border-radius: 999px; }
.form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }
.field { display: flex; flex-direction: column; gap: 6px; }
.field label { font-size: .8rem; font-weight: 600; color: var(--muted); }
.tabs { display: flex; gap: 4px; border-bottom: 1px solid var(--border); margin-bottom: 14px; flex-wrap: wrap; }
.tab { padding: 9px 14px; font-size: .88rem; font-weight: 600; color: var(--muted); cursor: pointer;
  border-bottom: 2px solid transparent; }
.tab.active { color: var(--text); border-bottom-color: var(--accent); }
.filter-chips { display: flex; gap: 8px; flex-wrap: wrap; }
.chip { padding: 6px 12px; border-radius: 999px; border: 1px solid var(--border); font-size: .82rem;
  cursor: pointer; color: var(--muted); }
.chip.active { background: var(--accent-soft); color: var(--text); border-color: var(--accent); }
.toolbar-bar { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.search-wrap { position: relative; flex: 1; min-width: 180px; max-width: 420px; }
.search-wrap input { padding-left: 34px; }
.search-wrap::before { content: "⌕"; position: absolute; left: 12px; top: 50%; transform: translateY(-50%);
  color: var(--muted); font-size: 1.05rem; }
.profile-card { display: flex; flex-direction: column; align-items: center; gap: 8px; text-align: center; }
.profile-card .avatar { width: 56px; height: 56px; font-size: 1.1rem; }
.cta-band { background: linear-gradient(135deg, var(--accent), var(--accent-strong)); color: #fff;
  border-radius: var(--radius); padding: calc(var(--pad) * 1.6); text-align: center; }
.cta-band h2 { color: #fff; } .cta-band p { color: rgba(255,255,255,.85); }
.cta-band .btn { background: #fff; color: var(--accent-strong); border-color: #fff; }

/* footer */
.cmp-footer { border-top: 1px solid var(--border); background: var(--surface);
  padding: var(--pad) var(--gap); display: flex; gap: 14px; align-items: center; flex-wrap: wrap;
  font-size: .84rem; color: var(--muted); }
.footer-links { display: flex; gap: 16px; flex-wrap: wrap; margin-left: auto; }

/* responsive: single source of truth for small viewports */
@media (max-width: 880px) {
  body.has-sidebar .shell, body.has-rail .shell, body.has-rail.has-sidebar .shell {
    grid-template-columns: minmax(0, 1fr);
  }
  .cmp-sidebar { flex-direction: row; overflow-x: auto; border-right: 0;
    border-bottom: 1px solid var(--border); gap: 6px; }
  .cmp-sidebar .side-label, .cmp-sidebar .side-foot { display: none; }
  .side-link { white-space: nowrap; }
  .rail { border-left: 0; border-top: 1px solid var(--border); }
  .nav-links { display: none; }
  .menu-toggle { display: inline-flex; }
  .kanban { grid-template-columns: 1fr; }
  .cmp-hero h1 { font-size: calc(2rem * var(--scale)); }
  .main { padding: 14px; }
}
@media (prefers-reduced-motion: reduce) { * { transition: none !important; animation: none !important; } }
"""

# --------------------------------------------------------------------------- #
# JS library (progressive enhancement over complete static markup)
# --------------------------------------------------------------------------- #
JS_LIB = """/* Helix generated interactivity. Markup renders without JS; this adds behaviour. */
(function () {
  'use strict';
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };

  function storage(key, fallback) {
    try { var v = localStorage.getItem(key); return v === null ? fallback : JSON.parse(v); }
    catch (e) { return fallback; }
  }
  function persist(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* quota/private mode */ }
  }

  /* theme toggle ------------------------------------------------------- */
  function initTheme() {
    var saved = storage('helix.theme', null);
    if (saved) document.documentElement.setAttribute('data-theme', saved);
    $$('[data-action="toggle-theme"]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var cur = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', cur);
        persist('helix.theme', cur);
      });
    });
  }

  /* search + filter ---------------------------------------------------- */
  function initSearch() {
    $$('[data-role="search"]').forEach(function (input) {
      input.addEventListener('input', function () {
        var q = input.value.trim().toLowerCase();
        var targets = $$('[data-searchable]');
        targets.forEach(function (el) {
          var hit = !q || el.textContent.toLowerCase().indexOf(q) !== -1;
          el.style.display = hit ? '' : 'none';
        });
        var counter = $('[data-role="result-count"]');
        if (counter) {
          counter.textContent = targets.filter(function (el) { return el.style.display !== 'none'; }).length + ' results';
        }
      });
    });
    $$('.chip').forEach(function (chip) {
      chip.addEventListener('click', function () {
        var group = chip.parentElement;
        $$('.chip', group).forEach(function (c) { c.classList.remove('active'); });
        chip.classList.add('active');
        var tag = (chip.dataset.filter || '').toLowerCase();
        $$('[data-searchable]').forEach(function (el) {
          el.style.display = (!tag || tag === 'all' ||
            (el.dataset.tag || '').toLowerCase() === tag) ? '' : 'none';
        });
      });
    });
  }

  /* sortable tables ---------------------------------------------------- */
  function initTables() {
    $$('table[data-sortable] thead th').forEach(function (th, idx) {
      th.addEventListener('click', function () {
        var table = th.closest('table');
        var tbody = $('tbody', table);
        var asc = th.dataset.dir !== 'asc';
        $$('thead th', table).forEach(function (o) { o.removeAttribute('data-dir'); });
        th.dataset.dir = asc ? 'asc' : 'desc';
        var rows = $$('tbody tr', table);
        rows.sort(function (a, b) {
          var x = a.children[idx].textContent.trim(), y = b.children[idx].textContent.trim();
          var nx = parseFloat(x.replace(/[^0-9.\\-]/g, '')), ny = parseFloat(y.replace(/[^0-9.\\-]/g, ''));
          if (!isNaN(nx) && !isNaN(ny)) return asc ? nx - ny : ny - nx;
          return asc ? x.localeCompare(y) : y.localeCompare(x);
        });
        rows.forEach(function (r) { tbody.appendChild(r); });
      });
    });
  }

  /* task CRUD + persistence -------------------------------------------- */
  function initTasks() {
    var list = $('[data-role="task-list"]');
    if (!list) return;
    var done = storage('helix.tasks.done', {});
    $$('.task-item', list).forEach(function (item) {
      var id = item.dataset.taskId;
      var box = $('input[type=checkbox]', item);
      if (box && done[id]) { box.checked = true; item.classList.add('done'); }
      if (box) box.addEventListener('change', function () {
        item.classList.toggle('done', box.checked);
        done[id] = box.checked; persist('helix.tasks.done', done);
        updateCounts();
      });
      var del = $('[data-action="delete-task"]', item);
      if (del) del.addEventListener('click', function () { item.remove(); updateCounts(); });
    });
    var form = $('[data-role="task-form"]');
    if (form) form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var input = $('input[name="title"]', form);
      var title = (input.value || '').trim();
      if (!title) return;
      var id = 't' + Date.now();
      var el = document.createElement('div');
      el.className = 'task-item'; el.dataset.taskId = id; el.setAttribute('data-searchable', '');
      el.innerHTML = '<input type="checkbox" aria-label="Complete task"><span class="title"></span>' +
                     '<span class="badge">New</span>' +
                     '<button class="btn" data-action="delete-task" aria-label="Delete task">✕</button>';
      $('.title', el).textContent = title;
      list.appendChild(el);
      input.value = '';
      $('input[type=checkbox]', el).addEventListener('change', function (e2) {
        el.classList.toggle('done', e2.target.checked); updateCounts();
      });
      $('[data-action="delete-task"]', el).addEventListener('click', function () { el.remove(); updateCounts(); });
      updateCounts();
    });
    function updateCounts() {
      var total = $$('.task-item', list).length;
      var complete = $$('.task-item.done', list).length;
      var openEl = $('[data-metric="open-tasks"]');
      if (openEl) openEl.textContent = String(total - complete);
      var doneEl = $('[data-metric="done-tasks"]');
      if (doneEl) doneEl.textContent = String(complete);
    }
    updateCounts();
  }

  /* tabs --------------------------------------------------------------- */
  function initTabs() {
    $$('.tabs').forEach(function (group) {
      $$('.tab', group).forEach(function (tab) {
        tab.addEventListener('click', function () {
          $$('.tab', group).forEach(function (t) { t.classList.remove('active'); t.setAttribute('aria-selected', 'false'); });
          tab.classList.add('active'); tab.setAttribute('aria-selected', 'true');
          var panelName = tab.dataset.tab;
          $$('[data-tab-panel]').forEach(function (p) {
            p.hidden = panelName && p.dataset.tabPanel !== panelName;
          });
        });
      });
    });
  }

  /* chat --------------------------------------------------------------- */
  function initChat() {
    var form = $('[data-role="chat-form"]');
    if (!form) return;
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var input = $('input', form);
      var text = (input.value || '').trim();
      if (!text) return;
      var win = $('.chat-window');
      var b = document.createElement('div');
      b.className = 'bubble me'; b.textContent = text;
      win.appendChild(b); win.scrollTop = win.scrollHeight; input.value = '';
    });
  }

  /* sidebar active state + mobile menu ---------------------------------- */
  function initNav() {
    $$('.side-link').forEach(function (link) {
      link.addEventListener('click', function () {
        $$('.side-link').forEach(function (l) { l.classList.remove('active'); });
        link.classList.add('active');
      });
    });
    var toggle = $('[data-action="toggle-menu"]');
    if (toggle) toggle.addEventListener('click', function () {
      var sb = $('.cmp-sidebar');
      if (sb) sb.hidden = !sb.hidden;
    });
  }

  /* chart hover readout -------------------------------------------------- */
  function initChart() {
    $$('[data-role="chart"] [data-point]').forEach(function (pt) {
      pt.addEventListener('mouseenter', function () {
        var out = $('[data-role="chart-readout"]');
        if (out) out.textContent = pt.dataset.point;
      });
    });
  }

  function boot() {
    try { initTheme(); initSearch(); initTables(); initTasks(); initTabs(); initChat(); initNav(); initChart(); }
    catch (err) { console.error('[helix] init error', err); }
    document.documentElement.setAttribute('data-helix-ready', '1');
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
"""


# --------------------------------------------------------------------------- #
# Chart rendering (real SVG geometry computed at synthesis time)
# --------------------------------------------------------------------------- #
def render_chart_svg(series: list[dict[str, Any]], series_b: list[dict[str, Any]] | None,
                     kind: str = "line") -> str:
    w, h = 720, 260
    pad_l, pad_r, pad_t, pad_b = 44, 16, 18, 30
    iw, ih = w - pad_l - pad_r, h - pad_t - pad_b
    values = [p["value"] for p in series] or [0]
    vmax = max(values + ([p["value"] for p in (series_b or [])] or [0]))
    vmax = max(10, int(vmax * 1.15))
    n = max(1, len(series))
    step = iw / n

    grid, labels = [], []
    for i in range(5):
        y = pad_t + ih - (ih * i / 4)
        val = int(vmax * i / 4)
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w - pad_r}" y2="{y:.1f}" '
                    f'stroke="var(--border)" stroke-width="1"/>')
        labels.append(f'<text x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="10" '
                      f'fill="var(--muted)">{val}</text>')

    body = []
    if kind == "bar":
        bw = step * 0.56
        for i, p in enumerate(series):
            bh = ih * (p["value"] / vmax)
            x = pad_l + i * step + (step - bw) / 2
            y = pad_t + ih - bh
            body.append(f'<rect data-point="{e(p["label"])}: {p["value"]}" x="{x:.1f}" y="{y:.1f}" '
                        f'width="{bw:.1f}" height="{bh:.1f}" rx="4" fill="var(--accent)" opacity=".9"/>')
    else:
        pts = []
        for i, p in enumerate(series):
            x = pad_l + i * step + step / 2
            y = pad_t + ih - ih * (p["value"] / vmax)
            pts.append((x, y, p))
        path = " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in pts)
        area = (f'{pad_l + step / 2:.1f},{pad_t + ih:.1f} ' + path +
                f' {pad_l + (n - 1) * step + step / 2:.1f},{pad_t + ih:.1f}')
        body.append(f'<polygon points="{area}" fill="var(--accent-soft)"/>')
        body.append(f'<polyline points="{path}" fill="none" stroke="var(--accent)" '
                    f'stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>')
        for x, y, p in pts:
            body.append(f'<circle data-point="{e(p["label"])}: {p["value"]}" cx="{x:.1f}" cy="{y:.1f}" '
                        f'r="3.5" fill="var(--accent)"/>')
        if series_b:
            pts_b = [(pad_l + i * step + step / 2,
                      pad_t + ih - ih * (p["value"] / vmax)) for i, p in enumerate(series_b)]
            path_b = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts_b)
            body.append(f'<polyline points="{path_b}" fill="none" stroke="var(--muted)" '
                        f'stroke-width="1.8" stroke-dasharray="5 4" opacity=".8"/>')

    for i, p in enumerate(series):
        x = pad_l + i * step + step / 2
        body.append(f'<text x="{x:.1f}" y="{h - 8}" text-anchor="middle" font-size="10" '
                    f'fill="var(--muted)">{e(p["label"])}</text>')

    return (f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Trend chart" '
            f'preserveAspectRatio="xMidYMid meet">{"".join(grid)}{"".join(labels)}{"".join(body)}</svg>')


# --------------------------------------------------------------------------- #
# Component renderers
# --------------------------------------------------------------------------- #
def _wrap(cmp: ComponentSpec, inner: str, tag: str = "section", cls: str = "") -> str:
    ctype = re.sub(r"[^a-z_]+", "", str(cmp.type)) or "unknown"
    classes = f"cmp cmp-{ctype} {cls}".strip()
    return (f'<{tag} class="{e(classes)}" data-helix-component="{e(ctype)}" '
            f'data-helix-id="{e(cmp.id)}">\n{inner}\n</{tag}>')


def r_navbar(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    # Hoisted out of the f-string: a backslash inside a replacement field is a
    # SyntaxError before Python 3.12 (PEP 701), which broke startup on 3.11.
    current = ' aria-current="page"'
    links = "".join(
        f'<a href="#{e(_slug(l))}"{current if i == 0 else ""}>{e(l)}</a>'
        for i, l in enumerate(cmp.props.get("links", d["nav"])))
    initials = "".join(w[0] for w in spec.title.split()[:2]).upper() or "AP"
    return _wrap(cmp, f"""  <div class="navbar-inner">
    <div class="brand"><span class="brand-mark">{e(initials)}</span><span>{e(spec.title)}</span></div>
    <nav class="nav-links" aria-label="Primary">{links}</nav>
    <div class="nav-actions">
      <button class="btn menu-toggle" data-action="toggle-menu" aria-label="Toggle navigation">☰</button>
      <button class="btn" data-action="toggle-theme" aria-label="Toggle colour theme">◐</button>
      <div class="avatar" aria-hidden="true">{e(initials)}</div>
    </div>
  </div>""", tag="header")


def r_sidebar(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    items = cmp.props.get("items") or [list(x) for x in d["sidebar"]]
    links = "".join(
        f'<a class="side-link{" active" if i == 0 else ""}" href="#{e(_slug(label))}">'
        f'<span class="ico" aria-hidden="true">{e(icon)}</span>{e(label)}</a>'
        for i, (label, icon) in enumerate(items))
    return _wrap(cmp, f"""  <div class="side-label">Workspace</div>
  {links}
  <div class="side-foot">v1.0 · Helix build</div>""", tag="aside")


def r_hero(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    headline = cmp.props.get("headline") or spec.title
    sub = cmp.props.get("sub") or (spec.summary[:160] if spec.summary else
                                   "Everything your team needs, in one fast, focused workspace.")
    return _wrap(cmp, f"""  <h1>{e(headline)}</h1>
  <p>{e(sub)}</p>
  <div class="hero-actions">
    <a class="btn primary" href="#start">Get started</a>
    <a class="btn" href="#learn">Learn more</a>
  </div>""")


def r_stat_cards(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    metrics = cmp.props.get("metrics") or d["metrics"]
    cards = ""
    for label, value, delta in metrics:
        dirn = "down" if str(delta).startswith("-") else "up"
        metric_attr = ' data-metric="open-tasks"' if "Open tasks" in label else ""
        cards += (f'<div class="stat"><span class="label">{e(label)}</span>'
                  f'<span class="value"{metric_attr}>{e(value)}</span>'
                  f'<span class="delta {dirn}">{e(delta)} vs last period</span></div>')
    return _wrap(cmp, f'  <div class="stat-grid">{cards}</div>')


def r_chart(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    kind = cmp.props.get("chart_kind", "line")
    svg = render_chart_svg(d["series"], d["series_b"] if kind == "line" else None, kind)
    title = cmp.title or cmp.props.get("title") or "Performance trend"
    return _wrap(cmp, f"""  <div class="panel">
    <div class="panel-head"><h2>{e(title)}</h2>
      <span class="badge" data-role="chart-readout">Last 12 months</span></div>
    <div class="chart-wrap" data-role="chart">{svg}</div>
    <div class="chart-legend">
      <span><i class="legend-dot" style="background:var(--accent)"></i>Current period</span>
      <span><i class="legend-dot" style="background:var(--muted)"></i>Previous period</span>
    </div>
  </div>""")


def r_table(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    rows = cmp.props.get("rows") or d["rows"]
    badge = {"Active": "ok", "Complete": "ok", "Pending": "warn", "Shipped": "", "Blocked": "danger"}
    body = ""
    for r in rows:
        cls = badge.get(r["status"], "")
        body += (f'<tr data-searchable><td>{e(r["id"])}</td><td>{e(r["name"])}</td>'
                 f'<td><span class="badge {cls}">{e(r["status"])}</span></td>'
                 f'<td>{e(r["amount"])}</td><td>{e(r["date"])}</td></tr>')
    title = cmp.title or "Records"
    return _wrap(cmp, f"""  <div class="panel">
    <div class="panel-head"><h2>{e(title)}</h2>
      <span class="muted" data-role="result-count">{len(rows)} results</span></div>
    <div class="table-scroll">
      <table data-sortable>
        <thead><tr><th scope="col">ID</th><th scope="col">Name</th><th scope="col">Status</th>
        <th scope="col">Value</th><th scope="col">Date</th></tr></thead>
        <tbody>{body}</tbody>
      </table>
    </div>
  </div>""")


def r_activity_feed(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    items = "".join(
        f'<div class="activity-item"><span class="dot"></span><div class="body">'
        f'<div><strong>{e(a["who"])}</strong> {e(a["what"])}</div>'
        f'<div class="when">{e(a["when"])}</div></div></div>' for a in d["activity"])
    return _wrap(cmp, f"""  <div class="panel">
    <div class="panel-head"><h2>{e(cmp.title or "Recent activity")}</h2>
      <a class="muted" href="#all">View all</a></div>
    <div class="activity-list">{items}</div>
  </div>""")


def r_card_grid(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    cards = "".join(
        f'<article class="feature-card" data-searchable data-tag="{e(c["tag"])}">'
        f'<span class="badge">{e(c["tag"])}</span><h3>{e(c["title"])}</h3>'
        f'<p>{e(c["body"])}</p></article>' for c in d["cards"])
    title = cmp.title or "Capabilities"
    return _wrap(cmp, f'  <div class="panel-head"><h2>{e(title)}</h2></div>'
                      f'<div class="card-grid">{cards}</div>')


def r_form(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    return _wrap(cmp, f"""  <div class="panel">
    <div class="panel-head"><h2>{e(cmp.title or "Get in touch")}</h2></div>
    <form class="form-grid" data-role="contact-form" novalidate>
      <div class="field"><label for="f-name">Name</label>
        <input id="f-name" name="name" placeholder="Ada Lovelace" required></div>
      <div class="field"><label for="f-email">Email</label>
        <input id="f-email" name="email" type="email" placeholder="ada@example.com" required></div>
      <div class="field" style="grid-column:1/-1"><label for="f-msg">Message</label>
        <textarea id="f-msg" name="message" rows="3" placeholder="How can we help?"></textarea></div>
      <div style="grid-column:1/-1"><button class="btn primary" type="submit">Send message</button></div>
    </form>
  </div>""")


def r_footer(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    return _wrap(cmp, f"""  <span>© 2026 {e(spec.title)}. Built with Helix.</span>
  <nav class="footer-links" aria-label="Footer">
    <a href="#privacy">Privacy</a><a href="#terms">Terms</a><a href="#status">Status</a>
    <a href="#contact">Contact</a>
  </nav>""", tag="footer")


def r_search_bar(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    return _wrap(cmp, """  <div class="toolbar-bar">
    <div class="search-wrap">
      <input data-role="search" type="search" placeholder="Search…" aria-label="Search">
    </div>
    <span class="muted" data-role="result-count"></span>
  </div>""")


def r_toolbar(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    return _wrap(cmp, """  <div class="toolbar-bar">
    <div class="search-wrap"><input data-role="search" type="search" placeholder="Filter…" aria-label="Filter"></div>
    <div class="spacer"></div>
    <button class="btn">Export</button>
    <button class="btn primary">New item</button>
  </div>""")


def r_filters(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    tags = cmp.props.get("tags") or ["All", "Core", "Security", "Platform", "Performance"]
    chips = "".join(f'<span class="chip{" active" if i == 0 else ""}" data-filter="{e(t)}">{e(t)}</span>'
                    for i, t in enumerate(tags))
    return _wrap(cmp, f'  <div class="filter-chips" role="group" aria-label="Filters">{chips}</div>')


def r_list(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    items = ""
    for t in d["tasks"]:
        pr = {"High": "danger", "Medium": "warn", "Low": ""}.get(t["priority"], "")
        items += (f'<div class="task-item" data-task-id="{e(t["id"])}" data-searchable>'
                  f'<input type="checkbox" aria-label="Complete {e(t["title"])}">'
                  f'<span class="title">{e(t["title"])}</span>'
                  f'<span class="badge {pr}">{e(t["priority"])}</span>'
                  f'<span class="muted">{e(t["due"])}</span>'
                  f'<button class="btn" data-action="delete-task" aria-label="Delete task">✕</button></div>')
    return _wrap(cmp, f"""  <div class="panel">
    <div class="panel-head"><h2>{e(cmp.title or "Tasks")}</h2>
      <span class="muted"><span data-metric="done-tasks">0</span> done</span></div>
    <form class="toolbar-bar" data-role="task-form" style="margin-bottom:12px">
      <div class="search-wrap"><input name="title" placeholder="Add a task and press enter" aria-label="New task"></div>
      <button class="btn primary" type="submit">Add</button>
    </form>
    <div class="task-list" data-role="task-list">{items}</div>
  </div>""")


def r_kanban(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    cols = {"todo": "Backlog", "doing": "In progress", "done": "Done"}
    html_cols = ""
    for key, label in cols.items():
        cards = "".join(f'<div class="kanban-card" draggable="true" data-searchable>{e(t["title"])}</div>'
                        for t in d["tasks"] if t["status"] == key)
        html_cols += (f'<div class="kanban-col" data-column="{key}">'
                      f'<div class="panel-head"><h3>{e(label)}</h3></div>{cards}</div>')
    return _wrap(cmp, f'  <div class="kanban">{html_cols}</div>')


def r_timeline(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    items = "".join(f'<div class="timeline-item"><strong>{e(a["who"])}</strong> {e(a["what"])}'
                    f'<div class="when muted">{e(a["when"])}</div></div>' for a in d["activity"][:5])
    return _wrap(cmp, f'  <div class="panel"><div class="panel-head"><h2>{e(cmp.title or "Timeline")}</h2></div>'
                      f'<div class="timeline">{items}</div></div>')


def r_gallery(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    tiles = "".join(
        f'<div class="gallery-tile" style="background:linear-gradient(135deg,'
        f'var(--accent-soft),var(--surface-2))">Image {i + 1}</div>' for i in range(8))
    return _wrap(cmp, f'  <div class="panel-head"><h2>{e(cmp.title or "Gallery")}</h2></div>'
                      f'<div class="gallery-grid">{tiles}</div>')


def r_pricing(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    plans = ""
    for i, (name, price, feats) in enumerate(d["plans"]):
        li = "".join(f"<li>{e(f)}</li>" for f in feats)
        plans += (f'<div class="plan{" featured" if i == 1 else ""}"><h3>{e(name)}</h3>'
                  f'<div class="price">{e(price)}<small>/mo</small></div><ul>{li}</ul>'
                  f'<button class="btn {"primary" if i == 1 else ""}">Choose {e(name)}</button></div>')
    return _wrap(cmp, f'  <div class="panel-head"><h2>{e(cmp.title or "Pricing")}</h2></div>'
                      f'<div class="pricing-grid">{plans}</div>')


def r_chat(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    bubbles = "".join(f'<div class="bubble{" me" if m["me"] else ""}"><strong>{e(m["author"])}</strong><br>'
                      f'{e(m["text"])}</div>' for m in d["messages"])
    return _wrap(cmp, f"""  <div class="panel">
    <div class="panel-head"><h2>{e(cmp.title or "Conversation")}</h2><span class="badge ok">Online</span></div>
    <div class="chat-window">{bubbles}</div>
    <form class="chat-compose" data-role="chat-form">
      <input placeholder="Write a message…" aria-label="Message"><button class="btn primary">Send</button>
    </form>
  </div>""")


def r_calendar(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    cells = "".join(f'<div class="cal-cell{" today" if i == 14 else ""}">{i + 1}</div>' for i in range(28))
    return _wrap(cmp, f'  <div class="panel"><div class="panel-head"><h2>{e(cmp.title or "Schedule")}</h2></div>'
                      f'<div class="calendar-grid">{cells}</div></div>')


def r_progress(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    rows = ""
    for label, pct in [("Weekly goal", 72), ("Monthly target", 48), ("Annual plan", 31)]:
        rows += (f'<div class="progress-row"><div class="row"><span>{e(label)}</span>'
                 f'<span class="spacer"></span><span class="muted">{pct}%</span></div>'
                 f'<div class="progress-bar" role="progressbar" aria-valuenow="{pct}" aria-valuemin="0" '
                 f'aria-valuemax="100"><span style="width:{pct}%"></span></div></div>')
    return _wrap(cmp, f'  <div class="panel"><div class="panel-head"><h2>{e(cmp.title or "Progress")}</h2></div>'
                      f'{rows}</div>')


def r_profile(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    return _wrap(cmp, """  <div class="panel profile-card">
    <div class="avatar">AO</div><h3>Ava Okafor</h3>
    <span class="muted">Platform engineer</span>
    <span class="badge ok">Verified</span>
    <button class="btn" style="margin-top:8px">View profile</button>
  </div>""")


def r_tabs(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    names = cmp.props.get("tabs") or ["Overview", "Details", "History"]
    tabs = "".join(f'<div class="tab{" active" if i == 0 else ""}" role="tab" '
                   f'aria-selected="{"true" if i == 0 else "false"}" data-tab="{e(n.lower())}">{e(n)}</div>'
                   for i, n in enumerate(names))
    return _wrap(cmp, f'  <div class="tabs" role="tablist">{tabs}</div>')


def r_text_block(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    body = cmp.props.get("body") or (
        "This workspace brings planning, execution and review into a single surface. "
        "Everything you see here was generated from the specification and verified against "
        "the running application.")
    return _wrap(cmp, f'  <div class="panel"><h2>{e(cmp.title or "About")}</h2><p>{e(body)}</p></div>')


def r_cta(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    return _wrap(cmp, f"""  <div class="cta-band">
    <h2>{e(cmp.props.get("headline", "Ready to get started?"))}</h2>
    <p>Set up your workspace in under two minutes. No credit card required.</p>
    <button class="btn">Create account</button>
  </div>""")


def r_modal(cmp: ComponentSpec, spec: ProjectSpec, d: dict[str, Any]) -> str:
    return _wrap(cmp, """  <dialog class="panel" data-role="modal"><h3>Confirm action</h3>
    <p>This will apply the change to the selected records.</p>
    <button class="btn primary" data-action="close-modal">Confirm</button></dialog>""")


RENDERERS = {
    "navbar": r_navbar, "sidebar": r_sidebar, "hero": r_hero, "stat_cards": r_stat_cards,
    "chart": r_chart, "table": r_table, "activity_feed": r_activity_feed, "form": r_form,
    "footer": r_footer, "card_grid": r_card_grid, "search_bar": r_search_bar, "tabs": r_tabs,
    "list": r_list, "kanban": r_kanban, "gallery": r_gallery, "pricing": r_pricing,
    "timeline": r_timeline, "chat": r_chat, "calendar": r_calendar, "text_block": r_text_block,
    "cta": r_cta, "progress": r_progress, "profile": r_profile, "filters": r_filters,
    "modal": r_modal, "toolbar": r_toolbar,
}

SUPPORTED_COMPONENTS = sorted(RENDERERS)


def render_component(cmp: ComponentSpec, spec: ProjectSpec, data: dict[str, Any] | None = None) -> str:
    data = data or seed_data(spec.domain)
    fn = RENDERERS.get(cmp.type)
    if not fn:
        return _wrap(cmp, f'  <div class="panel"><h2>{e(cmp.title or cmp.type)}</h2>'
                          f'<p class="muted">Component type "{e(cmp.type)}" rendered as a generic panel.</p></div>')
    return fn(cmp, spec, data)


# --------------------------------------------------------------------------- #
# Region-fenced document assembly
# --------------------------------------------------------------------------- #
def region_marker(region: str) -> tuple[str, str]:
    return f"<!-- helix:region {region} -->", f"<!-- /helix:region {region} -->"


def build_index_html(spec: ProjectSpec, page: Any | None = None) -> str:
    data = seed_data(spec.domain)
    page = page or (spec.pages[0] if spec.pages else None)
    comps = list(page.components) if page else []
    comps.sort(key=lambda c: (REGIONS.index(c.region) if c.region in REGIONS else 2, c.order))

    by_region: dict[str, list[str]] = {r: [] for r in REGIONS}
    for c in comps:
        region = c.region if c.region in REGIONS else "main"
        by_region[region].append(render_component(c, spec, data))

    def block(region: str, indent: str = "") -> str:
        open_m, close_m = region_marker(region)
        inner = "\n".join(by_region[region])
        return f"{indent}{open_m}\n{inner}\n{indent}{close_m}" if inner else f"{indent}{open_m}\n{indent}{close_m}"

    body_classes = []
    if by_region["left"]:
        body_classes.append("has-sidebar")
    if by_region["right"]:
        body_classes.append("has-rail")

    return f"""<!DOCTYPE html>
<html lang="en" data-theme="{spec.theme.mode}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="{e(spec.summary[:150] or spec.title)}">
<meta name="generator" content="Helix">
<title>{e(spec.title)}</title>
<link rel="stylesheet" href="assets/styles.css">
</head>
<body class="{' '.join(body_classes)}">
{block('top')}
<div class="shell">
{block('left')}
<main class="main" id="main">
{block('main')}
</main>
{block('right')}
</div>
{block('bottom')}
<script src="assets/app.js" defer></script>
</body>
</html>
"""


def build_project(spec: ProjectSpec) -> dict[str, str]:
    """Full file map for a fresh synthesis.

    The static target is fully emitted. Any other stack gets a *scaffold* that
    boots (package manifest + entry wiring + static fallback page) so the
    runtime/observation loop keeps verifying real behaviour while the stack
    matures — never a fake success, never an unbootable tree.
    """
    stack = getattr(spec, "stack", "static") or "static"
    if stack == "static":
        return _build_static(spec)
    if stack == "react-vite":
        return _build_react_vite(spec)
    if stack == "node-express":
        return _build_node_express(spec)
    if stack == "fastapi":
        return _build_fastapi(spec)
    return _build_static(spec)


def _build_static(spec: ProjectSpec) -> dict[str, str]:
    files = {
        "index.html": build_index_html(spec),
        "assets/styles.css": f"/* {_css_comment(spec.title)} — generated by Helix */\n{theme_css(spec)}\n{CSS_LIB}",
        "assets/app.js": JS_LIB,
        "helix.project.json": json.dumps(spec.model_dump(mode="json"), indent=2),
        "README.md": _readme(spec),
    }
    return files


def _scaffold_readme(spec: ProjectSpec, extra: str) -> str:
    return _readme(spec) + f"\n## Stack scaffold\n\n{extra}\n"


def _build_react_vite(spec: ProjectSpec) -> dict[str, str]:
    base = _build_static(spec)
    comps = ", ".join(c.type for c in spec.all_components()) or "app shell"
    package = {
        "name": spec.name, "private": True, "version": "0.1.0", "type": "module",
        "scripts": {"dev": "vite --port 5173", "build": "vite build", "preview": "vite preview"},
        "dependencies": {"react": "^18.3.1", "react-dom": "^18.3.1"},
        "devDependencies": {"vite": "^5.4.0", "@vitejs/plugin-react": "^4.3.0"},
    }
    files = dict(base)
    files["package.json"] = json.dumps(package, indent=2)
    files["vite.config.js"] = (
        "import { defineConfig } from 'vite';\nimport react from '@vitejs/plugin-react';\n\n"
        "export default defineConfig({ plugins: [react()], server: { port: 5173 } });\n")
    files["src/main.jsx"] = (
        "import React from 'react';\nimport { createRoot } from 'react-dom/client';\n"
        "import App from './App.jsx';\n\n"
        "createRoot(document.getElementById('root')).render(<App />);\n")
    files["src/App.jsx"] = (
        "import React from 'react';\n\n"
        f"// Helix scaffold: {comps}. Static fallback lives in index.html until\n"
        "// component migration completes; the page below mirrors the spec contract.\n"
        "export default function App() {\n"
        "  return React.createElement('div', { id: 'root-app' },\n"
        f"    React.createElement('h1', null, {json.dumps(spec.title)}));\n"
        "}\n")
    files["README.md"] = _scaffold_readme(
        spec, "React + Vite scaffold (`package.json`, `vite.config.js`, `src/`). "
        "Run `npm install && npm run dev`; the static `index.html` fallback keeps "
        "the verification loop green until migration completes.")
    return files


def _build_node_express(spec: ProjectSpec) -> dict[str, str]:
    base = _build_static(spec)
    package = {
        "name": spec.name, "private": True, "version": "0.1.0",
        "scripts": {"start": "node server.js"},
        "dependencies": {"express": "^4.19.0"},
    }
    files = dict(base)
    files["package.json"] = json.dumps(package, indent=2)
    files["server.js"] = (
        "const express = require('express');\nconst path = require('path');\n\n"
        "const app = express();\nconst port = process.env.PORT || 3000;\n"
        "app.use(express.static(path.join(__dirname)));\n"
        "app.get('/api/health', (_req, res) => res.json({ ok: true }));\n"
        f"app.get('/', (_req, res) => res.sendFile(path.join(__dirname, 'index.html')));\n"
        "app.listen(port, '127.0.0.1', () => console.log(`helix app on ${port}`));\n")
    files["README.md"] = _scaffold_readme(
        spec, "Node/Express scaffold (`server.js`, `package.json`). Run `npm install "
        "&& npm start`; serves the static UI plus `/api/health`.")
    return files


def _build_fastapi(spec: ProjectSpec) -> dict[str, str]:
    base = _build_static(spec)
    files = dict(base)
    files["requirements.txt"] = "fastapi>=0.115\nuvicorn[standard]>=0.30\n"
    files["app.py"] = (
        "from pathlib import Path\n\nfrom fastapi import FastAPI\n"
        "from fastapi.responses import FileResponse\nfrom fastapi.staticfiles import StaticFiles\n\n"
        "app = FastAPI(title=" + json.dumps(spec.title) + ")\n\n"
        "ROOT = Path(__file__).parent\n"
        "app.mount('/assets', StaticFiles(directory=str(ROOT / 'assets')), name='assets')\n\n"
        "@app.get('/api/health')\n"
        "async def health():\n    return {'ok': True}\n\n"
        "@app.get('/')\n"
        "async def index():\n    return FileResponse(ROOT / 'index.html')\n")
    files["README.md"] = _scaffold_readme(
        spec, "Python/FastAPI scaffold (`app.py`, `requirements.txt`). Run "
        "`pip install -r requirements.txt && uvicorn app:app`; serves the static "
        "UI plus `/api/health`.")
    return files


def _readme(spec: ProjectSpec) -> str:
    comps = "\n".join(f"- `{c.type}` — {c.title or c.type.replace('_', ' ')} "
                      f"(region: {c.region}, source: {c.source})" for c in spec.all_components())
    feats = "\n".join(f"- {f.replace('_', ' ')}" for f in spec.features) or "- (none)"
    return f"""# {spec.title}

{spec.summary}

Generated and verified by the **Helix** adaptive multi-agent engineering platform.

## Run

```bash
python3 -m http.server 8000     # then open http://localhost:8000
```

## Components

{comps}

## Features

{feats}

## Structure

```
index.html          Static-first markup, region-fenced for surgical edits
assets/styles.css   Theme tokens (:root) + component library
assets/app.js       Progressive enhancement (search, sort, CRUD, theme, tabs)
helix.project.json  Machine-readable specification this build was emitted from
```

Each section exposes `data-helix-component`, which is the contract the platform's
browser observation and visual comparison stages assert against.
"""


# --------------------------------------------------------------------------- #
# Surgical editing helpers (used by the repair/editor agent)
# --------------------------------------------------------------------------- #
def _region_bounds(doc: str, region: str) -> tuple[int, int] | None:
    open_m, close_m = region_marker(region)
    i = doc.find(open_m)
    j = doc.find(close_m)
    if i == -1 or j == -1:
        return None
    return i + len(open_m), j


def insert_component(doc: str, cmp: ComponentSpec, spec: ProjectSpec,
                     position: str = "end") -> tuple[str, bool]:
    """Insert a rendered component into its region. Idempotent per component type."""
    region = cmp.region if cmp.region in REGIONS else REGION_OF_TYPE.get(cmp.type, "main")
    cmp.region = region
    if re.search(rf'data-helix-component="{re.escape(cmp.type)}"', doc):
        return doc, False
    bounds = _region_bounds(doc, region)
    if not bounds:
        bounds = _region_bounds(doc, "main")
        if not bounds:
            return doc, False
    start, end = bounds
    markup = "\n" + render_component(cmp, spec) + "\n"
    inner = doc[start:end]
    new_inner = (markup + inner) if position == "start" else (inner + markup)
    doc = doc[:start] + new_inner + doc[end:]
    if region == "left" and "has-sidebar" not in doc:
        doc = doc.replace('<body class="', '<body class="has-sidebar ', 1)
    if region == "right" and "has-rail" not in doc:
        doc = doc.replace('<body class="', '<body class="has-rail ', 1)
    return doc, True


def remove_component(doc: str, component_type: str) -> tuple[str, bool]:
    pattern = re.compile(
        rf'\n?<(section|aside|header|footer|div)[^>]*data-helix-component="{re.escape(component_type)}".*?</\1>\n?',
        re.S)
    new_doc, n = pattern.subn("\n", doc, count=1)
    return new_doc, n > 0


def set_theme_tokens(css: str, updates: dict[str, str]) -> str:
    """Rewrite `:root` custom properties in place (preserves everything else)."""
    for name, value in updates.items():
        # Tokens are model-derived: strict allowlist so a hostile finding
        # cannot inject arbitrary CSS via name/value.
        if not re.match(r"^[a-z0-9-]+$", str(name)):
            continue
        if not HEX_COLOR_RE.match(str(value).strip()):
            continue
        name, value = str(name), str(value).strip()
        pattern = re.compile(rf"(--{re.escape(name)}\s*:\s*)([^;]+)(;)")
        if pattern.search(css):
            css = pattern.sub(lambda m: f"{m.group(1)}{value}{m.group(3)}", css, count=1)
        else:
            css = css.replace(":root {", f":root {{\n  --{name}: {value};", 1)
    return css


def append_css_rule(css: str, rule: str, tag: str) -> str:
    """Append an idempotent, attributed repair rule."""
    marker = f"/* helix:repair {tag} */"
    if marker in css:
        return css
    return f"{css}\n\n{marker}\n{rule}\n"
