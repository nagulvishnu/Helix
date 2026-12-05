"""Agent registry — the platform's capability map."""
from __future__ import annotations

from .base import Agent
from .engineering import CoderAgent, DebuggerAgent, EditorAgent, RepoAnalyst
from .intelligence import ArchitectAgent, PlannerAgent, ReferenceAnalyst, RequirementAgent
from .missing_piece import MissingPieceAnalysingAgent
from .quality import ComparatorAgent, VerifierAgent, VisualAnalyst
from .runtime import BrowserObserverAgent, RuntimeAgent, TesterAgent

AGENTS: dict[str, Agent] = {
    a.capability: a for a in [
        RequirementAgent(), ReferenceAnalyst(), ArchitectAgent(), PlannerAgent(),
        RepoAnalyst(), CoderAgent(), EditorAgent(), DebuggerAgent(),
        RuntimeAgent(), BrowserObserverAgent(), TesterAgent(),
        VisualAnalyst(), ComparatorAgent(), VerifierAgent(),
        MissingPieceAnalysingAgent(),
    ]
}


def get(capability: str) -> Agent:
    if capability not in AGENTS:
        raise KeyError(f"unknown capability '{capability}'")
    return AGENTS[capability]


def describe() -> list[dict]:
    """Public metadata for every registered specialist capability."""
    return [{"capability": a.capability, "name": a.name, "description": a.description,
             "uses_model": a.uses_model, "input_contract": a.input_contract,
             "output_contract": a.output_contract, "dependencies": list(a.dependencies),
             "mutates_workspace": a.mutates_workspace}
            for a in AGENTS.values()]


def metadata(capability: str) -> dict:
    """Orchestrator-facing metadata for one capability (or an empty dict)."""
    agent = AGENTS.get(capability)
    if agent is None:
        return {}
    return {"capability": agent.capability, "name": agent.name,
            "uses_model": agent.uses_model, "dependencies": list(agent.dependencies),
            "mutates_workspace": agent.mutates_workspace}
