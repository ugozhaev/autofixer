"""Core immutable domain models for multi-repo projects, tasks, patches, and runs."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

WorkType = Literal["bug", "feature", "chore", "research", "needs_info", "manual"]
ComplexityTier = Literal["low", "medium", "high"]
DeliveryMode = Literal["local_only", "draft_pr"]
AutoMergeMode = Literal["off", "safe", "all"]
RunnerKind = Literal["docker"]
ProjectMode = Literal["standard", "self_repair"]

PIPELINE_STAGES: tuple[tuple[str, str], ...] = (
    ("unlabeled", "Не размечено"),
    ("deferred", "Отложено"),
    ("ready", "В очереди"),
    ("in_progress", "В работе"),
    ("in_review", "На ревью"),
    ("fixing", "На исправлении"),
    ("ready_to_merge", "На мердже"),
    ("done", "Готово"),
    ("needs_attention", "Требует внимания"),
)
PIPELINE_STAGE_LABELS: dict[str, str] = dict(PIPELINE_STAGES)
QUEUE_COLUMN_NAMES: frozenset[str] = frozenset({"Не размечено", "В очереди", "TO DO"})


@dataclass(frozen=True)
class AutonomyPolicy:
    auto_merge: AutoMergeMode = "off"
    require_human_merge_paths: tuple[str, ...] = ()
    forbidden_topics: tuple[str, ...] = ()
    stage_verify_cmd: str = ""
    stage_verify_timeout_s: int = 300
    post_merge_check_cmd: str = ""
    post_merge_check_delays_min: tuple[int, ...] = (15, 60)
    auto_revert_on_post_merge_failure: bool = True
    quiet_auto_merge_notifications: bool = False
    report_language: str = ""
    ui_path_patterns: tuple[str, ...] = ()
    ui_stage_verify_cmd: str = ""
    ui_post_merge_cmd: str = ""
    ui_verify_timeout_s: int = 180
    ui_post_merge_delay_min: int = 10
    ui_post_merge_always: bool = False
    ui_post_merge_hard_gate: bool = False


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
    forbidden_paths: tuple[str, ...] = (".git/**", ".env*", "secrets/**")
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
    worker_fallback: tuple[str, ...] = ()
    reviewer: str = ""
    reviewer_fallback: tuple[str, ...] = ()
    fast: str = ""
    max_attempts: int = 3
    auth_paths: tuple[tuple[str, str], ...] = ()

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
    stale_after_days: int = 14
    skip_task_types: tuple[str, ...] = ("Epic",)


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
    create_team: str = ""
    assignee: str = ""
    labels: tuple[str, ...] = ()
    task_types: tuple[str, ...] = ()
    todo: str = "TO DO"
    progress: str = "IN PROGRESS"
    review: str = "CODE REVIEW"
    rework: str = "REWORK"
    done: str = "DONE"
    poll_interval_s: int = 60
    token_env: str = ""


@dataclass(frozen=True)
class ProjectProfile:
    id: str
    repos: dict[str, RepoConfig]
    tracker: TrackerConfig
    trackers: tuple[TrackerConfig, ...] = ()
    mode: ProjectMode = "standard"
    max_concurrency: int = 1
    autonomy: AutonomyPolicy = field(default_factory=AutonomyPolicy)
    cross_repo: CrossRepoConfig = field(default_factory=CrossRepoConfig)
    runner: RunnerConfig = field(default_factory=RunnerConfig)
    models: ModelPolicy = field(default_factory=ModelPolicy)
    budgets: BudgetPolicy = field(default_factory=BudgetPolicy)
    backlog: BacklogPolicy = field(default_factory=BacklogPolicy)
    sprint: SprintPolicy = field(default_factory=SprintPolicy)
    mcp_servers: tuple[McpServerConfig, ...] = ()
    instructions: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    source_path: Path | None = None

    @property
    def all_trackers(self) -> tuple[TrackerConfig, ...]:
        if self.trackers:
            return self.trackers
        return (self.tracker,)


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
    team: str = ""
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
    conversation_id: str = ""
    provider: str = ""
    resumed: bool = False


@dataclass(frozen=True)
class TriageDecision:
    project_id: str
    work_type: WorkType
    complexity: ComplexityTier
    confidence: float
    rationale: str = ""
    needs_confirmation: bool = False
    skip: bool = False
