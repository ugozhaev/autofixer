"""Cached, read-only external service availability monitor for Control API, Herdr, and Web UI."""
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import netrc
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
from typing import Any, Callable, Literal
import urllib.error
import urllib.parse
import urllib.request

from ..core.budgets import check_disk_space
from ..core.models import ProjectProfile, TrackerConfig
from ..core.security import redact_text
from ..trackers.base import TrackerError
from ..trackers.vibe import resolve_vibe_authorization
from ..vcs.hosting.base import lookup_netrc_credentials

ServiceKind = Literal["tracker", "hosting", "mcp", "runner", "monitor", "network", "observability", "storage"]
HealthState = Literal["ok", "auth_error", "unreachable", "error", "unknown"]

_KIND_ORDER: dict[str, int] = {
    "tracker": 0,
    "hosting": 1,
    "mcp": 2,
    "monitor": 3,
    "runner": 4,
    "network": 5,
    "observability": 6,
    "storage": 7,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class ServiceDescriptor:
    id: str
    name: str
    kind: ServiceKind
    subtype: str
    endpoint: str = ""
    sample_repo: str = ""
    token_env: str = ""
    auth_json_path: str = ""
    auth_json_field: str = "access_token"
    tracker_config: TrackerConfig | None = None
    projects: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceStatus:
    id: str
    name: str
    kind: ServiceKind
    status: HealthState
    detail: str = ""
    latency_ms: int = 0
    checked_at: str = ""
    projects: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "detail": redact_text(self.detail)[:120],
            "latency_ms": max(0, int(self.latency_ms)),
            "checked_at": self.checked_at,
            "projects": list(self.projects),
        }


def _display_name_for_kind(subtype: str) -> str:
    mapping = {
        "vibe": "Vibe",
        "github": "GitHub",
        "github_issues": "GitHub",
        "forgejo": "Forgejo",
        "forgejo_issues": "Forgejo",
        "bitbucket": "Bitbucket",
        "docker": "Docker",
        "remote": "Remote Runner",
        "proxy": "Proxy/VPN",
        "clickhouse": "ClickHouse",
    }
    return mapping.get(subtype.lower(), subtype or "Service")


def _host_label(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).hostname or ""
        return host
    except ValueError:
        return ""


def _read_netrc_auth(host: str, *, home: Path) -> str:
    if not host:
        return ""
    nrc_path = home / ".netrc"
    if not nrc_path.is_file() or nrc_path.is_symlink():
        return ""
    try:
        parsed = netrc.netrc(str(nrc_path))
        auth = parsed.authenticators(host)
        if not auth:
            return ""
        login, _, password = auth
        if not password:
            return ""
        if login:
            b64 = base64.b64encode(f"{login}:{password}".encode("utf-8")).decode("ascii")
            return f"Basic {b64}"
        return f"Bearer {password}"
    except (OSError, netrc.NetrcParseError):
        return ""


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout_s: float = 4.0,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return int(resp.status), ""
    except urllib.error.HTTPError as exc:
        return int(exc.code), f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        reason = redact_text(str(exc.reason or exc))[:100]
        return 0, reason or "unreachable"
    except (TimeoutError, socket.timeout):
        return 0, "timeout"
    except OSError as exc:
        return 0, redact_text(str(exc))[:100]


def _classify_http(code: int, err: str) -> tuple[HealthState, str]:
    if 200 <= code < 300:
        return "ok", f"HTTP {code}"
    if code in (401, 403):
        return "auth_error", f"HTTP {code}"
    if code == 0:
        return "unreachable", err or "unreachable"
    return "error", err or f"HTTP {code}"


def discover_services(
    profiles: list[ProjectProfile],
    *,
    proxy_url: str = "",
    clickhouse_endpoint: str = "",
    state_dir: Path | None = None,
) -> list[ServiceDescriptor]:
    """Discover deduplicated external services across loaded project profiles and runtime config."""
    by_id: dict[str, ServiceDescriptor] = {}
    proj_sets: dict[str, list[str]] = {}

    def _register(desc: ServiceDescriptor, project_id: str = "") -> None:
        if desc.id not in by_id:
            by_id[desc.id] = desc
            proj_sets[desc.id] = []
        if project_id and project_id not in proj_sets[desc.id]:
            proj_sets[desc.id].append(project_id)

    for p in profiles:
        # 1) Project tracker
        tr = p.tracker
        tr_type = tr.type.strip().lower()
        tr_ep = (tr.endpoint or "").strip().rstrip("/")
        if tr_type in ("github", "github_issues") and not tr_ep:
            tr_ep = "https://api.github.com"
        tr_id = f"tracker:{tr_type}:{tr_ep or tr.board_id}"
        _register(
            ServiceDescriptor(
                id=tr_id,
                name=_display_name_for_kind(tr_type),
                kind="tracker",
                subtype=tr_type,
                endpoint=tr_ep,
                token_env=tr.token_env,
                tracker_config=tr,
            ),
            p.id,
        )

        # 2) PR hosting providers on repos
        for r in p.repos.values():
            if r.delivery.mode != "draft_pr" or not r.delivery.provider:
                continue
            prov = r.delivery.provider.strip().lower()
            hep = (r.delivery.endpoint or "").strip().rstrip("/")
            if prov == "bitbucket" and not hep:
                hep = "https://api.bitbucket.org"
            elif prov == "github" and not hep:
                hep = "https://api.github.com"
            h_id = f"hosting:{prov}:{hep}"
            _register(
                ServiceDescriptor(
                    id=h_id,
                    name=_display_name_for_kind(prov),
                    kind="hosting",
                    subtype=prov,
                    endpoint=hep,
                    sample_repo=(r.delivery.repo or "").strip(),
                    token_env=r.delivery.token_env,
                ),
                p.id,
            )

        # 3) Project MCP servers
        for m in p.mcp_servers:
            m_url = (m.url or "").strip()
            if not m_url:
                continue
            m_id = f"mcp:{m.name}:{m_url.rstrip('/')}"
            _register(
                ServiceDescriptor(
                    id=m_id,
                    name=m.name,
                    kind="mcp",
                    subtype="mcp",
                    endpoint=m_url,
                    token_env=m.auth_env,
                    auth_json_path=m.auth_json_path,
                    auth_json_field=m.auth_json_field,
                ),
                p.id,
            )

        # 4) Candidate runner
        if p.runner.kind == "docker":
            _register(
                ServiceDescriptor(id="runner:docker", name="Docker", kind="runner", subtype="docker"),
                p.id,
            )

    if proxy_url.strip():
        _register(
            ServiceDescriptor(
                id=f"network:proxy:{proxy_url.strip()}",
                name="Proxy/VPN",
                kind="network",
                subtype="proxy",
                endpoint=proxy_url.strip(),
            )
        )
    if clickhouse_endpoint.strip():
        _register(
            ServiceDescriptor(
                id=f"observability:clickhouse:{clickhouse_endpoint.strip().rstrip('/')}",
                name="ClickHouse",
                kind="observability",
                subtype="clickhouse",
                endpoint=clickhouse_endpoint.strip().rstrip("/"),
            )
        )
    if state_dir is not None:
        _register(
            ServiceDescriptor(
                id="storage:disk",
                name="Disk",
                kind="storage",
                subtype="disk",
                endpoint=str(Path(state_dir).expanduser()),
            )
        )

    # Disambiguate duplicate (kind, name) pairs by host label
    name_counts: dict[tuple[str, str], int] = {}
    for d in by_id.values():
        key = (d.kind, d.name)
        name_counts[key] = name_counts.get(key, 0) + 1

    out: list[ServiceDescriptor] = []
    for sid, d in by_id.items():
        display = d.name
        if name_counts.get((d.kind, d.name), 0) > 1 and d.endpoint:
            host = _host_label(d.endpoint)
            if host:
                display = f"{d.name} ({host})"
        out.append(
            ServiceDescriptor(
                id=d.id,
                name=display,
                kind=d.kind,
                subtype=d.subtype,
                endpoint=d.endpoint,
                sample_repo=d.sample_repo,
                token_env=d.token_env,
                auth_json_path=d.auth_json_path,
                auth_json_field=d.auth_json_field,
                tracker_config=d.tracker_config,
                projects=tuple(sorted(proj_sets.get(sid, []))),
            )
        )
    out.sort(key=lambda x: (_KIND_ORDER.get(x.kind, 99), x.name.lower(), x.id))
    return out


class ServiceHealthMonitor:
    """Thread-safe cached service availability checker for Autofixer Control API."""

    def __init__(
        self,
        profiles: list[ProjectProfile],
        *,
        proxy_url: str = "",
        clickhouse_endpoint: str = "",
        state_dir: Path | None = None,
        home: Path | None = None,
        timeout_s: float = 8.0,
        transient_retries: int = 1,
        retry_delay_s: float | None = None,
        probe_fn: Callable[[ServiceDescriptor], tuple[HealthState, str]] | None = None,
    ):
        self._home = home or Path.home()
        self._timeout_s = timeout_s
        self._transient_retries = max(0, int(transient_retries))
        self._retry_delay_s = (
            max(0.0, float(retry_delay_s))
            if retry_delay_s is not None
            else (0.0 if probe_fn is not None else 1.0)
        )
        self._probe_fn = probe_fn
        self._descriptors = discover_services(
            profiles,
            proxy_url=proxy_url,
            clickhouse_endpoint=clickhouse_endpoint,
            state_dir=state_dir,
        )
        self._lock = threading.Lock()
        self._statuses: dict[str, ServiceStatus] = {
            d.id: ServiceStatus(
                id=d.id,
                name=d.name,
                kind=d.kind,
                status="unknown",
                detail="pending check",
                latency_ms=0,
                checked_at="",
                projects=d.projects,
            )
            for d in self._descriptors
        }
        self._last_checked_at = ""

    def _probe_single(self, d: ServiceDescriptor) -> ServiceStatus:
        attempts = 1 + self._transient_retries
        state: HealthState = "unknown"
        detail = ""
        ms = 0
        for attempt in range(attempts):
            t0 = time.monotonic()
            try:
                if self._probe_fn is not None:
                    state, detail = self._probe_fn(d)
                else:
                    state, detail = self._default_probe(d)
            except Exception as exc:
                state, detail = "error", redact_text(str(exc))[:120]
            ms = int((time.monotonic() - t0) * 1000)
            if state not in ("unreachable", "error") or attempt + 1 >= attempts:
                break
            if self._retry_delay_s > 0:
                time.sleep(self._retry_delay_s)
        return ServiceStatus(
            id=d.id,
            name=d.name,
            kind=d.kind,
            status=state,
            detail=redact_text(detail)[:120],
            latency_ms=ms,
            checked_at=_now_iso(),
            projects=d.projects,
        )

    def _default_probe(self, d: ServiceDescriptor) -> tuple[HealthState, str]:
        if d.kind == "tracker" and d.subtype == "vibe":
            if not d.endpoint or d.tracker_config is None:
                return "error", "missing vibe endpoint"
            try:
                auth = resolve_vibe_authorization(d.tracker_config, home=self._home)
            except TrackerError as exc:
                return "auth_error", str(exc)
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "health-1",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "autofixer-health", "version": "0.1.0"},
                    },
                }
            ).encode("utf-8")
            probe_url = d.endpoint.replace("://host.docker.internal", "://127.0.0.1")
            code, err = _http_request(
                probe_url,
                method="POST",
                headers={
                    "Authorization": auth,
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                body=payload,
                timeout_s=self._timeout_s,
            )
            return _classify_http(code, err)

        if d.subtype in ("github", "github_issues"):
            ep = (d.endpoint or "https://api.github.com").rstrip("/")
            headers = {"User-Agent": "autofixer-health", "Accept": "application/vnd.github+json"}
            tok = os.environ.get(d.token_env or "AUTOFIXER_GITHUB_TOKEN", "").strip()
            if tok:
                headers["Authorization"] = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
            code, err = _http_request(f"{ep}/rate_limit", headers=headers, timeout_s=self._timeout_s)
            return _classify_http(code, err)

        if d.subtype in ("forgejo", "forgejo_issues"):
            if not d.endpoint:
                return "error", "missing forgejo endpoint"
            headers = {"User-Agent": "autofixer-health", "Accept": "application/json"}
            tok = os.environ.get(d.token_env or "AUTOFIXER_FORGEJO_TOKEN", "").strip()
            host = _host_label(d.endpoint)
            auth_hdr = ""
            if tok:
                auth_hdr = f"token {tok}"
            else:
                creds = lookup_netrc_credentials(host) if host else None
                if creds is not None:
                    b64 = base64.b64encode(f"{creds[0]}:{creds[1]}".encode("utf-8")).decode("ascii")
                    auth_hdr = f"Basic {b64}"
                else:
                    auth_hdr = _read_netrc_auth(host, home=self._home)
            if auth_hdr:
                headers["Authorization"] = auth_hdr
                if d.sample_repo:
                    url = f"{d.endpoint.rstrip('/')}/api/v1/repos/{d.sample_repo}"
                else:
                    url = f"{d.endpoint.rstrip('/')}/api/v1/user"
            else:
                url = f"{d.endpoint.rstrip('/')}/api/v1/version"
            code, err = _http_request(url, headers=headers, timeout_s=self._timeout_s)
            return _classify_http(code, err)

        if d.subtype == "bitbucket":
            headers = {"User-Agent": "autofixer-health", "Accept": "application/json"}
            tok = os.environ.get(d.token_env or "AUTOFIXER_BITBUCKET_TOKEN", "").strip()
            auth_hdr = ""
            if tok:
                if ":" in tok:
                    b64 = base64.b64encode(tok.encode("utf-8")).decode("ascii")
                    auth_hdr = f"Basic {b64}"
                else:
                    auth_hdr = tok if tok.lower().startswith(("bearer ", "basic ")) else f"Bearer {tok}"
            else:
                creds = lookup_netrc_credentials("bitbucket")
                if creds is not None:
                    b64 = base64.b64encode(f"{creds[0]}:{creds[1]}".encode("utf-8")).decode("ascii")
                    auth_hdr = f"Basic {b64}"
                else:
                    auth_hdr = _read_netrc_auth("api.bitbucket.org", home=self._home) or _read_netrc_auth("bitbucket.org", home=self._home)
            if not auth_hdr:
                return "auth_error", "missing bitbucket credentials"
            headers["Authorization"] = auth_hdr
            ep = (d.endpoint or "https://api.bitbucket.org").rstrip("/")
            if d.sample_repo:
                url = f"{ep}/2.0/repositories/{d.sample_repo}/pullrequests?pagelen=1"
            else:
                url = f"{ep}/2.0/user"
            code, err = _http_request(url, headers=headers, timeout_s=self._timeout_s)
            return _classify_http(code, err)

        if d.kind == "mcp":
            if not d.endpoint:
                return "error", "missing mcp url"
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            tok = os.environ.get(d.token_env, "").strip() if d.token_env else ""
            if not tok and d.auth_json_path:
                ap = Path(d.auth_json_path).expanduser()
                if ap.is_file() and not ap.is_symlink():
                    try:
                        raw = json.loads(ap.read_text(encoding="utf-8"))
                        tok = str(raw.get(d.auth_json_field) or "").strip()
                    except (OSError, ValueError):
                        tok = ""
            if tok:
                headers["Authorization"] = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "health-1",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "autofixer-health", "version": "0.1.0"},
                    },
                }
            ).encode("utf-8")
            probe_url = d.endpoint
            parsed_mcp = urllib.parse.urlparse(probe_url)
            if parsed_mcp.hostname == "host.docker.internal":
                netloc = f"127.0.0.1:{parsed_mcp.port}" if parsed_mcp.port else "127.0.0.1"
                probe_url = urllib.parse.urlunparse(parsed_mcp._replace(netloc=netloc))
            code, err = _http_request(probe_url, method="POST", headers=headers, body=payload, timeout_s=self._timeout_s)
            return _classify_http(code, err)

        if d.kind == "runner" and d.subtype == "docker":
            try:
                proc = subprocess.run(
                    ["docker", "info", "--format", "{{.ServerVersion}}"],
                    capture_output=True,
                    text=True,
                    timeout=min(3.0, self._timeout_s),
                    check=False,
                )
                if proc.returncode == 0:
                    ver = proc.stdout.strip()[:40]
                    return "ok", f"v{ver}" if ver else "ok"
                return "unreachable", redact_text((proc.stderr or proc.stdout).strip())[:100] or "docker unavailable"
            except (OSError, subprocess.TimeoutExpired) as exc:
                return "unreachable", redact_text(str(exc))[:100]

        if d.kind == "runner" and d.subtype == "remote":
            headers = {}
            if d.token_env:
                tok = os.environ.get(d.token_env, "").strip()
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
            code, err = _http_request(f"{d.endpoint.rstrip('/')}/health", headers=headers, timeout_s=self._timeout_s)
            return _classify_http(code, err)

        if d.kind == "network" and d.subtype == "proxy":
            parsed = urllib.parse.urlparse(d.endpoint)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            hosts_to_try = [host]
            if host == "host.docker.internal":
                hosts_to_try = ["127.0.0.1", host]
            last_err = "unreachable"
            for candidate in hosts_to_try:
                try:
                    with socket.create_connection((candidate, port), timeout=min(2.0, self._timeout_s)):
                        return "ok", f"{candidate}:{port}"
                except OSError as exc:
                    last_err = redact_text(str(exc))[:80]
            return "unreachable", last_err

        if d.kind == "observability" and d.subtype == "clickhouse":
            code, err = _http_request(f"{d.endpoint.rstrip('/')}/ping", timeout_s=self._timeout_s)
            return _classify_http(code, err)

        if d.kind == "monitor" and d.endpoint:
            headers = {}
            if d.token_env:
                tok = os.environ.get(d.token_env, "").strip()
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
            code, err = _http_request(d.endpoint, headers=headers, timeout_s=self._timeout_s)
            return _classify_http(code, err)

        if d.kind == "storage" and d.subtype == "disk":
            res = check_disk_space(Path(d.endpoint) if d.endpoint else self._home)
            return ("ok" if res["ok"] else "error"), str(res.get("detail") or "")

        return "unknown", "no probe"

    def refresh(self, *, project_id: str | None = None) -> dict[str, Any]:
        targets = (
            [d for d in self._descriptors if project_id in d.projects]
            if project_id
            else list(self._descriptors)
        )
        if targets:
            workers = min(6, len(targets))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(self._probe_single, targets))
            now = _now_iso()
            with self._lock:
                for st in results:
                    self._statuses[st.id] = st
                self._last_checked_at = now
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            items = [self._statuses[d.id].to_dict() for d in self._descriptors if d.id in self._statuses]
            checked_at = self._last_checked_at
        by_project: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            for pid in item["projects"]:
                by_project.setdefault(str(pid), []).append(item)
        return {"services": items, "by_project": by_project, "checked_at": checked_at}

    def services_for_project(self, project_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._statuses[d.id].to_dict()
                for d in self._descriptors
                if project_id in d.projects and d.id in self._statuses
            ]

    def summary_services(self) -> list[dict[str, Any]]:
        """Services surfaced in the global top bar: all trackers, global infra, and any degraded service."""
        with self._lock:
            ordered = [self._statuses[d.id] for d in self._descriptors if d.id in self._statuses]
        selected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for st in ordered:
            is_top = st.kind in ("tracker", "network", "observability")
            is_degraded = st.status in ("auth_error", "unreachable", "error")
            if (is_top or is_degraded) and st.id not in seen:
                seen.add(st.id)
                selected.append(st.to_dict())
        return selected
