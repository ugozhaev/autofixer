"""Plain-text independent code reviewer over unified multi-repo diffs (zero JSON parsing)."""
from pathlib import Path
import re
import tempfile
from typing import Any

from ..core.models import PatchSet, ProjectProfile, ReviewVerdict, Task, VerificationResult
from ..core.summary import language_instruction
from ..llm.executor import AgenticContext
from ..llm.providers import RejectedReply
from ..llm.router import ModelRouter
from ..vcs.workspace import MultiRepoWorkspace

_VERDICT_PREFIX_RE = re.compile(r"^[\s#*`>_-]*(APPROVE|APPROVED|LGTM|REJECT|REJECTED)\b[:\s-]*(.*)$", re.IGNORECASE)


def _parse_review_reply(reply: Any) -> tuple[bool, str, tuple[str, ...]]:
    """Parse plain-text APPROVE/REJECT review response (with backwards-compatible dict support)."""
    if isinstance(reply, dict) and "approved" in reply:
        approved = bool(reply["approved"])
        summary = str(reply.get("summary") or "").strip()
        raw_findings = reply.get("findings") or []
        findings = tuple(str(f).strip() for f in raw_findings if str(f).strip())
        return approved, summary, findings

    text = str(reply.get("text") if isinstance(reply, dict) else reply or "").strip()
    if not text:
        raise ValueError("empty reviewer response")

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    approved: bool | None = None
    body_lines: list[str] = []

    m = _VERDICT_PREFIX_RE.match(lines[0])
    if m:
        approved = m.group(1).upper() in ("APPROVE", "APPROVED", "LGTM")
        tail = m.group(2).strip()
        if tail:
            body_lines.append(tail)
        body_lines.extend(lines[1:])
    else:
        for idx, ln in enumerate(lines):
            m_any = _VERDICT_PREFIX_RE.match(ln)
            if m_any:
                approved = m_any.group(1).upper() in ("APPROVE", "APPROVED", "LGTM")
                tail = m_any.group(2).strip()
                body_lines = lines[:idx] + ([tail] if tail else []) + lines[idx + 1 :]
                break
        if approved is None:
            approved = True
            body_lines = lines

    summary = "\n".join(body_lines).strip() or ("Approved" if approved else "Rejected")
    findings = tuple(
        ln.lstrip("-*• ").strip()
        for ln in body_lines
        if ln.startswith(("-", "*", "•")) and ln.lstrip("-*• ").strip()
    )
    return approved, summary, findings


class IndependentReviewer:
    """Reviews candidate diffs using an independent reviewer model tier with fallback."""

    def __init__(self, router: ModelRouter):
        self.router = router

    def review(
        self,
        *,
        profile: ProjectProfile,
        run_id: str,
        task: Task,
        patch: PatchSet,
        verification: VerificationResult,
        workspace: MultiRepoWorkspace | None = None,
    ) -> ReviewVerdict:
        tiers = self.router.select_reviewer_tiers(profile.models, project_id=profile.id)
        mcp_tools = [
            f"{srv.name}/{tname}"
            for srv in profile.mcp_servers
            for tname in srv.allowed_tools
        ]
        last_error: Exception | None = None
        tier_errors: list[str] = []

        for tier in tiers:
            use_agentic = workspace is not None and tier.provider in ("agy", "dsh")
            parts: list[str] = [
                "You are an independent senior code reviewer.",
                (
                    "The patched multi-repo snapshot is mounted read-only at /workspace/<repo_alias>. "
                    "Inspect callers, neighboring repos, runtime compatibility, and edge cases around the diff. "
                    "ENVIRONMENT & SHELL POLICY: Stay inside /workspace; target runtimes (php/node/composer/etc.) are NOT installed here — "
                    "do NOT search outside /workspace or run env/printenv/curl/wget/ssh or read /run, /etc, /proc, /sys, /root."
                    if use_agentic
                    else "Check correctness, security, runtime compatibility, and cross-repository contracts."
                ),
                "PRAGMATIC APPROVAL RULE: Reply APPROVE whenever the patch is safe, compatible with runtime_hint, and solves the task cleanly. "
                "Reply REJECT ONLY for concrete bugs, regressions, broken contracts, runtime syntax incompatibility, or real security defects. "
                "Do NOT reject for style preferences, theoretical edge cases, or unrelated refactors.",
                language_instruction(profile.autonomy.report_language)
                + "FORMAT: First line MUST be exactly APPROVE or REJECT. Below it, write a concise plain-text summary (and bullet findings if REJECT). No JSON needed.",
                "",
                f"## Task: {task.key} — {task.title}",
                str(task.description or ""),
            ]
            if task.comments:
                parts.append("### Comments")
                parts.extend(f"- {c}" for c in task.comments[:10])
            hints = [
                f"- {alias}: {profile.repos[alias].runtime_hint}"
                for alias in patch.affected_repos
                if alias in profile.repos and profile.repos[alias].runtime_hint
            ]
            if hints:
                parts.append("## Runtime constraints")
                parts.extend(hints)
            if use_agentic and mcp_tools:
                parts.append(f"## Read-only MCP tools: {', '.join(mcp_tools)}")
            parts.append(f"## Offline verification: passed={verification.passed} — {verification.summary}")
            parts.append(f"## Unified diff\n{patch.unified_diff}")
            prompt = "\n".join(parts)

            try:
                if use_agentic and workspace is not None:
                    with tempfile.TemporaryDirectory(prefix=f"autofixer-review-{profile.id}-") as tmp:
                        review_dir = Path(tmp) / "workspace"
                        workspace.export_sanitized_dir(review_dir, overlay=patch.files_by_repo)
                        agentic = AgenticContext(
                            workspace_dir=review_dir,
                            mode="review",
                            mcp_servers=profile.mcp_servers,
                            timeout_s=600,
                        )
                        res, cost = self.router.invoke(
                            project_id=profile.id,
                            run_id=run_id,
                            tier=tier,
                            budget_policy=profile.budgets,
                            prompt=prompt,
                            schema={},
                            agentic=agentic,
                            stage="review",
                        )
                else:
                    res, cost = self.router.invoke(
                        project_id=profile.id,
                        run_id=run_id,
                        tier=tier,
                        budget_policy=profile.budgets,
                        prompt=prompt,
                        schema={},
                        stage="review",
                    )
                approved, summary, findings = _parse_review_reply(res.reply)
            except (OSError, RejectedReply, ValueError) as exc:
                last_error = exc
                tier_errors.append(f"{tier.name}: {str(exc)[:180]}")
                continue

            return ReviewVerdict(
                approved=approved,
                summary=summary,
                findings=findings,
                model=tier.model,
                tokens=res.total_tokens,
                cost_usd=cost,
            )

        assert last_error is not None
        raise OSError(f"all reviewer tiers failed: {'; '.join(tier_errors)}") from last_error
