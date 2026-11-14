"""Grammar + lexicon based requirement understanding.

Deterministic, inspectable and fast: a lexicon maps surface forms to component
types / features / domains, a small set of rules resolves the product frame,
and domain presets fill the gaps a human would assume.  Every inference records
the evidence span that produced it, so the UI can justify the interpretation.
"""
from __future__ import annotations

import re
from typing import Any

# --------------------------------------------------------------------------- #
# Lexicon
# --------------------------------------------------------------------------- #
COMPONENT_LEXICON: dict[str, list[str]] = {
    "navbar": ["navbar", "nav bar", "navigation bar", "top bar", "topbar", "header", "app bar", "menu bar"],
    "sidebar": ["sidebar", "side bar", "side nav", "side navigation", "left panel", "left rail", "drawer"],
    "hero": ["hero", "hero section", "banner", "splash", "jumbotron", "above the fold"],
    "stat_cards": ["stat cards", "stats", "statistics", "kpi", "kpis", "metric cards", "metrics",
                   "summary cards", "counters", "key figures"],
    "chart": ["chart", "charts", "graph", "graphs", "plot", "line chart", "bar chart", "analytics graph",
              "trend", "sparkline", "visualization", "visualisation"],
    "table": ["table", "data table", "grid of rows", "datagrid", "spreadsheet", "records table",
              "orders table", "users table"],
    "activity_feed": ["activity", "activity feed", "recent activity", "feed", "timeline of events",
                      "notifications list", "event log", "news feed"],
    "form": ["form", "input form", "contact form", "signup", "sign up", "login", "log in", "sign in",
             "register", "subscribe form", "checkout form"],
    "footer": ["footer", "page footer", "bottom bar"],
    "card_grid": ["cards", "card grid", "tiles", "product grid", "catalog", "catalogue", "listings",
                  "posts grid", "feature cards"],
    "search_bar": ["search", "search bar", "search box", "filter box", "query input"],
    "tabs": ["tabs", "tabbed", "tab bar", "segmented control"],
    "list": ["list", "todo list", "task list", "checklist", "items list", "inbox"],
    "kanban": ["kanban", "board", "trello", "columns board", "swimlanes"],
    "gallery": ["gallery", "image grid", "photos", "portfolio grid", "lightbox"],
    "pricing": ["pricing", "price table", "plans", "tiers", "subscription plans"],
    "timeline": ["timeline", "roadmap", "history", "milestones"],
    "chat": ["chat", "messages", "messenger", "conversation", "inbox thread"],
    "calendar": ["calendar", "schedule", "agenda", "date picker"],
    "text_block": ["about section", "description section", "text block", "paragraph section", "content section"],
    "cta": ["call to action", "cta", "signup banner", "newsletter"],
    "progress": ["progress", "progress bar", "goals", "completion"],
    "profile": ["profile", "user profile", "account card", "avatar menu"],
    "filters": ["filters", "facets", "filter panel", "refine"],
    "toolbar": ["toolbar", "action bar", "controls bar"],
}

FEATURE_LEXICON: dict[str, list[str]] = {
    "dark_mode_toggle": ["dark mode", "light mode", "theme toggle", "theme switch", "night mode"],
    "search_filter": ["search", "filter", "filtering", "find", "query"],
    "sorting": ["sort", "sorting", "order by", "rank"],
    "crud": ["add", "create", "edit", "delete", "remove", "crud", "manage items"],
    "persistence": ["save", "persist", "local storage", "localstorage", "remember"],
    "responsive": ["responsive", "mobile", "mobile friendly", "adaptive", "tablet"],
    "charts": ["chart", "graph", "analytics", "trend"],
    "auth_mock": ["login", "sign in", "authentication", "auth", "sign up"],
    "pagination": ["pagination", "paging", "pages of results", "load more"],
    "keyboard_shortcuts": ["keyboard shortcut", "hotkey", "shortcuts"],
    "animations": ["animation", "animated", "transition", "smooth"],
    "export": ["export", "download csv", "download data"],
}

DOMAIN_LEXICON: dict[str, list[str]] = {
    "analytics_dashboard": ["dashboard", "analytics", "admin panel", "control panel", "metrics overview",
                            "monitoring", "bi tool"],
    "task_manager": ["todo", "to-do", "task manager", "tasks app", "project tracker", "kanban",
                     "issue tracker", "backlog"],
    "ecommerce": ["shop", "store", "ecommerce", "e-commerce", "products", "cart", "checkout", "catalog"],
    "landing_page": ["landing page", "marketing site", "product page", "saas site", "homepage",
                     "promo page", "startup site"],
    "blog": ["blog", "articles", "posts", "magazine", "news site", "cms"],
    "portfolio": ["portfolio", "personal site", "resume site", "showcase"],
    "chat_app": ["chat app", "messaging", "messenger", "support inbox"],
    "docs": ["documentation", "docs site", "knowledge base", "wiki", "handbook"],
    "finance": ["banking", "finance", "expenses", "budget", "invoices", "payments", "crypto", "trading"],
    "social": ["social network", "feed app", "community", "forum"],
    "crm": ["crm", "customers", "leads", "sales pipeline", "contacts"],
    "fitness": ["fitness", "workout", "health tracker", "habit tracker"],
}

DOMAIN_PRESETS: dict[str, dict[str, Any]] = {
    "analytics_dashboard": {
        "components": ["navbar", "sidebar", "stat_cards", "chart", "table", "activity_feed", "footer"],
        "features": ["search_filter", "sorting", "charts", "responsive", "dark_mode_toggle"],
        "entities": [{"name": "metric", "fields": ["label", "value", "delta"]},
                     {"name": "record", "fields": ["id", "name", "status", "amount", "date"]}],
        "title": "Operations Dashboard",
    },
    "task_manager": {
        "components": ["navbar", "sidebar", "toolbar", "stat_cards", "list", "activity_feed", "footer"],
        "features": ["crud", "persistence", "search_filter", "sorting", "responsive"],
        "entities": [{"name": "task", "fields": ["id", "title", "status", "priority", "due"]}],
        "title": "Task Workspace",
    },
    "ecommerce": {
        "components": ["navbar", "hero", "search_bar", "filters", "card_grid", "pricing", "footer"],
        "features": ["search_filter", "sorting", "crud", "responsive"],
        "entities": [{"name": "product", "fields": ["id", "name", "price", "category", "rating"]}],
        "title": "Storefront",
    },
    "landing_page": {
        "components": ["navbar", "hero", "card_grid", "pricing", "cta", "footer"],
        "features": ["responsive", "animations"],
        "entities": [{"name": "feature", "fields": ["title", "description", "icon"]}],
        "title": "Product Landing",
    },
    "blog": {
        "components": ["navbar", "hero", "card_grid", "sidebar", "footer"],
        "features": ["search_filter", "responsive"],
        "entities": [{"name": "post", "fields": ["title", "excerpt", "author", "date", "tag"]}],
        "title": "Publication",
    },
    "portfolio": {
        "components": ["navbar", "hero", "gallery", "timeline", "form", "footer"],
        "features": ["responsive", "animations"],
        "entities": [{"name": "project", "fields": ["title", "description", "year", "tag"]}],
        "title": "Portfolio",
    },
    "chat_app": {
        "components": ["navbar", "sidebar", "chat", "form", "footer"],
        "features": ["persistence", "responsive", "crud"],
        "entities": [{"name": "message", "fields": ["id", "author", "text", "time"]}],
        "title": "Messages",
    },
    "docs": {
        "components": ["navbar", "sidebar", "search_bar", "text_block", "footer"],
        "features": ["search_filter", "responsive"],
        "entities": [{"name": "article", "fields": ["title", "section", "body"]}],
        "title": "Documentation",
    },
    "finance": {
        "components": ["navbar", "sidebar", "stat_cards", "chart", "table", "footer"],
        "features": ["charts", "sorting", "search_filter", "responsive"],
        "entities": [{"name": "transaction", "fields": ["id", "merchant", "amount", "category", "date"]}],
        "title": "Finance Console",
    },
    "social": {
        "components": ["navbar", "sidebar", "card_grid", "activity_feed", "footer"],
        "features": ["crud", "responsive", "search_filter"],
        "entities": [{"name": "post", "fields": ["author", "text", "likes", "time"]}],
        "title": "Community",
    },
    "crm": {
        "components": ["navbar", "sidebar", "stat_cards", "table", "chart", "footer"],
        "features": ["search_filter", "sorting", "crud", "responsive"],
        "entities": [{"name": "lead", "fields": ["id", "company", "owner", "stage", "value"]}],
        "title": "Revenue CRM",
    },
    "fitness": {
        "components": ["navbar", "stat_cards", "chart", "progress", "list", "footer"],
        "features": ["charts", "persistence", "responsive"],
        "entities": [{"name": "session", "fields": ["id", "activity", "duration", "calories", "date"]}],
        "title": "Training Tracker",
    },
    "generic": {
        "components": ["navbar", "hero", "card_grid", "footer"],
        "features": ["responsive"],
        "entities": [{"name": "item", "fields": ["title", "description"]}],
        "title": "Application",
    },
}

COLOR_WORDS = {
    "blue": "#3b82f6", "indigo": "#6366f1", "violet": "#8b5cf6", "purple": "#a855f7",
    "pink": "#ec4899", "red": "#ef4444", "orange": "#f97316", "amber": "#f59e0b",
    "yellow": "#eab308", "lime": "#84cc16", "green": "#22c55e", "emerald": "#10b981",
    "teal": "#14b8a6", "cyan": "#06b6d4", "sky": "#0ea5e9", "slate": "#64748b",
    "gray": "#6b7280", "grey": "#6b7280", "black": "#111827", "white": "#f8fafc",
    "gold": "#d4af37", "mint": "#4ade80", "coral": "#fb7185",
}

HEX_RE = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})\b")
QUOTED_RE = re.compile(r"[\"“']([^\"”']{2,40})[\"”']")
NEGATION_RE = re.compile(r"\b(no|without|don'?t|do not|avoid|exclude|skip)\b")


def _find_terms(text: str, lexicon: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
    """Span-consuming longest-match scan with word boundaries and negation awareness.

    Longest surfaces win and *consume* their span, so "stat cards" cannot also
    fire the shorter "cards" rule, and "dashboard" cannot fire "board".
    """
    low = text.lower()
    pairs: list[tuple[str, str]] = [(key, s) for key, surfaces in lexicon.items() for s in surfaces]
    pairs.sort(key=lambda kv: len(kv[1]), reverse=True)

    hits: dict[str, dict[str, Any]] = {}
    consumed: list[tuple[int, int]] = []

    def overlaps(a: int, b: int) -> bool:
        return any(not (b <= s or a >= e) for s, e in consumed)

    for key, surface in pairs:
        if key in hits:
            continue
        for m in re.finditer(rf"(?<![\w-]){re.escape(surface)}(?![\w-])", low):
            if overlaps(m.start(), m.end()):
                continue
            # Negation is clause-bounded: only text after the last sentence
            # boundary (., !, ?, ; or newline) within the 40-char window can
            # negate this match, so "I don't want a hero. Add a navbar" no
            # longer excludes the navbar.
            raw_window = low[max(0, m.start() - 40):m.start()]
            clause = re.split(r"[.!?;\n]", raw_window)[-1]
            hits[key] = {
                "term": surface,
                "negated": bool(NEGATION_RE.search(clause)),
                "evidence": low[max(0, m.start() - 30):m.end() + 30].strip(),
                "span": [m.start(), m.end()],
            }
            consumed.append((m.start(), m.end()))
            break
    return hits


STACK_KEYWORDS = {
    "react-vite": ["react", "vite", "tsx", "jsx", "react app", "react application"],
    "node-express": ["express", "node api", "node.js api", "rest api in node", "nodejs backend"],
    "fastapi": ["fastapi", "python api", "python backend", "uvicorn", "pydantic api"],
}

STACK_BY_FRAMEWORK = {
    "react": "react-vite", "vite": "react-vite",
    "express": "node-express", "fastapi": "fastapi",
}


def _word_boundary_hit(haystack: str, needle: str) -> bool:
    return re.search(rf"(?<![\w#+\-.]){re.escape(needle)}(?![\w#+\-.])", haystack) is not None


def detect_stack(request: str, repo_frameworks: list[str] | None = None) -> str:
    """Choose a project stack from explicit request language or repo evidence.

    Defaults to ``static`` (the verified static-first pipeline) unless the
    user explicitly asks for another stack or an adopted repo already uses one.
    Matching is word-boundary aware so "expression parser in node" does not
    scaffold node-express and "reaction-time trainer" does not scaffold react.
    Multi-word cues ("node.js api", "react app") use substring matching since
    their internal boundaries are explicit.
    """
    low = (request or "").lower()
    for stack, keywords in STACK_KEYWORDS.items():
        for k in keywords:
            if " " in k or "." in k:
                if k in low:
                    return stack
            elif _word_boundary_hit(low, k):
                return stack
    for fw in repo_frameworks or []:
        if fw in STACK_BY_FRAMEWORK:
            return STACK_BY_FRAMEWORK[fw]
    return "static"


def understand(request: str, reference_components: list[str] | None = None) -> dict[str, Any]:
    """Turn a natural-language request into a machine-actionable requirement set."""
    text = (request or "").strip()
    low = text.lower()
    reference_components = reference_components or []

    domain_hits = _find_terms(text, DOMAIN_LEXICON)
    domain_scores: dict[str, int] = {}
    for d, info in domain_hits.items():
        if not info["negated"]:
            domain_scores[d] = domain_scores.get(d, 0) + 2
    # component evidence nudges the domain when it is not stated outright
    comp_hits = _find_terms(text, COMPONENT_LEXICON)
    for d, preset in DOMAIN_PRESETS.items():
        overlap = len(set(preset["components"]) & set(comp_hits))
        if overlap >= 3:
            domain_scores[d] = domain_scores.get(d, 0) + 1
    domain = max(domain_scores, key=lambda k: domain_scores[k]) if domain_scores else "generic"
    preset = DOMAIN_PRESETS[domain]

    explicit, excluded = [], []
    evidence: dict[str, str] = {}
    for comp, info in comp_hits.items():
        (excluded if info["negated"] else explicit).append(comp)
        evidence[comp] = info["evidence"]

    components = list(dict.fromkeys([*explicit, *preset["components"]]))
    components = [c for c in components if c not in excluded]

    feature_hits = _find_terms(text, FEATURE_LEXICON)
    features = [f for f, i in feature_hits.items() if not i["negated"]]
    features = list(dict.fromkeys([*features, *preset["features"]]))
    features = [f for f in features if f not in [x for x, i in feature_hits.items() if i["negated"]]]
    if "chart" in components and "charts" not in features:
        features.append("charts")

    # theme
    mode = "light" if re.search(r"\blight (mode|theme)\b|\bwhite background\b", low) else "dark"
    if re.search(r"\bdark (mode|theme|ui)\b|\bnight\b", low):
        mode = "dark"
    accents = HEX_RE.findall(text)
    accent = accents[0] if accents else None
    if not accent:
        for word, hexv in COLOR_WORDS.items():
            if re.search(rf"\b{word}\b", low):
                accent = hexv
                break

    # product title
    title = None
    q = QUOTED_RE.search(text)
    if q:
        title = q.group(1).strip()
    if not title:
        m = re.search(r"\b(?:called|named|titled)\s+([A-Z][\w\- ]{1,30})", text)
        if m:
            title = m.group(1).strip()
    if not title:
        title = preset["title"]

    density = "compact" if re.search(r"\b(compact|dense|data[- ]heavy)\b", low) else (
        "spacious" if re.search(r"\b(spacious|airy|minimal|whitespace)\b", low) else "regular")

    constraints = []
    if re.search(r"\bno (javascript|js)\b", low):
        constraints.append("no-javascript")
    if re.search(r"\b(accessib|a11y|wcag)\w*", low):
        constraints.append("accessibility")
    if re.search(r"\b(fast|performance|lightweight)\b", low):
        constraints.append("performance")

    acceptance = [f"Renders a {c.replace('_', ' ')} that is visible in the running application"
                  for c in components[:8]]
    acceptance.append("Application loads with zero console errors")
    acceptance.append("Layout holds at 390px width without horizontal overflow")
    if reference_components:
        acceptance.append("Rendered UI structurally matches the supplied visual reference")

    ambiguities = []
    if domain == "generic":
        ambiguities.append("Product domain not explicit — defaulted to a generic application shell.")
    if not accents and not accent:
        ambiguities.append("No brand colour specified — palette derived from reference/theme defaults.")
    if len(text.split()) < 6:
        ambiguities.append("Very short request — requirements were expanded from domain presets.")

    return {
        "product_title": title,
        "domain": domain,
        "domain_confidence": round(min(0.45 + 0.2 * domain_scores.get(domain, 0), 0.97), 2),
        "summary": text[:400] or f"Build a {domain.replace('_', ' ')}",
        "components": components,
        "explicit_components": explicit,
        "excluded_components": excluded,
        "component_evidence": evidence,
        "features": features,
        "entities": preset["entities"],
        "stack": detect_stack(text),
        "theme": {"mode": mode, "accent": accent, "density": density},
        "constraints": constraints,
        "acceptance_criteria": acceptance,
        "ambiguities": ambiguities,
        "analyzer": "helix-grammar",
    }
