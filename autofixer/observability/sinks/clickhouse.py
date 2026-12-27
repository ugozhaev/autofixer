"""Optional configurable ClickHouse EventSink with durable local pending -> ack spool."""
import base64
import json
import os
from pathlib import Path
import re
from typing import Any, Callable
import urllib.error
import urllib.request

from ...core.json_utils import canonical, digest
from ...core.receipts import exclusive, save_json
from ...core.security import redact_value

IDENT_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,63}")


class ClickHouseSink:
    """Durable at-least-once ClickHouse sink (fully configurable, zero hardcoded endpoints)."""

    def __init__(
        self,
        *,
        spool_dir: Path,
        url: str,
        database: str = "autofixer",
        table: str = "operation_events",
        username: str = "",
        password: str = "",
        http_post: Callable[[str, bytes, dict[str, str]], None] | None = None,
    ):
        if not IDENT_RE.fullmatch(database) or not IDENT_RE.fullmatch(table):
            raise ValueError("invalid ClickHouse database or table identifier")
        self.spool_dir = Path(spool_dir)
        self.url = url.rstrip("/")
        self.database = database
        self.table = table
        self.headers: dict[str, str] = {"Content-Type": "text/plain; charset=utf-8"}
        if username or password:
            token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            self.headers["Authorization"] = f"Basic {token}"
        self._http_post = http_post

    def _deliver(self, row: dict[str, Any]) -> None:
        encoded = dict(row)
        if isinstance(encoded.get("details"), (dict, list)):
            encoded["details"] = json.dumps(encoded["details"], ensure_ascii=False, sort_keys=True)
        payload = f"INSERT INTO {self.database}.{self.table} FORMAT JSONEachRow\n".encode("utf-8") + canonical(encoded)
        if self._http_post is not None:
            self._http_post(self.url, payload, dict(self.headers))
            return
        req = urllib.request.Request(self.url, data=payload, method="POST", headers=self.headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status != 200:
                raise OSError(f"ClickHouse HTTP {resp.status}")

    def _confirm_path(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        checksum = data.pop("checksum", None)
        if not checksum or checksum != digest(data):
            raise ValueError(f"corrupt spooled event: {path.name}")
        self._deliver(data)
        ack_dir = self.spool_dir / "ack"
        ack_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.replace(path, ack_dir / path.name)

    def emit(self, event: dict[str, Any]) -> None:
        clean = redact_value(event)
        pending = self.spool_dir / "pending"
        pending.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = pending / f"{clean['event_id']}.json"
        with exclusive(self.spool_dir / "clickhouse.spool"):
            if not path.exists() and not (self.spool_dir / "ack" / path.name).exists():
                save_json(path, dict(clean, checksum=digest(clean)))
            if path.exists():
                self._confirm_path(path)

    def flush(self) -> int:
        pending = self.spool_dir / "pending"
        if not pending.is_dir():
            return 0
        delivered = 0
        with exclusive(self.spool_dir / "clickhouse.spool"):
            for path in sorted(pending.glob("*.json")):
                self._confirm_path(path)
                delivered += 1
        return delivered
