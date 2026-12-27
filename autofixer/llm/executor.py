"""Isolated `autofixer-author` Docker invocation with first-class proxy and VPN sidecar routing."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Callable, Literal
import urllib.error
import urllib.request

from ..core.json_utils import loads_strict
from .providers import ProviderResult, RejectedReply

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
                if "host.docker.internal" in self.network.proxy_url:
                    extra_args.extend(["--add-host", "host.docker.internal:host-gateway"])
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
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": net.proxy_url, "https": net.proxy_url})
            )
            req = urllib.request.Request(net.healthcheck_url, method="HEAD")
            try:
                with opener.open(req, timeout=10) as resp:
                    if resp.status >= 500:
                        raise VpnPreflightError(f"proxy healthcheck HTTP {resp.status}")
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
        mounts: list[str] = []
        if auth_file is not None:
            if auth_file.is_symlink() or not auth_file.is_file():
                raise OSError("provider auth file missing or symlinked")
            mounts.extend(["-v", f"{auth_file.resolve()}:/run/provider-auth:ro"])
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
            raw = subprocess.check_output(
                cmd,
                cwd=self.compose_root,
                env=env,
                input=packet,
                stderr=subprocess.PIPE,
                text=True,
                timeout=190,
            )
        parsed = loads_strict(raw)
        if "rejected" in parsed:
            raise RejectedReply(parsed["rejected"])
        return ProviderResult(
            reply=parsed["reply"],
            metadata=parsed["metadata"],
            input_tokens=int(parsed.get("input_tokens", 0)),
            output_tokens=int(parsed.get("output_tokens", 0)),
        )
