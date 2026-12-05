"""Evidence report builders for CODRA.

These modules convert measured run state into typed, storable reports. They never
perform inference on their own: every fact comes from an artifact, a browser
observation, a test result, or an explicit user instruction.
"""
from .reference_report import build_reference_report, render_reference_markdown
from .output_report import build_output_report, render_output_markdown
from .missing_piece import compare_reports, render_missing_markdown

__all__ = [
    "build_reference_report", "render_reference_markdown",
    "build_output_report", "render_output_markdown",
    "compare_reports", "render_missing_markdown",
]
