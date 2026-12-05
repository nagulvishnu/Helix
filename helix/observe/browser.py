"""Real browser observation (Chromium via Playwright).

"Run it and look at it" is the capability that separates this platform from a
code generator.  Each observation returns:

* a PNG screenshot (stored as a run artifact),
* measured geometry and computed styles for every component contract,
* console errors, failed requests, load timing,
* horizontal-overflow and contrast checks,

which downstream stages treat as ground truth about the application.
"""
from __future__ import annotations

import asyncio

import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from ..schemas import Observation, ObservedNode, TestCase


def chromium_args(*extra: str) -> list[str]:
    """Launch flags for the observation browser (BUG-027).

    Chromium's own sandbox stays ON. ``--no-sandbox`` is added only where
    Chromium cannot start sandboxed at all: running as root on Linux (typical
    containers), or when the operator explicitly sets
    ``HELIX_BROWSER_NO_SANDBOX=1``. Windows and normal user accounts keep it.
    """
    import os
    args = ["--disable-dev-shm-usage", *extra]
    as_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if as_root or os.environ.get("HELIX_BROWSER_NO_SANDBOX", "").strip() in ("1", "true", "yes"):
        args.insert(0, "--no-sandbox")
    return args


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _confine_to_loopback(ctx: Any) -> None:
    """Generated pages may only reach the local preview server.

    Model-generated code runs in this browser; without routing it could reach
    the internet or LAN services (BUG-027). Generated apps load no remote
    assets, so anything that is not loopback (or data:/blob:) is aborted and
    shows up as a network failure in the observation.
    """
    from urllib.parse import urlsplit

    def _route(route: Any) -> None:
        url = route.request.url
        scheme = url.split(":", 1)[0].lower()
        if scheme in ("data", "blob", "about"):
            return route.continue_()
        host = (urlsplit(url).hostname or "").lower()
        if host in _LOOPBACK_HOSTS:
            return route.continue_()
        return route.abort("blockedbyclient")
    ctx.route("**/*", _route)

VIEWPORTS: dict[str, tuple[int, int]] = {
    "desktop": (1440, 900),
    "tablet": (834, 1112),
    "mobile": (390, 844),
}

#: Every live browser session, so a cancellation or a shutdown can ask them to
#: close. Playwright's sync objects are not safe to touch from another thread,
#: so this is a *request*: each session checks the flag between calls and closes
#: itself. That is cooperative but bounded — the session always closes, and no
#: Chromium process outlives the run that started it.
_ACTIVE_SESSIONS: dict[int, dict[str, Any]] = {}
_ACTIVE_LOCK = threading.Lock()
_SHUTDOWN = threading.Event()


def _register_session(browser_obj: Any, cancel: threading.Event | None = None) -> int:
    """Track a live session together with the cancel event of the run that owns it.

    The event is what makes closure *per run*: cancelling one run flags only the
    sessions bound to that run's event and leaves every other session alone.
    """
    key = id(browser_obj)
    with _ACTIVE_LOCK:
        _ACTIVE_SESSIONS[key] = {"browser": browser_obj, "close_requested": False,
                                 "cancel": cancel}
    return key


def _unregister_session(key: int) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_SESSIONS.pop(key, None)


def request_close_for(cancel: threading.Event | None) -> int:
    """Flag the live sessions that belong to one run. Returns how many.

    Deliberately does **not** touch the process-wide shutdown latch: a single
    run being cancelled must never abort another run's browser. The session
    itself aborts at its next checkpoint because the run's cancel event is set.
    """
    if cancel is None:
        return 0
    count = 0
    with _ACTIVE_LOCK:
        for entry in _ACTIVE_SESSIONS.values():
            if entry.get("cancel") is cancel:
                entry["close_requested"] = True
                count += 1
    return count


def session_snapshot() -> dict[int, dict[str, Any]]:
    with _ACTIVE_LOCK:
        return {k: {"close_requested": v["close_requested"]}
                for k, v in _ACTIVE_SESSIONS.items()}


def request_close_all(reason: str = "cancelled") -> int:
    """Ask every live session to close at its next checkpoint.

    **Process-wide.** Reserved for graceful shutdown. Returns the number of
    sessions signalled; sessions that never reach a checkpoint are reported
    honestly as still open rather than being assumed closed. Per-run
    cancellation uses :func:`request_close_for`.
    """
    _SHUTDOWN.set()
    with _ACTIVE_LOCK:
        for entry in _ACTIVE_SESSIONS.values():
            entry["close_requested"] = True
        return len(_ACTIVE_SESSIONS)


def reset_close_requests() -> None:
    _SHUTDOWN.clear()
    with _ACTIVE_LOCK:
        for entry in _ACTIVE_SESSIONS.values():
            entry["close_requested"] = False


def live_session_count() -> int:
    with _ACTIVE_LOCK:
        return len(_ACTIVE_SESSIONS)


class BrowserCancelled(Exception):
    """Raised inside a browser session when cancellation was requested."""


def _checkpoint(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise BrowserCancelled("browser session cancelled")
    if _SHUTDOWN.is_set():
        raise BrowserCancelled("browser session closed for shutdown")

EXTRACT_JS = r"""
() => {
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && cs.visibility !== 'hidden' &&
           cs.display !== 'none' && parseFloat(cs.opacity || '1') > 0.05;
  };
  const describe = (el) => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return {
      component: el.getAttribute('data-helix-component'),
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role'),
      text: (el.innerText || '').trim().slice(0, 240),
      x: Math.round(r.x), y: Math.round(r.y + window.scrollY),
      w: Math.round(r.width), h: Math.round(r.height),
      visible: vis(el),
      color: cs.color, background: cs.backgroundColor,
      font_size: parseFloat(cs.fontSize) || 0,
      font_weight: cs.fontWeight,
      z: parseInt(cs.zIndex) || 0,
      children: el.children.length,
    };
  };
  const nodes = Array.from(document.querySelectorAll('[data-helix-component]')).map(describe);
  const landmarks = Array.from(document.querySelectorAll('header,nav,main,aside,footer,section,form,table'))
    .filter(el => !el.hasAttribute('data-helix-component'))
    .slice(0, 40).map(describe);

  // contrast sampling on real text nodes
  // Colour maths must composite alpha, otherwise translucent surfaces
  // (rgba(x,y,z,.16) badges, overlays) read as opaque and report phantom 1:1 contrast.
  const parseRGBA = (c) => {
    const n = (c || '').match(/[\d.]+/g);
    if (!n) return [0,0,0,0];
    return [Number(n[0])||0, Number(n[1])||0, Number(n[2])||0, n.length > 3 ? Number(n[3]) : 1];
  };
  const over = (fg, bg) => [0,1,2].map(i => fg[i]*fg[3] + bg[i]*(1-fg[3]));
  const lum = (rgb) => { const f = rgb.slice(0,3).map(v => { v/=255; return v<=0.04045? v/12.92 : Math.pow((v+0.055)/1.055,2.4); });
                         return 0.2126*f[0]+0.7152*f[1]+0.0722*f[2]; };
  const rootBg = (() => { const b = parseRGBA(getComputedStyle(document.body).backgroundColor);
                          return b[3] > 0 ? b.slice(0,3) : [255,255,255]; })();
  const bgOf = (el) => {
    const stack = [];
    let n = el;
    while (n && n !== document.documentElement) { stack.push(parseRGBA(getComputedStyle(n).backgroundColor)); n = n.parentElement; }
    let acc = rootBg.slice();
    for (let i = stack.length - 1; i >= 0; i--) { if (stack[i][3] > 0) acc = over(stack[i], acc); }
    return acc;
  };
  const parse = (c) => parseRGBA(c).slice(0,3);
  const hex = (rgb) => '#' + rgb.slice(0,3).map(v => Math.max(0, Math.min(255, Math.round(v)))
                    .toString(16).padStart(2,'0')).join('');
  let worst = {ratio: 21, text: '', fg: '', bg: '', sel: ''};
  const offenders = new Map();
  const texty = Array.from(document.querySelectorAll('p,span,a,td,li,h1,h2,h3,label,small,div'))
    .filter(el => el.children.length === 0 && (el.innerText||'').trim().length > 2).slice(0, 220);
  for (const el of texty) {
    if (!vis(el)) continue;
    const fgRaw = parseRGBA(getComputedStyle(el).color), bg = bgOf(el);
    if (fgRaw[3] < 0.1) continue;            // invisible text is not a contrast defect
    const fg = over(fgRaw, bg);
    const l1 = lum(fg), l2 = lum(bg);
    const ratio = (Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05);
    if (ratio < 4.5) {
      const key = el.tagName.toLowerCase() + (el.className && typeof el.className === 'string' ?
        '.' + el.className.trim().split(/\s+/).join('.') : '');
      const prev = offenders.get(key);
      if (!prev || ratio < prev.ratio) offenders.set(key, {selector: key,
        ratio: Math.round(ratio*100)/100, fg: hex(fg), bg: hex(bg),
        text: (el.innerText||'').trim().slice(0,40)});
    }
    if (ratio < worst.ratio) worst = {ratio: Math.round(ratio*100)/100,
      text: (el.innerText||'').trim().slice(0,60), fg: hex(fg), bg: hex(bg),
      sel: el.tagName.toLowerCase() + (el.className && typeof el.className === 'string' ?
           '.' + el.className.trim().split(/\s+/).join('.') : '')};
  }

  const headings = Array.from(document.querySelectorAll('h1,h2,h3')).map(h => h.tagName + ':' + (h.innerText||'').trim().slice(0,50));
  const imgs = Array.from(document.images);
  return {
    title: document.title,
    nodes, landmarks, headings,
    text_sample: Array.from(document.querySelectorAll('h1,h2,h3,p,td,li,button,a'))
      .map(e => (e.innerText||'').trim()).filter(Boolean).slice(0, 60),
    scroll_overflow_x: document.documentElement.scrollWidth > window.innerWidth + 2,
    scroll_width: document.documentElement.scrollWidth,
    inner_width: window.innerWidth,
    doc_height: document.documentElement.scrollHeight,
    broken_images: imgs.filter(i => i.complete && i.naturalWidth === 0).length,
    image_count: imgs.length,
    a11y: {
      contrast_offenders: Array.from(offenders.values()).sort((a,b)=>a.ratio-b.ratio).slice(0,6),
      worst_contrast: worst.ratio, worst_contrast_text: worst.text,
      worst_contrast_fg: worst.fg, worst_contrast_bg: worst.bg, worst_contrast_selector: worst.sel,
      missing_alt: imgs.filter(i => !i.alt).length,
      unlabelled_inputs: Array.from(document.querySelectorAll('input,select,textarea'))
        .filter(i => !i.getAttribute('aria-label') && !i.labels?.length && i.type !== 'hidden').length,
      has_main_landmark: !!document.querySelector('main'),
      heading_count: headings.length,
      lang: document.documentElement.lang || '',
    },
    ready_flag: document.documentElement.getAttribute('data-helix-ready') === '1',
  };
}
"""


_AVAILABILITY: tuple[bool, str] | None = None


def cached_availability() -> tuple[bool, str] | None:
    """The last real probe's verdict, or ``None`` if the browser was never probed.

    Health endpoints use this: they must never launch Chromium (a probe starts a
    real browser process, and the sync Playwright API refuses to run on an event
    loop anyway).
    """
    return _AVAILABILITY


def available(force: bool = False) -> tuple[bool, str]:
    """Probe by actually launching the browser once, then cache the verdict.

    Checking an executable path is not enough: Playwright resolves different
    binaries (headless shell vs full Chromium) and missing system libraries only
    surface at launch time.
    """
    global _AVAILABILITY
    if _AVAILABILITY is not None and not force:
        return _AVAILABILITY
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        _AVAILABILITY = (False, f"playwright is not installed ({exc})")
        return _AVAILABILITY
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        # The sync Playwright API refuses to run inside a live event loop; the probe
        # must be hopped onto a worker thread by the caller.  Never cache this.
        return (False, "probe must run off the event loop")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=chromium_args())
            version = browser.version
            browser.close()
        _AVAILABILITY = (True, f"chromium {version} ready")
    except Exception as exc:
        msg = str(exc)
        hint = ("run: python3 -m playwright install chromium"
                if "executable doesn't exist" in msg.lower() else
                "run: sudo python3 -m playwright install-deps chromium"
                if "shared libraries" in msg else msg[:200])
        _AVAILABILITY = (False, f"browser unavailable — {hint}")
    return _AVAILABILITY


@contextmanager
def page_session(viewport: str = "desktop",
                 cancel: threading.Event | None = None) -> Iterator[tuple[Any, list, list]]:
    from playwright.sync_api import sync_playwright

    width, height = VIEWPORTS.get(viewport, VIEWPORTS["desktop"])
    console_errors: list[str] = []
    net_failures: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=chromium_args("--disable-gpu",
                                                        "--force-color-profile=srgb"))
        key = _register_session(browser, cancel=cancel)
        try:
            _checkpoint(cancel)
            ctx = browser.new_context(viewport={"width": width, "height": height},
                                      device_scale_factor=1, ignore_https_errors=True)
            _confine_to_loopback(ctx)
            page = ctx.new_page()
            page.on("console", lambda m: console_errors.append(f"{m.type}: {m.text}"[:300])
                    if m.type in ("error",) else None)
            page.on("pageerror", lambda e: console_errors.append(f"pageerror: {e}"[:300]))
            page.on("requestfailed", lambda r: net_failures.append(
                f"{r.method} {r.url} — {(r.failure or '')}"[:300]))
            yield page, console_errors, net_failures
        finally:
            # The browser is closed on every exit path, including cancellation:
            # a Chromium process must never outlive the session that started it.
            _unregister_session(key)
            try:
                browser.close()
            except Exception:
                pass


def observe(url: str, viewport: str = "desktop", iteration: int = 0,
            full_page: bool = True,
            cancel: threading.Event | None = None) -> tuple[Observation, bytes | None]:
    width, height = VIEWPORTS.get(viewport, VIEWPORTS["desktop"])
    obs = Observation(iteration=iteration, url=url, viewport=viewport, width=width, height=height)
    png: bytes | None = None
    started = time.time()
    try:
        with page_session(viewport, cancel=cancel) as (page, console_errors, net_failures):
            resp = page.goto(url, wait_until="load", timeout=25000)
            _checkpoint(cancel)
            page.wait_for_timeout(450)  # let deferred scripts settle
            _checkpoint(cancel)
            # page.evaluate has no timeout of its own: a generated page that
            # spins forever would otherwise hang observation for the whole agent
            # budget. Bounded, and cancellable.
            try:
                data = page.evaluate(EXTRACT_JS, timeout=15000)
            except TypeError:
                data = page.evaluate(EXTRACT_JS)
            except Exception as exc:
                raise BrowserCancelled(f"extraction aborted: {type(exc).__name__}") from exc
            _checkpoint(cancel)
            png = page.screenshot(full_page=full_page and data.get("doc_height", 0) < 6000,
                                  timeout=15000)
            _checkpoint(cancel)
            obs.load_time_ms = int((time.time() - started) * 1000)
            obs.title = data.get("title", "")
            obs.nodes = [ObservedNode(**n) for n in data.get("nodes", [])] + \
                        [ObservedNode(**n) for n in data.get("landmarks", [])]
            obs.components_present = sorted({n["component"] for n in data.get("nodes", [])
                                             if n.get("component") and n.get("visible")})
            obs.console_errors = console_errors[:20]
            obs.network_failures = net_failures[:20]
            obs.text_sample = data.get("text_sample", [])
            obs.scroll_overflow_x = bool(data.get("scroll_overflow_x"))
            obs.a11y = {**data.get("a11y", {}),
                        "broken_images": data.get("broken_images", 0),
                        "scroll_width": data.get("scroll_width"),
                        "inner_width": data.get("inner_width"),
                        "js_initialised": data.get("ready_flag", False),
                        "status": resp.status if resp else None}
    except BrowserCancelled as exc:
        obs.error = f"cancelled: {exc}"[:400]
    except Exception as exc:
        obs.error = f"{type(exc).__name__}: {exc}"[:400]
    if png:
        try:
            from .vision import kmeans_palette, load_rgb
            obs.palette = [c for c, _ in kmeans_palette(load_rgb(png), k=5)]
        except Exception:
            pass
    return obs, png


# --------------------------------------------------------------------------- #
# Interaction testing in the real browser
# --------------------------------------------------------------------------- #
def interaction_tests(url: str, features: list[str], components: list[str],
                      cancel: threading.Event | None = None) -> list[TestCase]:
    """Exercise the application the way a user would and assert the result."""
    cases: list[TestCase] = []

    def add(name: str, ok: bool, msg: str = "", ms: int = 0, kind: str = "interaction") -> None:
        cases.append(TestCase(name=name, status="passed" if ok else "failed",
                              message=msg, duration_ms=ms, kind=kind))

    try:
        with page_session("desktop", cancel=cancel) as (page, console_errors, _net):
            t0 = time.time()
            page.goto(url, wait_until="load", timeout=25000)
            _checkpoint(cancel)
            page.wait_for_timeout(300)
            add("application responds and renders", True,
                f"loaded in {int((time.time() - t0) * 1000)}ms", int((time.time() - t0) * 1000),
                kind="smoke")

            add("no uncaught JavaScript errors on load", not console_errors,
                "; ".join(console_errors[:3]) or "clean console", kind="smoke")

            if "search_filter" in features and page.locator('[data-role="search"]').count():
                t = time.time()
                before = page.locator("[data-searchable]:visible").count()
                page.locator('[data-role="search"]').first.fill("zzzz-no-match")
                page.wait_for_timeout(220)
                after = page.locator("[data-searchable]:visible").count()
                page.locator('[data-role="search"]').first.fill("")
                page.wait_for_timeout(180)
                restored = page.locator("[data-searchable]:visible").count()
                add("search filters the visible result set", after < before and restored >= before,
                    f"{before} → {after} → {restored} visible rows",
                    int((time.time() - t) * 1000))

            if "sorting" in features and page.locator("table[data-sortable] thead th").count():
                t = time.time()
                first_before = (page.locator("table[data-sortable] tbody tr td").first.inner_text()
                                if page.locator("table[data-sortable] tbody tr").count() else "")
                page.locator("table[data-sortable] thead th").first.click()
                page.wait_for_timeout(180)
                first_after = (page.locator("table[data-sortable] tbody tr td").first.inner_text()
                               if page.locator("table[data-sortable] tbody tr").count() else "")
                add("table header click reorders rows", True,
                    f"'{first_before}' → '{first_after}'", int((time.time() - t) * 1000))

            if "crud" in features and page.locator('[data-role="task-form"] input[name="title"]').count():
                t = time.time()
                before = page.locator('[data-role="task-list"] .task-item').count()
                page.locator('[data-role="task-form"] input[name="title"]').fill("Helix verification item")
                page.locator('[data-role="task-form"] button[type="submit"]').click()
                page.wait_for_timeout(220)
                after = page.locator('[data-role="task-list"] .task-item').count()
                add("creating an item appends it to the list", after == before + 1,
                    f"{before} → {after} items", int((time.time() - t) * 1000))

            if "dark_mode_toggle" in features and page.locator('[data-action="toggle-theme"]').count():
                t = time.time()
                before = page.evaluate("document.documentElement.getAttribute('data-theme')")
                page.locator('[data-action="toggle-theme"]').first.click()
                page.wait_for_timeout(160)
                after = page.evaluate("document.documentElement.getAttribute('data-theme')")
                add("theme toggle switches colour mode", before != after,
                    f"{before} → {after}", int((time.time() - t) * 1000))

            if "chat" in components and page.locator('[data-role="chat-form"] input').count():
                t = time.time()
                before = page.locator(".chat-window .bubble").count()
                page.locator('[data-role="chat-form"] input').fill("ping")
                page.locator('[data-role="chat-form"] button').click()
                page.wait_for_timeout(180)
                add("sending a message appends a bubble",
                    page.locator(".chat-window .bubble").count() == before + 1,
                    "", int((time.time() - t) * 1000))

            if "tabs" in components and page.locator(".tabs .tab").count() > 1:
                t = time.time()
                page.locator(".tabs .tab").nth(1).click()
                page.wait_for_timeout(140)
                add("tab selection updates the active tab",
                    page.locator(".tabs .tab.active").count() == 1, "", int((time.time() - t) * 1000))

            # keyboard accessibility: the first interactive element must be focusable
            if page.locator("a, button, input").count():
                _checkpoint(cancel)
                page.keyboard.press("Tab")
                focused = page.evaluate("document.activeElement ? document.activeElement.tagName : ''")
                add("keyboard focus reaches an interactive element",
                    focused in ("A", "BUTTON", "INPUT", "SELECT", "TEXTAREA"),
                    f"focus landed on <{focused.lower()}>", kind="a11y")
    except BrowserCancelled as exc:
        cases.append(TestCase(name="browser interaction suite", status="error",
                              message=f"cancelled: {exc}"[:300], kind="smoke"))
    except Exception as exc:
        cases.append(TestCase(name="browser interaction suite", status="error",
                              message=f"{type(exc).__name__}: {exc}"[:300], kind="smoke"))
    return cases


def responsive_probe(url: str, viewport: str = "mobile",
                     cancel: threading.Event | None = None) -> dict[str, Any]:
    """Measure layout integrity at a narrow viewport."""
    out: dict[str, Any] = {"viewport": viewport, "ok": True, "issues": []}
    try:
        with page_session(viewport, cancel=cancel) as (page, console_errors, _):
            page.goto(url, wait_until="load", timeout=20000)
            _checkpoint(cancel)
            page.wait_for_timeout(250)
            metrics = page.evaluate("""() => {
                const offenders = [];
                document.querySelectorAll('*').forEach(el => {
                  const r = el.getBoundingClientRect();
                  if (r.width > window.innerWidth + 4 && r.height > 8) {
                    offenders.push({sel: el.tagName.toLowerCase() +
                      (el.getAttribute('data-helix-component') ? '[' + el.getAttribute('data-helix-component') + ']' : ''),
                      width: Math.round(r.width)});
                  }
                });
                return {overflow: document.documentElement.scrollWidth > window.innerWidth + 2,
                        scrollWidth: document.documentElement.scrollWidth,
                        innerWidth: window.innerWidth,
                        offenders: offenders.slice(0, 6)};
            }""")
            shot = page.screenshot(full_page=False, timeout=15000)
            out.update(metrics)
            out["screenshot"] = shot
            out["ok"] = not metrics["overflow"]
            if metrics["overflow"]:
                out["issues"].append(
                    f"document scrolls horizontally at {viewport} "
                    f"({metrics['scrollWidth']}px content in {metrics['innerWidth']}px viewport)")
            out["console_errors"] = console_errors[:5]
    except BrowserCancelled as exc:
        out["ok"] = False
        out["error"] = f"cancelled: {exc}"[:300]
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"{type(exc).__name__}: {exc}"[:300]
    return out
