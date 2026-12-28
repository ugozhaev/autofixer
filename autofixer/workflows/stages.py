"""Plain-text agentic coding stage controller — disk diff is the sole source of truth, zero JSON parsing."""
from pathlib import Path
import tempfile
from typing import Any

from ..core.models import PatchSet, ProjectProfile, Task
from ..core.summary import language_instruction
from ..llm.executor import AgenticContext
from ..llm.providers import RejectedReply
from ..llm.router import ModelRouter
from ..vcs.patch import collect_patch_from_dir, validate_edit_path
from ..vcs.workspace import MultiRepoWorkspace


def is_shell_or_tool_policy_rejection(exc: Exception) -> bool:
    """Return True when a RejectedReply came from the agentic shell/tool policy guard."""
    if not isinstance(exc, RejectedReply):
        return False
    msg = str(exc).lower()
    return (
        "disallowed shell command" in msg
        or "disallowed agentic tool" in msg
        or "disallowed write tool" in msg
    )


def format_shell_policy_feedback(exc: Exception) -> str:
    """Format short guidance if a command touched forbidden container auth/system paths."""
    meta = exc.metadata if isinstance(exc, RejectedReply) and isinstance(exc.metadata, dict) else {}
    cmd = str(meta.get("cmd") or "").strip()
    detail = f"Rejected command `{cmd}`." if cmd else str(exc).strip()
    return f"POLICY REJECTION: {detail} Stay inside /workspace and do not access /run, /etc, /proc, /sys, /root, or network tools (curl/wget/ssh/env)."


class PartialAgenticEditError(OSError):
    """Raised when an agentic edit session fails/times out after saving valid partial edits on disk."""

    def __init__(self, patch: PatchSet, error: str):
        self.patch = patch
        super().__init__(error)


def _format_edit_prompt(
    *,
    profile: ProjectProfile,
    task: Task,
    mcp_tools: list[str],
    history: list[dict[str, Any]],
    seeded_files: list[str],
    conflict_context: dict[str, Any] | None,
) -> str:
    lines: list[str] = [
        "You are a fully autonomous senior software engineer working in /workspace.",
        "Solve the task end-to-end by editing files directly in /workspace. Do NOT ask the human for clarification or defer follow-up work.",
    ]
    if conflict_context:
        lines.append(
            "MERGE CONFLICT RESOLUTION MODE: /workspace already contains the fresh target branch, clean auto-merged files, "
            "and conflicting files with Git markers (<<<<<<< ... ======= ... >>>>>>>). "
            "Resolve every conflict marker so BOTH upstream changes and the original repair fix are preserved cleanly. "
            "Leave ZERO conflict markers."
        )
    elif seeded_files:
        lines.append(
            "PREVIOUS ATTEMPT PROGRESS: /workspace already has your edits from the previous attempt "
            f"({', '.join(seeded_files)}). Keep valid progress and fix only the remaining issues in History below."
        )
    if any("tg_" in t for t in mcp_tools):
        lines.append(
            "CHAT CONTEXT: When the ticket mentions chat messages (#<id>, t.me/... links, or support discussions), "
            "use the Telegram MCP tools (tg_get_messages, tg_get_thread, tg_get_context_around, tg_search_chat) to read the full thread and replies."
        )
    lines.append(
        "If live MCP data is incomplete or a method does not exist, deduce the cause from code, schemas, and tests in /workspace; "
        "if extending a read-only MCP repo inside /workspace helps solve the task, edit it directly in this change. "
        "Follow each repo's runtime_hint strictly. Offline verification runs automatically after you finish."
    )
    lines.append(
        language_instruction(profile.autonomy.report_language)
        + "When edits are saved in /workspace, reply in plain text (no JSON needed): briefly state the root cause and what you changed."
    )
    lines.append("")
    lines.append(f"## Task: {task.key} — {task.title}")
    if task.description:
        lines.append(str(task.description))
    if task.comments:
        lines.append("### Comments")
        for c in task.comments:
            lines.append(f"- {c}")
    lines.append("")
    lines.append("## Repositories in /workspace")
    for alias, repo in sorted(profile.repos.items()):
        hint = f" | runtime: {repo.runtime_hint}" if repo.runtime_hint else ""
        lines.append(f"- /workspace/{alias}{hint}")
    if mcp_tools:
        lines.append(f"## Read-only MCP tools: {', '.join(mcp_tools)}")
    if conflict_context:
        lines.append("## Conflict details")
        for alias, files in sorted((conflict_context.get("conflicting_files") or {}).items()):
            lines.append(f"- Conflicting in {alias}: {', '.join(files)}")
        for alias, diffs in sorted((conflict_context.get("original_branch_diffs") or {}).items()):
            for rel, diff in sorted(diffs.items()):
                lines.append(f"### Original fix diff: {alias}/{rel}\n{diff}")
    if history:
        lines.append("## History from previous attempts")
        for item in history[-6:]:
            parts = [f"attempt {item.get('attempt', '?')} ({item.get('stage', '')})"]
            if item.get("failure"):
                parts.append(str(item["failure"]))
            if item.get("summary"):
                parts.append(str(item["summary"]))
            if item.get("findings"):
                parts.append("Findings: " + "; ".join(str(f) for f in item["findings"]))
            lines.append("- " + " — ".join(parts))
    return "\n".join(lines)


class StageController:
    """Runs isolated agentic coding turns over a multi-repo /workspace copy."""

    def __init__(self, router: ModelRouter):
        self.router = router

    def run_agentic_edit(
        self,
        *,
        profile: ProjectProfile,
        workspace: MultiRepoWorkspace,
        run_id: str,
        task: Task,
        attempt: int = 1,
        history: list[dict[str, Any]] | None = None,
        seed_overlay: dict[str, dict[str, str]] | None = None,
        conflict_context: dict[str, Any] | None = None,
        timeout_s: int = 1200,
    ) -> tuple[PatchSet, int, float, str, dict[str, Any]]:
        """Run an isolated agentic coding session over /workspace and diff edits directly from disk."""
        tier = self.router.select_worker_tier(profile.models, attempt=attempt, project_id=profile.id)
        with tempfile.TemporaryDirectory(prefix=f"autofixer-agent-{profile.id}-") as tmp:
            work_dir = Path(tmp) / "workspace"
            baseline = workspace.export_sanitized_dir(work_dir)
            seeded_files: list[str] = []
            if seed_overlay:
                for alias, rel_map in sorted(seed_overlay.items()):
                    if alias not in profile.repos:
                        continue
                    for rel, content in sorted(rel_map.items()):
                        validate_edit_path(profile.repos[alias], rel)
                        dest = work_dir / alias / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_text(content, encoding="utf-8")
                        seeded_files.append(f"{alias}/{rel}")
            mcp_tools = [
                f"{srv.name}/{tname}"
                for srv in profile.mcp_servers
                for tname in srv.allowed_tools
            ]
            prompt = _format_edit_prompt(
                profile=profile,
                task=task,
                mcp_tools=mcp_tools,
                history=history or [],
                seeded_files=seeded_files,
                conflict_context=conflict_context,
            )
            agentic = AgenticContext(
                workspace_dir=work_dir,
                mode="edit",
                mcp_servers=profile.mcp_servers,
                timeout_s=timeout_s,
            )
            try:
                res, cost = self.router.invoke(
                    project_id=profile.id,
                    run_id=run_id,
                    tier=tier,
                    budget_policy=profile.budgets,
                    prompt=prompt,
                    schema={},
                    agentic=agentic,
                    stage=f"edit_{attempt}",
                )
            except OSError as exc:
                try:
                    partial = collect_patch_from_dir(profile, baseline, work_dir)
                except ValueError:
                    raise exc
                raise PartialAgenticEditError(partial, str(exc)) from exc
            except RejectedReply as exc:
                if is_shell_or_tool_policy_rejection(exc) or "disallowed mcp tool" in str(exc).lower():
                    raise
                # Salvage valid on-disk edits even if provider returned a non-security rejection
                try:
                    patch = collect_patch_from_dir(profile, baseline, work_dir)
                except ValueError:
                    raise exc
                meta = exc.metadata if isinstance(exc.metadata, dict) else {}
                in_tok = int(meta.get("input_tokens", 0))
                out_tok = int(meta.get("output_tokens", 0))
                est_cost = tier.estimate_cost(in_tok, out_tok)
                edited = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
                return (
                    patch,
                    in_tok + out_tok,
                    est_cost,
                    tier.model,
                    {"cause": f"Updated {', '.join(edited[:5])}", "summary": f"Edited {', '.join(edited[:5])}", "edited_files": edited},
                )

            patch = collect_patch_from_dir(profile, baseline, work_dir)
            edited = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
            reply = res.reply if isinstance(res.reply, dict) else {"text": str(res.reply or "")}
            raw_text = str(reply.get("summary") or reply.get("text") or "").strip()
            cause = str(reply.get("cause") or "").strip()
            if not cause:
                first_line = next((ln.strip(" -#*>") for ln in raw_text.splitlines() if ln.strip()), "")
                cause = first_line[:300] if first_line else f"Updated {', '.join(edited[:5])}"
            summary = raw_text or f"Edited {', '.join(edited[:5])}"
            return patch, res.total_tokens, cost, tier.model, {"cause": cause, "summary": summary, "edited_files": edited}
