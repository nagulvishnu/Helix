"""Contracts shared by every subsystem.

These models are the *lingua franca* of the platform: agents consume and emit
them, the orchestrator persists them, and the frontend renders them.  Keeping
them in one place is what stops the system from degenerating into a pile of
disconnected demos.
"""
from __future__ import annotations

import time
import uuid
from enum import Enum
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, field_validator


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def stable_id(prefix: str, *parts: Any) -> str:
    """A deterministic, stable identifier derived from its source facts.

    Report requirement IDs must survive re-analysis of the same evidence so a
    requirement can be tracked from the reference report through correction and
    validation without an identity change.
    """
    import hashlib

    raw = "|".join(str(p) for p in parts)
    return f"{prefix}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


def now() -> float:
    return time.time()


# --------------------------------------------------------------------------- #
# Shared vocabulary
#
# These aliases are the single source of truth for the closed value sets the
# platform passes across subsystem boundaries (specs, findings, runs, artifacts).
# Naming them keeps every consumer type-checkable instead of re-spelling an
# inline ``Literal[...]`` at each call site.
# --------------------------------------------------------------------------- #
Region = Literal["top", "left", "right", "main", "bottom"]
REGIONS: tuple[Region, ...] = ("top", "left", "right", "main", "bottom")

Severity = Literal["blocker", "major", "minor", "info"]
FindingStatus = Literal["open", "fixing", "resolved", "wontfix", "regressed"]

ProjectKind = Literal["web-static", "web-node", "web-react-vite", "api-fastapi",
                      "api-node-express"]
ProjectStack = Literal["static", "react-vite", "node-express", "fastapi"]

RuntimeHealth = Literal["unknown", "healthy", "unhealthy", "crashed"]
RunMode = Literal["autonomous", "supervised"]

ArtifactKind = Literal["reference", "screenshot", "diff", "report", "log", "other"]
CheckpointKind = Literal["plan_approval", "destructive_op", "iteration_limit", "manual_pause"]
TestStatus = Literal["passed", "failed", "skipped", "error"]
AgentStatus = Literal["started", "succeeded", "failed", "skipped", "cancelled"]

ARTIFACT_KINDS: tuple[ArtifactKind, ...] = (
    "reference", "screenshot", "diff", "report", "log", "other")


def as_region(value: Any, default: Region = "main") -> Region:
    """Narrow untrusted/derived input (model output, diffs) to a valid region."""
    return cast(Region, value) if value in REGIONS else default


def as_severity(value: Any, default: Severity = "major") -> Severity:
    return cast(Severity, value) if value in ("blocker", "major", "minor", "info") else default


def as_project_kind(value: Any, default: ProjectKind = "web-static") -> ProjectKind:
    kinds: tuple[Any, ...] = ("web-static", "web-node", "web-react-vite",
                              "api-fastapi", "api-node-express")
    return cast(ProjectKind, value) if value in kinds else default


def as_artifact_kind(value: Any, default: ArtifactKind = "other") -> ArtifactKind:
    return cast(ArtifactKind, value) if value in ARTIFACT_KINDS else default



# --------------------------------------------------------------------------- #
# Capabilities & models
# --------------------------------------------------------------------------- #
class Capability(str, Enum):
    TEXT = "text"
    CODING = "coding"
    REASONING = "reasoning"
    VISION = "vision"
    TOOL_USE = "tool_use"
    STRUCTURED_OUTPUT = "structured_output"
    LONG_CONTEXT = "long_context"
    PLANNING = "planning"
    ANALYSIS = "analysis"
    AGENTIC = "agentic"


class CapabilityRequest(BaseModel):
    """What a task needs from a model, expressed as graded demands 0..1."""

    needs: dict[Capability, float] = Field(default_factory=dict)
    hard: list[Capability] = Field(default_factory=list)
    min_context_tokens: int = 8_000
    prefer: Literal["quality", "balanced", "economy"] | None = None
    label: str = "task"


class ModelCard(BaseModel):
    id: str
    provider: str
    display_name: str
    family: str = ""
    capabilities: dict[Capability, float] = Field(default_factory=dict)
    context_tokens: int = 8_000
    max_output_tokens: int = 4_096
    cost_in_per_mtok: float = 0.0
    cost_out_per_mtok: float = 0.0
    median_latency_s: float = 4.0
    supports_json_mode: bool = True
    local: bool = False
    notes: str = ""


class ModelHealth(BaseModel):
    model_id: str
    calls: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    reliability: float = 1.0          # EWMA of success
    avg_latency_s: float = 0.0
    circuit_open_until: float = 0.0
    last_error: str | None = None
    last_error_kind: str | None = None

    @property
    def circuit_open(self) -> bool:
        return self.circuit_open_until > now()


class RoutingDecision(BaseModel):
    task_label: str
    chosen: str | None
    provider: str | None
    chain: list[str] = Field(default_factory=list)
    scores: dict[str, float] = Field(default_factory=dict)
    rationale: str = ""
    excluded: dict[str, str] = Field(default_factory=dict)
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    fallbacks: list[dict[str, Any]] = Field(default_factory=list)
    fell_back: bool = False
    created_at: float = Field(default_factory=now)


# --------------------------------------------------------------------------- #
# Product / UI specification (reference-driven development core)
# --------------------------------------------------------------------------- #
ComponentType = Literal[
    "navbar", "sidebar", "hero", "stat_cards", "chart", "table", "activity_feed",
    "form", "footer", "card_grid", "search_bar", "tabs", "list", "kanban",
    "gallery", "pricing", "timeline", "chat", "calendar", "text_block", "cta",
    "progress", "profile", "filters", "modal", "toolbar",
]


class ComponentSpec(BaseModel):
    id: str = Field(default_factory=lambda: new_id("cmp"))
    type: str
    title: str | None = None
    region: Region = "main"
    order: int = 0
    props: dict[str, Any] = Field(default_factory=dict)
    source: Literal["requirement", "reference", "repair", "existing"] = "requirement"
    confidence: float = 1.0
    evidence: str = ""


class ThemeSpec(BaseModel):
    mode: Literal["dark", "light"] = "dark"
    palette: list[str] = Field(default_factory=lambda: ["#0d1117", "#161b22", "#4f8cff", "#e6edf3"])
    accent: str = "#4f8cff"
    background: str = "#0d1117"
    surface: str = "#161b22"
    text: str = "#e6edf3"
    font_stack: str = "Inter, 'Segoe UI', system-ui, -apple-system, sans-serif"
    radius_px: int = 12
    density: Literal["compact", "regular", "spacious"] = "regular"

    @field_validator("accent", "background", "surface", "text", mode="before")
    @classmethod
    def _hex_must_be_color(cls, v: object) -> object:
        import re as _re
        if isinstance(v, str) and _re.match(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", v.strip()):
            return v.strip()
        raise ValueError(f"theme color must be #rgb/#rrggbb, got {v!r}")

    @field_validator("font_stack", mode="before")
    @classmethod
    def _font_stack_safe(cls, v: object) -> object:
        import re as _re
        s = str(v or "")
        if len(s) > 200 or not _re.match(r"^[A-Za-z0-9 ,'\-\"_]+$", s):
            raise ValueError(f"unsafe font_stack: {s[:60]!r}")
        if any(tok in s for tok in (";", "{", "}", "url(", "expression")):
            raise ValueError(f"unsafe font_stack: {s[:60]!r}")
        return s

    @field_validator("palette", mode="before")
    @classmethod
    def _palette_safe(cls, v: object) -> object:
        import re as _re
        if not isinstance(v, list):
            return v
        out = [c for c in v if isinstance(c, str)
               and _re.match(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$", c.strip())]
        return out or ["#0d1117", "#161b22", "#4f8cff", "#e6edf3"]


class PageSpec(BaseModel):
    name: str = "Home"
    route: str = "/"
    file: str = "index.html"
    components: list[ComponentSpec] = Field(default_factory=list)


class ProjectSpec(BaseModel):
    """Machine-actionable description of the product to build."""

    name: str = "app"
    title: str = "Application"
    summary: str = ""
    kind: ProjectKind = "web-static"
    stack: ProjectStack = "static"
    domain: str = "generic"
    theme: ThemeSpec = Field(default_factory=ThemeSpec)
    pages: list[PageSpec] = Field(default_factory=list)
    features: list[str] = Field(default_factory=list)
    data_entities: list[dict[str, Any]] = Field(default_factory=list)
    nonfunctional: list[str] = Field(default_factory=list)

    def all_components(self) -> list[ComponentSpec]:
        return [c for p in self.pages for c in p.components]

    def component_types(self) -> list[str]:
        return [c.type for c in self.all_components()]


class ReferenceSpec(BaseModel):
    """Structured understanding extracted from a visual reference."""

    artifact_id: str
    width: int = 0
    height: int = 0
    mode: Literal["dark", "light"] = "dark"
    palette: list[str] = Field(default_factory=list)
    accent: str | None = None
    layout: str = "unknown"            # e.g. "sidebar+topbar", "single-column"
    regions: list[dict[str, Any]] = Field(default_factory=list)
    components: list[ComponentSpec] = Field(default_factory=list)
    typography: dict[str, Any] = Field(default_factory=dict)
    density: str = "regular"
    analyzer: str = "cv"               # "cv" | "vlm" | "cv+vlm"
    confidence: float = 0.5
    notes: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Plan / tasks
# --------------------------------------------------------------------------- #
class TaskState(str, Enum):
    PENDING = "pending"
    ACTIVE = "active"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class Task(BaseModel):
    id: str = Field(default_factory=lambda: new_id("task"))
    title: str
    capability: str                      # agent capability key
    detail: str = ""
    state: TaskState = TaskState.PENDING
    depends_on: list[str] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)
    attempts: int = 0
    result_summary: str = ""
    started_at: float | None = None
    finished_at: float | None = None


class Plan(BaseModel):
    id: str = Field(default_factory=lambda: new_id("plan"))
    goal: str = ""
    strategy: str = ""
    tasks: list[Task] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Workspace / file ops
# --------------------------------------------------------------------------- #
class FileChange(BaseModel):
    path: str
    action: Literal["create", "update", "delete"]
    bytes_before: int = 0
    bytes_after: int = 0
    added_lines: int = 0
    removed_lines: int = 0
    diff: str = ""
    by: str = "coder"
    iteration: int = 0
    at: float = Field(default_factory=now)


class RepoProfile(BaseModel):
    root: str
    file_count: int = 0
    total_bytes: int = 0
    languages: dict[str, int] = Field(default_factory=dict)
    entrypoints: list[str] = Field(default_factory=list)
    package_manager: str | None = None
    frameworks: list[str] = Field(default_factory=list)
    test_commands: list[str] = Field(default_factory=list)
    run_command: str | None = None
    tree: list[dict[str, Any]] = Field(default_factory=list)
    notable_files: list[str] = Field(default_factory=list)
    helix_components: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# Execution / observation
# --------------------------------------------------------------------------- #
class RuntimeStatus(BaseModel):
    running: bool = False
    url: str | None = None
    preview_path: str | None = None
    port: int | None = None
    pid: int | None = None
    command: str | None = None
    health: RuntimeHealth = "unknown"
    log_tail: list[str] = Field(default_factory=list)
    started_at: float | None = None


class ObservedNode(BaseModel):
    component: str | None = None
    tag: str = ""
    role: str | None = None
    text: str = ""
    x: float = 0
    y: float = 0
    w: float = 0
    h: float = 0
    visible: bool = True
    color: str = ""
    background: str = ""
    font_size: float = 0
    font_weight: str = ""
    z: int = 0
    children: int = 0


class Observation(BaseModel):
    id: str = Field(default_factory=lambda: new_id("obs"))
    iteration: int = 0
    url: str = ""
    viewport: str = "desktop"
    width: int = 1440
    height: int = 900
    screenshot_artifact: str | None = None
    title: str = ""
    nodes: list[ObservedNode] = Field(default_factory=list)
    components_present: list[str] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    network_failures: list[str] = Field(default_factory=list)
    palette: list[str] = Field(default_factory=list)
    text_sample: list[str] = Field(default_factory=list)
    scroll_overflow_x: bool = False
    load_time_ms: int = 0
    a11y: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    at: float = Field(default_factory=now)


FindingKind = Literal[
    "missing_component", "unexpected_component", "layout_mismatch", "color_mismatch",
    "typography_mismatch", "spacing_mismatch", "content_missing", "responsive_issue",
    "console_error", "runtime_error", "test_failure", "build_failure",
    "accessibility_issue", "interaction_issue", "hierarchy_mismatch",
]


class Finding(BaseModel):
    id: str = Field(default_factory=lambda: new_id("find"))
    kind: str
    severity: Severity = "major"
    title: str
    detail: str = ""
    component: str | None = None
    expected: Any = None
    actual: Any = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    fix_directive: str = ""           # actionable instruction for the editor
    source: str = "comparator"
    iteration: int = 0
    status: FindingStatus = "open"
    attempts: int = 0
    resolved_iteration: int | None = None
    at: float = Field(default_factory=now)


class ComparisonReport(BaseModel):
    id: str = Field(default_factory=lambda: new_id("cmp"))
    iteration: int = 0
    reference_artifact: str | None = None
    actual_artifact: str | None = None
    structural_score: float = 0.0
    palette_score: float = 0.0
    layout_score: float = 0.0
    content_score: float = 0.0
    overall_score: float = 0.0
    matched: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    extra: list[str] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    summary: str = ""


class TestCase(BaseModel):
    name: str
    status: TestStatus
    duration_ms: int = 0
    message: str = ""
    kind: str = "dom"


class TestReport(BaseModel):
    id: str = Field(default_factory=lambda: new_id("test"))
    iteration: int = 0
    suite: str = "helix"
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    duration_ms: int = 0
    cases: list[TestCase] = Field(default_factory=list)
    command: str | None = None
    raw_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.failed == 0


class VerificationReport(BaseModel):
    id: str = Field(default_factory=lambda: new_id("ver"))
    verdict: Literal["verified", "partial", "failed", "unverified"] = "unverified"
    confidence: float = 0.0
    criteria: list[dict[str, Any]] = Field(default_factory=list)
    open_findings: int = 0
    resolved_findings: int = 0
    iterations: int = 0
    evidence: dict[str, Any] = Field(default_factory=dict)
    recommendation: str = ""
    summary: str = ""


# --------------------------------------------------------------------------- #
# Run state & events
# --------------------------------------------------------------------------- #
class Phase(str, Enum):
    INTAKE = "intake"
    REFERENCE_ANALYSIS = "reference_analysis"
    REQUIREMENTS = "requirements"
    PLANNING = "planning"
    ARCHITECTURE = "architecture"
    IMPLEMENT = "implement"
    BUILD = "build"
    RUN = "run"
    OBSERVE = "observe"
    TEST = "test"
    COMPARE = "compare"
    EVALUATE = "evaluate"
    REPAIR = "repair"
    VERIFY = "verify"
    REPORT = "report"
    DONE = "done"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    CANCELLED = "cancelled"


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Artifact(BaseModel):
    id: str = Field(default_factory=lambda: new_id("art"))
    run_id: str | None = None
    kind: ArtifactKind = "other"
    filename: str = ""
    media_type: str = "application/octet-stream"
    bytes: int = 0
    meta: dict[str, Any] = Field(default_factory=dict)
    at: float = Field(default_factory=now)


class AgentActivity(BaseModel):
    id: str = Field(default_factory=lambda: new_id("act"))
    agent: str
    capability: str
    phase: str
    status: AgentStatus = "started"
    model_id: str | None = None
    provider: str | None = None
    routing: RoutingDecision | None = None
    summary: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)
    iteration: int = 0
    duration_ms: int = 0
    at: float = Field(default_factory=now)


class Checkpoint(BaseModel):
    id: str = Field(default_factory=lambda: new_id("ckpt"))
    kind: CheckpointKind
    question: str
    options: list[str] = Field(default_factory=lambda: ["approve", "reject"])
    context: dict[str, Any] = Field(default_factory=dict)
    answered: str | None = None
    note: str | None = None
    at: float = Field(default_factory=now)


class RunState(BaseModel):
    id: str = Field(default_factory=lambda: new_id("run"))
    project_id: str
    status: RunStatus = RunStatus.QUEUED
    phase: Phase = Phase.INTAKE
    request: str = ""
    mode: RunMode = "autonomous"
    iteration: int = 0
    max_iterations: int = 6
    created_at: float = Field(default_factory=now)
    updated_at: float = Field(default_factory=now)
    finished_at: float | None = None

    reference_artifacts: list[str] = Field(default_factory=list)
    reference_specs: list[ReferenceSpec] = Field(default_factory=list)
    requirements: dict[str, Any] = Field(default_factory=dict)
    spec: ProjectSpec | None = None
    plan: Plan | None = None
    repo: RepoProfile | None = None

    runtime: RuntimeStatus = Field(default_factory=RuntimeStatus)
    observations: list[Observation] = Field(default_factory=list)
    comparisons: list[ComparisonReport] = Field(default_factory=list)
    tests: list[TestReport] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    changes: list[FileChange] = Field(default_factory=list)
    activities: list[AgentActivity] = Field(default_factory=list)
    routing_log: list[RoutingDecision] = Field(default_factory=list)
    checkpoints: list[Checkpoint] = Field(default_factory=list)
    verification: VerificationReport | None = None

    model_calls: int = 0
    errors: list[dict[str, Any]] = Field(default_factory=list)
    timeline: list[dict[str, Any]] = Field(default_factory=list)
    quality_history: list[dict[str, Any]] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    # Last orchestrator policy decision — persisted so final status can be
    # gated on it (a loop that exits on stop_*/fail must never be reported
    # as COMPLETED just because the verifier is lenient).
    last_policy_decision: str | None = None
    # User-facing verification outcome, set when the run reaches a terminal
    # state: VERIFIED | PARTIALLY_VERIFIED | FAILED | BLOCKED (None while
    # running or when cancelled). Additive field; older stored runs load as None.
    verification_state: str | None = None
    verification_explanation: str = ""
    last_policy_reason: str = ""

    # ---- cancellation & provenance ---------------------------------------
    # ``cancel_requested`` is written the moment cancellation is accepted and is
    # never cleared, so a crash between the request and the terminal write can be
    # reconciled to CANCELLED rather than FAILED.
    owner_id: str | None = None
    cancel_requested: bool = False
    cancel_reason: str | None = None
    cancelled_at: float | None = None
    # Workspace checkpoints bracketing autonomous modifications, newest last.
    # Public metadata only: the content manifest lives in the checkpoint store,
    # never in the run record.
    workspace_checkpoints: list[dict[str, Any]] = Field(default_factory=list)
    # Rollbacks performed during this run, always with the verified outcome.
    rollbacks: list[dict[str, Any]] = Field(default_factory=list)
    # Automatic (regression-triggered) rollbacks performed in this run.
    auto_rollbacks: int = 0
    # True once the workspace was changed *after* the run's evidence was
    # gathered (a rollback on a finished run): the stored verdict then describes a
    # state that no longer exists and must not be read as proof of the current one.
    workspace_diverged: bool = False

    # ---- CODRA evidence reports and central agent lifecycle ----------------
    #: Conversation that initiated this run; its earlier user turns are carried
    #: as context so a follow-up prompt stays in the same development thread.
    conversation_id: str | None = None
    conversation_context: list[str] = Field(default_factory=list)

    reference_report: "ReferenceAnalysisReport | None" = None
    output_report: "OutputAnalysisReport | None" = None
    missing_piece_reports: list["MissingPieceReport"] = Field(default_factory=list)
    agent_tasks: list["AgentTaskRecord"] = Field(default_factory=list)
    corrections: list["CorrectionAssignment"] = Field(default_factory=list)
    report_artifacts: dict[str, str] = Field(default_factory=dict)

    def open_findings(self) -> list[Finding]:
        # "fixing" counts as open: a repair was attempted but not yet re-verified by
        # observation, so it must not be able to satisfy the completion policy.
        return [f for f in self.findings if f.status in ("open", "regressed", "fixing")]

    def latest_comparison(self) -> ComparisonReport | None:
        return self.comparisons[-1] if self.comparisons else None

    def latest_observation(self) -> Observation | None:
        return self.observations[-1] if self.observations else None


class Project(BaseModel):
    id: str = Field(default_factory=lambda: new_id("prj"))
    name: str
    slug: str
    root: str
    description: str = ""
    created_at: float = Field(default_factory=now)
    updated_at: float = Field(default_factory=now)
    last_run_id: str | None = None
    kind: str = "web-static"
    adopted: bool = False      # True when imported from an existing codebase
    # Ownership: the principal that created this project. Resource-level
    # authorization is decided from this, never from id unguessability.
    owner_id: str | None = None
    # Workspace provenance. ``helix_owned`` marks a workspace Helix created and
    # may therefore checkpoint/reset; an adopted workspace is user code and is
    # never hard-reset.
    helix_owned: bool = True


class ConversationMessage(BaseModel):
    """One turn in a project-scoped development conversation."""

    id: str = Field(default_factory=lambda: new_id("msg"))
    role: Literal["user", "assistant"] = "user"
    content: str = ""
    at: float = Field(default_factory=now)
    run_id: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    #: Who wrote this message. Set by the server only: everything posted
    #: through the API is ``client`` (a browser-written note), so a client can
    #: never pass off text as a model or server answer (BUG-035).
    source: Literal["client", "server"] = "client"


class Conversation(BaseModel):
    """A persisted conversation owned by one principal and tied to one project."""

    id: str = Field(default_factory=lambda: new_id("conv"))
    project_id: str
    owner_id: str | None = None
    title: str = "New conversation"
    messages: list[ConversationMessage] = Field(default_factory=list)
    created_at: float = Field(default_factory=now)
    updated_at: float = Field(default_factory=now)


# --------------------------------------------------------------------------- #
# CODRA evidence reports and central agent lifecycle
# --------------------------------------------------------------------------- #
RequirementStatus = Literal["SATISFIED", "PARTIALLY_SATISFIED", "MISSING", "INCORRECT",
                            "UNVERIFIABLE"]
RequirementSource = Literal["explicit", "reference", "inferred", "visual", "behaviour"]
RequirementKind = Literal["component", "layout", "colour", "typography", "asset", "interaction",
                          "functional", "responsive", "content", "quality"]


class AcceptanceCriterion(BaseModel):
    id: str = Field(default_factory=lambda: new_id("ac"))
    requirement_id: str = ""
    description: str
    measurable: bool = True
    metric: str = ""
    target: str = ""
    source: RequirementSource = "inferred"


class RequirementRecord(BaseModel):
    """One tracked requirement with stable identity and traceable evidence."""

    id: str
    description: str
    subject: str = ""
    category: RequirementKind = "component"
    source: RequirementSource = "inferred"
    confidence: float = 0.5
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    mandatory: bool = True
    notes: str = ""


class ReferenceAnalysisReport(BaseModel):
    """Evidence-backed understanding of supplied reference materials."""

    id: str = Field(default_factory=lambda: new_id("rar"))
    run_id: str = ""
    reference_artifact_id: str = ""
    input_details: dict[str, Any] = Field(default_factory=dict)
    analyzer: str = "cv"
    overall_description: str = ""
    structure: dict[str, Any] = Field(default_factory=dict)
    components: list[dict[str, Any]] = Field(default_factory=list)
    layout_measurements: list[dict[str, Any]] = Field(default_factory=list)
    palette: list[str] = Field(default_factory=list)
    accent: str | None = None
    typography: dict[str, Any] = Field(default_factory=dict)
    assets_and_effects: dict[str, Any] = Field(default_factory=dict)
    responsive_observations: list[str] = Field(default_factory=list)
    interaction_requirements: list[RequirementRecord] = Field(default_factory=list)
    functional_requirements: list[RequirementRecord] = Field(default_factory=list)
    explicit_instructions: list[RequirementRecord] = Field(default_factory=list)
    inferred_requirements: list[RequirementRecord] = Field(default_factory=list)
    requirements: list[RequirementRecord] = Field(default_factory=list)
    ambiguities: list[str] = Field(default_factory=list)
    confidence: float = 0.5
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    created_at: float = Field(default_factory=now)

    @staticmethod
    def stable_id(*parts: Any) -> str:
        return stable_id("req", *parts)


class OutputAnalysisReport(BaseModel):
    """What the generated application actually did, measured from a live run."""

    id: str = Field(default_factory=lambda: new_id("oar"))
    run_id: str = ""
    iteration: int = 0
    runtime: dict[str, Any] = Field(default_factory=dict)
    screenshots: list[dict[str, Any]] = Field(default_factory=list)
    viewports: dict[str, Any] = Field(default_factory=dict)
    components: list[dict[str, Any]] = Field(default_factory=list)
    computed_styles: list[dict[str, Any]] = Field(default_factory=list)
    colours: list[str] = Field(default_factory=list)
    typography: dict[str, Any] = Field(default_factory=dict)
    layout_measurements: list[dict[str, Any]] = Field(default_factory=list)
    responsive: list[dict[str, Any]] = Field(default_factory=list)
    interactions: list[dict[str, Any]] = Field(default_factory=list)
    console_errors: list[str] = Field(default_factory=list)
    network_failures: list[str] = Field(default_factory=list)
    accessibility: dict[str, Any] = Field(default_factory=dict)
    tests: dict[str, Any] = Field(default_factory=dict)
    comparison: dict[str, Any] = Field(default_factory=dict)
    failure: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    unverified_properties: list[str] = Field(default_factory=list)
    created_at: float = Field(default_factory=now)


class RequirementAssessment(BaseModel):
    """One requirement's requirement-by-requirement verdict."""

    id: str = Field(default_factory=lambda: new_id("ass"))
    requirement_id: str
    reference_report_id: str = ""
    output_report_id: str = ""
    description: str = ""
    expected: Any = None
    actual: Any = None
    status: RequirementStatus = "UNVERIFIABLE"
    severity: Severity = "major"
    confidence: float = 0.0
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    difference: str = ""
    recommended_correction: str = ""
    recommended_capability: str | None = None
    correction_acceptance: list[str] = Field(default_factory=list)


class MissingPieceReport(BaseModel):
    """Structured comparison of reference, output and original requirements."""

    id: str = Field(default_factory=lambda: new_id("mpr"))
    run_id: str = ""
    iteration: int = 0
    reference_report_id: str = ""
    output_report_id: str = ""
    assessments: list[RequirementAssessment] = Field(default_factory=list)
    summary: dict[str, int] = Field(default_factory=dict)
    unresolved: list[str] = Field(default_factory=list)
    method: str = "deterministic"
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    original_requirement_count: int = 0
    aggregated_requirement_count: int = 0
    aggregated_requirement_ids: dict[str, list[str]] = Field(default_factory=dict)
    created_at: float = Field(default_factory=now)

    def critical_unresolved(self) -> list[RequirementAssessment]:
        return [a for a in self.assessments
                if a.status in ("MISSING", "INCORRECT", "UNVERIFIABLE")
                and a.severity in ("blocker", "major")]


class AgentTaskRecord(BaseModel):
    """Orchestrator-owned lifecycle record for one agent assignment."""

    id: str = Field(default_factory=lambda: new_id("atask"))
    run_id: str = ""
    iteration: int = 0
    plan_task_id: str = ""
    capability: str = ""
    agent: str = ""
    status: str = "pending"
    dependencies: list[str] = Field(default_factory=list)
    attempts: int = 0
    retries: int = 0
    max_attempts: int = 2
    error: str | None = None
    result_summary: str = ""
    started_at: float | None = None
    finished_at: float | None = None
    duration_ms: int = 0
    artifacts: list[str] = Field(default_factory=list)
    reassigned_from: str | None = None


class CorrectionAssignment(BaseModel):
    """A targeted correction dispatched by the Orchestrator."""

    id: str = Field(default_factory=lambda: new_id("corr"))
    run_id: str = ""
    iteration: int = 0
    requirement_id: str = ""
    capability: str = ""
    agent: str = ""
    reason: str = ""
    status: str = "assigned"
    accepted: bool = False
    artifacts: list[str] = Field(default_factory=list)
    created_at: float = Field(default_factory=now)


RunState.model_rebuild()
