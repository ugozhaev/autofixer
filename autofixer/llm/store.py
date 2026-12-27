"""Crash-safe proposal cache so interrupted model calls never silently double-bill."""
from pathlib import Path
from typing import Any, Callable

from ..core.json_utils import digest, loads_strict
from ..core.receipts import exclusive, require_access, save_json
from .providers import ProviderResult, RejectedReply


class UnconfirmedCall(OSError):
    pass


class ProposalStore:
    def __init__(self, folder: Path, call_fn: Callable[[str], ProviderResult] | None):
        self.folder = Path(folder)
        self.call_fn = call_fn

    def obtain(self, prompt_text: str, attempt: int, *, max_attempts: int = 5) -> ProviderResult:
        if not 1 <= attempt <= max_attempts:
            raise ValueError("attempt out of range")
        require_access(self.folder)
        path = self.folder / f"{attempt}.json"
        identity = digest(prompt_text)
        with exclusive(path):
            if path.exists():
                data = loads_strict(path.read_text(encoding="utf-8"))
                if data.get("input") != identity:
                    raise ValueError("prompt context changed for cached attempt")
                if data.get("state") == "rejected":
                    if data.get("checksum") != digest([identity, "rejected", data["metadata"]]):
                        raise ValueError("corrupt rejection receipt")
                    raise RejectedReply(data["metadata"])
                if data.get("state") != "received":
                    raise UnconfirmedCall("unconfirmed model call requires reconciliation")
                if data.get("checksum") != digest([identity, data["reply"], data["metadata"]]):
                    raise ValueError("corrupt model receipt")
                return ProviderResult(
                    reply=data["reply"],
                    metadata=data["metadata"],
                    input_tokens=int(data.get("input_tokens", 0)),
                    output_tokens=int(data.get("output_tokens", 0)),
                )
            if self.call_fn is None:
                raise OSError("no provider configured and no cached result")
            save_json(path, {"state": "intent", "input": identity})
            try:
                res = self.call_fn(prompt_text)
            except RejectedReply as exc:
                save_json(
                    path,
                    {
                        "state": "rejected",
                        "input": identity,
                        "metadata": exc.metadata,
                        "checksum": digest([identity, "rejected", exc.metadata]),
                    },
                )
                raise
            save_json(
                path,
                {
                    "state": "received",
                    "input": identity,
                    "reply": res.reply,
                    "metadata": res.metadata,
                    "input_tokens": res.input_tokens,
                    "output_tokens": res.output_tokens,
                    "checksum": digest([identity, res.reply, res.metadata]),
                },
            )
            return res
