"""Agentic coding stage controller with diff-first edit salvage and checkpoint recovery."""
import json
from pathlib import Path
import tempfile
from typing import Any

from ..core.json_utils import digest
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
    """Format actionable replanning guidance after a disallowed shell command or tool rejection."""
    meta = exc.metadata if isinstance(exc, RejectedReply) and isinstance(exc.metadata, dict) else {}
    cmd = str(meta.get("cmd") or "").strip()
    reason = str(meta.get("policy_reason") or "").strip()
    if cmd and reason:
        detail = f"Rejected command `{cmd}` ({reason})."
    elif cmd:
        detail = f"Rejected command `{cmd}`."
    else:
        detail = str(exc).strip()
    return (
        f"POLICY REJECTION: {detail} "
        "Replan and continue using ONLY read_file and safe read-only shell commands "
        "(ls, find, grep, rg, cat, head, tail, wc, sort, cut, echo, sed -n, awk, file, stat) "
        "scoped inside /workspace — do NOT use mutating/network/interpreter commands, "
        "non-/dev/null output redirections, or forbidden system paths (/run, /etc, /proc, /sys, /root)."
    )


class MissingMcpCapabilitiesError(Exception):
    """Raised when the agentic executor reports missing read-only MCP capabilities and makes no edits."""

    def __init__(
        self,
        capabilities: list[str],
        summary: str,
        tokens: int,
        cost_usd: float,
        model: str,
    ):
        self.capabilities = tuple(capabilities)
        self.summary = summary
        self.tokens = tokens
        self.cost_usd = cost_usd
        self.model = model
        super().__init__(f"Missing read-only MCP capabilities: {', '.join(capabilities)}")


class PartialAgenticEditError(OSError):
    """Raised when an agentic edit session fails/times out after saving valid partial edits on disk."""

    def __init__(self, patch: PatchSet, error: str):
        self.patch = patch
        super().__init__(error)


AGENTIC_EDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["context", "cause", "summary", "edited_files", "missing_mcp_capabilities"],
    "properties": {
        "context": {"type": "string"},
        "cause": {"type": "string"},
        "summary": {"type": "string"},
        "edited_files": {"type": "array", "items": {"type": "string"}},
        "missing_mcp_capabilities": {"type": "array", "items": {"type": "string"}},
    },
}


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
        """Run an isolated agentic coding session over a sanitized multi-repo copy and diff edits on the host."""
        tier = self.router.select_worker_tier(profile.models, project_id=profile.id)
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
            body: dict[str, Any] = {
                "task": {
                    "key": task.key,
                    "title": str(task.title),
                    "description": str(task.description),
                    "comments": [str(c) for c in task.comments],
                },
                "repos": {
                    alias: {
                        "path_in_workspace": f"/workspace/{alias}",
                        "edit_paths": list(repo.edit_paths),
                        "forbidden_paths": list(repo.forbidden_paths),
                        "max_changed_files": repo.max_changed_files,
                        **({"runtime_hint": repo.runtime_hint} if repo.runtime_hint else {}),
                    }
                    for alias, repo in sorted(profile.repos.items())
                },
                "read_only_mcp_tools": mcp_tools,
                "history": history or [],
            }
            if seeded_files:
                body["previous_attempt_files_in_workspace"] = seeded_files
            if conflict_context:
                body["conflict_resolution"] = conflict_context
            ctx = digest(body)
            body["context"] = ctx
            carry_note = (
                "MERGE CONFLICT RESOLUTION MODE: /workspace is ALREADY pre-seeded with the fresh target branch plus all cleanly auto-merged files "
                "from the existing PR branch (conflict_resolution.clean_files) and the conflicting files containing Git markers "
                "(<<<<<<< ... ======= ... >>>>>>>) listed in conflict_resolution.conflicting_files. "
                "Your ONLY job is to resolve every conflict marker in conflict_resolution.conflicting_files so that BOTH the newly merged upstream "
                "changes on the target branch AND our original repair fix (shown in conflict_resolution.original_branch_diffs) are preserved cleanly. "
                "Do NOT re-investigate unrelated files, do NOT undo clean_files, and leave ZERO conflict markers (<<<<<<<, =======, >>>>>>>). "
                if conflict_context
                else (
                    "PREVIOUS ATTEMPT PROGRESS: /workspace ALREADY contains the candidate edits from the previous attempt "
                    "(listed in previous_attempt_files_in_workspace). Keep valid progress and fix only the remaining issues reported in history. "
                    if seeded_files
                    else ""
                )
            )
            prompt = (
                "You are an autonomous software engineer working inside a sanitized multi-repo source copy at /workspace "
                "(there is no .git directory in /workspace — NEVER run git, tests, linters, builds, npm, vitest, php, or python commands; "
                "offline build/lint/test verification runs automatically in a separate container after you return JSON). "
                + carry_note
                + "Investigate the task using file search/read tools and the listed read-only MCP tools. "
                "DATA ACCESS RULE: Read any live/production task, user, or database data EXCLUSIVELY via the listed read-only MCP tools "
                "(never scan runtime data directories, never attempt direct DB/SSH/HTTP access). "
                "If a needed read-only MCP capability is missing, record it in missing_mcp_capabilities instead of guessing; "
                "if the repository set includes the MCP server repo, only edit it when explicitly required by the task. "
                "Make minimal, clean, backwards-compatible edits ONLY inside each repo's allowed edit_paths "
                "(never touch forbidden_paths, never delete files, never add secrets). "
                "Strictly follow each repository's runtime_hint language/version constraints (never use syntax or standard library functions unsupported by that runtime). "
                + language_instruction(profile.autonomy.report_language)
                + "When edits are saved on disk in /workspace, echo context and return JSON matching schema.\nDATA\n"
                + json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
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
                    schema=AGENTIC_EDIT_SCHEMA,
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
                err_text = str(exc).lower()
                hard_security_markers = (
                    "disallowed agentic tool",
                    "disallowed mcp tool",
                    "disallowed shell command",
                    "disallowed write tool",
                    "disallowed tool event",
                    "disallowed subagent",
                )
                if not any(marker in err_text for marker in hard_security_markers):
                    # Diff-first salvage: valid on-disk edits in /workspace are the source of truth
                    # even when the final stdout JSON was malformed, truncated, empty, or had extra keys.
                    try:
                        patch = collect_patch_from_dir(profile, baseline, work_dir)
                    except ValueError:
                        raise exc
                    meta = exc.metadata if isinstance(exc.metadata, dict) else {}
                    in_tok = int(meta.get("input_tokens", 0))
                    out_tok = int(meta.get("output_tokens", 0))
                    est_cost = tier.estimate_cost(in_tok, out_tok)
                    edited = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
                    cause_text = f"Updated {', '.join(edited[:5])}"
                    summary_text = f"Applied workspace edits to {len(edited)} file(s): {', '.join(edited[:5])}"
                    try:
                        diff_summary_schema = {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["cause", "summary"],
                            "properties": {
                                "cause": {"type": "string", "minLength": 1},
                                "summary": {"type": "string", "minLength": 1},
                            },
                        }
                        synth_prompt = (
                            "Summarize the root cause and code change concisely from this task and diff. "
                            + language_instruction(profile.autonomy.report_language)
                            + "Return JSON with keys cause and summary.\nDATA\n"
                            + json.dumps(
                                {
                                    "task_title": str(task.title)[:300],
                                    "edited_files": edited,
                                    "diff": (patch.unified_diff or "")[:6000],
                                },
                                ensure_ascii=False,
                            )
                        )
                        synth = self.router.invoke_triage(
                            policy=profile.models,
                            project_id=profile.id,
                            run_id=run_id,
                            budget_policy=profile.budgets,
                            prompt=synth_prompt,
                            schema=diff_summary_schema,
                            parse=lambda r, c: (True, (r.reply, r.total_tokens, c)),
                            stage="triage",
                        )
                        if isinstance(synth, tuple) and len(synth) == 3 and isinstance(synth[0], dict):
                            cause_text = str(synth[0].get("cause") or cause_text)
                            summary_text = str(synth[0].get("summary") or summary_text)
                            in_tok += int(synth[1])
                            est_cost += float(synth[2])
                    except Exception:
                        pass
                    fallback_reply: dict[str, Any] = {
                        "context": ctx,
                        "cause": cause_text,
                        "summary": summary_text,
                        "edited_files": edited,
                        "missing_mcp_capabilities": [],
                    }
                    return patch, in_tok + out_tok, est_cost, tier.model, fallback_reply
                raise
            if res.reply.get("context") != ctx:
                raise ValueError("stale context hash from agentic executor")
            missing_mcp = [
                str(item).strip()
                for item in res.reply.get("missing_mcp_capabilities", [])
                if str(item).strip()
            ]
            try:
                patch = collect_patch_from_dir(profile, baseline, work_dir)
            except ValueError as exc:
                if missing_mcp and "no file edits" in str(exc):
                    raise MissingMcpCapabilitiesError(
                        capabilities=missing_mcp,
                        summary=str(res.reply.get("summary", "")),
                        tokens=res.total_tokens,
                        cost_usd=cost,
                        model=tier.model,
                    ) from exc
                raise
            return patch, res.total_tokens, cost, tier.model, res.reply
