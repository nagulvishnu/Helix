"""Repository intelligence.

Before the platform touches an existing project it builds an evidence-based
profile: languages, entrypoints, frameworks, how to run it, how to test it, and
which Helix component contracts already exist.  Adoption over rewriting is a
hard rule — the coder only regenerates files it owns, unless the user asks.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..schemas import RepoProfile
from .fs import Workspace

LANG_BY_EXT = {
    ".py": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".jsx": "JavaScript", ".html": "HTML",
    ".css": "CSS", ".json": "JSON", ".md": "Markdown", ".svg": "SVG", ".yml": "YAML",
    ".yaml": "YAML", ".sh": "Shell", ".vue": "Vue", ".svelte": "Svelte",
}
FRAMEWORK_SIGNATURES = {
    "react": ["react"], "next": ["next"], "vue": ["vue"], "svelte": ["svelte"],
    "vite": ["vite"], "express": ["express"], "fastapi": ["fastapi"], "flask": ["flask"],
    "django": ["django"], "tailwind": ["tailwindcss"], "astro": ["astro"],
    "uvicorn": ["uvicorn"], "pytest": ["pytest"],
}
COMPONENT_RE = re.compile(r'''data-helix-component=["']([a-z_]+)["']''')


def profile(ws: Workspace) -> RepoProfile:
    tree = ws.tree()
    languages: dict[str, int] = {}
    total = 0
    for entry in tree:
        total += entry["bytes"]
        lang = LANG_BY_EXT.get(entry["ext"])
        if lang:
            languages[lang] = languages.get(lang, 0) + entry["bytes"]

    paths = {t["path"] for t in tree}
    entrypoints = [p for p in ("index.html", "public/index.html", "src/index.html", "app.py",
                               "main.py", "server.js", "src/main.js", "src/main.ts", "src/App.jsx")
                   if p in paths]

    package_manager = None
    frameworks: list[str] = []
    test_commands: list[str] = []
    run_command: str | None = None
    warnings: list[str] = []

    if "package.json" in paths:
        package_manager = "npm"
        try:
            pkg = json.loads(ws.read("package.json"))
            deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
            for name, keys in FRAMEWORK_SIGNATURES.items():
                if any(k in deps for k in keys):
                    frameworks.append(name)
            scripts = pkg.get("scripts", {}) or {}
            for cand in ("dev", "start", "serve", "preview"):
                if cand in scripts:
                    run_command = f"npm run {cand}"
                    break
            if "test" in scripts:
                test_commands.append("npm test --silent")
        except Exception as exc:
            warnings.append(f"package.json could not be parsed: {exc}")
    if "requirements.txt" in paths or "pyproject.toml" in paths:
        package_manager = package_manager or "pip"
        blob = ""
        for f in ("requirements.txt", "pyproject.toml"):
            if f in paths:
                blob += ws.read(f).lower()
        for name, keys in FRAMEWORK_SIGNATURES.items():
            if any(k in blob for k in keys):
                frameworks.append(name)
        if any(p.startswith("tests/") or p.startswith("test_") for p in paths):
            test_commands.append("python3 -m pytest -q")
    else:
        blob = ""
    if not run_command:
        # Stack-aware run inference: prefer framework entrypoints, fall back to
        # the static server only when nothing else applies.
        if "app.py" in paths and ("fastapi" in frameworks or "uvicorn" in blob):
            run_command = "uvicorn app:app --port {port}"
        elif "server.js" in paths and "express" in frameworks:
            run_command = "node server.js"
        elif "package.json" in paths and "vite" in frameworks:
            run_command = "npm run dev"
    if not run_command and "index.html" in paths:
        run_command = "python3 -m http.server"

    helix_components: list[str] = []
    for entry in tree:
        if entry["ext"] in (".html", ".htm") and entry["bytes"] < 1_000_000:
            try:
                helix_components += COMPONENT_RE.findall(ws.read(entry["path"]))
            except Exception:
                continue

    notable = [p for p in paths if p in (
        "package.json", "requirements.txt", "pyproject.toml", "index.html",
        "helix.project.json", "README.md", "vite.config.js", "next.config.js")]

    if len(tree) > 2000:
        warnings.append("Large repository — analysis limited to the first 4000 files.")

    return RepoProfile(
        root=str(ws.root), file_count=len(tree), total_bytes=total, languages=languages,
        entrypoints=entrypoints, package_manager=package_manager,
        frameworks=sorted(set(frameworks)), test_commands=test_commands,
        run_command=run_command, tree=tree[:800], notable_files=sorted(notable),
        helix_components=sorted(set(helix_components)), warnings=warnings,
    )


def existing_component_spec(ws: Workspace) -> dict:
    """Read back a previously emitted helix.project.json, if present."""
    if ws.exists("helix.project.json"):
        try:
            spec = json.loads(ws.read("helix.project.json"))
            comps = [c for p in spec.get("pages", []) for c in p.get("components", [])]
            return {"spec": spec, "components": comps}
        except Exception:
            return {}
    html_path = next((p for p in ("index.html", "public/index.html") if ws.exists(p)), None)
    if html_path:
        comps = [{"type": t, "region": "main"} for t in
                 sorted(set(COMPONENT_RE.findall(ws.read(html_path))))]
        return {"components": comps}
    return {}
