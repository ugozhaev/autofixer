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
MAX_REVIEWER_SESSION_TURNS = 3


def _parse_review_reply(reply: Any) -> tuple[bool, str, tuple[str, ...]]:
    """Parse plain-text APPROVE/REJECT review response (with backwards-compatible dict support)."""
    if isinstance(reply, dict) and "approved" in reply:
        is_approved = bool(reply["approved"])
        summary = str(reply.get("summary") or "").strip()
        raw_findings = reply.get("findings") or []
        findings = tuple(str(f).strip() for f in raw_findings if str(f).strip())
        return is_approved, summary, findings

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
        session_dir: Path | None = None,
        resume_conversation_id: str = "",
        resume_provider: str = "",
        resume_model: str = "",
        handoff_summary: str = "",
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
                + "FORMAT: First line MUST be exactly APPROVE or REJECT. Below it, write at most 1-3 short plain sentences (if REJECT, 1-4 brief bullet points). No JSON, no essays.",
                "",
                f"## Task: {task.key} — {task.title}",
                str(task.description or ""),
            ]
            if task.comments:
                parts.append("### Comments")
                parts.extend(f"- {c}" for c in task.comments[:10])
            if handoff_summary:
                parts.append("## Context from previous review/session")
                parts.append(handoff_summary.strip())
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
            full_prompt = "\n".join(parts)

            can_resume = bool(
                use_agentic
                and tier.provider == "agy"
                and session_dir is not None
                and resume_conversation_id
                and (not resume_provider or resume_provider == tier.provider)
                and (not resume_model or resume_model == tier.model)
            )
            delta_prompt = (
                "The worker updated the patch for this same ticket. Re-review the updated diff mounted at /workspace/<repo_alias>. "
                "Verify whether your previous findings are resolved and no new regressions were introduced.\n"
                + language_instruction(profile.autonomy.report_language)
                + "FORMAT: First line MUST be exactly APPROVE or REJECT. Below it, max 1-3 short plain sentences.\n\n"
                f"## Offline verification: passed={verification.passed} — {verification.summary}\n"
                f"## Updated unified diff\n{patch.unified_diff}"
            )

            try:
                used_resume = can_resume
                if use_agentic and workspace is not None:
                    if session_dir is not None and tier.provider == "agy":
                        session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        (session_dir / "gemini").mkdir(mode=0o700, parents=True, exist_ok=True)
                        (session_dir / "ctl").mkdir(mode=0o700, parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(prefix=f"autofixer-review-{profile.id}-") as tmp:
                        review_dir = Path(tmp) / "workspace"
                        workspace.export_sanitized_dir(review_dir, overlay=patch.files_by_repo)

                        def _run_review_once(
                            cid: str,
                            ptext: str,
                            _review_dir: Path = review_dir,
                            _tier: Any = tier,
                        ) -> tuple[Any, float]:
                            agentic = AgenticContext(
                                workspace_dir=_review_dir,
                                mode="review",
                                mcp_servers=profile.mcp_servers,
                                timeout_s=600,
                                session_dir=session_dir if (session_dir is not None and _tier.provider == "agy") else None,
                                resume_conversation_id=cid if _tier.provider == "agy" else "",
                                run_id=run_id,
                            )
                            return self.router.invoke(
                                project_id=profile.id,
                                run_id=run_id,
                                tier=_tier,
                                budget_policy=profile.budgets,
                                prompt=ptext,
                                schema={},
                                agentic=agentic,
                                stage="review",
                            )

                        try:
                            res, cost = _run_review_once(resume_conversation_id if can_resume else "", delta_prompt if can_resume else full_prompt)
                        except (OSError, RejectedReply, ValueError):
                            if not can_resume:
                                raise
                            used_resume = False
                            res, cost = _run_review_once("", full_prompt)
                else:
                    used_resume = False
                    res, cost = self.router.invoke(
                        project_id=profile.id,
                        run_id=run_id,
                        tier=tier,
                        budget_policy=profile.budgets,
                        prompt=full_prompt,
                        schema={},
                        stage="review",
                    )
                approved, summary, findings = _parse_review_reply(res.reply)
            except (OSError, RejectedReply, ValueError) as exc:
                last_error = exc
                tier_errors.append(f"{tier.name}: {str(exc)[:180]}")
                continue

            conv_id = str((res.metadata or {}).get("conversation_id") or (resume_conversation_id if used_resume else "") or "").strip()
            return ReviewVerdict(
                approved=approved,
                summary=summary,
                findings=findings,
                model=tier.model,
                tokens=res.total_tokens,
                cost_usd=cost,
                conversation_id=conv_id,
                provider=tier.provider,
                resumed=used_resume,
            )

        assert last_error is not None
        raise OSError(f"all reviewer tiers failed: {'; '.join(tier_errors)}") from last_error
