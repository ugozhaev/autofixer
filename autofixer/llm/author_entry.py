"""Entry point executed inside the isolated `autofixer-author` container."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

try:
    from .providers import (
        AgyProvider,
        ClaudeProvider,
        CodexProvider,
        DshProvider,
        OpenAICompatProvider,
        RejectedReply,
        SessionPausedInterrupt,
    )
except ImportError:
    from providers import (  # type: ignore[import-not-found,no-redef]
        AgyProvider,
        ClaudeProvider,
        CodexProvider,
        DshProvider,
        OpenAICompatProvider,
        RejectedReply,
        SessionPausedInterrupt,
    )


def main() -> None:
    request = json.load(sys.stdin)
    provider = request["provider"]
    if provider in ("deepseek", "openai-compat"):
        endpoint = request.get("endpoint") or "https://api.deepseek.com/v1/chat/completions"
        if request.get("probe"):
            auth_file = Path("/run/provider-auth")
            if not auth_file.is_file() or not auth_file.stat().st_size:
                raise SystemExit("provider auth file missing")
            print(json.dumps({"version": "http-v1"}))
            return
        try:
            res = OpenAICompatProvider(
                name=provider,
                endpoint=endpoint,
                model=request["model"],
                effort=request.get("effort", "low"),
                token_path=Path("/run/provider-auth"),
            ).structured(request["text"], request["schema"])
        except RejectedReply as exc:
            print(json.dumps({"rejected": exc.metadata, "reason": str(exc)}))
            return
        print(
            json.dumps(
                {
                    "reply": res.reply,
                    "metadata": res.metadata,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                },
                allow_nan=False,
            )
        )
        return

    if provider == "dsh":
        os.environ["NARB_DISABLE_NATIVE_CACHE"] = "1"
        auth_file = Path("/run/provider-auth")
        if auth_file.is_file() and auth_file.stat().st_size:
            os.environ["DEEPSEEK_API_KEY"] = auth_file.read_text(encoding="utf-8").strip()
        if request.get("probe"):
            version = subprocess.check_output(
                ["node", "/opt/dsh/node_modules/.bin/dsh", "--version"], timeout=10, text=True
            ).strip()
            print(json.dumps({"version": version}))
            return
        try:
            res = DshProvider(
                model=request["model"],
                effort=request.get("effort", "high"),
                agentic_mode=str(request.get("agentic_mode", "")),
                workspace_dir=str(request.get("workspace_dir", "")),
                timeout_s=int(request.get("timeout_s", 360)),
            ).structured(request["text"], request["schema"])
        except RejectedReply as exc:
            print(json.dumps({"rejected": exc.metadata, "reason": str(exc)}))
            return
        print(
            json.dumps(
                {
                    "reply": res.reply,
                    "metadata": res.metadata,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                },
                allow_nan=False,
            )
        )
        return

    if provider == "agy":
        agy_auth_dir = Path("/run/agy-auth")
        if agy_auth_dir.is_dir():
            (Path("/tmp") / ".gemini/antigravity-cli").mkdir(mode=0o700, parents=True, exist_ok=True)
            for root_sub in (".config", ".gemini", ".local"):
                src_sub = agy_auth_dir / root_sub
                if not src_sub.is_dir() or src_sub.is_symlink():
                    continue
                dst_sub = Path("/tmp") / root_sub
                dst_sub.mkdir(mode=0o700, parents=True, exist_ok=True)
                for item in src_sub.iterdir():
                    if item.is_symlink():
                        continue
                    dest_item = dst_sub / item.name
                    if item.is_file() and not dest_item.exists():
                        shutil.copy2(item, dest_item)
                    elif item.is_dir():
                        shutil.copytree(item, dest_item, symlinks=False, dirs_exist_ok=True)
        else:
            auth_file = Path("/run/provider-auth")
            if auth_file.is_file() and auth_file.stat().st_size:
                os.environ["GEMINI_API_KEY"] = auth_file.read_text(encoding="utf-8").strip()
        mcp_cfg_src = Path("/run/mcp-config.json")
        if mcp_cfg_src.is_file() and mcp_cfg_src.stat().st_size:
            mcp_dst = Path("/tmp/.gemini/config/mcp_config.json")
            mcp_dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(mcp_cfg_src, mcp_dst)
        if request.get("probe"):
            version = subprocess.check_output(["agy", "--version"], timeout=10, text=True).strip()
            print(json.dumps({"version": version}))
            return
        try:
            res = AgyProvider(
                model=request["model"],
                effort=request.get("effort", "high"),
                agentic_mode=str(request.get("agentic_mode", "")),
                workspace_dir=str(request.get("workspace_dir", "")),
                allowed_mcp_tools=tuple(str(x) for x in request.get("allowed_mcp_tools", [])),
                timeout_s=int(request.get("timeout_s", 180)),
                session_ctl_dir=str(request.get("session_ctl_dir", "")),
                resume_conversation_id=str(request.get("resume_conversation_id", "")),
            ).structured(request["text"], request["schema"])
        except SessionPausedInterrupt as exc:
            print(
                json.dumps(
                    {
                        "paused": True,
                        "conversation_id": exc.conversation_id,
                        "metadata": exc.metadata,
                        "input_tokens": exc.input_tokens,
                        "output_tokens": exc.output_tokens,
                    },
                    allow_nan=False,
                )
            )
            return
        except RejectedReply as exc:
            print(json.dumps({"rejected": exc.metadata, "reason": str(exc)}))
            return
        print(
            json.dumps(
                {
                    "reply": res.reply,
                    "metadata": res.metadata,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                },
                allow_nan=False,
            )
        )
        return

    auth = Path("/tmp") / (".codex/auth.json" if provider == "codex" else ".claude/.credentials.json")
    auth.parent.mkdir(mode=0o700, exist_ok=True)
    if not auth.exists():
        auth.symlink_to("/run/provider-auth")
    if request.get("probe"):
        version = subprocess.check_output([provider, "--version"], timeout=10, text=True).strip()
        print(json.dumps({"version": version}))
        return
    try:
        cli = (
            CodexProvider(model=request["model"], effort=request.get("effort", "low"))
            if provider == "codex"
            else ClaudeProvider(model=request["model"], effort=request.get("effort", "low"))
        )
        res = cli.structured(request["text"], request["schema"])
    except RejectedReply as exc:
        print(json.dumps({"rejected": exc.metadata, "reason": str(exc)}))
        return
    print(
        json.dumps(
            {
                "reply": res.reply,
                "metadata": res.metadata,
                "input_tokens": res.input_tokens,
                "output_tokens": res.output_tokens,
            },
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
