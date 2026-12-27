"""Entry point executed inside the isolated `autofixer-author` container."""
import json
from pathlib import Path
import subprocess
import sys

try:
    from .providers import ClaudeProvider, CodexProvider, OpenAICompatProvider, RejectedReply
except ImportError:
    from providers import ClaudeProvider, CodexProvider, OpenAICompatProvider, RejectedReply  # type: ignore[no-redef]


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
            print(json.dumps({"rejected": exc.metadata}))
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
        print(json.dumps({"rejected": exc.metadata}))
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
