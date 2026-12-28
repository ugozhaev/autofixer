"""Formalizes raw messenger messages into structured board tickets."""
from dataclasses import dataclass
import json
from typing import Any

from ..core.json_utils import digest
from ..core.models import BudgetPolicy, ModelPolicy, ProjectProfile
from ..core.security import redact_text
from ..llm.router import ModelRouter

FORMALIZE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["context", "title", "description", "work_type", "labels"],
    "properties": {
        "context": {"type": "string"},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "work_type": {"type": "string", "enum": ["bug", "feature", "chore", "research"]},
        "labels": {"type": "array", "items": {"type": "string"}},
    },
}


@dataclass(frozen=True)
class DraftTicket:
    title: str
    description: str
    work_type: str
    labels: tuple[str, ...]
    project_id: str


class TicketFormalizer:
    def __init__(self, router: ModelRouter | None = None):
        self.router = router

    def from_message(
        self,
        profile: ProjectProfile,
        raw_text: str,
        *,
        run_id: str,
        model_policy: ModelPolicy | None = None,
        budget_policy: BudgetPolicy | None = None,
    ) -> DraftTicket:
        clean = redact_text(raw_text.strip())
        if not clean:
            raise ValueError("cannot formalize empty message")
        if self.router is None:
            first_line = clean.splitlines()[0][:100]
            return DraftTicket(
                title=first_line,
                description=clean,
                work_type="feature",
                labels=profile.tracker.labels,
                project_id=profile.id,
            )

        body = {"project_id": profile.id, "repos": sorted(profile.repos), "message": clean}
        ctx = digest(body)
        body["context"] = ctx
        prompt = (
            "Convert this operator message into a clear, structured issue ticket (title, description, "
            "work_type, labels). Never invent credentials or secrets. Echo context.\nDATA\n"
            + json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
        )

        def parse(res: Any, _cost: float) -> tuple[bool, DraftTicket]:
            reply = res.reply
            if reply.get("context") != ctx:
                raise ValueError("stale formalizer context hash")
            title = redact_text(str(reply["title"])).strip()[:160]
            description = redact_text(str(reply["description"])).strip()
            if not title or not description:
                raise ValueError("formalizer returned empty title or description")
            return True, DraftTicket(
                title=title,
                description=description,
                work_type=str(reply["work_type"]),
                labels=tuple(str(x) for x in reply.get("labels", [])) or profile.tracker.labels,
                project_id=profile.id,
            )

        return self.router.invoke_triage(
            policy=model_policy or profile.models,
            project_id=profile.id,
            run_id=run_id,
            budget_policy=budget_policy or profile.budgets,
            prompt=prompt,
            schema=FORMALIZE_SCHEMA,
            parse=parse,
            allow_project_paused=True,
        )
