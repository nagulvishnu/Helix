"""Dedicated Missing-Piece Analysing Agent.

It compares the Reference Analysis Report, the Generated Output Analysis Report
and the original requirements requirement by requirement. It only analyses and
recommends: it never edits files and never starts development work.
"""
from __future__ import annotations

from ..analysis import compare_reports, render_missing_markdown
from ..analysis.output_report import build_output_report
from ..schemas import MissingPieceReport, RunState
from .base import Agent, AgentContext, AgentResult


class MissingPieceAnalysingAgent(Agent):
    name = "Missing-Piece Analysing Agent"
    capability = "missing_piece_analysis"
    description = ("Compares reference, output and requirement reports item by item "
                   "and produces a structured correction recommendation report.")
    uses_model = False
    input_contract = "ReferenceAnalysisReport + OutputAnalysisReport + RunState requirements"
    output_contract = "AgentResult with MissingPieceReport in data['report']"
    dependencies = ("reference_analysis", "browser_observation")
    mutates_workspace = False

    def execute(self, ctx: AgentContext) -> AgentResult:
        run: RunState = ctx.run
        reference = ctx.extras.get("reference_report") or run.reference_report
        output = ctx.extras.get("output_report") or run.output_report or build_output_report(run)
        if reference is None:
            # A reference-free run still has requirements; build a report from
            # the structured requirement set so comparison remains possible.
            from ..analysis import build_reference_report

            reference = build_reference_report(run)
        if output is None:
            output = build_output_report(run)

        report: MissingPieceReport = compare_reports(
            reference, output, run, iteration=ctx.iteration)
        ctx.extras["missing_piece_report"] = report
        markdown = render_missing_markdown(report)
        summary = ", ".join(f"{k}={v}" for k, v in sorted(report.summary.items()))
        return AgentResult(
            ok=True, deterministic=True,
            summary=f"{len(report.assessments)} requirement(s) assessed · {summary}",
            data={"report": report.model_dump(mode="json"), "markdown": markdown,
                  "report_id": report.id},
        )
