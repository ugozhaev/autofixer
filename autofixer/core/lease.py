"""Exclusive local POSIX flock task lease with monotonic fencing epochs."""
from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
import json
from pathlib import Path
import re
from typing import Any, Protocol, TextIO
from uuid import UUID

from .receipts import save_json

KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _read_lease_meta(meta_path: Path) -> dict[str, Any] | None:
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class LeaseError(RuntimeError):
    pass


class Superseded(LeaseError):
    pass


class LeaseBackend(Protocol):
    def acquire(self, key: str, token: str, previous: int | None = None) -> int: ...
    def owned(self, key: str) -> bool: ...
    def close(self) -> None: ...


class LocalLease:
    """POSIX flock-backed exclusive lease with monotonic fencing epochs."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock_fh: TextIO | None = None
        self.key: str | None = None
        self.token: str | None = None
        self.epoch: int | None = None

    def _safe_key(self, key: str) -> str:
        if not isinstance(key, str) or not KEY_RE.fullmatch(key) or ".." in key or "/" in key:
            raise ValueError(f"invalid lease key: {key!r}")
        return key.replace(":", "__")

    def close(self) -> None:
        if self._lock_fh is not None:
            fh, self._lock_fh = self._lock_fh, None
            try:
                flock(fh.fileno(), LOCK_UN)
            finally:
                fh.close()
        self.key = None
        self.token = None
        self.epoch = None

    def acquire(self, key: str, token: str, previous: int | None = None) -> int:
        self.close()
        safe = self._safe_key(key)
        canonical_token = str(UUID(token))
        lock_path = self.directory / f"{safe}.lease.lock"
        meta_path = self.directory / f"{safe}.lease.json"
        fh = lock_path.open("a+", encoding="utf-8")
        try:
            flock(fh.fileno(), LOCK_EX | LOCK_NB)
        except BlockingIOError as exc:
            fh.close()
            raise LeaseError(f"lease already held for {key}") from exc

        existing = _read_lease_meta(meta_path)
        raw_epoch = existing.get("epoch") if existing is not None else 0
        current_epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) and raw_epoch >= 0 else 0
        if previous is not None:
            if (
                existing is None
                or type(previous) is not int
                or not 1 <= previous <= current_epoch
                or existing.get("token") != canonical_token
            ):
                flock(fh.fileno(), LOCK_UN)
                fh.close()
                raise Superseded(f"lease superseded for {key}")
        new_epoch = current_epoch + 1
        try:
            save_json(meta_path, {"key": key, "token": canonical_token, "epoch": new_epoch})
        except BaseException:
            flock(fh.fileno(), LOCK_UN)
            fh.close()
            raise
        self._lock_fh = fh
        self.key = key
        self.token = canonical_token
        self.epoch = new_epoch
        return new_epoch

    def owned(self, key: str) -> bool:
        if self._lock_fh is None or self.key != key or self.epoch is None:
            return False
        safe = self._safe_key(key)
        meta = _read_lease_meta(self.directory / f"{safe}.lease.json")
        if meta is None:
            return False
        return meta.get("token") == self.token and meta.get("epoch") == self.epoch

    def is_held(self, key: str) -> bool:
        """Non-blocking OS-level probe: True iff a live process currently holds the exclusive flock for key."""
        safe = self._safe_key(key)
        lock_path = self.directory / f"{safe}.lease.lock"
        if not lock_path.is_file():
            return False
        fh = lock_path.open("a+", encoding="utf-8")
        try:
            flock(fh.fileno(), LOCK_EX | LOCK_NB)
        except BlockingIOError:
            return True
        else:
            flock(fh.fileno(), LOCK_UN)
            return False
        finally:
            fh.close()

    def has_any_held(self) -> bool:
        """Return True iff any task lease lock file in this directory is currently held by a live process."""
        if not self.directory.is_dir():
            return False
        try:
            entries = list(self.directory.glob("*.lease.lock"))
        except OSError:
            return True
        for lock_path in entries:
            try:
                fh = lock_path.open("a+", encoding="utf-8")
            except OSError:
                continue
            try:
                flock(fh.fileno(), LOCK_EX | LOCK_NB)
            except BlockingIOError:
                return True
            else:
                flock(fh.fileno(), LOCK_UN)
            finally:
                fh.close()
        return False
