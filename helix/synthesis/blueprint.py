"""Specification composition: requirements + reference understanding → ProjectSpec.

This is where the two sources of truth are reconciled.  Text says *what the
product is*; the visual reference says *what it should look like and contain*.
Conflicts resolve with explicit precedence rules rather than silent overwrites,
and every component records where it came from (``source``) plus the evidence.
"""
from __future__ import annotations

import re
from typing import Any

from ..schemas import (ComponentSpec, PageSpec, ProjectKind, ProjectSpec, ProjectStack,
                       ThemeSpec)
from .emit import REGION_OF_TYPE, SUPPORTED_COMPONENTS

#: Closed vocabularies, shared with :mod:`helix.schemas` so normalisation and
#: validation cannot drift apart.
VALID_STACKS: tuple[ProjectStack, ...] = ("static", "react-vite", "node-express",
                                           "fastapi")
KIND_BY_STACK: dict[str, ProjectKind] = {
    "static": "web-static", "react-vite": "web-react-vite",
    "node-express": "api-node-express", "fastapi": "api-fastapi",
}

DEFAULT_ORDER = [
    "navbar", "sidebar", "hero", "toolbar", "search_bar", "filters", "tabs", "stat_cards",
    "chart", "progress", "table", "list", "kanban", "card_grid", "gallery", "calendar",
    "chat", "timeline", "activity_feed", "pricing", "text_block", "form", "cta",
    "profile", "modal", "footer",
]

DARK_DEFAULT = ThemeSpec(mode="dark", background="#0d1117", surface="#161b22",
                         text="#e6edf3", accent="#4f8cff")
LIGHT_DEFAULT = ThemeSpec(mode="light", background="#f7f8fa", surface="#ffffff",
                          text="#111827", accent="#2563eb",
                          palette=["#f7f8fa", "#ffffff", "#2563eb", "#111827"])


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "app").lower()).strip("-")
    return s or "app"


def _order_of(ctype: str) -> int:
    return DEFAULT_ORDER.index(ctype) if ctype in DEFAULT_ORDER else len(DEFAULT_ORDER)


def compose_spec(requirements: dict[str, Any], reference: dict[str, Any] | None = None,
                 existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a ProjectSpec dict.

    Precedence:
      * component set   : union(requirement, reference) minus explicit exclusions
      * visual identity : reference wins (that is the point of a reference)
      * naming/domain   : requirement wins (text carries intent)
      * existing project: preserved component identities are reused, not recreated
      * stack           : explicit request wins, else adopted repo frameworks,
                          else static-first (the verified synthesis target)
    """
    reference = reference or {}
    existing = existing or {}

    title = requirements.get("product_title") or "Application"
    domain = requirements.get("domain", "generic")
    excluded = set(requirements.get("excluded_components", []))

    # ---- theme ---------------------------------------------------------- #
    req_theme = requirements.get("theme", {}) or {}
    mode = reference.get("mode") or req_theme.get("mode") or "dark"
    theme = (DARK_DEFAULT if mode == "dark" else LIGHT_DEFAULT).model_copy(deep=True)
    import re as _re
    _hex = _re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
    palette = [c.strip() for c in (reference.get("palette") or [])
               if isinstance(c, str) and _hex.match(c.strip())]
    if palette:
        theme.palette = palette[:6]
        theme.background = palette[0]
        theme.surface = palette[1] if len(palette) > 1 else palette[0]
    ref_accent = reference.get("accent")
    accent = req_theme.get("accent") or ref_accent
    if accent and isinstance(accent, str) and _hex.match(accent.strip()):
        theme.accent = accent.strip()
    if palette and len(palette) > 3:
        # pick the most legible palette entry as text colour
        theme.text = _best_text_colour(theme.background, palette)
    theme.density = req_theme.get("density") or reference.get("density") or "regular"

    # ---- components ------------------------------------------------------ #
    chosen: dict[str, ComponentSpec] = {}

    for ctype in requirements.get("components", []):
        if ctype in excluded or ctype not in SUPPORTED_COMPONENTS:
            continue
        chosen[ctype] = ComponentSpec(
            type=ctype, region=REGION_OF_TYPE.get(ctype, "main"), order=_order_of(ctype),
            source="requirement", confidence=0.9,
            evidence=(requirements.get("component_evidence", {}) or {}).get(ctype, "stated requirement"),
        )

    for rc in reference.get("components", []) or []:
        ctype = rc.get("type") if isinstance(rc, dict) else getattr(rc, "type", None)
        if not ctype or ctype in excluded or ctype not in SUPPORTED_COMPONENTS:
            continue
        conf = float(rc.get("confidence", 0.6) if isinstance(rc, dict) else 0.6)
        if ctype in chosen:
            chosen[ctype].confidence = min(0.99, chosen[ctype].confidence + 0.08)
            chosen[ctype].source = "requirement"
            continue
        if conf < 0.35:
            continue
        chosen[ctype] = ComponentSpec(
            type=ctype, region=(rc.get("region") if isinstance(rc, dict) else None)
            or REGION_OF_TYPE.get(ctype, "main"),
            order=_order_of(ctype), source="reference", confidence=conf,
            evidence=(rc.get("evidence") if isinstance(rc, dict) else "") or "detected in visual reference",
        )

    for ec in existing.get("components", []) or []:
        ctype = ec.get("type")
        if ctype and ctype not in chosen and ctype not in excluded and ctype in SUPPORTED_COMPONENTS:
            chosen[ctype] = ComponentSpec(type=ctype, region=ec.get("region", "main"),
                                          order=_order_of(ctype), source="existing", confidence=0.8,
                                          evidence="already present in the project")

    if not chosen:
        for ctype in ("navbar", "hero", "card_grid", "footer"):
            chosen[ctype] = ComponentSpec(type=ctype, region=REGION_OF_TYPE.get(ctype, "main"),
                                          order=_order_of(ctype), source="requirement",
                                          confidence=0.5, evidence="default application shell")

    components = sorted(chosen.values(), key=lambda c: c.order)

    # ---- stack ------------------------------------------------------------ #
    # The default stays static-first (verified pipeline). Any other stack is an
    # explicit choice: requested in text or evidenced by an adopted repository.
    from .nlu import STACK_BY_FRAMEWORK, detect_stack  # local import: no cycle
    requested = str(requirements.get("stack") or "static")
    existing_frameworks = [str(f).lower() for f in (existing.get("frameworks") or [])]
    stack = requested if requested != "static" else detect_stack(
        requirements.get("summary", ""), existing_frameworks)
    if requested == "static" and any(f in STACK_BY_FRAMEWORK for f in existing_frameworks):
        stack = next(STACK_BY_FRAMEWORK[f] for f in existing_frameworks if f in STACK_BY_FRAMEWORK)
    # ``stack`` arrives from a model or a repository profile, so it is untrusted
    # input meeting a closed vocabulary. Normalise rather than let a ValidationError
    # abort synthesis: an unrecognised stack degrades to static, it does not fail.
    if stack not in VALID_STACKS:
        stack = "static"
    kind = KIND_BY_STACK.get(stack, "web-static")

    spec = ProjectSpec(
        name=slugify(title), title=title,
        summary=requirements.get("summary", "")[:400],
        kind=kind, stack=stack, domain=domain, theme=theme,
        pages=[PageSpec(name="Home", route="/", file="index.html", components=components)],
        features=list(dict.fromkeys(requirements.get("features", []))),
        data_entities=requirements.get("entities", []),
        nonfunctional=requirements.get("constraints", []),
    )
    return spec.model_dump(mode="json")


def _luminance(hex_color: str) -> float:
    h = (hex_color or "#000").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        return 0.0

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast_ratio(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _saturation(hex_color: str) -> float:
    h = (hex_color or "#000").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return 0.0
    hi, lo = max(r, g, b), min(r, g, b)
    return 0.0 if hi == 0 else (hi - lo) / hi


def _best_text_colour(background: str, palette: list[str]) -> str:
    """Pick body text from the reference palette — but only a *plausible* text colour.

    A k-means palette of a design is dominated by surfaces and the accent hue; the
    accent often has the highest contrast against the background, and adopting it as
    body text produces purple paragraphs that then fail AA for every muted variant
    derived from them.  Body text must be high-contrast *and* near-neutral.
    """
    best, best_ratio = None, 0.0
    for c in palette:
        if _saturation(c) > 0.25:        # a saturated hue is an accent, not body text
            continue
        ratio = contrast_ratio(background, c)
        if ratio > best_ratio:
            best, best_ratio = c, ratio
    if best_ratio >= 7.0 and best:       # body text should be comfortably above AA
        return best
    return "#f8fafc" if _luminance(background) < 0.4 else "#111827"
