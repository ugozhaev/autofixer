"""Isolated `autofixer-author` Docker invocation with first-class proxy and VPN sidecar routing."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Literal
import urllib.error
import urllib.parse
import urllib.request

from ..core.json_utils import loads_strict
from ..core.models import McpServerConfig
from ..core.security import redact_text
from .providers import LLMProvider, ProviderResult, RejectedReply

NetworkMode = Literal["direct", "proxy", "vpn_sidecar"]


@dataclass(frozen=True)
class AgenticContext:
    workspace_dir: Path
    mode: Literal["edit", "review"]
    mcp_servers: tuple[McpServerConfig, ...] = ()
    timeout_s: int = 300
    session_dir: Path | None = None
    resume_conversation_id: str = ""
    run_id: str = ""


class SessionPausedError(Exception):
    """Raised when an isolated author container cleanly pauses an interactive session."""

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


class VpnPreflightError(OSError):
    pass


@dataclass(frozen=True)
class NetworkConfig:
    mode: NetworkMode = "direct"
    require_vpn: bool = False
    proxy_url: str = ""
    no_proxy: str = "localhost,127.0.0.1"
    vpn_service: str = "autofixer-vpn"
    healthcheck_url: str = ""


def native_cli(name: str) -> Path:
    executable = shutil.which(name)
    if not executable:
        raise OSError(f"missing CLI binary on host: {name}")
    path = Path(executable).resolve(strict=True)
    if name == "codex" and path.name == "codex.js":
        arch = {"x86_64": "x64", "aarch64": "arm64"}[platform.machine()]
        package = path.parents[1] / "node_modules" / "@openai" / ("codex-linux-" + arch)
        path = package / "vendor" / (platform.machine() + "-unknown-linux-musl") / "bin/codex"
    with path.open("rb") as fh:
        if fh.read(4) != b"\x7fELF" or not os.access(path, os.X_OK):
            raise OSError(f"native Linux ELF executable required for {name}: {path}")
    return path


def default_auth_file(provider: str) -> Path | None:
    home = Path.home()
    if provider == "codex":
        return Path(os.environ.get("CODEX_HOME", str(home / ".codex"))) / "auth.json"
    if provider == "claude":
        return home / ".claude/.credentials.json"
    if provider in ("deepseek", "openai-compat", "dsh"):
        env_path = os.environ.get("AUTOFIXER_PROVIDER_AUTH_FILE", "").strip()
        if env_path:
            return Path(env_path)
        default_key = home / ".config/autofixer/deepseek.key"
        return default_key if default_key.is_file() else None
    if provider == "agy":
        env_dir = os.environ.get("AUTOFIXER_AGY_AUTH_DIR", "").strip()
        if env_dir:
            return Path(env_dir)
        env_key = os.environ.get("AUTOFIXER_AGY_API_KEY_FILE", "").strip()
        if env_key:
            return Path(env_key)
        default_dir = home / ".config/autofixer/agy-auth"
        return default_dir if default_dir.is_dir() else None
    return None


class AuthorExecutor:
    """Builds container commands and performs fail-closed VPN/proxy preflight for LLM calls."""

    def __init__(
        self,
        network: NetworkConfig | None = None,
        *,
        compose_root: Path | None = None,
        probe_fn: Callable[[NetworkConfig], bool] | None = None,
        run_fn: Callable[[list[str], str, dict[str, str]], str] | None = None,
    ):
        self.network = network or NetworkConfig()
        self.compose_root = compose_root or Path(__file__).resolve().parents[2]
        self._probe_fn = probe_fn
        self._run_fn = run_fn

    def build_compose_command(
        self,
        mounts: list[str] | None = None,
        *,
        run_id: str = "",
    ) -> tuple[list[str], dict[str, str]]:
        env = dict(os.environ)
        extra_args: list[str] = list(mounts or [])
        clean_run_id = str(run_id or "").strip()
        if clean_run_id:
            extra_args.extend(["--label", f"autofixer.run_id={clean_run_id}"])
        if self.network.mode == "vpn_sidecar":
            compose_file = "docker/vpn.compose.yaml"
            service = "autofixer-author-vpn"
        else:
            compose_file = "docker/author.compose.yaml"
            service = "autofixer-author"
            if self.network.mode == "proxy":
                if not self.network.proxy_url:
                    raise VpnPreflightError("proxy_url is required when network.mode == 'proxy'")
                env["AUTOFIXER_HTTP_PROXY"] = self.network.proxy_url
                env["AUTOFIXER_HTTPS_PROXY"] = self.network.proxy_url
                env["AUTOFIXER_ALL_PROXY"] = self.network.proxy_url
                env["AUTOFIXER_NO_PROXY"] = self.network.no_proxy
        cmd = [
            "docker",
            "compose",
            "-f",
            compose_file,
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            *extra_args,
            service,
            "python3",
            "-B",
            "-s",
            "/opt/author_entry.py",
        ]
        return cmd, env

    def _provider_mounts(self, provider: str, auth_file: Path | None = None) -> list[str]:
        mounts: list[str] = []
        cred = auth_file or default_auth_file(provider)
        if provider == "agy":
            binary = native_cli("agy")
            mounts.extend(["-v", f"{binary}:/usr/local/bin/agy:ro"])
            if cred is None or cred.is_symlink():
                raise OSError("provider auth dir or key file missing for agy (set AUTOFIXER_AGY_AUTH_DIR or AUTOFIXER_AGY_API_KEY_FILE)")
            if cred.is_dir():
                mounts.extend(["-v", f"{cred.resolve()}:/run/agy-auth:ro"])
            elif cred.is_file() and cred.stat().st_size:
                mounts.extend(["-v", f"{cred.resolve()}:/run/provider-auth:ro"])
            else:
                raise OSError("provider auth invalid for agy")
            return mounts
        if cred is None or cred.is_symlink() or not cred.is_file() or not cred.stat().st_size:
            raise OSError(f"provider auth file missing or invalid for {provider}")
        mounts.extend(["-v", f"{cred.resolve()}:/run/provider-auth:ro"])
        if provider in ("codex", "claude"):
            binary = native_cli(provider)
            mounts.extend(["-v", f"{binary}:/usr/local/bin/{provider}:ro"])
        elif provider == "dsh":
            node_bin = native_cli("node")
            dsh_dir = Path(os.environ.get("AUTOFIXER_DSH_DIR", "").strip() or (Path.home() / ".local/share/dsh"))
            if dsh_dir.is_symlink() or not (dsh_dir / "node_modules/.bin/dsh").exists():
                raise OSError(f"dsh installation missing or invalid: {dsh_dir}")
            mounts.extend([
                "-v", f"{node_bin}:/usr/local/bin/node:ro",
                "-v", f"{dsh_dir.resolve()}:/opt/dsh:ro",
            ])
        return mounts

    def preflight(self) -> None:
        """Fail closed when VPN/proxy is required and unreachable."""
        net = self.network
        if net.require_vpn and net.mode == "direct":
            raise VpnPreflightError("require_vpn=true forbids direct network mode")
        if net.mode == "proxy" and not net.proxy_url:
            raise VpnPreflightError("proxy_url missing for proxy mode")
        if not net.require_vpn and net.mode == "direct":
            return

        if self._probe_fn is not None:
            ok = self._probe_fn(net)
            if not ok:
                raise VpnPreflightError(f"VPN/proxy health check failed for mode={net.mode}")
            return

        if net.mode == "proxy" and net.healthcheck_url:
            proxy_host_url = net.proxy_url.replace("host.docker.internal", "127.0.0.1")
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_host_url, "https": proxy_host_url})
            )
            req = urllib.request.Request(net.healthcheck_url, method="GET")
            try:
                with opener.open(req, timeout=10) as resp:
                    if resp.status >= 500:
                        raise VpnPreflightError(f"proxy healthcheck HTTP {resp.status}")
            except urllib.error.HTTPError as exc:
                # 401/403 from an API endpoint still proves the proxy and TLS tunnel reached the upstream.
                if exc.code >= 500:
                    raise VpnPreflightError(f"proxy healthcheck HTTP {exc.code}") from exc
            except (urllib.error.URLError, OSError) as exc:
                raise VpnPreflightError(f"proxy healthcheck unreachable: {exc}") from exc
        elif net.mode == "vpn_sidecar":
            proc = subprocess.run(
                ["docker", "compose", "-f", "docker/vpn.compose.yaml", "ps", "--status", "running", "-q", net.vpn_service],
                cwd=self.compose_root,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                raise VpnPreflightError(f"VPN sidecar {net.vpn_service} is not running")

    def probe_provider(self, provider: str, *, auth_file: Path | None = None) -> str:
        self.preflight()
        mounts = self._provider_mounts(provider, auth_file)
        cmd, env = self.build_compose_command(mounts)
        packet = json.dumps({"provider": provider, "probe": True})
        if self._run_fn is not None:
            raw = self._run_fn(cmd, packet, env)
        else:
            raw = subprocess.check_output(
                cmd,
                cwd=self.compose_root,
                env=env,
                input=packet,
                stderr=subprocess.PIPE,
                text=True,
                timeout=45,
            )
        parsed = loads_strict(raw)
        return str(parsed["version"])

    def _build_mcp_config_file(
        self,
        servers: tuple[McpServerConfig, ...],
        tmp_dir: Path,
    ) -> tuple[Path | None, list[str], list[str]]:
        if not servers:
            return None, [], []
        mcp_map: dict[str, Any] = {}
        allowed_tools: list[str] = []
        hosts: list[str] = []
        for srv in servers:
            token = ""
            if srv.auth_env:
                token = os.environ.get(srv.auth_env, "").strip()
            elif srv.auth_json_path:
                auth_path = Path(srv.auth_json_path).expanduser()
                if auth_path.is_file() and not auth_path.is_symlink():
                    raw = json.loads(auth_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        token = str(raw.get(srv.auth_json_field, "")).strip()
            entry: dict[str, Any] = {
                "serverUrl": srv.url,
                "timeoutSeconds": srv.timeout_s,
            }
            if token:
                entry["headers"] = {"Authorization": f"Bearer {token}"}
            mcp_map[srv.name] = entry
            for tname in srv.allowed_tools:
                allowed_tools.append(f"{srv.name}/{tname}")
            host = (urllib.parse.urlparse(srv.url).hostname or "").strip()
            if host and host not in hosts:
                hosts.append(host)
        cfg_file = tmp_dir / "mcp_config.json"
        cfg_file.write_text(json.dumps({"mcpServers": mcp_map}), encoding="utf-8")
        os.chmod(cfg_file, 0o600)
        return cfg_file, allowed_tools, hosts

    def invoke(
        self,
        *,
        provider: str,
        model: str,
        effort: str,
        prompt: str,
        schema: dict[str, Any],
        auth_file: Path | None = None,
        endpoint: str = "",
        agentic: AgenticContext | None = None,
    ) -> ProviderResult:
        self.preflight()
        if self._run_fn is None:
            mounts = self._provider_mounts(provider, auth_file)
        elif auth_file is not None:
            if auth_file.is_symlink():
                raise OSError(f"provider auth path must not be a symlink: {auth_file}")
            target_mount = "/run/agy-auth:ro" if (provider == "agy" and auth_file.is_dir()) else "/run/provider-auth:ro"
            mounts = ["-v", f"{auth_file.resolve()}:{target_mount}"]
        else:
            mounts = []
        req_timeout = 390
        extra_no_proxy: list[str] = []
        allowed_mcp_tools: list[str] = []
        agentic_mode = ""
        workspace_in_container = ""
        inner_timeout = 360
        session_ctl_in_container = ""
        resume_conv_id = ""

        with tempfile.TemporaryDirectory(prefix="autofixer-mcp-") as mcp_tmp:
            if agentic is not None and provider in ("agy", "dsh"):
                agentic_mode = agentic.mode
                workspace_in_container = "/workspace"
                inner_timeout = agentic.timeout_s
                # Inner agy/dsh runner enforces idle-stream timeout; keep outer container cap generous (1h).
                req_timeout = max(3660, agentic.timeout_s + 60)
                ro_flag = "ro" if agentic.mode == "review" else "rw"
                mounts.extend(["-v", f"{agentic.workspace_dir.resolve()}:/workspace:{ro_flag}"])
                if provider == "agy":
                    if agentic.session_dir is not None:
                        sdir = agentic.session_dir.resolve()
                        gemini_dir = sdir / "gemini"
                        ctl_dir = sdir / "ctl"
                        gemini_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        ctl_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        mounts.extend([
                            "-v", f"{gemini_dir}:/tmp/.gemini:rw",
                            "-v", f"{ctl_dir}:/run/session-ctl:rw",
                        ])
                        session_ctl_in_container = "/run/session-ctl"
                        resume_conv_id = str(agentic.resume_conversation_id or "").strip()
                    cfg_file, allowed_mcp_tools, extra_no_proxy = self._build_mcp_config_file(
                        agentic.mcp_servers, Path(mcp_tmp)
                    )
                    if cfg_file is not None:
                        mounts.extend(["-v", f"{cfg_file.resolve()}:/run/mcp-config.json:ro"])

            cmd, env = self.build_compose_command(
                mounts,
                run_id=agentic.run_id if agentic is not None else "",
            )
            if extra_no_proxy and "AUTOFIXER_NO_PROXY" in env:
                existing_np = [x.strip() for x in env["AUTOFIXER_NO_PROXY"].split(",") if x.strip()]
                for h in extra_no_proxy:
                    if h not in existing_np:
                        existing_np.append(h)
                env["AUTOFIXER_NO_PROXY"] = ",".join(existing_np)

            packet = json.dumps(
                {
                    "provider": provider,
                    "model": model,
                    "effort": effort,
                    "text": prompt,
                    "schema": schema,
                    "endpoint": endpoint,
                    "agentic_mode": agentic_mode,
                    "workspace_dir": workspace_in_container,
                    "allowed_mcp_tools": allowed_mcp_tools,
                    "timeout_s": inner_timeout,
                    "session_ctl_dir": session_ctl_in_container,
                    "resume_conversation_id": resume_conv_id,
                },
                allow_nan=False,
            )
            if self._run_fn is not None:
                raw = self._run_fn(cmd, packet, env)
            else:
                try:
                    raw = subprocess.check_output(
                        cmd,
                        cwd=self.compose_root,
                        env=env,
                        input=packet,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=req_timeout,
                    )
                except subprocess.CalledProcessError as exc:
                    tail = redact_text((exc.stderr or "").strip())[-500:]
                    raise OSError(f"author container failed (rc={exc.returncode}): {tail}") from exc
        parsed = loads_strict(raw)
        if parsed.get("paused"):
            raise SessionPausedError(
                conversation_id=str(parsed.get("conversation_id") or ""),
                metadata=parsed.get("metadata") if isinstance(parsed.get("metadata"), dict) else {},
                input_tokens=int(parsed.get("input_tokens", 0)),
                output_tokens=int(parsed.get("output_tokens", 0)),
            )
        if "rejected" in parsed:
            reason = redact_text(str(parsed.get("reason") or "unusable model result"))
            raise RejectedReply(parsed["rejected"], reason)
        return ProviderResult(
            reply=parsed["reply"],
            metadata=parsed["metadata"],
            input_tokens=int(parsed.get("input_tokens", 0)),
            output_tokens=int(parsed.get("output_tokens", 0)),
        )

    def build_interactive_attach_command(
        self,
        *,
        session_dir: Path,
        conversation_id: str,
        model: str,
        effort: str = "high",
        mcp_servers: tuple[McpServerConfig, ...] = (),
        auth_file: Path | None = None,
    ) -> dict[str, Any]:
        """Build an isolated container command for interactive `agy --resume` TUI attach."""
        sdir = session_dir.resolve()
        ws_dir = sdir / "workspace"
        gemini_dir = sdir / "gemini"
        if not ws_dir.is_dir() or not gemini_dir.is_dir():
            raise ValueError("session workspace or gemini state directory missing")
        if not conversation_id.strip():
            raise ValueError("conversation_id required for interactive attach")
        mounts = self._provider_mounts("agy", auth_file)
        mounts.extend([
            "-w", "/workspace",
            "-v", f"{ws_dir}:/workspace:rw",
            "-v", f"{gemini_dir}:/tmp/.gemini:rw",
        ])
        allowed_mcp = [
            f"mcp({srv.name}/{tname})"
            for srv in mcp_servers
            for tname in srv.allowed_tools
        ]
        settings_payload = {
            "agentMode": "accept-edits",
            "allowNonWorkspaceAccess": False,
            "enableTerminalSandbox": True,
            "permissions": {
                "allow": [
                    "read_file(/workspace)",
                    "read_file(/tmp/.gemini/antigravity-cli)",
                    "write_file(/workspace)",
                    "command(*)",
                    *allowed_mcp,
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
        compose_file = "docker/vpn.compose.yaml" if self.network.mode == "vpn_sidecar" else "docker/author.compose.yaml"
        service = "autofixer-author-vpn" if self.network.mode == "vpn_sidecar" else "autofixer-author"
        env_out: dict[str, str] = {"HUSKY": "0", "COMPOSE_IGNORE_ORPHANS": "1"}
        if self.network.mode == "proxy" and self.network.proxy_url:
            env_out["AUTOFIXER_HTTP_PROXY"] = self.network.proxy_url
            env_out["AUTOFIXER_HTTPS_PROXY"] = self.network.proxy_url
            env_out["AUTOFIXER_ALL_PROXY"] = self.network.proxy_url
            env_out["AUTOFIXER_NO_PROXY"] = self.network.no_proxy
        inner_cmd = [
            "agy",
            "--no-server",
            "--resume",
            conversation_id.strip(),
            "--model",
            model,
        ]
        if effort and "orchestrator" not in model.lower():
            inner_cmd.extend(["--effort", effort])
        inner_cmd.extend(["--settings", json.dumps(settings_payload, separators=(",", ":"))])
        argv = [
            "docker",
            "compose",
            "-f",
            compose_file,
            "run",
            "--rm",
            "--no-deps",
            "-it",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            *mounts,
            service,
            *inner_cmd,
        ]
        return {
            "argv": argv,
            "cwd": str(self.compose_root),
            "env": env_out,
            "conversation_id": conversation_id.strip(),
        }


class ContainerLLMProvider:
    """Adapter presenting AuthorExecutor as an LLMProvider for ModelRouter."""

    def __init__(
        self,
        executor: AuthorExecutor,
        *,
        name: str,
        model: str,
        effort: str,
        endpoint: str = "",
        auth_file: Path | None = None,
    ):
        self.executor = executor
        self.name = name
        self.model = model
        self.effort = effort
        self.endpoint = endpoint
        self.auth_file = auth_file

    def structured(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        agentic: AgenticContext | None = None,
    ) -> ProviderResult:
        return self.executor.invoke(
            provider=self.name,
            model=self.model,
            effort=self.effort,
            prompt=prompt,
            schema=schema,
            auth_file=self.auth_file,
            endpoint=self.endpoint,
            agentic=agentic,
        )
