"""Plain-text ticket formalizer: converts raw messages into title + description (zero JSON)."""
from dataclasses import dataclass
from typing import Any

from ..core.models import BudgetPolicy, ModelPolicy, ProjectProfile
from ..llm.router import ModelRouter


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
        clean = raw_text.strip()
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

        prompt = (
            f"Convert this message for project {profile.id} (repos: {', '.join(sorted(profile.repos))}) into a clear issue ticket.\n"
            "Reply in plain text:\n"
            "TITLE: <short ticket title>\n"
            "TYPE: bug|feature|chore\n"
            "---\n"
            "<clear description>\n\n"
            f"Message:\n{clean}\n"
        )

        def parse(res: Any, _cost: float) -> tuple[bool, DraftTicket]:
            reply = res.reply
            if isinstance(reply, dict) and "title" in reply and "description" in reply:
                title = str(reply["title"]).strip()[:160]
                desc = str(reply["description"]).strip()
                wt = str(reply.get("work_type") or "bug").strip().lower()
                labels = tuple(str(x) for x in reply.get("labels", [])) or profile.tracker.labels
                return True, DraftTicket(title=title, description=desc, work_type=wt, labels=labels, project_id=profile.id)

            text = str(reply.get("text") if isinstance(reply, dict) else reply or "").strip()
            if not text:
                raise ValueError("formalizer returned empty response")
            title = ""
            work_type = "bug"
            desc_lines: list[str] = []
            in_desc = False
            for ln in text.splitlines():
                stripped = ln.strip()
                if not in_desc:
                    if stripped == "---":
                        in_desc = True
                        continue
                    low = stripped.lower()
                    if low.startswith("title:"):
                        title = stripped.split(":", 1)[1].strip()[:160]
                        continue
                    if low.startswith("type:"):
                        cand = stripped.split(":", 1)[1].strip().lower()
                        if cand in ("bug", "feature", "chore"):
                            work_type = cand
                        continue
                desc_lines.append(ln)
            description = "\n".join(desc_lines).strip() or clean
            if not title:
                title = next((ln.strip()[:160] for ln in description.splitlines() if ln.strip()), clean[:100])
            return True, DraftTicket(
                title=title,
                description=description,
                work_type=work_type,
                labels=profile.tracker.labels,
                project_id=profile.id,
            )

        return self.router.invoke_triage(
            policy=model_policy or profile.models,
            project_id=profile.id,
            run_id=run_id,
            budget_policy=budget_policy or profile.budgets,
            prompt=prompt,
            schema={},
            parse=parse,
            allow_project_paused=True,
        )
