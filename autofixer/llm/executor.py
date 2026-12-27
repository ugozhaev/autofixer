"""Isolated `autofixer-author` Docker invocation with first-class proxy and VPN sidecar routing."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
from typing import Any, Callable, Literal
import urllib.error
import urllib.request

from ..core.json_utils import loads_strict
from ..core.security import redact_text
from .providers import LLMProvider, ProviderResult, RejectedReply

NetworkMode = Literal["direct", "proxy", "vpn_sidecar"]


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
    if provider in ("deepseek", "openai-compat"):
        env_path = os.environ.get("AUTOFIXER_PROVIDER_AUTH_FILE", "").strip()
        return Path(env_path) if env_path else None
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

    def build_compose_command(self, mounts: list[str] | None = None) -> tuple[list[str], dict[str, str]]:
        env = dict(os.environ)
        extra_args: list[str] = list(mounts or [])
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
    ) -> ProviderResult:
        self.preflight()
        mounts = self._provider_mounts(provider, auth_file) if self._run_fn is None else (
            ["-v", f"{auth_file.resolve()}:/run/provider-auth:ro"] if auth_file else []
        )
        cmd, env = self.build_compose_command(mounts)
        packet = json.dumps(
            {
                "provider": provider,
                "model": model,
                "effort": effort,
                "text": prompt,
                "schema": schema,
                "endpoint": endpoint,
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
                    timeout=190,
                )
            except subprocess.CalledProcessError as exc:
                tail = redact_text((exc.stderr or "").strip())[-500:]
                raise OSError(f"author container failed (rc={exc.returncode}): {tail}") from exc
        parsed = loads_strict(raw)
        if "rejected" in parsed:
            raise RejectedReply(parsed["rejected"])
        return ProviderResult(
            reply=parsed["reply"],
            metadata=parsed["metadata"],
            input_tokens=int(parsed.get("input_tokens", 0)),
            output_tokens=int(parsed.get("output_tokens", 0)),
        )


class ContainerLLMProvider:
    """Adapter presenting AuthorExecutor as an LLMProvider for ModelRouter."""

    def __init__(self, executor: AuthorExecutor, *, name: str, model: str, effort: str, endpoint: str = ""):
        self.executor = executor
        self.name = name
        self.model = model
        self.effort = effort
        self.endpoint = endpoint

    def structured(self, prompt: str, schema: dict[str, Any]) -> ProviderResult:
        return self.executor.invoke(
            provider=self.name,
            model=self.model,
            effort=self.effort,
            prompt=prompt,
            schema=schema,
            endpoint=self.endpoint,
        )
