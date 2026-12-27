"""Exclusive task lease backends (local SQLite/file default and optional Keeper)."""
from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock
import json
import os
from pathlib import Path
import re
import select
import subprocess
from typing import Protocol, TextIO
from uuid import UUID

KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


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

        existing = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else None
        current_epoch = int(existing["epoch"]) if existing else 0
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
        meta_path.write_text(
            json.dumps({"key": key, "token": canonical_token, "epoch": new_epoch}, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self._lock_fh = fh
        self.key = key
        self.token = canonical_token
        self.epoch = new_epoch
        return new_epoch

    def owned(self, key: str) -> bool:
        if self._lock_fh is None or self.key != key or self.epoch is None:
            return False
        safe = self._safe_key(key)
        meta_path = self.directory / f"{safe}.lease.json"
        if not meta_path.is_file():
            return False
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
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


class KeeperLease:
    """Distributed lease backed by ClickHouse Keeper via docker/keeper.compose.yaml."""

    def __init__(self, compose_root: Path | None = None, project_name: str | None = None):
        self.compose_root = compose_root or Path(__file__).resolve().parents[2]
        self.project_name = project_name or os.environ.get("AUTOFIXER_KEEPER_PROJECT", "autofixer")
        self.proc: subprocess.Popen[str] | None = None
        self.number: int | None = None
        self.key: str | None = None

    def close(self) -> None:
        if self.proc is not None:
            proc, self.proc = self.proc, None
            try:
                if proc.stdin:
                    proc.stdin.close()
            except BrokenPipeError:
                pass
            proc.wait(timeout=12)
            if proc.stdout:
                proc.stdout.close()
        self.number = None
        self.key = None

    def _ask(self, question: str) -> int:
        if self.proc is None or self.proc.poll() is not None or not self.proc.stdin or not self.proc.stdout:
            raise LeaseError("no active keeper lease")
        self.proc.stdin.write(question + "\n")
        self.proc.stdin.flush()
        if select.select([self.proc.stdout], [], [], 15)[0]:
            value = self.proc.stdout.readline().strip()
            if value == "superseded":
                self.close()
                raise Superseded("keeper ownership changed")
            if value.isdecimal():
                return int(value)
        raise LeaseError("unconfirmed keeper session")

    def acquire(self, key: str, token: str, previous: int | None = None) -> int:
        self.close()
        self.proc = subprocess.Popen(
            [
                "docker",
                "compose",
                "-p",
                self.project_name,
                "-f",
                "docker/keeper.compose.yaml",
                "run",
                "--rm",
                "-T",
                "--no-deps",
                "autofixer-lease",
            ],
            cwd=self.compose_root,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self.key = key
        self.number = self._ask(json.dumps({"key": key, "token": token, "previous": previous}))
        if not self.number:
            self.close()
            raise LeaseError("lease unavailable")
        return self.number

    def owned(self, key: str) -> bool:
        return bool(self.number and self.key == key and self._ask("check") == self.number)
