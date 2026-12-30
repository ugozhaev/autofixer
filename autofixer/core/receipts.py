"""Crash-safe atomic persistence, POSIX locks, and multi-repo task receipts."""
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Iterator

RECEIPT_SCHEMA_VERSION = 2
SAFE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _ensure_parent_dir(path: Path) -> None:
    parent = path.parent
    if parent.exists() and not parent.is_dir():
        raise OSError(f"parent directory path is occupied by a non-directory file: {parent}")
    parent.mkdir(mode=0o700, exist_ok=True, parents=True)


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    _ensure_parent_dir(path)
    with path.with_suffix(path.suffix + ".lock").open("a", encoding="utf-8") as lock:
        flock(lock, LOCK_EX | LOCK_NB)
        yield


def save_json(path: Path | None, payload: dict[str, Any]) -> None:
    if path is None:
        return
    _ensure_parent_dir(path)
    tmp_name = ""
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            tmp_name = tmp.name
            json.dump(payload, tmp, ensure_ascii=False, sort_keys=True, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise
    parent = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def finish_material(folder: Path) -> None:
    """Seal task artifacts once so completion timestamps cannot be silently extended."""
    marker = folder / "completed.json"
    with exclusive(marker):
        if not marker.exists():
            save_json(marker, {"at": int(time.time())})


def require_access(folder: Path, *, max_age_days: int = 30) -> None:
    marker = folder / "completed.json"
    if not marker.exists():
        return
    completed = load_json(marker).get("at")
    now = time.time()
    if type(completed) is not int or not 0 < completed <= now:
        raise ValueError("invalid completion time")
    if now - completed >= max_age_days * 86400:
        investigation = folder / "investigation.json"
        if not investigation.exists() or load_json(investigation).get("open") is not True:
            raise ValueError("material expired")


def task_fingerprint(title: str, description: str, labels: tuple[str, ...] | list[str], assignee: str = "") -> str:
    payload = [title, description, sorted(labels), assignee]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def quarantine_path(receipt_path: Path, task_key: str) -> Path:
    if not isinstance(task_key, str) or not SAFE_KEY_RE.fullmatch(task_key) or ".." in task_key or "/" in task_key:
        raise ValueError("invalid receipt key")
    safe = task_key.replace(":", "__")
    return receipt_path.with_suffix(".blocked") / f"{safe}.json"


class ReceiptStore:
    """Durable per-project receipt store supporting multi-repo two-phase publication."""

    def __init__(self, receipt_path: Path):
        self.path = Path(receipt_path)

    @contextmanager
    def lock(self) -> Iterator[None]:
        with exclusive(self.path):
            yield

    def read(self) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        data = load_json(self.path)
        if data.get("schema_version") != RECEIPT_SCHEMA_VERSION:
            raise ValueError(f"unsupported receipt schema_version: {data.get('schema_version')}")
        return data

    def write(self, data: dict[str, Any]) -> None:
        payload = dict(data)
        payload["schema_version"] = RECEIPT_SCHEMA_VERSION
        save_json(self.path, payload)

    def quarantine(self, task_key: str, data: dict[str, Any], reason: str) -> Path:
        qpath = quarantine_path(self.path, task_key)
        snapshot = dict(data)
        snapshot["schema_version"] = RECEIPT_SCHEMA_VERSION
        snapshot["quarantine_reason"] = reason
        snapshot["quarantined_at"] = int(time.time())
        save_json(qpath, snapshot)
        self.write({"status": "quarantined", "key": task_key, "reason": reason})
        return qpath

    def is_quarantined(self, task_key: str) -> bool:
        return quarantine_path(self.path, task_key).exists()

    def release_quarantine(self, task_key: str) -> bool:
        qpath = quarantine_path(self.path, task_key)
        if not qpath.exists():
            return False
        qpath.unlink()
        current = self.read()
        if current and current.get("status") == "quarantined" and current.get("key") == task_key:
            self.write({"status": "released", "key": task_key})
        return True
