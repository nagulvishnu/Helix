"""Production hardening regression tests (part 3): multi-stack synthesis."""
from __future__ import annotations

from helix.synthesis import emit
from helix.synthesis.blueprint import compose_spec
from helix.synthesis.nlu import detect_stack, understand
from helix.schemas import ProjectSpec
from helix.workspace.repo import profile
from helix.workspace.fs import Workspace


def _spec(stack: str = "static") -> ProjectSpec:
    req = {"product_title": "T", "domain": "generic", "components": ["navbar"],
           "features": [], "entities": [], "theme": {}, "stack": stack,
           "summary": "t", "component_evidence": {}}
    return ProjectSpec.model_validate(compose_spec(req, None, None))


def test_stack_detection_defaults_to_static():
    assert detect_stack("Build a dashboard with charts") == "static"
    assert detect_stack("Build a react vite dashboard") == "react-vite"
    assert detect_stack("Build a fastapi backend", ["fastapi"]) == "fastapi"
    assert understand("Build a dashboard")["stack"] == "static"


def test_compose_spec_carries_stack_and_kind():
    assert _spec("react-vite").kind == "web-react-vite"
    assert _spec("fastapi").kind == "api-fastapi"
    assert _spec("static").kind == "web-static"


def test_every_stack_emits_a_bootable_file_map():
    for stack in ("static", "react-vite", "node-express", "fastapi"):
        files = emit.build_project(_spec(stack))
        assert "index.html" in files and "helix.project.json" in files
        assert "data-helix-component" in files["index.html"]
    rv = emit.build_project(_spec("react-vite"))
    assert "package.json" in rv and "vite.config.js" in rv and "src/App.jsx" in rv
    nx = emit.build_project(_spec("node-express"))
    assert "server.js" in nx and "express" in nx["package.json"]
    fa = emit.build_project(_spec("fastapi"))
    assert "app.py" in fa and "requirements.txt" in fa


def test_repo_profiler_infers_stack_run_commands(tmp_path):
    ws = Workspace(tmp_path / "fastapi-proj")
    ws.write("app.py", "from fastapi import FastAPI\napp = FastAPI()")
    ws.write("requirements.txt", "fastapi\nuvicorn[standard]")
    prof = profile(ws)
    assert "fastapi" in prof.frameworks
    assert prof.run_command and "uvicorn" in prof.run_command
    req = {"product_title": "T", "domain": "generic", "components": ["navbar"],
           "features": [], "entities": [], "theme": {}, "stack": "static",
           "summary": "t", "component_evidence": {}}
    spec = compose_spec(req, None, {"frameworks": prof.frameworks})
    assert spec["stack"] == "fastapi"
