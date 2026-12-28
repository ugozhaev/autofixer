"""Core immutable domain models for multi-repo projects, tasks, patches, and runs."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

WorkType = Literal["bug", "feature", "chore", "research", "needs_info", "manual"]
ComplexityTier = Literal["low", "medium", "high"]
DeliveryMode = Literal["local_only", "draft_pr"]
AutoMergeMode = Literal["off", "low_risk", "all"]
RunnerKind = Literal["docker", "plugin", "remote"]
ProjectMode = Literal["standard", "self_repair"]
IntakeMode = Literal["auto", "confirm"]
AuditStatus = Literal[
    "still_valid",
    "already_done",
    "partially_done",
    "obsolete",
    "needs_info",
    "needs_approval",
    "skipped_type",
]


@dataclass(frozen=True)
class AutonomyPolicy:
    auto_bugfix: bool = True
    auto_mcp_readonly: bool = False
    approve_features: bool = True
    approve_ambiguous_triage: bool = True
    approve_monitors: bool = False
    report_language: str = ""
    sanitize_tickets: bool = False
    skip_intermediate_approvals: bool = True
    auto_merge: AutoMergeMode = "off"
    auto_merge_max_files: int = 4
    auto_merge_max_lines: int = 200
    require_human_merge_paths: tuple[str, ...] = ()
    allow_auto_merge_self_repair: bool = False


@dataclass(frozen=True)
class DeliveryPolicy:
    mode: DeliveryMode = "local_only"
    provider: str = ""
    remote: str = "origin"
    repo: str = ""
    target_branch: str = ""
    merge_order: int = 0
    endpoint: str = ""
    token_env: str = ""


@dataclass(frozen=True)
class RepoConfig:
    alias: str
    path: Path
    base: str = "main"
    read_paths: tuple[str, ...] = ("**",)
    edit_paths: tuple[str, ...] = ()
    forbidden_paths: tuple[str, ...] = (".git/**", ".env*", "secrets/**")
    max_file_bytes: int = 262144
    max_changed_files: int = 6
    candidate_image: str = "python:3.13-bookworm"
    verify_commands: tuple[str, ...] = ()
    repro_command: str = ""
    runtime_hint: str = ""
    delivery: DeliveryPolicy = field(default_factory=DeliveryPolicy)


@dataclass(frozen=True)
class CrossRepoConfig:
    merge_order: tuple[str, ...] = ()
    integration_command: str = ""
    candidate_image: str = "python:3.13-bookworm"


@dataclass(frozen=True)
class RunnerConfig:
    kind: RunnerKind = "docker"
    plugin_path: str = ""
    plugin_symbol: str = "create_runner"
    remote_url: str = ""
    remote_token_env: str = ""
    timeout_s: int = 120


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    url: str
    auth_env: str = ""
    auth_json_path: str = ""
    auth_json_field: str = "access_token"
    allowed_tools: tuple[str, ...] = ()
    timeout_s: int = 30


@dataclass(frozen=True)
class ModelPolicy:
    worker: str = ""
    low: str = "fast-default"
    medium: str = "balanced-default"
    high: str = "strong-default"
    planner: str = ""
    reviewer: str = "strong-reviewer"
    reviewer_fallback: tuple[str, ...] = ()
    fast: str = ""
    triage: str = "fast-default"
    triage_escalation: tuple[str, ...] = ()
    escalation: bool = True
    max_attempts: int = 3
    agentic_executor: bool = False
    agentic_reviewer: bool = False
    investigate_first: bool = False
    plan_review: bool = False
    auth_paths: tuple[tuple[str, str], ...] = ()
    explicit_fields: tuple[str, ...] = ()

    def auth_path_for(self, *, provider: str, tier_name: str = "") -> str:
        """Resolve per-project auth path override (tier name takes precedence over provider name)."""
        if not self.auth_paths:
            return ""
        mapping = dict(self.auth_paths)
        if tier_name and tier_name in mapping:
            return mapping[tier_name]
        if provider and provider in mapping:
            return mapping[provider]
        return ""


@dataclass(frozen=True)
class BudgetPolicy:
    max_tokens_per_task: int = 200_000
    max_cost_usd_per_task: float = 5.0
    daily_tokens: int = 2_000_000
    daily_cost_usd: float = 40.0


@dataclass(frozen=True)
class BacklogPolicy:
    audit_required: bool = True
    stale_after_days: int = 14
    daily_backlog_limit: int = 3
    daily_backlog_cost_usd: float = 5.0
    skip_task_types: tuple[str, ...] = ("Epic",)
    risk_paths: tuple[str, ...] = ("**/migrations/**", "**/auth/**", "**/billing/**", "**/infra/**")


@dataclass(frozen=True)
class SprintPolicy:
    use_active_sprint: bool = False
    refill_enabled: bool = False
    min_active_tasks: int = 5
    max_active_tasks: int = 10
    stalled_hours: int = 24
    digest_chat_id: str = ""


@dataclass(frozen=True)
class SprintInfo:
    id: str
    name: str
    status: str
    start_day: str = ""
    end_day: str = ""
    todo_count: int = 0
    in_progress_count: int = 0
    done_count: int = 0
    total_count: int = 0


@dataclass(frozen=True)
class TrackerConfig:
    board_id: str
    type: str
    endpoint: str = ""
    repo: str = ""
    project: str = ""
    team: str = ""
    labels: tuple[str, ...] = ()
    task_types: tuple[str, ...] = ()
    todo: str = "TO DO"
    progress: str = "IN PROGRESS"
    review: str = "CODE REVIEW"
    rework: str = "REWORK"
    done: str = "DONE"
    approval: str = ""
    poll_interval_s: int = 60
    token_env: str = ""
    shared_board: bool = False


@dataclass(frozen=True)
class MonitorConfig:
    name: str
    source: str
    path: str = ""
    query: str = ""
    pattern: str = "ERROR|Exception|Traceback|FATAL"
    endpoint: str = ""
    token_env: str = ""
    interval_s: int = 60
    dedup_cooldown_s: int = 3600
    storm_limit_per_hour: int = 10
    intake_mode: IntakeMode = "confirm"


@dataclass(frozen=True)
class ProjectProfile:
    id: str
    repos: dict[str, RepoConfig]
    tracker: TrackerConfig
    mode: ProjectMode = "standard"
    max_concurrency: int = 1
    autonomy: AutonomyPolicy = field(default_factory=AutonomyPolicy)
    cross_repo: CrossRepoConfig = field(default_factory=CrossRepoConfig)
    runner: RunnerConfig = field(default_factory=RunnerConfig)
    models: ModelPolicy = field(default_factory=ModelPolicy)
    budgets: BudgetPolicy = field(default_factory=BudgetPolicy)
    backlog: BacklogPolicy = field(default_factory=BacklogPolicy)
    sprint: SprintPolicy = field(default_factory=SprintPolicy)
    monitors: tuple[MonitorConfig, ...] = ()
    mcp_servers: tuple[McpServerConfig, ...] = ()
    source_path: Path | None = None


@dataclass(frozen=True)
class Task:
    board_id: str
    key: str
    version: int
    title: str
    description: str
    status: str
    labels: tuple[str, ...] = ()
    task_type: str = "Bug"
    assignee: str = ""
    url: str = ""
    created_at: str = ""
    updated_at: str = ""
    sprint_id: str = ""
    comments: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FileEdit:
    repo: str
    path: str
    old: str
    new: str


@dataclass(frozen=True)
class PatchSet:
    files_by_repo: dict[str, dict[str, str]]
    unified_diff: str = ""
    repro_files_by_repo: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def affected_repos(self) -> tuple[str, ...]:
        return tuple(sorted(self.files_by_repo))


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    repro_failed_before: bool = False
    repro_passed_after: bool = False
    regression_passed: bool = False
    cross_repo_passed: bool = True
    summary: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReviewVerdict:
    approved: bool
    summary: str
    findings: tuple[str, ...] = ()
    model: str = ""
    tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True)
class TriageDecision:
    project_id: str
    work_type: WorkType
    complexity: ComplexityTier
    confidence: float
    rationale: str = ""
    needs_confirmation: bool = False


@dataclass(frozen=True)
class AuditVerdict:
    status: AuditStatus
    confidence: float
    rationale: str = ""
    evidence_commits: tuple[str, ...] = ()
    evidence_paths: tuple[str, ...] = ()
    remaining_scope: str = ""
    recommended_complexity: ComplexityTier = "low"
    tokens: int = 0
    cost_usd: float = 0.0


@dataclass(frozen=True)
class ErrorEvent:
    source: str
    service: str
    error_type: str
    message: str
    stacktrace: str
    fingerprint: str
    occurred_at: str
    count: int = 1
