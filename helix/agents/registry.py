"""Agent registry — the platform's capability map."""
from __future__ import annotations

from .base import Agent
from .engineering import CoderAgent, DebuggerAgent, EditorAgent, RepoAnalyst
from .intelligence import ArchitectAgent, PlannerAgent, ReferenceAnalyst, RequirementAgent
from .quality import ComparatorAgent, VerifierAgent, VisualAnalyst
from .runtime import BrowserObserverAgent, RuntimeAgent, TesterAgent

AGENTS: dict[str, Agent] = {
    a.capability: a for a in [
        RequirementAgent(), ReferenceAnalyst(), ArchitectAgent(), PlannerAgent(),
        RepoAnalyst(), CoderAgent(), EditorAgent(), DebuggerAgent(),
        RuntimeAgent(), BrowserObserverAgent(), TesterAgent(),
        VisualAnalyst(), ComparatorAgent(), VerifierAgent(),
    ]
}


def get(capability: str) -> Agent:
    if capability not in AGENTS:
        raise KeyError(f"unknown capability '{capability}'")
    return AGENTS[capability]


def describe() -> list[dict]:
    return [{"capability": a.capability, "name": a.name, "description": a.description,
             "uses_model": a.uses_model} for a in AGENTS.values()]
