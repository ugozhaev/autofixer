"""Plain-text task classification: shared-board project routing and intake intent (zero JSON/context-hash)."""
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..core.models import BudgetPolicy, ComplexityTier, ModelPolicy, ProjectProfile, Task, TriageDecision, WorkType
from ..llm.router import ModelRouter

VALID_WORK_TYPES: tuple[WorkType, ...] = ("bug", "feature", "chore", "research", "needs_info", "manual")
VALID_COMPLEXITIES: tuple[ComplexityTier, ...] = ("low", "medium", "high")
IntakeIntent = Literal["ticket", "idea", "ambiguous"]
VALID_INTENTS: tuple[IntakeIntent, ...] = ("ticket", "idea", "ambiguous")


@dataclass(frozen=True)
class IntakeClassification:
    intent: IntakeIntent
    project_id: str
    work_type: WorkType
    complexity: ComplexityTier
    confidence: float
    rationale: str
    ambiguous: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "project_id": self.project_id,
            "work_type": self.work_type,
            "complexity": self.complexity,
            "confidence": self.confidence,
            "rationale": self.rationale,
            "ambiguous": self.ambiguous,
        }


def _read_repo_summary(repo_path: Path) -> str:
    """Return a brief README excerpt (<= 220 chars) for routing context, or empty string."""
    try:
        root = repo_path.resolve()
        if not root.is_dir():
            return ""
        for name in ("README.md", "README.rst", "README.txt", "readme.md"):
            candidate = root / name
            if not candidate.is_file() or candidate.is_symlink():
                continue
            raw = candidate.read_bytes()[:4096].decode("utf-8", errors="ignore")
            lines = [ln.strip().lstrip("#").strip() for ln in raw.splitlines() if ln.strip()]
            return " — ".join(lines[:3])[:220]
    except OSError:
        return ""
    return ""


def _format_projects_text(candidate_profiles: list[ProjectProfile]) -> str:
    lines: list[str] = []
    for p in candidate_profiles:
        repo_bits: list[str] = []
        for alias in sorted(p.repos):
            summary = _read_repo_summary(p.repos[alias].path)
            repo_bits.append(f"{alias} ({summary})" if summary else alias)
        mode = f" mode={p.mode}" if p.mode != "standard" else ""
        lines.append(f"- {p.id}{mode}: {', '.join(repo_bits)}")
    return "\n".join(lines)


def _parse_kv_text(reply: Any) -> dict[str, str]:
    """Parse simple `key: value` plain-text lines (or pass through dict fields)."""
    if isinstance(reply, dict) and set(reply.keys()) != {"text"}:
        return {str(k).lower(): str(v) for k, v in reply.items()}
    text = str(reply.get("text") if isinstance(reply, dict) else reply or "").strip()
    out: dict[str, str] = {"_raw": text}
    for ln in text.splitlines():
        clean = ln.strip().lstrip("-* ").strip()
        if ":" in clean:
            k, v = clean.split(":", 1)
            key = k.strip().lower().strip("*`")
            val = v.strip().strip("*`")
            if key and key not in out:
                out[key] = val
    return out


def _parse_float(raw: str, default: float = 0.85) -> float:
    try:
        val = float(str(raw).strip().rstrip("%"))
        return val / 100.0 if val > 1.0 else max(0.0, min(1.0, val))
    except (TypeError, ValueError):
        return default


class TaskClassifier:
    """Classifies tasks across shared boards and intake requests using plain-text LLM replies."""

    def __init__(self, router: ModelRouter, *, confidence_threshold: float = 0.75):
        self.router = router
        self.confidence_threshold = confidence_threshold

    def classify(
        self,
        task: Task,
        candidate_profiles: list[ProjectProfile],
        *,
        run_id: str,
        model_policy: ModelPolicy | None = None,
        budget_policy: BudgetPolicy | None = None,
    ) -> TriageDecision:
        if not candidate_profiles:
            raise ValueError("at least one candidate project profile is required")
        policy = model_policy or candidate_profiles[0].models
        budgets = budget_policy or candidate_profiles[0].budgets
        valid_ids = {p.id for p in candidate_profiles}

        prompt = (
            "Choose which project_id should handle this task, or `skip` if it is NOT a coding/software task for any listed project "
            "(for example: meetings, demos, acceptance reviews, organizational chores, or unrelated repositories).\n"
            "Never skip a real bug, feature, or code task just because the ticket is brief — the coding agent can inspect the codebase itself.\n"
            "Reply in plain text with these lines:\n"
            "project: <project_id or skip>\n"
            "type: bug|feature|chore|research|manual\n"
            "confidence: <0.0..1.0>\n"
            "reason: <one short sentence>\n\n"
            f"Projects:\n{_format_projects_text(candidate_profiles)}\n\n"
            f"Task {task.key}: {task.title}\n"
            f"{task.description}\n"
        )

        def parse(res: Any, _cost: float) -> tuple[bool, TriageDecision]:
            kv = _parse_kv_text(res.reply)
            raw_project = (kv.get("project") or kv.get("project_id") or "").strip()
            confidence = _parse_float(kv.get("confidence", ""), default=0.85)
            rationale = (kv.get("reason") or kv.get("rationale") or "").strip()
            if raw_project.lower() in ("skip", "none", "ignore", "null", "-"):
                raw_skip_wt = (kv.get("type") or kv.get("work_type") or "").strip().lower()
                skip_wt: WorkType = (
                    raw_skip_wt  # type: ignore[assignment]
                    if raw_skip_wt in ("research", "manual", "chore", "feature")
                    else "manual"
                )
                return True, TriageDecision(
                    project_id="",
                    work_type=skip_wt,
                    complexity="low",
                    confidence=confidence,
                    rationale=rationale or "skipped by model",
                    needs_confirmation=False,
                    skip=True,
                )
            chosen_project = raw_project
            if chosen_project not in valid_ids:
                alias_owners: dict[str, set[str]] = {}
                for p in candidate_profiles:
                    for alias in p.repos:
                        alias_owners.setdefault(alias.lower(), set()).add(p.id)
                owners = alias_owners.get(raw_project.lower(), set())
                if len(owners) == 1:
                    chosen_project = next(iter(owners))
            if chosen_project not in valid_ids:
                raw_low = kv.get("_raw", "").lower()
                chosen_project = next((p.id for p in candidate_profiles if p.id.lower() in raw_low), "")
            raw_wt = (kv.get("type") or kv.get("work_type") or "bug").strip().lower()
            work_type: WorkType = raw_wt if raw_wt in ("bug", "feature", "chore") else "bug"  # type: ignore[assignment]
            raw_cx = (kv.get("complexity") or "low").strip().lower()
            complexity: ComplexityTier = raw_cx if raw_cx in VALID_COMPLEXITIES else "low"  # type: ignore[assignment]
            ambiguous = chosen_project not in valid_ids or confidence < self.confidence_threshold
            if chosen_project not in valid_ids:
                chosen_project = candidate_profiles[0].id if len(candidate_profiles) == 1 else ""
            decision = TriageDecision(
                project_id=chosen_project,
                work_type=work_type,
                complexity=complexity,
                confidence=confidence,
                rationale=rationale,
                needs_confirmation=ambiguous,
                skip=False,
            )
            return (not ambiguous), decision

        return self.router.invoke_triage(
            policy=policy,
            project_id=candidate_profiles[0].id,
            run_id=run_id,
            budget_policy=budgets,
            prompt=prompt,
            schema={},
            parse=parse,
            allow_project_paused=True,
        )

    def classify_intake(
        self,
        raw_text: str,
        candidate_profiles: list[ProjectProfile],
        *,
        run_id: str,
        auto_intent: bool = True,
        model_policy: ModelPolicy | None = None,
        budget_policy: BudgetPolicy | None = None,
    ) -> IntakeClassification:
        if not candidate_profiles:
            raise ValueError("at least one candidate project profile is required")
        clean = raw_text.strip()
        if not clean:
            raise ValueError("intake text cannot be empty")

        policy = model_policy or candidate_profiles[0].models
        budgets = budget_policy or candidate_profiles[0].budgets
        want_ru = any(p.autonomy.report_language == "ru" for p in candidate_profiles)
        lang_hint = "Write reason concisely in Russian." if want_ru else ""
        intent_hint = (
            "Choose intent=ticket for concrete bugs or actionable tasks; intent=idea for rough ideas; intent=ambiguous if unclear."
            if auto_intent
            else "The operator requested a board ticket: choose intent=ticket if the project is clear, else intent=ambiguous."
        )
        prompt = (
            "Analyze the incoming message and pick intent and project. "
            "Note: projects with mode=self_repair are for the automation platform itself, not product apps. "
            f"{intent_hint} {lang_hint}\n"
            "Reply in plain text with these lines:\n"
            "intent: ticket|idea|ambiguous\n"
            "project: <project_id or none>\n"
            "type: bug|feature|chore\n"
            "confidence: <0.0..1.0>\n"
            "reason: <one short sentence>\n\n"
            f"Projects:\n{_format_projects_text(candidate_profiles)}\n\n"
            f"Message:\n{clean}\n"
        )
        valid_ids = {p.id for p in candidate_profiles}

        def parse(res: Any, _cost: float) -> tuple[bool, IntakeClassification]:
            kv = _parse_kv_text(res.reply)
            raw_intent = (kv.get("intent") or "ambiguous").strip().lower()
            intent: IntakeIntent = raw_intent if raw_intent in VALID_INTENTS else "ambiguous"  # type: ignore[assignment]
            chosen_project = (kv.get("project") or kv.get("project_id") or "").strip()
            if chosen_project.lower() in ("none", "null", "-", ""):
                chosen_project = ""
            if chosen_project not in valid_ids:
                chosen_project = ""
            confidence = _parse_float(kv.get("confidence", ""), default=0.85)
            raw_wt = (kv.get("type") or kv.get("work_type") or "bug").strip().lower()
            work_type: WorkType = raw_wt if raw_wt in ("bug", "feature", "chore") else "bug"  # type: ignore[assignment]
            raw_cx = (kv.get("complexity") or "low").strip().lower()
            complexity: ComplexityTier = raw_cx if raw_cx in VALID_COMPLEXITIES else "low"  # type: ignore[assignment]
            rationale = (kv.get("reason") or kv.get("rationale") or "").strip()

            if auto_intent and intent == "idea" and confidence >= self.confidence_threshold:
                ambiguous = False
            elif intent == "ticket" and confidence >= self.confidence_threshold and chosen_project in valid_ids:
                ambiguous = False
            else:
                ambiguous = True
                if not auto_intent and intent == "idea":
                    intent = "ambiguous"

            decision = IntakeClassification(
                intent=intent,
                project_id=chosen_project,
                work_type=work_type,
                complexity=complexity,
                confidence=confidence,
                rationale=rationale,
                ambiguous=ambiguous,
            )
            return (not ambiguous), decision

        return self.router.invoke_triage(
            policy=policy,
            project_id=candidate_profiles[0].id,
            run_id=run_id,
            budget_policy=budgets,
            prompt=prompt,
            schema={},
            parse=parse,
            allow_project_paused=True,
        )
