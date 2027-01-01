"""Isolated LLM providers (CLI and HTTP) with strict JSON Schema output enforcement."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import time
from typing import Any, Callable, Protocol
import urllib.error
import urllib.parse
import urllib.request

try:
    from ..core.json_utils import loads_strict
except ImportError:
    from json_utils import loads_strict  # type: ignore[import-not-found,no-redef]

try:
    from ..core.security import redact_text as _redact_text
except ImportError:
    try:
        from security import redact_text as _redact_text  # type: ignore[import-not-found,no-redef]
    except ImportError:
        def _redact_text(text: str) -> str:
            return text


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _write_session_meta(ctl_dir: Path | None, data: dict[str, Any]) -> None:
    if ctl_dir is None:
        return
    try:
        ctl_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        meta_path = ctl_dir / "meta.json"
        tmp_path = ctl_dir / f".meta.{os.getpid()}.tmp"
        existing: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, ValueError):
                pass
        existing.update(data)
        existing["updated_at"] = _utc_now_iso()
        tmp_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(meta_path)
    except OSError:
        pass


class _SessionEventWriter:
    """Append-only redacted NDJSON writer for live executor step streaming."""

    def __init__(self, ctl_dir: Path | None):
        self.ctl_dir = ctl_dir
        self._seq = 0
        if ctl_dir is not None:
            events_path = ctl_dir / "events.jsonl"
            if events_path.is_file():
                try:
                    with events_path.open("r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            if line.strip():
                                self._seq += 1
                except OSError:
                    pass

    def append(self, kind: str, **fields: Any) -> None:
        if self.ctl_dir is None:
            return
        self._seq += 1
        rec: dict[str, Any] = {
            "seq": self._seq,
            "ts": _utc_now_iso(),
            "kind": kind,
        }
        for k, v in fields.items():
            if v is None:
                continue
            if isinstance(v, str):
                rec[k] = _redact_text(v)[:4000]
            else:
                rec[k] = v
        try:
            self.ctl_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (self.ctl_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass


def _run_streaming_with_idle_timeout(
    cmd: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str],
    stdin_data: str,
    idle_timeout_s: float,
    max_timeout_s: float = 3600.0,
    on_stdout_line: Callable[[str], None] | None = None,
    should_pause: Callable[[], bool] | None = None,
    pause_grace_s: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    """Run a streaming CLI subprocess, killing it only after true stream silence (idle_timeout_s) or max_timeout_s."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        if stdin_data:
            proc.stdin.write(stdin_data.encode("utf-8"))
        proc.stdin.close()
    except BrokenPipeError:
        pass

    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "stdout")
    sel.register(proc.stderr, selectors.EVENT_READ, "stderr")
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    stdout_line_buf = b""
    started = time.monotonic()
    last_activity = started
    pause_sent_at: float | None = None
    term_sent = False

    def _dispatch_stdout_lines(data: bytes, *, flush: bool = False) -> None:
        nonlocal stdout_line_buf
        if on_stdout_line is None:
            return
        stdout_line_buf += data
        while b"\n" in stdout_line_buf:
            raw_line, stdout_line_buf = stdout_line_buf.split(b"\n", 1)
            on_stdout_line(raw_line.decode("utf-8", errors="replace"))
        if flush and stdout_line_buf:
            tail = stdout_line_buf
            stdout_line_buf = b""
            on_stdout_line(tail.decode("utf-8", errors="replace"))

    try:
        while sel.get_map():
            now = time.monotonic()
            if should_pause is not None and pause_sent_at is None and should_pause():
                pause_sent_at = now
                try:
                    proc.send_signal(signal.SIGINT)
                except OSError:
                    pass
            elif pause_sent_at is not None:
                elapsed_pause = now - pause_sent_at
                if elapsed_pause > pause_grace_s and not term_sent:
                    term_sent = True
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                elif elapsed_pause > pause_grace_s + 5.0:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
            idle_rem = idle_timeout_s - (now - last_activity)
            max_rem = max_timeout_s - (now - started)
            if pause_sent_at is None and (idle_rem <= 0 or max_rem <= 0):
                proc.kill()
                proc.wait(timeout=5)
                raise subprocess.TimeoutExpired(cmd, idle_timeout_s if idle_rem <= 0 else max_timeout_s)
            poll_cap = 0.25 if should_pause is not None else 0.5
            wait_s = min(poll_cap, max(0.05, idle_rem), max(0.05, max_rem))
            events = sel.select(timeout=wait_s)
            if not events:
                if proc.poll() is not None:
                    for key in list(sel.get_map().values()):
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            (out_chunks if key.data == "stdout" else err_chunks).append(chunk)
                            if key.data == "stdout":
                                _dispatch_stdout_lines(chunk)
                        sel.unregister(key.fileobj)
                    break
                continue
            for key, _ in events:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                last_activity = time.monotonic()
                (out_chunks if key.data == "stdout" else err_chunks).append(chunk)
                if key.data == "stdout":
                    _dispatch_stdout_lines(chunk)
        _dispatch_stdout_lines(b"", flush=True)
        rc = proc.wait(timeout=15)
    except Exception:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        sel.close()
        try:
            proc.stdout.close()
            proc.stderr.close()
        except OSError:
            pass

    return subprocess.CompletedProcess(
        cmd,
        rc,
        stdout=b"".join(out_chunks).decode("utf-8", errors="replace"),
        stderr=b"".join(err_chunks).decode("utf-8", errors="replace"),
    )


class RejectedReply(ValueError):
    def __init__(self, metadata: dict[str, Any], message: str = "unusable model result"):
        super().__init__(message)
        self.metadata = metadata


class SessionPausedInterrupt(Exception):
    """Raised when an operator pauses an in-flight agentic turn without terminating the session."""

    def __init__(
        self,
        *,
        conversation_id: str,
        metadata: dict[str, Any],
        input_tokens: int = 0,
        output_tokens: int = 0,
        message: str = "session paused by operator",
    ):
        super().__init__(message)
        self.conversation_id = conversation_id
        self.metadata = metadata
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


@dataclass(frozen=True)
class ProviderResult:
    reply: dict[str, Any]
    metadata: dict[str, Any]
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class LLMProvider(Protocol):
    name: str
    model: str
    effort: str

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult: ...


def validate_json_schema(data: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Lightweight strict JSON Schema validator for structured LLM replies."""
    stype = schema.get("type")
    if isinstance(stype, list):
        if data is None and "null" in stype:
            return
        non_null = [t for t in stype if t != "null"]
        stype = non_null[0] if non_null else None
    if stype == "object":
        if not isinstance(data, dict):
            raise ValueError(f"{path}: expected object")
        required = schema.get("required", [])
        for key in required:
            if key not in data:
                raise ValueError(f"{path}: missing required key {key!r}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(data) - set(props)
            if extra:
                raise ValueError(f"{path}: unexpected keys {sorted(extra)}")
        for key, val in data.items():
            if key in props:
                validate_json_schema(val, props[key], f"{path}.{key}")
    elif stype == "array":
        if not isinstance(data, list):
            raise ValueError(f"{path}: expected array")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(data):
                validate_json_schema(item, item_schema, f"{path}[{idx}]")
    elif stype == "string":
        if not isinstance(data, str) or "\0" in data:
            raise ValueError(f"{path}: expected clean string")
        enum = schema.get("enum")
        if enum is not None and data not in enum:
            raise ValueError(f"{path}: value {data!r} not in enum {enum}")
    elif stype == "boolean":
        if type(data) is not bool:
            raise ValueError(f"{path}: expected boolean")
    elif stype == "integer":
        if type(data) is not int:
            raise ValueError(f"{path}: expected integer")
    elif stype == "number":
        if type(data) not in (int, float):
            raise ValueError(f"{path}: expected number")


def _matches_no_proxy(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host:
        return False
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for item in raw.split(","):
        pat = item.strip().lower()
        if not pat:
            continue
        if pat == "*":
            return True
        if pat.startswith(".") and (host == pat[1:] or host.endswith(pat)):
            return True
        if host == pat or host.endswith("." + pat):
            return True
    return False


def _proxy_opener(url: str = "") -> urllib.request.OpenerDirector:
    if url and _matches_no_proxy(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    proxies: dict[str, str] = {}
    for scheme in ("http", "https"):
        val = os.environ.get(f"{scheme.upper()}_PROXY") or os.environ.get(f"{scheme}_proxy") or os.environ.get("ALL_PROXY")
        if val:
            proxies[scheme] = val
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies)) if proxies else urllib.request.build_opener()


class OpenAICompatProvider:
    """OpenAI-compatible JSON-mode HTTP provider (covers DeepSeek, OpenAI, OpenRouter, local vLLM)."""

    def __init__(
        self,
        *,
        name: str = "openai-compat",
        endpoint: str = "https://api.deepseek.com/v1/chat/completions",
        model: str = "deepseek-chat",
        effort: str = "low",
        token_path: Path | None = None,
        token_env: str = "DEEPSEEK_API_KEY",
    ):
        self.name = name
        self.endpoint = endpoint
        self.model = model
        self.effort = effort
        self.token_path = token_path
        self.token_env = token_env

    def _read_token(self) -> str:
        if self.token_path is not None and self.token_path.is_file() and not self.token_path.is_symlink():
            token = self.token_path.read_text(encoding="utf-8").strip()
            if token:
                return token
        auth_file = Path("/run/provider-auth")
        if auth_file.is_file() and not auth_file.is_symlink():
            token = auth_file.read_text(encoding="utf-8").strip()
            if token:
                return token
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise OSError(f"missing API credential for {self.name}")
        return token

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult:
        token = self._read_token()
        if schema:
            system = (
                "Return ONLY one valid JSON object matching this JSON Schema. "
                "No markdown fences, comments, or extra prose.\nSCHEMA\n"
                + json.dumps(schema, ensure_ascii=False, sort_keys=True)
            )
            payload: dict[str, Any] = {
                "model": self.model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            }
        else:
            payload = {
                "model": self.model,
                "temperature": 0,
                "messages": [{"role": "user", "content": prompt}],
            }
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        start = time.monotonic()
        opener = _proxy_opener(self.endpoint)
        try:
            with opener.open(req, timeout=360) as resp:
                envelope = loads_strict(resp.read())
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise OSError(f"{self.name} request failed: {exc}") from exc
        usage = envelope.get("usage") if isinstance(envelope, dict) else {}
        in_tok = int(usage.get("prompt_tokens", 0)) if isinstance(usage, dict) else 0
        out_tok = int(usage.get("completion_tokens", 0)) if isinstance(usage, dict) else 0
        stats = {
            "provider": self.name,
            "model_requested": self.model,
            "effort_requested": self.effort,
            "duration_ms": round((time.monotonic() - start) * 1000),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
        }
        try:
            content = str(envelope["choices"][0]["message"]["content"] or "")
            if schema:
                reply = loads_strict(content)
                validate_json_schema(reply, schema)
            else:
                reply = {"text": content.strip()}
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise RejectedReply(stats, str(exc)) from exc
        return ProviderResult(reply=reply, metadata=stats, input_tokens=in_tok, output_tokens=out_tok)


class CodexProvider:
    name = "codex"

    def __init__(self, model: str = "codex-balanced", effort: str = "low"):
        self.model = model
        self.effort = effort

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult:
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "CODEX_HOME", "LANG", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
            if k in os.environ
        }
        with tempfile.TemporaryDirectory() as folder:
            schema_file = Path(folder) / "schema.json"
            result_file = Path(folder) / "result.json"
            schema_file.write_text(json.dumps(schema), encoding="utf-8")
            cmd = [
                "codex",
                "exec",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--skip-git-repo-check",
                "--no-subagents",
                "--sandbox",
                "read-only",
                "--disable",
                "apps",
                "--disable",
                "plugins",
                "--disable",
                "shell_tool",
                "--disable",
                "multi_agent_v2",
                "-c",
                'web_search="disabled"',
                "-c",
                "project_doc_max_bytes=0",
                "-m",
                self.model,
                "-c",
                "model_reasoning_effort=" + json.dumps(self.effort),
                *(["--output-schema", str(schema_file)] if schema else []),
                "--json",
                "-o",
                str(result_file),
                "-",
            ]
            start = time.monotonic()
            proc = subprocess.run(cmd, cwd=folder, env=env, timeout=360, input=prompt, capture_output=True, text=True)
            if proc.returncode or result_file.is_symlink() or not result_file.is_file():
                raise OSError("codex did not return a valid result")
            usage: dict[str, Any] = {}
            for line in proc.stdout.splitlines():
                ev = json.loads(line)
                if ev.get("type") == "turn.completed":
                    usage = ev.get("usage") or {}
                if ev.get("type") in ("turn.failed", "error") or ev.get("item", {}).get("type") in (
                    "command_execution",
                    "mcp_tool_call",
                    "file_change",
                    "web_search",
                ):
                    raise OSError("rejected disallowed tool or error event from codex")
            in_tok = int(usage.get("input_tokens", 0))
            out_tok = int(usage.get("output_tokens", 0))
            stats = {
                "provider": self.name,
                "model_requested": self.model,
                "effort_requested": self.effort,
                "duration_ms": round((time.monotonic() - start) * 1000),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
            }
            raw_out = result_file.read_text(encoding="utf-8")
            if schema:
                try:
                    reply = loads_strict(raw_out)
                    validate_json_schema(reply, schema)
                except ValueError as exc:
                    raise RejectedReply(stats, str(exc)) from exc
            else:
                reply = {"text": raw_out.strip()}
            return ProviderResult(reply=reply, metadata=stats, input_tokens=in_tok, output_tokens=out_tok)


class ClaudeProvider:
    name = "claude"

    def __init__(self, model: str = "sonnet", effort: str = "low"):
        self.model = model
        self.effort = effort

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult:
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "LANG", "ANTHROPIC_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
            if k in os.environ
        }
        with tempfile.TemporaryDirectory() as folder:
            cmd = [
                "claude",
                "--print",
                "--restricted",
                "--strict-mcp-config",
                "--tools",
                "",
                "--disable-slash-commands",
                "--no-session-persistence",
                "--output-format",
                "json",
                "--model",
                self.model,
                "--effort",
                self.effort,
                *(["--json-schema", json.dumps(schema)] if schema else []),
            ]
            start = time.monotonic()
            proc = subprocess.run(cmd, cwd=folder, env=env, timeout=360, input=prompt, capture_output=True, text=True)
            if proc.returncode or len(proc.stdout) > 262144:
                raise OSError("unconfirmed claude result")
            envelope = loads_strict(proc.stdout)
            usage = envelope.get("usage") if isinstance(envelope, dict) else {}
            in_tok = int(usage.get("input_tokens", 0)) if isinstance(usage, dict) else 0
            out_tok = int(usage.get("output_tokens", 0)) if isinstance(usage, dict) else 0
            stats = {
                "provider": self.name,
                "model_requested": self.model,
                "effort_requested": self.effort,
                "duration_ms": round((time.monotonic() - start) * 1000),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
            }
            if not isinstance(envelope, dict) or envelope.get("is_error"):
                raise RejectedReply(stats, "claude output missing or errored")
            if schema:
                if not isinstance(envelope.get("structured_output"), dict):
                    raise RejectedReply(stats, "claude structured output missing or errored")
                reply = envelope["structured_output"]
                try:
                    validate_json_schema(reply, schema)
                except ValueError as exc:
                    raise RejectedReply(stats, str(exc)) from exc
            else:
                reply = {"text": str(envelope.get("result") or "").strip()}
            return ProviderResult(reply=reply, metadata=stats, input_tokens=in_tok, output_tokens=out_tok)


def _extract_json_reply(raw_text: str) -> Any:
    """Parse strict JSON from a model response, tolerating markdown code fences or prose wrapping."""
    text = raw_text.strip()
    if not text:
        raise ValueError("empty model response")
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        return loads_strict(text)
    except ValueError:
        pass
    # Try extracting the last top-level JSON object when prose surrounds JSON
    end = text.rfind("}")
    if end != -1:
        depth = 0
        in_str = False
        esc = False
        for idx in range(end, -1, -1):
            ch = text[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "}":
                depth += 1
            elif ch == "{":
                depth -= 1
                if depth == 0:
                    return loads_strict(text[idx : end + 1])
    raise ValueError("no valid JSON object in model response")


class AgyProvider:
    """Isolated Google Antigravity CLI (`agy`) provider with strict tool-denial and JSON Schema enforcement."""

    name = "agy"

    SAFE_SEARCH_COMMANDS = frozenset(
        {
            "grep", "egrep", "fgrep", "rg", "find", "ls", "head", "tail", "wc", "sort", "cut", "cat",
            "echo", "printf", "pwd", "uniq", "stat", "basename", "dirname", "nl", "tr", "sed", "awk", "file",
            "cd", "true", "false", "tree", "realpath", "readlink", "diff", "comm", "tac", "rev", "paste",
            "fold", "strings", "du", "which",
        }
    )
    DENIED_COMMANDS = (
        "curl", "wget", "python", "python3", "node", "php", "sh", "bash", "dash", "zsh",
        "rm", "mv", "cp", "chmod", "chown", "git", "ssh", "nc", "ncat", "env", "printenv", "sudo", "dd", "kill",
    )
    DISALLOWED_AGENTIC_TOOLS = frozenset(
        {
            "send_command_input",
            "command_status",
            "bash",
            "shell",
            "read_url_content",
            "swarm",
        }
    )
    WRITE_TOOLS = frozenset(
        {
            "edit_file",
            "write_file",
            "write_to_file",
            "replace_file_content",
            "multi_replace_file_content",
            "delete_file",
        }
    )

    @classmethod
    def _is_safe_readonly_command(cls, cmd_line: str) -> bool:
        """Block container auth/system path reads and exfiltration tools; allow full workspace commands."""
        raw = re.sub(r"\\\r?\n", " ", cmd_line).strip()
        if not raw:
            return False

        # Hard-block container auth/system paths anywhere in the command.
        if re.search(r"(?:^|[\s\"'=:/;(&|])(?:/run(?:/|$|[\s\"'|;&)])|/etc/|/proc/|/sys/|/root(?:/|$|[\s\"'|;&)]))", raw):
            return False
        allowed_gemini_prefixes = (
            "/tmp/.gemini/antigravity-cli/mcp",
            "/tmp/.gemini/antigravity-cli/brain",
        )
        for m in re.finditer(r"/tmp/\.gemini[^\s\"'|;&)]*", raw):
            tok = m.group(0)
            if ".." in tok:
                return False
            if not any(tok == pref or tok.startswith(pref + "/") for pref in allowed_gemini_prefixes):
                return False

        # Block only network exfiltration / credential-dumping binaries.
        blocked_binaries = frozenset(
            {"curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "socat", "env", "printenv", "sudo", "su"}
        )
        segments = re.split(r"(?:\|\||&&|[|;\r\n])", re.sub(r"\$\(|[`()]", ";", raw))
        for seg in segments:
            words = seg.strip().split()
            if not words:
                continue
            first = words[0].strip("\"'").rsplit("/", 1)[-1]
            if first in blocked_binaries:
                return False
        return True

    @classmethod
    def _check_readonly_command(cls, cmd_line: str) -> str | None:
        return None if cls._is_safe_readonly_command(cmd_line) else "disallowed shell command"

    def _validate_step_update(self, step: dict[str, Any], allowed_mcp_set: set[str]) -> None:
        stype = step.get("step_type")
        if stype == "subagent":
            if not self.agentic_mode:
                raise RejectedReply(
                    {"provider": self.name, "model_requested": self.model},
                    "disallowed subagent event from agy",
                )
            return
        if stype != "tool":
            return
        step_state = step.get("state")
        if not self.agentic_mode:
            if step_state in (None, "DONE"):
                raise RejectedReply(
                    {"provider": self.name, "model_requested": self.model},
                    "disallowed tool event from agy",
                )
            return
        tname = str(step.get("tool_name") or "")
        if step_state in (None, "DONE"):
            if tname in self.DISALLOWED_AGENTIC_TOOLS or tname.startswith("browser"):
                raise RejectedReply(
                    {"provider": self.name, "model_requested": self.model, "tool": tname},
                    f"disallowed agentic tool from agy: {tname}",
                )
            if self.agentic_mode == "review" and tname in self.WRITE_TOOLS:
                raise RejectedReply(
                    {"provider": self.name, "model_requested": self.model, "tool": tname},
                    f"disallowed write tool during review: {tname}",
                )
        if tname == "run_command" and step_state in (None, "DONE"):
            tinfo = step.get("tool_info") or {}
            tparams = tinfo.get("parameters") if isinstance(tinfo, dict) else {}
            cmd_str = str(tparams.get("CommandLine") or "") if isinstance(tparams, dict) else ""
            if cmd_str:
                block_reason = self._check_readonly_command(cmd_str)
                if block_reason is not None:
                    raise RejectedReply(
                        {
                            "provider": self.name,
                            "model_requested": self.model,
                            "tool": tname,
                            "cmd": cmd_str[:120],
                            "policy_reason": block_reason,
                        },
                        f"disallowed shell command from agy: {cmd_str[:120]} ({block_reason})",
                    )
        if tname == "call_mcp_tool":
            tinfo = step.get("tool_info") or {}
            tparams = tinfo.get("parameters") if isinstance(tinfo, dict) else {}
            if isinstance(tparams, dict):
                srv = str(tparams.get("ServerName") or "")
                mtool = str(tparams.get("ToolName") or "")
                if srv and mtool and f"{srv}/{mtool}" not in allowed_mcp_set:
                    raise RejectedReply(
                        {"provider": self.name, "model_requested": self.model, "mcp": f"{srv}/{mtool}"},
                        f"disallowed MCP tool from agy: {srv}/{mtool}",
                    )

    def __init__(
        self,
        model: str = "gemini-4-neon-high",
        effort: str = "high",
        *,
        agentic_mode: str = "",
        workspace_dir: str = "",
        allowed_mcp_tools: tuple[str, ...] = (),
        timeout_s: int = 180,
        session_ctl_dir: str = "",
        resume_conversation_id: str = "",
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ):
        self.model = model
        self.effort = effort
        self.agentic_mode = agentic_mode
        self.workspace_dir = workspace_dir
        self.allowed_mcp_tools = tuple(allowed_mcp_tools)
        self.timeout_s = timeout_s
        self.session_ctl_dir = session_ctl_dir
        self.resume_conversation_id = resume_conversation_id
        self._run_cmd = run_cmd or subprocess.run

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult:
        env = {
            k: os.environ[k]
            for k in (
                "PATH",
                "HOME",
                "LANG",
                "GEMINI_API_KEY",
                "AGY_ADC_AUTH",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "NO_PROXY",
            )
            if k in os.environ
        }
        with tempfile.TemporaryDirectory() as folder:
            schema_file = Path(folder) / "schema.json"
            schema_file.write_text(json.dumps(schema), encoding="utf-8")
            work_cwd = self.workspace_dir if (self.agentic_mode and self.workspace_dir) else folder
            if self.agentic_mode == "edit":
                mcp_allows = [f"mcp({item})" for item in self.allowed_mcp_tools]
                settings_payload: dict[str, Any] = {
                    "agentMode": "accept-edits",
                    "allowNonWorkspaceAccess": False,
                    "enableTerminalSandbox": True,
                    "permissions": {
                        "allow": [
                            f"read_file({work_cwd})",
                            "read_file(/tmp/.gemini/antigravity-cli)",
                            f"write_file({work_cwd})",
                            "command(*)",
                            *mcp_allows,
                        ],
                        "deny": [
                            "command(curl)",
                            "command(wget)",
                            "command(ssh)",
                            "command(nc)",
                            "command(env)",
                            "command(printenv)",
                            "read_url(*)",
                            "execute_url(*)",
                            "read_file(/run)",
                            "write_file(/run)",
                            "read_file(/tmp/.gemini/config)",
                            "write_file(/tmp/.gemini/config)",
                            "read_file(/tmp/.gemini/antigravity)",
                            "write_file(/tmp/.gemini/antigravity)",
                            "write_file(/tmp/.gemini)",
                        ],
                    },
                }
            elif self.agentic_mode == "review":
                mcp_allows = [f"mcp({item})" for item in self.allowed_mcp_tools]
                settings_payload = {
                    "allowNonWorkspaceAccess": False,
                    "enableTerminalSandbox": True,
                    "permissions": {
                        "allow": [
                            f"read_file({work_cwd})",
                            "read_file(/tmp/.gemini/antigravity-cli)",
                            "command(*)",
                            *mcp_allows,
                        ],
                        "deny": [
                            "write_file(*)",
                            "command(curl)",
                            "command(wget)",
                            "command(ssh)",
                            "command(nc)",
                            "command(env)",
                            "command(printenv)",
                            "read_url(*)",
                            "execute_url(*)",
                            "read_file(/run)",
                            "write_file(/run)",
                            "read_file(/tmp/.gemini/config)",
                            "write_file(/tmp/.gemini/config)",
                            "read_file(/tmp/.gemini/antigravity)",
                            "write_file(/tmp/.gemini/antigravity)",
                            "write_file(/tmp/.gemini)",
                        ],
                    },
                }
            else:
                settings_payload = {
                    "toolPermission": "strict",
                    "allowNonWorkspaceAccess": False,
                    "enableTerminalSandbox": True,
                    "permissions": {
                        "deny": [
                            "command(*)",
                            "read_file(*)",
                            "write_file(*)",
                            "read_url(*)",
                            "execute_url(*)",
                            "mcp(*)",
                        ]
                    },
                }
            if env.get("GEMINI_API_KEY"):
                settings_payload["modelProvider"] = "gemini"
            cmd = [
                "agy",
                "--no-server",
                "--disable-slash-commands",
            ]
            if self.resume_conversation_id:
                cmd.extend(["--resume", self.resume_conversation_id])
            cmd.extend([
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--model",
                self.model,
            ])
            if self.effort and "orchestrator" not in self.model.lower():
                cmd.extend(["--effort", self.effort])
            effective_prompt = prompt
            if schema:
                if self.agentic_mode:
                    effective_prompt = (
                        prompt
                        + "\n\nOUTPUT REQUIREMENT: Respond with ONLY a single strict JSON object matching this JSON Schema (no markdown prose):\n"
                        + json.dumps(schema, ensure_ascii=False, sort_keys=True)
                    )
                else:
                    cmd.extend(["--json-schema", str(schema_file)])
            cmd.extend([
                "--settings",
                json.dumps(settings_payload, separators=(",", ":")),
            ])
            stdin_payload = (
                json.dumps(
                    {"event": "user", "message": {"content": effective_prompt}},
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            )
            start = time.monotonic()
            allowed_mcp_set = set(self.allowed_mcp_tools)
            ctl_dir = Path(self.session_ctl_dir) if self.session_ctl_dir else None
            pause_flag = (ctl_dir / "pause") if ctl_dir is not None else None
            ev_writer = _SessionEventWriter(ctl_dir)
            live_conv_id = self.resume_conversation_id
            pause_triggered = False
            step_text_buf: dict[int, str] = {}
            step_last_flush: dict[int, float] = {}

            def _should_pause() -> bool:
                nonlocal pause_triggered
                if pause_flag is not None and pause_flag.exists():
                    pause_triggered = True
                    return True
                return False

            def _summarize_tool_params(tname: str, step: dict[str, Any]) -> str:
                tinfo = step.get("tool_info") or {}
                params = tinfo.get("parameters") if isinstance(tinfo, dict) else {}
                if not isinstance(params, dict):
                    return ""
                if tname == "run_command":
                    return str(params.get("CommandLine") or "")[:240]
                for key in ("Path", "path", "FilePath", "TargetFile", "Query", "Pattern", "ToolName"):
                    val = params.get(key)
                    if val:
                        return str(val)[:240]
                return ""

            def _flush_step_text(sidx: int, *, final: bool = False) -> None:
                txt = step_text_buf.get(sidx, "").strip()
                if not txt:
                    return
                ev_writer.append(
                    "agent_message" if final else "agent_progress",
                    step_index=sidx,
                    text=txt,
                )
                step_last_flush[sidx] = time.monotonic()
                if final:
                    step_text_buf.pop(sidx, None)
                    step_last_flush.pop(sidx, None)

            def _validate_live_line(raw_line: str) -> None:
                nonlocal live_conv_id
                line = raw_line.strip()
                if not line:
                    return
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    return
                if not isinstance(ev, dict):
                    return
                etype = ev.get("event")
                if etype == "init":
                    cid = str(ev.get("conversation_id") or "").strip()
                    if cid:
                        live_conv_id = cid
                        _write_session_meta(ctl_dir, {"conversation_id": cid, "model": self.model, "status": "running"})
                        ev_writer.append("init", conversation_id=cid, model=self.model)
                    return
                if etype == "step_update":
                    step = ev.get("step_update") or {}
                    if not isinstance(step, dict):
                        return
                    cid = str(step.get("conversation_id") or "").strip()
                    if cid and cid != live_conv_id:
                        live_conv_id = cid
                        _write_session_meta(ctl_dir, {"conversation_id": cid, "model": self.model})
                    self._validate_step_update(step, allowed_mcp_set)
                    if ctl_dir is None:
                        return
                    stype = str(step.get("step_type") or "")
                    sstate = str(step.get("state") or "")
                    sidx = int(step.get("step_index") or 0)
                    if stype == "tool":
                        tname = str(step.get("tool_name") or "")
                        if tname and sstate in ("ACTIVE", "DONE"):
                            ev_writer.append(
                                "tool_start" if sstate == "ACTIVE" else "tool_done",
                                step_index=sidx,
                                tool_name=tname,
                                detail=_summarize_tool_params(tname, step),
                            )
                    elif stype in ("agent_response", "assistant", "planner_response", "message"):
                        delta = str(step.get("text_delta") or "")
                        full_txt = str(step.get("response") or step.get("text") or step.get("content") or "")
                        if delta:
                            step_text_buf[sidx] = step_text_buf.get(sidx, "") + delta
                        elif full_txt and not step_text_buf.get(sidx):
                            step_text_buf[sidx] = full_txt
                        if sstate == "DONE":
                            _flush_step_text(sidx, final=True)
                        elif step_text_buf.get(sidx):
                            now_t = time.monotonic()
                            if now_t - step_last_flush.get(sidx, 0.0) >= 1.2:
                                _flush_step_text(sidx, final=False)

            def _exec_agy() -> subprocess.CompletedProcess[str]:
                if self._run_cmd is subprocess.run:
                    return _run_streaming_with_idle_timeout(
                        cmd,
                        cwd=work_cwd,
                        env=env,
                        stdin_data=stdin_payload,
                        idle_timeout_s=float(self.timeout_s),
                        max_timeout_s=3600.0,
                        on_stdout_line=_validate_live_line,
                        should_pause=_should_pause if pause_flag is not None else None,
                    )
                res_proc = self._run_cmd(
                    cmd,
                    cwd=work_cwd,
                    env=env,
                    input=stdin_payload,
                    timeout=self.timeout_s,
                    capture_output=True,
                    text=True,
                )
                for ln in (res_proc.stdout or "").splitlines():
                    _validate_live_line(ln)
                if pause_flag is not None and pause_flag.exists():
                    _should_pause()
                return res_proc

            try:
                proc = _exec_agy()
            except subprocess.TimeoutExpired as exc:
                raise OSError(f"agy idle-timed out after {self.timeout_s}s without stream activity") from exc
            if proc.returncode and not pause_triggered and "authentication failed or timed out" in (proc.stderr or "").lower():
                time.sleep(2)
                try:
                    proc = _exec_agy()
                except subprocess.TimeoutExpired as exc:
                    raise OSError(f"agy idle-timed out after {self.timeout_s}s without stream activity (retry)") from exc

            for rem_idx in list(step_text_buf.keys()):
                _flush_step_text(rem_idx, final=True)

            result_payload: dict[str, Any] | None = None
            usage: dict[str, Any] = {}
            tools_used: list[str] = []
            last_text_step = ""
            for raw_line in proc.stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("event") == "init":
                    cid = str(ev.get("conversation_id") or "").strip()
                    if cid:
                        live_conv_id = cid
                elif ev.get("event") == "step_update":
                    step = ev.get("step_update") or {}
                    if not isinstance(step, dict):
                        continue
                    self._validate_step_update(step, allowed_mcp_set)
                    stype = step.get("step_type")
                    if stype in ("agent_response", "assistant", "planner_response", "message"):
                        cand_txt = str(step.get("response") or step.get("text") or step.get("content") or "").strip()
                        if not cand_txt:
                            for subkey in ("planner_response", "assistant", "message"):
                                sub = step.get(subkey)
                                if isinstance(sub, dict):
                                    cand_txt = str(sub.get("response") or sub.get("text") or sub.get("content") or "").strip()
                                    if cand_txt:
                                        break
                        if cand_txt:
                            last_text_step = cand_txt
                    if stype == "tool" and step.get("state") == "DONE":
                        tname = str(step.get("tool_name") or "")
                        if tname:
                            tools_used.append(tname)
                elif ev.get("event") == "result":
                    res_obj = ev.get("result")
                    if isinstance(res_obj, dict):
                        result_payload = res_obj
                        cid = str(res_obj.get("conversation_id") or "").strip()
                        if cid:
                            live_conv_id = cid
                        raw_usage = res_obj.get("usage")
                        usage = raw_usage if isinstance(raw_usage, dict) else {}

            in_tok = int(usage.get("input_tokens", 0))
            out_tok = int(usage.get("output_tokens", 0))
            stats: dict[str, Any] = {
                "provider": self.name,
                "model_requested": self.model,
                "effort_requested": self.effort,
                "agentic_mode": self.agentic_mode,
                "conversation_id": live_conv_id,
                "tools_used": tools_used[:50],
                "duration_ms": round((time.monotonic() - start) * 1000),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
            }

            interrupted_reason = str((result_payload or {}).get("finished_reason") or "").lower()
            if pause_triggered or (pause_flag is not None and pause_flag.exists()) or interrupted_reason == "interrupted":
                if pause_flag is not None:
                    try:
                        pause_flag.unlink(missing_ok=True)
                    except OSError:
                        pass
                _write_session_meta(ctl_dir, {"conversation_id": live_conv_id, "status": "paused"})
                ev_writer.append("paused", conversation_id=live_conv_id, reason="operator_pause")
                raise SessionPausedInterrupt(
                    conversation_id=live_conv_id,
                    metadata=stats,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                )

            if proc.returncode:
                err_tail = (proc.stderr or "").strip()[-400:]
                raise OSError(f"agy exited with status {proc.returncode}: {err_tail}")

            if result_payload is None or result_payload.get("status") != "SUCCESS":
                raise OSError("unconfirmed agy result")

            if not schema:
                resp_text = str(result_payload.get("response") or "").strip() or last_text_step
                if resp_text and ctl_dir is not None:
                    ev_writer.append("turn_done", conversation_id=live_conv_id, text=resp_text)
                return ProviderResult(reply={"text": resp_text}, metadata=stats, input_tokens=in_tok, output_tokens=out_tok)
            try:
                raw_reply = result_payload.get("structured_output")
                if isinstance(raw_reply, dict):
                    reply = raw_reply
                else:
                    resp_text = str(result_payload.get("response") or "").strip() or last_text_step
                    reply = _extract_json_reply(resp_text)
                validate_json_schema(reply, schema)
            except (TypeError, ValueError) as exc:
                fin = str(result_payload.get("finished_reason") or "")
                raise RejectedReply(
                    stats,
                    f"{exc} (finished_reason={fin}, tools={len(tools_used)}, resp_len={len(str(result_payload.get('response') or ''))})",
                ) from exc
            return ProviderResult(reply=reply, metadata=stats, input_tokens=in_tok, output_tokens=out_tok)


class DshProvider:
    """Isolated DeepSeek Harness (`@deepseek-ai/dsh`) headless CLI provider with NDJSON tool/usage audit."""

    name = "dsh"
    DISALLOWED_TOOLS = frozenset(
        {"bash", "pwsh", "shell", "web_search", "web_fetch", "subagent", "subagent_fork", "agent_team"}
    )
    WRITE_TOOLS = frozenset({"edit", "write", "write_file", "edit_file", "delete", "apply_patch"})

    def __init__(
        self,
        model: str = "deepseek-v4-pro",
        effort: str = "high",
        *,
        agentic_mode: str = "",
        workspace_dir: str = "",
        dsh_bin: str = "/opt/dsh/node_modules/.bin/dsh",
        timeout_s: int = 360,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ):
        self.model = model
        self.effort = effort
        self.agentic_mode = agentic_mode
        self.workspace_dir = workspace_dir
        self.dsh_bin = dsh_bin
        self.timeout_s = timeout_s
        self._run_cmd = run_cmd or subprocess.run

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult:
        with tempfile.TemporaryDirectory() as folder:
            dsh_home = Path(folder) / "dsh-home"
            dsh_home.mkdir(mode=0o700, parents=True, exist_ok=True)
            patch_lines = [
                "- id: agent-default-model",
                "  config:",
                "    provider: deepseek-official",
                f"    model: {self.model}",
                "- id: session-telemetry-otel",
                "  disabled: true",
                "- id: tool-bash",
                "  disabled: true",
                "- id: tool-pwsh",
                "  disabled: true",
                "- id: tool-web",
                "  disabled: true",
                "- id: tool-subagent",
                "  disabled: true",
                "- id: tool-subagent-fork",
                "  disabled: true",
                "- id: tool-agent-team",
                "  disabled: true",
                "- id: tool-jobs",
                "  disabled: true",
            ]
            if not self.agentic_mode:
                patch_lines.extend([
                    "- id: tool-fs",
                    "  disabled: true",
                    "- id: tool-fs-search",
                    "  disabled: true",
                ])
            patch_file = Path(folder) / "patch.yml"
            patch_file.write_text("\n".join(patch_lines) + "\n", encoding="utf-8")

            env = {
                k: os.environ[k]
                for k in ("PATH", "HOME", "LANG", "DEEPSEEK_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
                if k in os.environ
            }
            env["DSH_HOME"] = str(dsh_home)
            env["NARB_DISABLE_NATIVE_CACHE"] = "1"

            work_cwd = self.workspace_dir if (self.agentic_mode and self.workspace_dir) else folder
            perm_mode = "workspace-write" if self.agentic_mode == "edit" else "read-only"
            cmd = [
                "node",
                self.dsh_bin,
                "--profile",
                "headless",
                "--patch",
                str(patch_file),
                "--permission-mode",
                perm_mode,
                "--approval-policy",
                "never",
                "--json",
                "-",
            ]
            full_prompt = (
                prompt
                + "\n\nOUTPUT REQUIREMENT: Respond with ONLY a single strict JSON object matching this JSON Schema (no markdown prose):\n"
                + json.dumps(schema, ensure_ascii=False, sort_keys=True)
                if schema
                else prompt
            )
            start = time.monotonic()
            try:
                if self._run_cmd is subprocess.run:
                    proc = _run_streaming_with_idle_timeout(
                        cmd,
                        cwd=work_cwd,
                        env=env,
                        stdin_data=full_prompt,
                        idle_timeout_s=float(self.timeout_s),
                        max_timeout_s=3600.0,
                    )
                else:
                    proc = self._run_cmd(
                        cmd,
                        cwd=work_cwd,
                        env=env,
                        input=full_prompt,
                        timeout=self.timeout_s,
                        capture_output=True,
                        text=True,
                    )
            except subprocess.TimeoutExpired as exc:
                raise OSError(f"dsh idle-timed out after {self.timeout_s}s without stream activity") from exc
            if proc.returncode:
                err_tail = (proc.stderr or "").strip()[-400:]
                raise OSError(f"dsh exited with status {proc.returncode}: {err_tail}")

            final_text = ""
            last_text = ""
            tools_used: list[str] = []
            in_tok = 0
            out_tok = 0
            cache_read_tok = 0
            completed = False

            for raw_line in proc.stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = ev.get("type")
                if etype == "tool_call":
                    tname = str(ev.get("tool") or "")
                    if not self.agentic_mode:
                        raise RejectedReply(
                            {"provider": self.name, "model_requested": self.model, "tool": tname},
                            f"disallowed tool event from dsh: {tname}",
                        )
                    if tname in self.DISALLOWED_TOOLS or tname.startswith("web_"):
                        raise RejectedReply(
                            {"provider": self.name, "model_requested": self.model, "tool": tname},
                            f"disallowed agentic tool from dsh: {tname}",
                        )
                    if self.agentic_mode == "review" and tname in self.WRITE_TOOLS:
                        raise RejectedReply(
                            {"provider": self.name, "model_requested": self.model, "tool": tname},
                            f"disallowed write tool during review: {tname}",
                        )
                    if tname:
                        tools_used.append(tname)
                elif etype == "status" and ev.get("phase") == "step_end":
                    u = ev.get("usage")
                    if isinstance(u, dict):
                        in_tok += int(u.get("inputTokens", 0)) + int(u.get("cacheReadTokens", 0))
                        out_tok += int(u.get("outputTokens", 0))
                        cache_read_tok += int(u.get("cacheReadTokens", 0))
                elif etype == "text":
                    txt = str(ev.get("text") or "").strip()
                    if txt:
                        last_text = txt
                elif etype == "final":
                    reason = ev.get("reason")
                    completed = isinstance(reason, dict) and reason.get("kind") == "completed"
                    final_text = str(ev.get("text") or "").strip()

            if not completed and not final_text and not last_text:
                raise OSError("unconfirmed dsh result")

            stats: dict[str, Any] = {
                "provider": self.name,
                "model_requested": self.model,
                "effort_requested": self.effort,
                "agentic_mode": self.agentic_mode,
                "tools_used": tools_used[:80],
                "duration_ms": round((time.monotonic() - start) * 1000),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cache_read_tokens": cache_read_tok,
            }
            if not schema:
                return ProviderResult(
                    reply={"text": (final_text or last_text).strip()},
                    metadata=stats,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                )
            try:
                reply = _extract_json_reply(final_text or last_text)
                validate_json_schema(reply, schema)
            except (TypeError, ValueError) as exc:
                raise RejectedReply(stats, f"{exc} (tools={len(tools_used)}, resp_len={len(final_text or last_text)})") from exc
            return ProviderResult(reply=reply, metadata=stats, input_tokens=in_tok, output_tokens=out_tok)


class FakeProvider:
    """Deterministic test provider supporting scripted replies and tool/schema fault injection."""

    def __init__(
        self,
        handler: Callable[[str, dict[str, Any]], dict[str, Any]],
        *,
        name: str = "fake",
        model: str = "fake-model",
        effort: str = "low",
        input_tokens: int = 100,
        output_tokens: int = 50,
    ):
        self.handler = handler
        self.name = name
        self.model = model
        self.effort = effort
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult:
        self.calls.append((prompt, schema))
        raw = self.handler(prompt, schema)
        stats = {
            "provider": self.name,
            "model_requested": self.model,
            "effort_requested": self.effort,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }
        if isinstance(raw, dict) and raw.get("__tool_call__"):
            raise RejectedReply(stats, "disallowed tool call event")
        if schema:
            try:
                validate_json_schema(raw, schema)
            except ValueError as exc:
                raise RejectedReply(stats, str(exc)) from exc
            reply_out: Any = raw
        else:
            reply_out = raw if isinstance(raw, dict) else {"text": str(raw)}
        return ProviderResult(
            reply=reply_out,
            metadata=stats,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )
