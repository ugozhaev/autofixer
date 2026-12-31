"""Plain-text agentic coding stage controller — disk diff is the sole source of truth, zero JSON parsing."""
from contextlib import ExitStack
from pathlib import Path
import shutil
import tempfile
from typing import Any

from ..core.models import PatchSet, ProjectProfile, Task
from ..core.security import contains_secrets, redact_text
from ..core.summary import language_instruction
from ..llm.executor import AgenticContext, SessionPausedError
from ..llm.providers import RejectedReply
from ..llm.router import ModelRouter, TierSpec
from ..vcs.patch import collect_patch_from_dir, validate_edit_path
from ..vcs.workspace import MultiRepoWorkspace

_ORIG_MARKER = "\n---\n**Исходное обращение:**\n\n"
MAX_WORKER_SESSION_TURNS = 6


def cleanup_task_workspace_dir(task_dir: Path | str | None) -> None:
    """Remove a persistent ticket directory (workspace + worker/reviewer sessions) on terminal completion."""
    if not task_dir:
        return
    root = Path(task_dir)
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)


def build_handoff_summary(
    *,
    task_key: str,
    cause: str = "",
    edited_files: list[str] | tuple[str, ...] = (),
    verify_summary: str = "",
    review_summary: str = "",
    review_findings: list[str] | tuple[str, ...] = (),
    last_error: str = "",
    previous_handoff: str = "",
) -> str:
    """Build a compact plain-text handoff summary across sessions (zero extra LLM calls)."""
    lines: list[str] = []
    if cause:
        lines.append(f"Root cause / notes ({task_key}): {cause.strip()[:400]}")
    if edited_files:
        lines.append("Modified files on disk: " + ", ".join(str(f) for f in edited_files[:20]))
    if verify_summary:
        lines.append(f"Last verification: {verify_summary.strip()[:500]}")
    if review_summary:
        lines.append(f"Last review: {review_summary.strip()[:500]}")
    if review_findings:
        lines.append("Open review findings:\n" + "\n".join(f"- {str(f).strip()[:240]}" for f in review_findings[:8]))
    if last_error:
        lines.append(f"Last failure: {last_error.strip()[:400]}")
    text = "\n".join(lines).strip()
    if not text:
        return (previous_handoff or "").strip()[:2500]
    return text[:2500]


def merge_triage_description(original: str, summary: str) -> str:
    """Prepend structured triage summary while strictly preserving the raw original ticket text."""
    clean_sum = (summary or "").strip()
    orig = (original or "").strip()
    if not clean_sum:
        return orig
    if "**Исходное обращение:**" in orig:
        _, tail = orig.split("**Исходное обращение:**", 1)
        orig_body = tail.strip()
    else:
        orig_body = orig
    if not orig_body:
        return clean_sum
    return f"{clean_sum}{_ORIG_MARKER}{orig_body}"


def parse_ticket_triage(raw_text: str) -> dict[str, Any]:
    """Parse optional TICKET_* lines from the strong model's plain-text reply."""
    text = (raw_text or "").strip()
    if not text:
        return {}
    out: dict[str, Any] = {}
    body_lines: list[str] = []
    for line in text.splitlines():
        clean = line.strip()
        upper = clean.upper()
        matched = False
        for prefix, key in (
            ("TICKET_TITLE:", "title"),
            ("TICKET_TYPE:", "type"),
            ("TICKET_LABELS:", "labels"),
            ("TICKET_PRIORITY:", "priority"),
            ("TICKET_ACTION:", "action"),
            ("TICKET_SUMMARY:", "summary"),
        ):
            if upper.startswith(prefix):
                val = clean[len(prefix) :].strip().strip("`*")
                if val and val.lower() not in ("none", "null", "-", "нет"):
                    if key == "labels":
                        out[key] = tuple(x.strip() for x in val.split(",") if x.strip() and x.strip().lower() != "none")
                    elif key == "type":
                        low = val.lower()
                        out[key] = "Feature" if low.startswith("feat") else ("Task" if low.startswith("task") else "Bug")
                    elif key == "priority":
                        norm = val.strip().capitalize()
                        if norm in ("Lowest", "Low", "Medium", "High", "Highest"):
                            out[key] = norm
                    elif key == "action":
                        low_act = val.lower().replace("-", "_").replace(" ", "_")
                        if low_act.startswith(("already_done", "already", "done", "implemented", "уже_реализ", "уже_сделан", "реализован")):
                            out[key] = "already_done"
                        elif low_act.startswith(("obsolete", "not_a_task", "invalid", "noise", "неактуал", "не_задача")):
                            out[key] = "obsolete"
                        elif low_act.startswith(("defer", "feature", "skip", "отлож")):
                            out[key] = "defer"
                        else:
                            out[key] = "fix"
                    else:
                        out[key] = val
                matched = True
                break
        if not matched:
            body_lines.append(line)
    out["_body"] = "\n".join(body_lines).strip()
    return out


def cleanup_session_runtime_dirs(session_dir: Path | str | None) -> None:
    """Remove sensitive/bulky runtime subdirs (gemini auth/db, workspace copy, pause flag) on session end."""
    if not session_dir:
        return
    root = Path(session_dir)
    if not root.is_dir():
        return
    for sub in ("gemini", "workspace"):
        target = root / sub
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
    pause_file = root / "ctl" / "pause"
    try:
        pause_file.unlink(missing_ok=True)
    except OSError:
        pass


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


def load_project_context_snippets(profile: ProjectProfile, work_dir: Path | None = None) -> str:
    """Load bounded, sanitized project instructions, skills, and workspace AGENTS.md/CLAUDE.md excerpts."""
    sections: list[str] = []
    seen_files: set[Path] = set()
    budget_chars = 8000

    def _read_bounded(path: Path, label: str, cap: int = 2500) -> None:
        nonlocal budget_chars
        if budget_chars <= 0:
            return
        try:
            target = path.expanduser()
            if target.is_dir():
                for candidate in ("SKILL.md", "README.md"):
                    if (target / candidate).is_file() and not (target / candidate).is_symlink():
                        target = target / candidate
                        break
            if not target.is_file() or target.is_symlink():
                return
            resolved = target.resolve()
            if resolved in seen_files:
                return
            seen_files.add(resolved)
            raw = resolved.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return
        if not raw or contains_secrets(raw):
            return
        excerpt = redact_text(raw)[: min(cap, budget_chars)].strip()
        if not excerpt:
            return
        sections.append(f"### {label}\n{excerpt}")
        budget_chars -= len(excerpt)

    for raw_p in getattr(profile, "instructions", ()) or ():
        p = Path(raw_p)
        _read_bounded(p, f"Instruction: {p.name}", cap=2500)
    for raw_s in getattr(profile, "skills", ()) or ():
        p = Path(raw_s)
        _read_bounded(p, f"Skill: {p.name}", cap=2500)
    if work_dir is not None and work_dir.is_dir():
        for alias in sorted(profile.repos):
            repo_dir = work_dir / alias
            for fname in ("AGENTS.md", "CLAUDE.md"):
                cand = repo_dir / fname
                if cand.is_file() and not cand.is_symlink():
                    _read_bounded(cand, f"{alias}/{fname}", cap=1800)
                    break
    return "\n\n".join(sections).strip()


def _format_edit_prompt(
    *,
    profile: ProjectProfile,
    task: Task,
    mcp_tools: list[str],
    history: list[dict[str, Any]],
    seeded_files: list[str],
    conflict_context: dict[str, Any] | None,
    available_labels: tuple[str, ...] = (),
    allow_defer: bool = False,
    handoff_summary: str = "",
    project_context: str = "",
) -> str:
    lines: list[str] = [
        "You are a fully autonomous senior software engineer working in /workspace.",
        "Inspect the real codebase first. Do NOT ask the human for clarification.",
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
        "ENVIRONMENT & SHELL POLICY: This authoring container only has basic shell/Python tools — target project runtimes "
        "(php, node, npm, composer, etc.) are NOT installed here and run automatically in the offline verification container afterward. "
        "Do NOT search outside /workspace for missing runtimes, and NEVER run env/printenv/curl/wget/ssh or read /run, /etc, /proc, /sys, /root "
        "(any violating command immediately aborts and discards the entire attempt)."
    )
    if allow_defer:
        lbl_hint = f" Allowed labels (use ONLY from this list): {', '.join(available_labels)}." if available_labels else ""
        lines.append(
            "SINGLE-PASS TRIAGE + FIX: After inspecting the code, classify this ticket and start your final plain-text reply with these exact lines:\n"
            "TICKET_TITLE: <clean concise title>\n"
            "TICKET_TYPE: Bug|Feature|Task\n"
            "TICKET_LABELS: <comma-separated labels or none>\n"
            "TICKET_PRIORITY: Low|Medium|High|Highest\n"
            "TICKET_ACTION: fix|defer|already_done|obsolete\n"
            "TICKET_SUMMARY: <1-2 short sentences (under 250 chars) in plain words>\n"
            "Rules:\n"
            "- If this is a real bug/regression/crash or small code fix that is NOT yet fixed -> set TICKET_ACTION: fix and implement it in /workspace right now.\n"
            "- If the requested fix or behavior is ALREADY implemented/present in the current codebase (no code changes needed) -> set TICKET_ACTION: already_done, leave /workspace untouched, and briefly state where it is already handled.\n"
            "- If this is NOT a code task (e.g. a stray chat remark, no defect exists in code, or a pure informational note requiring no code change) -> set TICKET_ACTION: obsolete, leave /workspace untouched, and briefly explain why.\n"
            f"- If this is a new product feature (TICKET_TYPE: Feature) -> set TICKET_ACTION: defer and leave /workspace untouched.{lbl_hint}"
        )
    else:
        lines.append(
            "ALREADY-DONE / OBSOLETE CHECK: If after inspecting the real code in /workspace you confirm the requested fix/feature is ALREADY implemented, "
            "or that this ticket is NOT a code task (no defect exists / stray chat note), leave /workspace untouched and start your reply with:\n"
            "TICKET_ACTION: already_done|obsolete\n"
            "TICKET_SUMMARY: <1 short sentence stating why no code changes are needed>"
        )
    lines.append(
        language_instruction(profile.autonomy.report_language)
        + "Reply in plain text (no JSON, no markdown tables/headers): 1 sentence for what was wrong + 1-2 short sentences for what you fixed."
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
    if project_context:
        lines.append("## Project instructions & skills")
        lines.append(project_context)
    if mcp_tools:
        lines.append(f"## Read-only MCP tools: {', '.join(mcp_tools)}")
    if conflict_context:
        lines.append("## Conflict details")
        for alias, files in sorted((conflict_context.get("conflicting_files") or {}).items()):
            lines.append(f"- Conflicting in {alias}: {', '.join(files)}")
        for alias, diffs in sorted((conflict_context.get("original_branch_diffs") or {}).items()):
            for rel, diff in sorted(diffs.items()):
                lines.append(f"### Original fix diff: {alias}/{rel}\n{diff}")
    if handoff_summary:
        lines.append("## Handoff from previous session (workspace already contains prior edits)")
        lines.append(handoff_summary.strip())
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
        session_dir: Path | None = None,
        resume_conversation_id: str = "",
        resume_prompt: str = "",
        tier_override: TierSpec | None = None,
        available_labels: tuple[str, ...] = (),
        allow_defer: bool = False,
        task_workspace_dir: Path | None = None,
        handoff_summary: str = "",
        delta_prompt: str = "",
        refresh_workspace: bool = False,
    ) -> tuple[PatchSet | None, int, float, str, dict[str, Any]]:
        """Run an isolated agentic coding session over /workspace and diff edits directly from disk."""
        tier = tier_override or self.router.select_worker_tier(profile.models, attempt=attempt, project_id=profile.id)
        with ExitStack() as stack:
            if session_dir is not None:
                session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                (session_dir / "gemini").mkdir(mode=0o700, parents=True, exist_ok=True)
                (session_dir / "ctl").mkdir(mode=0o700, parents=True, exist_ok=True)
            if task_workspace_dir is not None:
                work_dir = task_workspace_dir
            elif session_dir is not None:
                work_dir = session_dir / "workspace"
            else:
                tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix=f"autofixer-agent-{profile.id}-"))
                work_dir = Path(tmp) / "workspace"

            baseline = workspace.files_by_repo()
            seeded_files: list[str] = []
            reuse_existing_dir = work_dir.is_dir() and not refresh_workspace and (task_workspace_dir is not None or bool(resume_conversation_id))
            if not reuse_existing_dir:
                if work_dir.exists():
                    shutil.rmtree(work_dir, ignore_errors=True)
                baseline = workspace.export_sanitized_dir(work_dir)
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
            elif seed_overlay and conflict_context is not None:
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
            project_context = load_project_context_snippets(profile, work_dir)
            full_prompt = _format_edit_prompt(
                profile=profile,
                task=task,
                mcp_tools=mcp_tools,
                history=history or [],
                seeded_files=seeded_files,
                conflict_context=conflict_context,
                available_labels=available_labels,
                allow_defer=allow_defer,
                handoff_summary=handoff_summary,
                project_context=project_context,
            )
            resuming_existing = bool(resume_conversation_id and tier.provider == "agy" and work_dir.is_dir())
            prompt = (
                resume_prompt.strip()
                or delta_prompt.strip()
                or "Оператор вернул управление автовыполнению. Продолжи и заверши решение задачи в /workspace, затем кратко опиши изменения."
            ) if resuming_existing else full_prompt

            def _invoke_once(use_resume_id: str, use_prompt: str) -> tuple[Any, float]:
                agentic = AgenticContext(
                    workspace_dir=work_dir,
                    mode="edit",
                    mcp_servers=profile.mcp_servers,
                    timeout_s=timeout_s,
                    session_dir=session_dir if tier.provider == "agy" else None,
                    resume_conversation_id=use_resume_id if tier.provider == "agy" else "",
                    run_id=run_id,
                )
                return self.router.invoke(
                    project_id=profile.id,
                    run_id=run_id,
                    tier=tier,
                    budget_policy=profile.budgets,
                    prompt=use_prompt,
                    schema={},
                    agentic=agentic,
                    stage=f"edit_{attempt}",
                )

            used_resume = resuming_existing
            try:
                res, cost = _invoke_once(resume_conversation_id if resuming_existing else "", prompt)
            except SessionPausedError:
                raise
            except (OSError, RejectedReply) as exc:
                if resuming_existing and not (
                    is_shell_or_tool_policy_rejection(exc) or "disallowed mcp tool" in str(exc).lower()
                ):
                    # Soft fallback: if --resume failed (expired/corrupted session), retry cleanly in a fresh session with handoff on the same workspace.
                    used_resume = False
                    try:
                        res, cost = _invoke_once("", full_prompt)
                    except SessionPausedError:
                        raise
                    except OSError as exc2:
                        try:
                            partial = collect_patch_from_dir(profile, baseline, work_dir)
                        except ValueError:
                            raise exc2 from None
                        raise PartialAgenticEditError(partial, str(exc2)) from exc2
                    except RejectedReply as exc2:
                        if is_shell_or_tool_policy_rejection(exc2) or "disallowed mcp tool" in str(exc2).lower():
                            raise
                        try:
                            patch = collect_patch_from_dir(profile, baseline, work_dir)
                        except ValueError:
                            raise exc2 from None
                        meta = exc2.metadata if isinstance(exc2.metadata, dict) else {}
                        in_tok = int(meta.get("input_tokens", 0))
                        out_tok = int(meta.get("output_tokens", 0))
                        est_cost = tier.estimate_cost(in_tok, out_tok)
                        edited = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
                        return (
                            patch,
                            in_tok + out_tok,
                            est_cost,
                            tier.model,
                            {"cause": f"Updated {', '.join(edited[:5])}", "summary": f"Edited {', '.join(edited[:5])}", "edited_files": edited, "resumed": False},
                        )
                elif isinstance(exc, OSError):
                    try:
                        partial = collect_patch_from_dir(profile, baseline, work_dir)
                    except ValueError:
                        raise exc from None
                    raise PartialAgenticEditError(partial, str(exc)) from exc
                else:
                    if is_shell_or_tool_policy_rejection(exc) or "disallowed mcp tool" in str(exc).lower():
                        raise
                    try:
                        patch = collect_patch_from_dir(profile, baseline, work_dir)
                    except ValueError:
                        raise exc from None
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
                        {"cause": f"Updated {', '.join(edited[:5])}", "summary": f"Edited {', '.join(edited[:5])}", "edited_files": edited, "resumed": used_resume},
                    )

            reply = res.reply if isinstance(res.reply, dict) else {"text": str(res.reply or "")}
            raw_text = str(reply.get("summary") or reply.get("text") or "").strip()
            triage = parse_ticket_triage(raw_text)
            body_text = str(triage.get("_body") or "").strip() or raw_text
            conv_id = str(res.metadata.get("conversation_id") or (resume_conversation_id if used_resume else "") or "").strip()

            if triage.get("action") in ("already_done", "obsolete"):
                act_name = str(triage.get("action"))
                try:
                    patch_check = collect_patch_from_dir(profile, baseline, work_dir)
                except ValueError:
                    patch_check = None
                if patch_check is None:
                    default_msg = "Неактуально / не требует правок в коде" if act_name == "obsolete" else "Уже реализовано в коде"
                    return (
                        None,
                        res.total_tokens,
                        cost,
                        tier.model,
                        {
                            "action": act_name,
                            "triage": triage,
                            "summary": str(triage.get("summary") or body_text or default_msg).strip(),
                            "resumed": used_resume,
                            **({"conversation_id": conv_id} if conv_id else {}),
                        },
                    )

            if allow_defer and triage.get("action") == "defer":
                try:
                    patch_check = collect_patch_from_dir(profile, baseline, work_dir)
                except ValueError:
                    patch_check = None
                if patch_check is None:
                    return (
                        None,
                        res.total_tokens,
                        cost,
                        tier.model,
                        {
                            "action": "defer",
                            "triage": triage,
                            "summary": str(triage.get("summary") or body_text or "Отложено как фича").strip(),
                            "resumed": used_resume,
                            **({"conversation_id": conv_id} if conv_id else {}),
                        },
                    )

            patch = collect_patch_from_dir(profile, baseline, work_dir)
            edited = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
            cause = str(reply.get("cause") or triage.get("summary") or "").strip()
            summary = body_text or cause or f"Изменены файлы: {', '.join(edited[:5])}"
            return (
                patch,
                res.total_tokens,
                cost,
                tier.model,
                {
                    "cause": cause,
                    "summary": summary,
                    "edited_files": edited,
                    "triage": triage,
                    "resumed": used_resume,
                    **({"conversation_id": conv_id} if conv_id else {}),
                },
            )
