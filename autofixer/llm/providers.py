"""Isolated LLM providers (CLI and HTTP) with strict JSON Schema output enforcement."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import posixpath
import re
import selectors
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
    from json_utils import loads_strict  # type: ignore[no-redef]


def _run_streaming_with_idle_timeout(
    cmd: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str],
    stdin_data: str,
    idle_timeout_s: float,
    max_timeout_s: float = 3600.0,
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
    started = time.monotonic()
    last_activity = started

    try:
        while sel.get_map():
            now = time.monotonic()
            idle_rem = idle_timeout_s - (now - last_activity)
            max_rem = max_timeout_s - (now - started)
            if idle_rem <= 0 or max_rem <= 0:
                proc.kill()
                proc.wait(timeout=5)
                raise subprocess.TimeoutExpired(cmd, idle_timeout_s if idle_rem <= 0 else max_timeout_s)
            wait_s = min(0.5, idle_rem, max_rem)
            events = sel.select(timeout=wait_s)
            if not events:
                if proc.poll() is not None:
                    for key in list(sel.get_map().values()):
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            (out_chunks if key.data == "stdout" else err_chunks).append(chunk)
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
        rc = proc.wait(timeout=15)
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
        system = (
            "Return ONLY one valid JSON object matching this JSON Schema. "
            "No markdown fences, comments, or extra prose.\nSCHEMA\n"
            + json.dumps(schema, ensure_ascii=False, sort_keys=True)
        )
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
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
            content = envelope["choices"][0]["message"]["content"]
            reply = loads_strict(content)
            validate_json_schema(reply, schema)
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
                "--output-schema",
                str(schema_file),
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
            try:
                reply = loads_strict(result_file.read_text(encoding="utf-8"))
                validate_json_schema(reply, schema)
            except ValueError as exc:
                raise RejectedReply(stats, str(exc)) from exc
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
                "--json-schema",
                json.dumps(schema),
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
            if not isinstance(envelope, dict) or envelope.get("is_error") or not isinstance(envelope.get("structured_output"), dict):
                raise RejectedReply(stats, "claude structured output missing or errored")
            reply = envelope["structured_output"]
            try:
                validate_json_schema(reply, schema)
            except ValueError as exc:
                raise RejectedReply(stats, str(exc)) from exc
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
        """Validate shell commands against sensitive paths and network/mutating binaries without brittle shlex failures."""
        raw = re.sub(r"\\\r?\n", " ", cmd_line).strip()
        if not raw:
            return False

        # 1. Hard-block sensitive system/auth paths anywhere in the command (even inside quotes).
        if re.search(r"(?:^|[\s\"'=:/;(&|])(?:/run(?:/|$|[\s\"'|;&)])|/etc/|/proc/|/sys/|/root(?:/|$|[\s\"'|;&)]))", raw):
            return False
        allowed_gemini_prefix = "/tmp/.gemini/antigravity-cli/mcp"
        for m in re.finditer(r"/tmp/\.gemini[^\s\"'|;&)]*", raw):
            tok = m.group(0)
            if ".." in tok:
                return False
            if not (tok == allowed_gemini_prefix or tok.startswith(allowed_gemini_prefix + "/")):
                return False

        # 2. Build an unquoted skeleton tolerating unbalanced quotes and multiline loops.
        out: list[str] = []
        in_single = False
        in_double = False
        escaped = False
        for ch in raw:
            if escaped:
                escaped = False
                if not in_single and not in_double:
                    out.append(ch)
                continue
            if ch == "\\" and not in_single:
                escaped = True
                if not in_double:
                    out.append(" ")
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
                out.append(" ")
                continue
            if ch == '"' and not in_single:
                in_double = not in_double
                out.append(" ")
                continue
            if not in_single and not in_double:
                out.append(ch)
        unquoted = "".join(out)

        # Strip harmless stderr redirects before checking for output file writes.
        redir_check = re.sub(r"\b2\s*>\s*/dev/null\b", " ", unquoted)
        redir_check = re.sub(r"\b2\s*>&\s*1\b", " ", redir_check)
        redir_check = re.sub(r"&>\s*/dev/null\b", " ", redir_check)
        if ">" in redir_check:
            return False

        blocked_binaries = frozenset(
            {
                "curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat", "netcat", "socat",
                "rm", "rmdir", "mv", "chmod", "chown", "sudo", "su", "env", "printenv",
                "kill", "pkill", "dd", "mkfs", "git",
            }
        )
        forbidden_find_flags = frozenset(
            {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fls", "-fprint", "-fprint0", "-fprintf"}
        )

        # Split unquoted skeleton into command segments across pipes, chains, subshells, and control keywords.
        normalized_seg = re.sub(r"\$\(|[`()]", ";", redir_check)
        segments = re.split(r"(?:\|\||&&|[|;\r\n])", normalized_seg)
        for seg in segments:
            words = seg.strip().split()
            if not words:
                continue
            # Skip shell loop/conditional prefixes and leading VAR=val assignments.
            idx = 0
            while idx < len(words):
                w = words[idx]
                if w in ("for", "while", "until", "if", "elif"):
                    idx = len(words)
                    break
                if w in ("do", "then", "else", "done", "fi", "!", "time"):
                    idx += 1
                    continue
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", w):
                    idx += 1
                    continue
                break
            if idx >= len(words):
                continue
            cmd_words = words[idx:]
            first = cmd_words[0].rsplit("/", 1)[-1]
            if first in blocked_binaries:
                return False
            if first == "cd":
                if len(cmd_words) >= 2:
                    dest = cmd_words[1]
                    if ".." in dest or (dest.startswith("/") and not dest.startswith("/workspace")):
                        return False
                continue
            if first == "find" and any(w in forbidden_find_flags for w in cmd_words[1:]):
                return False
        return True

    @classmethod
    def _check_readonly_command(cls, cmd_line: str) -> str | None:
        return None if cls._is_safe_readonly_command(cmd_line) else "disallowed shell command"

    def __init__(
        self,
        model: str = "gemini-4-neon-high",
        effort: str = "high",
        *,
        agentic_mode: str = "",
        workspace_dir: str = "",
        allowed_mcp_tools: tuple[str, ...] = (),
        timeout_s: int = 180,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ):
        self.model = model
        self.effort = effort
        self.agentic_mode = agentic_mode
        self.workspace_dir = workspace_dir
        self.allowed_mcp_tools = tuple(allowed_mcp_tools)
        self.timeout_s = timeout_s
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
                cmd_allows = [f"command({c})" for c in sorted(self.SAFE_SEARCH_COMMANDS)]
                cmd_denies = [f"command({c})" for c in self.DENIED_COMMANDS]
                settings_payload: dict[str, Any] = {
                    "agentMode": "accept-edits",
                    "allowNonWorkspaceAccess": False,
                    "enableTerminalSandbox": True,
                    "permissions": {
                        "allow": [
                            f"read_file({work_cwd})",
                            "read_file(/tmp/.gemini/antigravity-cli)",
                            f"write_file({work_cwd})",
                            *cmd_allows,
                            *mcp_allows,
                        ],
                        "deny": [
                            *cmd_denies,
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
                cmd_allows = [f"command({c})" for c in sorted(self.SAFE_SEARCH_COMMANDS)]
                cmd_denies = [f"command({c})" for c in self.DENIED_COMMANDS]
                settings_payload = {
                    "allowNonWorkspaceAccess": False,
                    "enableTerminalSandbox": True,
                    "permissions": {
                        "allow": [
                            f"read_file({work_cwd})",
                            "read_file(/tmp/.gemini/antigravity-cli)",
                            *cmd_allows,
                            *mcp_allows,
                        ],
                        "deny": [
                            "write_file(*)",
                            *cmd_denies,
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
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--model",
                self.model,
            ]
            if self.effort and "orchestrator" not in self.model.lower():
                cmd.extend(["--effort", self.effort])
            effective_prompt = prompt
            if self.agentic_mode:
                # Avoid `--json-schema` in multi-step agentic sessions where agy can return an empty final reply.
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

            def _exec_agy() -> subprocess.CompletedProcess[str]:
                if self._run_cmd is subprocess.run:
                    return _run_streaming_with_idle_timeout(
                        cmd,
                        cwd=work_cwd,
                        env=env,
                        stdin_data=stdin_payload,
                        idle_timeout_s=float(self.timeout_s),
                        max_timeout_s=3600.0,
                    )
                return self._run_cmd(
                    cmd,
                    cwd=work_cwd,
                    env=env,
                    input=stdin_payload,
                    timeout=self.timeout_s,
                    capture_output=True,
                    text=True,
                )

            try:
                proc = _exec_agy()
            except subprocess.TimeoutExpired as exc:
                raise OSError(f"agy idle-timed out after {self.timeout_s}s without stream activity") from exc
            if proc.returncode and "authentication failed or timed out" in (proc.stderr or "").lower():
                time.sleep(2)
                try:
                    proc = _exec_agy()
                except subprocess.TimeoutExpired as exc:
                    raise OSError(f"agy idle-timed out after {self.timeout_s}s without stream activity (retry)") from exc
            if proc.returncode:
                err_tail = (proc.stderr or "").strip()[-400:]
                raise OSError(f"agy exited with status {proc.returncode}: {err_tail}")

            result_payload: dict[str, Any] | None = None
            usage: dict[str, Any] = {}
            tools_used: list[str] = []
            last_text_step = ""
            allowed_mcp_set = set(self.allowed_mcp_tools)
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
                if ev.get("event") == "step_update":
                    step = ev.get("step_update") or {}
                    if not isinstance(step, dict):
                        continue
                    stype = step.get("step_type")
                    if stype == "subagent":
                        if not self.agentic_mode:
                            raise RejectedReply(
                                {"provider": self.name, "model_requested": self.model},
                                "disallowed subagent event from agy",
                            )
                        continue
                    if stype in ("assistant", "planner_response", "message"):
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
                    if stype == "tool":
                        if not self.agentic_mode:
                            if step.get("state") in (None, "DONE"):
                                raise RejectedReply(
                                    {"provider": self.name, "model_requested": self.model},
                                    "disallowed tool event from agy",
                                )
                            continue
                        tname = str(step.get("tool_name") or "")
                        step_state = step.get("state")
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
                        if step.get("state") == "DONE" and tname:
                            tools_used.append(tname)
                elif ev.get("event") == "result":
                    res_obj = ev.get("result")
                    if isinstance(res_obj, dict):
                        result_payload = res_obj
                        raw_usage = res_obj.get("usage")
                        usage = raw_usage if isinstance(raw_usage, dict) else {}

            if result_payload is None or result_payload.get("status") != "SUCCESS":
                raise OSError("unconfirmed agy result")

            in_tok = int(usage.get("input_tokens", 0))
            out_tok = int(usage.get("output_tokens", 0))
            stats: dict[str, Any] = {
                "provider": self.name,
                "model_requested": self.model,
                "effort_requested": self.effort,
                "agentic_mode": self.agentic_mode,
                "tools_used": tools_used[:50],
                "duration_ms": round((time.monotonic() - start) * 1000),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
            }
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
        try:
            validate_json_schema(raw, schema)
        except ValueError as exc:
            raise RejectedReply(stats, str(exc)) from exc
        return ProviderResult(
            reply=raw,
            metadata=stats,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )
