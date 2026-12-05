# Project Summary — For Initial Discussion with the Project Guide

**Project title:** Adaptive Multi-Agent Development Platform (AMASE)
**Repository implementation name:** Helix (`FinalYearProject/`)
**Task type:** Documentation-only; the existing repository was preserved unchanged.

---

## One-paragraph description

AMASE is an AI-native development platform that takes a software request, optionally with an image reference, and runs a closed engineering loop: it measures the reference, extracts a structured requirement set, composes a machine-actionable specification, plans, generates code, starts the application as a real process, observes it in Chromium, runs tests, compares the result with the specification and reference, derives typed findings, applies targeted repairs, re-verifies, and only then reports success. It also supports prompt-only development by skipping the reference phase. A central persistent Orchestrator coordinates fifteen capability-keyed agents; model selection is handled separately by a transparent capability-scored router with failover.

## The central research idea

> An Adaptive Multi-Agent Development Platform that understands user requirements through visual reference analysis, converts those requirements into structured specifications, dynamically coordinates specialized AI development agents, validates generated outputs against the original requirements, identifies missing elements, and enables iterative corrective development. The platform also supports reference-free development through intelligent agent selection and orchestration.

## Two development modes

| Mode | Input | Implementation status |
| --- | --- | --- |
| **A — Reference-driven** | Prompt + reference image(s) | Implemented for images. Video input is **not** implemented. |
| **B — Reference-free** | Prompt only | Execution path implemented; reference-analysis phase is skipped. |

## What is actually implemented

- Persistent orchestrator with a phase machine, budgets, policy-driven termination, and a strict completion gate.
- 15 centrally registered agents: requirements, reference analysis, architecture, planning, repo intelligence, coding, editing, debugging, execution, browser observation, testing, visual analysis, comparison, verification, and the dedicated Missing-Piece Analysing Agent.
- Computer-vision reference analysis (palette, accent, layout regions, component hypotheses with evidence) plus optional vision-model refinement and a deterministic fallback.
- Structured requirements, `ProjectSpec` with provenance, and a `Plan` with capability-tagged tasks and acceptance criteria.
- Code synthesis (static project or additive augmentation of an adopted project), real process execution with health probes, Playwright observation at desktop and mobile, and structural/interaction/project tests.
- Typed findings with evidence and fix directives; iterative repairs with attempt limits and verified automatic rollback on regression.
- Capability-scored model router over 11 model cards and 6 provider adapters, with health tracking, circuit breakers, failover, per-user keys, and an always-available deterministic engine.
- SQLite persistence, git/filesystem checkpoints with verified rollback, cooperative cancellation, crash reconciliation, authentication/authorization/tickets, tiered rate limits, governance, and a vanilla-JS control dashboard with live SSE.

## What is narrower than its name suggests

- A dedicated **Missing-Piece Analysing Agent** is now registered under `missing_piece_analysis`; it produces a requirement-by-requirement report and never edits files itself.
- Structured **Reference Analysis**, **Generated Output Analysis** and **Missing-Piece Analysis** reports are now stored as run artifacts and shown in the dashboard; a standalone exportable **Requirement Document** file is still not implemented.
- **Capability-based task assignment and dependency checks** are now implemented in the Orchestrator (agent-task ledger, task graph, bounded read-only concurrency). The main phase sequence remains deterministic to avoid file conflicts. Model selection is a separate, genuinely dynamic responsibility.
- **Two-level model fallback** is implemented and recorded: Level 1 same-provider, Level 2 cross-provider, respecting capability, modality, context and tool constraints.
- **Resumable workflows** are limited to crash *finalization*, not mid-run resume.
- **PostgreSQL** and a **distributed job queue** are interface seams only; this build ships SQLite and an in-process dispatcher.
- **Video reference analysis** is not present.

## Suggested guide discussion points

1. Confirm that describing the repository's "Helix" implementation as the concrete realization of the AMASE title is acceptable for submission.
2. Confirm that the dual-mode distinction should be presented as reference-driven vs reference-free (implemented via presence of reference artifacts), while the API's `mode` field (`autonomous`/`supervised`) is presented as an approval setting, not a development mode.
3. Decide whether the partially implemented items above should be described as future work in the final submission or implemented in a later iteration.
4. Agree on whether a benchmark against single-agent and fixed multi-agent baselines is feasible within the remaining project timeline; no measured results are claimed in this documentation.

## Deliverables in this folder

`PROJECT_REPORT.md`, `PROJECT_SUMMARY.md`, `IMPLEMENTED_FEATURES.md`, `WORKFLOW_DIAGRAM.md`, `SYSTEM_ARCHITECTURE.md`, `TECHNOLOGY_STACK.md`, `PROJECT_GUIDE_PRESENTATION.md`.

All seven documents use the same implementation-status labels and describe the same architecture.
