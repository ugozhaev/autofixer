"""Incremental local session-log usage ingestion for interactive dialog terminals."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from ..llm.router import ModelCatalog

# Conservative fallback USD rates per 1k tokens: (input_per_1k, output_per_1k).
_FALLBACK_RATES_PER_1K: tuple[tuple[str, float, float], ...] = (
    ("claude-opus", 0.015, 0.075),
    ("claude-sonnet", 0.003, 0.015),
    ("claude-haiku", 0.0008, 0.004),
    ("gpt-6", 0.005, 0.015),
    ("gpt-5", 0.0025, 0.01),
    ("gpt-4.1", 0.002, 0.008),
    ("gpt-4o", 0.0025, 0.01),
    ("o3", 0.002, 0.008),
    ("o4", 0.0011, 0.0044),
    ("codex", 0.002, 0.008),
    ("gemini-neon", 0.002, 0.012),
    ("gemini-carbon", 0.00125, 0.01),
    ("gemini-2.5-pro", 0.00125, 0.01),
    ("gemini-2.5-flash", 0.00015, 0.0006),
    ("gemini-flash", 0.00015, 0.0006),
    ("gemini-helium", 0.0003, 0.0012),
    ("gemini", 0.00125, 0.01),
    ("deepseek", 0.00027, 0.0011),
)


@dataclass(frozen=True)
class UsageDelta:
    tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model: str = ""
    log_path: str = ""
    cursor: dict[str, Any] | None = None


def session_marker(session_id: str) -> str:
    return f"[autofixer-session:{session_id}]"


def _resolve_rates(model: str, catalog: ModelCatalog | None) -> tuple[float, float]:
    norm = (model or "").strip().lower()
    if catalog is not None and norm:
        for spec in catalog.tiers.values():
            if spec.model.strip().lower() == norm and (
                spec.cost_per_1k_input_usd > 0 or spec.cost_per_1k_output_usd > 0
            ):
                return spec.cost_per_1k_input_usd, spec.cost_per_1k_output_usd
        for spec in catalog.tiers.values():
            sm = spec.model.strip().lower()
            if sm and (sm in norm or norm in sm) and (
                spec.cost_per_1k_input_usd > 0 or spec.cost_per_1k_output_usd > 0
            ):
                return spec.cost_per_1k_input_usd, spec.cost_per_1k_output_usd
    for prefix, in_rate, out_rate in _FALLBACK_RATES_PER_1K:
        if prefix in norm:
            return in_rate, out_rate
    return 0.0, 0.0


def estimate_cost_usd(
    model: str,
    *,
    uncached_input: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    catalog: ModelCatalog | None = None,
) -> float:
    in_rate, out_rate = _resolve_rates(model, catalog)
    if in_rate <= 0.0 and out_rate <= 0.0:
        return 0.0
    eff_in = (
        max(0, uncached_input)
        + max(0, cache_read_tokens) * 0.1
        + max(0, cache_write_tokens) * 1.25
    )
    return round((eff_in / 1000.0) * in_rate + (max(0, output_tokens) / 1000.0) * out_rate, 6)


def _file_contains_marker(path: Path, marker: str, max_bytes: int = 65536) -> bool:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            head = fh.read(max_bytes)
        return marker in head
    except OSError:
        return False


def _recent_files(paths: list[Path], limit: int = 40) -> list[Path]:
    items: list[tuple[float, Path]] = []
    for p in paths:
        try:
            items.append((p.stat().st_mtime, p))
        except OSError:
            continue
    items.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in items[:limit]]


def _parse_iso_epoch_ms(iso_str: str) -> int:
    raw = (iso_str or "").strip()
    if not raw:
        return 0
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _sync_agy(
    session: dict[str, Any],
    *,
    home: Path,
    catalog: ModelCatalog | None,
) -> UsageDelta:
    sid = str(session["session_id"])
    marker = session_marker(sid)
    log_path = Path(str(session.get("log_path") or "")) if session.get("log_path") else None

    if log_path is None or not log_path.is_file():
        brain_root = home / ".gemini" / "antigravity-cli" / "brain"
        if not brain_root.is_dir():
            return UsageDelta()
        candidates = _recent_files(
            [p / ".system_generated" / "logs" / "transcript.jsonl" for p in brain_root.iterdir() if p.is_dir()]
        )
        matched: Path | None = None
        for cand in candidates:
            if _file_contains_marker(cand, marker):
                matched = cand
                break
        if matched is None:
            return UsageDelta()
        log_path = matched

    cursor = dict(session.get("cursor") or {})
    last_step = int(cursor.get("last_step_index", -1))
    delta_in = 0
    delta_out = 0
    delta_cost = 0.0
    last_model = str(session.get("last_model") or "")

    try:
        with log_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "PLANNER_RESPONSE":
                    continue
                step_idx = int(obj.get("step_index", -1))
                if step_idx <= last_step:
                    continue
                in_tok = max(0, int(obj.get("input_tokens") or 0))
                cache_read = max(0, int(obj.get("cache_read_tokens") or 0))
                out_tok = max(0, int(obj.get("output_tokens") or 0))
                model = str(obj.get("model") or last_model or "antigravity").strip()
                uncached = max(0, in_tok - cache_read) if cache_read <= in_tok else in_tok
                step_in_total = in_tok if cache_read <= in_tok else (in_tok + cache_read)
                delta_in += step_in_total
                delta_out += out_tok
                delta_cost += estimate_cost_usd(
                    model,
                    uncached_input=uncached,
                    cache_read_tokens=cache_read,
                    output_tokens=out_tok,
                    catalog=catalog,
                )
                last_model = model
                last_step = step_idx
    except OSError:
        return UsageDelta(log_path=str(log_path), cursor=cursor)

    cursor["last_step_index"] = last_step
    return UsageDelta(
        tokens=delta_in + delta_out,
        input_tokens=delta_in,
        output_tokens=delta_out,
        cost_usd=round(delta_cost, 6),
        model=last_model,
        log_path=str(log_path),
        cursor=cursor,
    )


def _sync_claude(
    session: dict[str, Any],
    *,
    home: Path,
    catalog: ModelCatalog | None,
) -> UsageDelta:
    sid = str(session["session_id"])
    marker = session_marker(sid)
    log_path = Path(str(session.get("log_path") or "")) if session.get("log_path") else None

    if log_path is None or not log_path.is_file():
        proj_root = home / ".claude" / "projects"
        if not proj_root.is_dir():
            return UsageDelta()
        # Direct match when --session-id <sid> was passed
        direct = list(proj_root.glob(f"*/{sid}.jsonl"))
        if direct and direct[0].is_file():
            log_path = direct[0]
        else:
            candidates = _recent_files(list(proj_root.glob("*/*.jsonl")))
            for cand in candidates:
                if _file_contains_marker(cand, marker):
                    log_path = cand
                    break
        if log_path is None:
            return UsageDelta()

    cursor = dict(session.get("cursor") or {})
    seen_ids = set(str(x) for x in (cursor.get("seen_ids") or []))
    delta_in = 0
    delta_out = 0
    delta_cost = 0.0
    last_model = str(session.get("last_model") or "")

    try:
        with log_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line_no, raw_line in enumerate(fh):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                raw_msg = obj.get("message")
                msg: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else {}
                raw_usage = msg.get("usage")
                usage = raw_usage if isinstance(raw_usage, dict) else obj.get("usage")
                if not isinstance(usage, dict):
                    continue
                uid = str(obj.get("requestId") or msg.get("id") or obj.get("uuid") or f"line:{line_no}")
                if uid in seen_ids:
                    continue
                seen_ids.add(uid)
                in_tok = max(0, int(usage.get("input_tokens") or 0))
                cache_read = max(0, int(usage.get("cache_read_input_tokens") or 0))
                cache_write = max(0, int(usage.get("cache_creation_input_tokens") or 0))
                out_tok = max(0, int(usage.get("output_tokens") or 0))
                model = str(msg.get("model") or obj.get("model") or last_model or "claude").strip()
                step_in_total = in_tok + cache_read + cache_write
                if step_in_total == 0 and out_tok == 0:
                    continue
                delta_in += step_in_total
                delta_out += out_tok
                raw_cost = obj.get("costUSD")
                if isinstance(raw_cost, (int, float)) and float(raw_cost) > 0:
                    delta_cost += float(raw_cost)
                else:
                    delta_cost += estimate_cost_usd(
                        model,
                        uncached_input=in_tok,
                        cache_read_tokens=cache_read,
                        cache_write_tokens=cache_write,
                        output_tokens=out_tok,
                        catalog=catalog,
                    )
                last_model = model
    except OSError:
        return UsageDelta(log_path=str(log_path), cursor=cursor)

    cursor["seen_ids"] = sorted(seen_ids)[-2000:]
    return UsageDelta(
        tokens=delta_in + delta_out,
        input_tokens=delta_in,
        output_tokens=delta_out,
        cost_usd=round(delta_cost, 6),
        model=last_model,
        log_path=str(log_path),
        cursor=cursor,
    )


def _sync_codex(
    session: dict[str, Any],
    *,
    home: Path,
    catalog: ModelCatalog | None,
) -> UsageDelta:
    sid = str(session["session_id"])
    marker = session_marker(sid)
    log_path = Path(str(session.get("log_path") or "")) if session.get("log_path") else None

    if log_path is None or not log_path.is_file():
        sess_root = home / ".codex" / "sessions"
        if not sess_root.is_dir():
            return UsageDelta()
        candidates = _recent_files(list(sess_root.rglob("rollout-*.jsonl")))
        for cand in candidates:
            if _file_contains_marker(cand, marker):
                log_path = cand
                break
        if log_path is None:
            return UsageDelta()

    cursor = dict(session.get("cursor") or {})
    seen_ids = set(str(x) for x in (cursor.get("seen_ids") or []))
    delta_in = 0
    delta_out = 0
    delta_cost = 0.0
    last_model = str(session.get("last_model") or "")

    try:
        with log_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line_no, raw_line in enumerate(fh):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "token_usage_record":
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                usage = payload.get("usage")
                if not isinstance(usage, dict):
                    continue
                rid = str(payload.get("response_id") or obj.get("ordinal") or f"line:{line_no}")
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
                in_tok = max(0, int(usage.get("input_tokens") or 0))
                cached = max(0, int(usage.get("cached_input_tokens") or 0))
                cache_write = max(0, int(usage.get("cache_write_input_tokens") or 0))
                out_tok = max(0, int(usage.get("output_tokens") or 0))
                model = str(payload.get("model") or last_model or "codex").strip()
                uncached = max(0, in_tok - cached) if cached <= in_tok else in_tok
                step_in_total = in_tok if cached <= in_tok else (in_tok + cached)
                delta_in += step_in_total
                delta_out += out_tok
                delta_cost += estimate_cost_usd(
                    model,
                    uncached_input=uncached,
                    cache_read_tokens=cached,
                    cache_write_tokens=cache_write,
                    output_tokens=out_tok,
                    catalog=catalog,
                )
                last_model = model
    except OSError:
        return UsageDelta(log_path=str(log_path), cursor=cursor)

    cursor["seen_ids"] = sorted(seen_ids)[-2000:]
    return UsageDelta(
        tokens=delta_in + delta_out,
        input_tokens=delta_in,
        output_tokens=delta_out,
        cost_usd=round(delta_cost, 6),
        model=last_model,
        log_path=str(log_path),
        cursor=cursor,
    )


def _sync_opencode(
    session: dict[str, Any],
    *,
    home: Path,
    catalog: ModelCatalog | None,
) -> UsageDelta:
    db_path = home / ".local" / "share" / "opencode" / "opencode.db"
    if not db_path.is_file():
        return UsageDelta()

    sid = str(session["session_id"])
    marker = session_marker(sid)
    oc_session_id = str(session.get("log_path") or "").strip()
    cursor = dict(session.get("cursor") or {})
    seen_ids = set(str(x) for x in (cursor.get("seen_ids") or []))
    delta_in = 0
    delta_out = 0
    delta_cost = 0.0
    last_model = str(session.get("last_model") or "")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        if not oc_session_id:
            # Prefer deterministic marker match in message or part tables
            row = conn.execute(
                "SELECT session_id FROM message WHERE data LIKE ? ORDER BY time_created DESC LIMIT 1",
                (f"%{marker}%",),
            ).fetchone()
            if row is not None:
                oc_session_id = str(row["session_id"])
            else:
                try:
                    prow = conn.execute(
                        "SELECT session_id FROM part WHERE data LIKE ? ORDER BY time_created DESC LIMIT 1",
                        (f"%{marker}%",),
                    ).fetchone()
                    if prow is not None:
                        oc_session_id = str(prow["session_id"])
                except sqlite3.Error:
                    pass
            if not oc_session_id and session.get("workspace_root"):
                started_ms = _parse_iso_epoch_ms(str(session.get("started_at") or ""))
                srow = conn.execute(
                    "SELECT id FROM session WHERE directory = ? AND time_created >= ? ORDER BY time_created ASC LIMIT 1",
                    (str(session["workspace_root"]), max(0, started_ms - 5000)),
                ).fetchone()
                if srow is not None:
                    oc_session_id = str(srow["id"])
        if not oc_session_id:
            return UsageDelta()

        rows = conn.execute(
            "SELECT id, data FROM message WHERE session_id = ? ORDER BY time_created ASC",
            (oc_session_id,),
        ).fetchall()
        for r in rows:
            mid = str(r["id"])
            if mid in seen_ids:
                continue
            try:
                data = json.loads(str(r["data"] or "{}"))
            except ValueError:
                continue
            if not isinstance(data, dict) or data.get("role") != "assistant":
                continue
            raw_toks = data.get("tokens")
            toks: dict[str, Any] = raw_toks if isinstance(raw_toks, dict) else {}
            in_tok = max(0, int(toks.get("input") or 0))
            out_tok = max(0, int(toks.get("output") or 0)) + max(0, int(toks.get("reasoning") or 0))
            raw_cache = toks.get("cache")
            cache_obj: dict[str, Any] = raw_cache if isinstance(raw_cache, dict) else {}
            cache_read = max(0, int(cache_obj.get("read") or 0))
            cache_write = max(0, int(cache_obj.get("write") or 0))
            step_in_total = in_tok + cache_read + cache_write
            if step_in_total == 0 and out_tok == 0 and not data.get("cost"):
                continue
            seen_ids.add(mid)
            model = str(data.get("modelID") or data.get("model") or last_model or "opencode").strip()
            delta_in += step_in_total
            delta_out += out_tok
            raw_cost = data.get("cost")
            if isinstance(raw_cost, (int, float)) and float(raw_cost) > 0:
                delta_cost += float(raw_cost)
            else:
                delta_cost += estimate_cost_usd(
                    model,
                    uncached_input=in_tok,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                    output_tokens=out_tok,
                    catalog=catalog,
                )
            last_model = model
    except sqlite3.Error:
        return UsageDelta(log_path=oc_session_id, cursor=cursor)
    finally:
        if conn is not None:
            conn.close()

    cursor["seen_ids"] = sorted(seen_ids)[-2000:]
    return UsageDelta(
        tokens=delta_in + delta_out,
        input_tokens=delta_in,
        output_tokens=delta_out,
        cost_usd=round(delta_cost, 6),
        model=last_model,
        log_path=oc_session_id,
        cursor=cursor,
    )


def collect_session_usage_delta(
    session: dict[str, Any],
    *,
    home: Path | None = None,
    catalog: ModelCatalog | None = None,
) -> UsageDelta:
    """Read new token/cost deltas from local CLI logs for the given dialog session."""
    base_home = home or Path.home()
    agent = str(session.get("agent_key") or "").strip().lower()
    if agent in ("agy", "antigravity"):
        return _sync_agy(session, home=base_home, catalog=catalog)
    if agent == "claude":
        return _sync_claude(session, home=base_home, catalog=catalog)
    if agent == "codex":
        return _sync_codex(session, home=base_home, catalog=catalog)
    if agent == "opencode":
        return _sync_opencode(session, home=base_home, catalog=catalog)
    return UsageDelta()
