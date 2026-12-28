"""Betting book: storage, upsert, filters, and summary metrics.

Production uses the Supabase `bets` table (see supabase_bets.sql). Local
`./run.sh` with no SUPABASE_URL / SUPABASE_KEY falls back to bets.json,
matching search history and the purgatory watchlist.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("uvicorn.error")

BETS_TABLE = "bets"
BETS_FILE = Path(__file__).parent / "bets.json"
_PAGE_SIZE = 1000

BET_TYPES = ("moneyline", "spread", "total", "prop", "parlay")
RESULTS = ("pending", "win", "loss", "push", "void")
GRADED_RESULTS = frozenset({"win", "loss", "push", "void"})
BOOKS = ("all", "placed", "paper")
STATUSES = ("all", "pending", "graded")

# Fields Degen may send. id / created_at / updated_at are handled separately.
WRITABLE_FIELDS = (
    "recommended",
    "slate",
    "tier",
    "sport",
    "matchup",
    "start_et",
    "bet",
    "bet_type",
    "odds",
    "stake",
    "result",
    "profit",
    "graded_on",
    "notes",
    "confidence_pct",
    "ev_pct",
)

# Optional percentage fields. Aliases are accepted on write; storage and
# responses always use the canonical names.
PCT_ALIASES = {
    "confidence_pct": "confidence",
    "ev_pct": "ev",
}
_PCT_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
INSERT_REQUIRED = (
    "recommended",
    "slate",
    "tier",
    "sport",
    "matchup",
    "start_et",
    "bet",
    "bet_type",
    "odds",
    "stake",
)

_lock = threading.Lock()
_get_supabase: Callable[[], Any] = lambda: None
_json_path: Path = BETS_FILE


def bind(get_supabase: Callable[[], Any], json_path: Path | None = None) -> None:
    """Wire the live Supabase client getter (and optional JSON path for tests)."""
    global _get_supabase, _json_path
    _get_supabase = get_supabase
    if json_path is not None:
        _json_path = json_path


def set_json_path(path: Path) -> None:
    global _json_path
    _json_path = path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _client() -> Any:
    try:
        return _get_supabase()
    except Exception:  # noqa: BLE001
        return None


# ----------------------------- normalisation -----------------------------

def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def normalize_odds(value: Any) -> str:
    """Keep American odds as a signed string (`+119`, `-240`)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("odds is required")
    if isinstance(value, bool):
        raise ValueError("odds must be American odds, e.g. +119 or -240")
    if isinstance(value, (int, float)):
        n = int(value)
        if n == 0:
            raise ValueError("odds cannot be 0")
        return f"+{n}" if n > 0 else str(n)
    text = str(value).strip().replace("−", "-")
    if text.startswith("+"):
        body = text[1:]
        sign = "+"
    elif text.startswith("-"):
        body = text[1:]
        sign = "-"
    else:
        body = text
        sign = "+"
    if not body.isdigit():
        raise ValueError(f"odds must be American odds, got {value!r}")
    n = int(body)
    if n == 0:
        raise ValueError("odds cannot be 0")
    return f"{sign}{n}" if sign == "+" else f"-{n}"


def _as_number(value: Any, field: str, *, allow_null: bool = False) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if allow_null:
            return None
        raise ValueError(f"{field} is required")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a number") from exc


def _as_float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n):
        return None
    return n


def parse_pct(value: Any, field: str, *, lo: float | None = None, hi: float | None = None) -> float | None:
    """Coerce a percentage. Blank and JSON null become null.

    Accepts numbers and strings such as ``68%``, ``68.5``, ``+4.5%``, ``-1.2``.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number")
    if isinstance(value, (int, float)):
        n = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        text = (
            text.replace("−", "-")
            .replace("–", "-")
            .replace("%", "")
            .replace(" ", "")
            .replace("\u00a0", "")
        )
        if not text:
            return None
        if not _PCT_NUMBER.fullmatch(text):
            raise ValueError(f"{field} must be a number")
        n = float(text)
    if not math.isfinite(n):
        raise ValueError(f"{field} must be a finite number")
    n = round(n, 4)
    if lo is not None and hi is not None and (n < lo or n > hi):
        raise ValueError(f"{field} must be between {lo:g} and {hi:g}")
    return n


def _read_pct(raw: dict[str, Any], canonical: str, *, lo: float | None = None, hi: float | None = None) -> tuple[float | None, bool]:
    """Return (value, present). Canonical key wins over its alias."""
    alias = PCT_ALIASES[canonical]
    if canonical in raw:
        return parse_pct(raw[canonical], canonical, lo=lo, hi=hi), True
    if alias in raw:
        return parse_pct(raw[alias], canonical, lo=lo, hi=hi), True
    return None, False


def _as_id(value: Any) -> int | None:
    if value is None or (isinstance(value, str) and not str(value).strip()):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("id must be an integer") from exc
    if n <= 0:
        raise ValueError("id must be a positive integer")
    return n


def normalize_fields(raw: dict[str, Any], *, partial: bool) -> dict[str, Any]:
    """Validate and coerce writable fields. `partial` skips missing keys."""
    if not isinstance(raw, dict):
        raise ValueError("each bet must be an object")
    out: dict[str, Any] = {}
    for key in WRITABLE_FIELDS:
        if key in PCT_ALIASES:
            continue
        if key not in raw:
            if partial:
                continue
            if key in INSERT_REQUIRED:
                raise ValueError(f"{key} is required")
            continue
        value = raw[key]
        if key == "odds":
            out[key] = normalize_odds(value)
        elif key == "stake":
            stake = _as_number(value, "stake")
            if stake is None or stake < 0:
                raise ValueError("stake must be a number >= 0")
            out[key] = stake
        elif key == "profit":
            out[key] = _as_number(value, "profit", allow_null=True)
        elif key in ("graded_on", "notes"):
            out[key] = _as_str(value)
        elif key == "bet_type":
            text = (_as_str(value) or "").lower()
            if text not in BET_TYPES:
                raise ValueError(f"bet_type must be one of {', '.join(BET_TYPES)}")
            out[key] = text
        elif key == "result":
            text = (_as_str(value) or "pending").lower()
            if text not in RESULTS:
                raise ValueError(f"result must be one of {', '.join(RESULTS)}")
            out[key] = text
        elif key == "tier":
            text = (_as_str(value) or "").lower()
            if not text:
                raise ValueError("tier is required")
            out[key] = text
        else:
            text = _as_str(value)
            if not text:
                raise ValueError(f"{key} is required")
            out[key] = text
    confidence, has_confidence = _read_pct(raw, "confidence_pct", lo=0, hi=100)
    if has_confidence:
        out["confidence_pct"] = confidence
    ev, has_ev = _read_pct(raw, "ev_pct")
    if has_ev:
        out["ev_pct"] = ev
    return out


def public_row(row: dict[str, Any]) -> dict[str, Any]:
    """JSON-safe bet row for API responses."""
    profit = row.get("profit")
    stake = row.get("stake")
    return {
        "id": int(row["id"]),
        "recommended": row.get("recommended"),
        "slate": row.get("slate"),
        "tier": row.get("tier"),
        "sport": row.get("sport"),
        "matchup": row.get("matchup"),
        "start_et": row.get("start_et"),
        "bet": row.get("bet"),
        "bet_type": row.get("bet_type"),
        "odds": row.get("odds"),
        "stake": None if stake is None else float(stake),
        "result": row.get("result") or "pending",
        "profit": None if profit is None or profit == "" else float(profit),
        "confidence_pct": _as_float_or_none(row.get("confidence_pct")),
        "ev_pct": _as_float_or_none(row.get("ev_pct")),
        "graded_on": row.get("graded_on") or None,
        "notes": row.get("notes") or None,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "placed": (row.get("tier") or "") == "placed",
    }


# ----------------------------- JSON backend -----------------------------

def _load_json() -> list[dict[str, Any]]:
    if not _json_path.exists():
        return []
    try:
        data = json.loads(_json_path.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    if isinstance(data, dict):
        rows = data.get("bets", [])
    else:
        rows = data
    return [r for r in rows if isinstance(r, dict) and r.get("id") is not None]


def _save_json(rows: list[dict[str, Any]]) -> None:
    tmp = _json_path.with_suffix(".tmp")
    payload = {"bets": sorted(rows, key=lambda r: int(r["id"]))}
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(_json_path)


def _list_json() -> list[dict[str, Any]]:
    with _lock:
        return [dict(r) for r in _load_json()]


def _upsert_json(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    with _lock:
        rows = _load_json()
        by_id = {int(r["id"]): r for r in rows}
        next_id = max(by_id, default=0) + 1
        saved: list[dict[str, Any]] = []
        now = _now_iso()
        for rec in records:
            bet_id = rec.get("id")
            if bet_id is None:
                bet_id = next_id
                next_id += 1
            else:
                bet_id = int(bet_id)
                if bet_id >= next_id:
                    next_id = bet_id + 1
            existing = by_id.get(bet_id)
            if existing is None:
                row = {k: rec.get(k) for k in WRITABLE_FIELDS}
                row["id"] = bet_id
                row.setdefault("result", "pending")
                if row.get("result") is None:
                    row["result"] = "pending"
                row["created_at"] = now
                row["updated_at"] = now
                by_id[bet_id] = row
            else:
                merged = dict(existing)
                for k in WRITABLE_FIELDS:
                    if k in rec:
                        merged[k] = rec[k]
                merged["updated_at"] = now
                by_id[bet_id] = merged
            saved.append(dict(by_id[bet_id]))
        _save_json(list(by_id.values()))
        return saved


# ----------------------------- Supabase backend -----------------------------

def _page_all(build_query) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        res = build_query().range(start, start + _PAGE_SIZE - 1).execute()
        page = list(res.data or [])
        rows.extend(page)
        if len(page) < _PAGE_SIZE:
            return rows
        start += _PAGE_SIZE


def _list_supabase(client: Any) -> list[dict[str, Any]]:
    return _page_all(
        lambda: client.table(BETS_TABLE).select("*").order("id")
    )


def _max_id_supabase(client: Any) -> int:
    res = (
        client.table(BETS_TABLE)
        .select("id")
        .order("id", desc=True)
        .limit(1)
        .execute()
    )
    if res.data:
        return int(res.data[0]["id"])
    return 0


def _fetch_ids_supabase(client: Any, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    found: dict[int, dict[str, Any]] = {}
    # PostgREST `in` filters are fine for the batch sizes Degen sends.
    for i in range(0, len(ids), 100):
        chunk = ids[i : i + 100]
        res = client.table(BETS_TABLE).select("*").in_("id", chunk).execute()
        for row in res.data or []:
            found[int(row["id"])] = row
    return found


def _upsert_supabase(client: Any, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    existing_ids = [int(r["id"]) for r in records if r.get("id") is not None]
    existing = _fetch_ids_supabase(client, existing_ids)
    next_id = _max_id_supabase(client) + 1
    now = _now_iso()
    payload: list[dict[str, Any]] = []
    for rec in records:
        bet_id = rec.get("id")
        if bet_id is None:
            bet_id = next_id
            next_id += 1
        else:
            bet_id = int(bet_id)
            if bet_id >= next_id:
                next_id = bet_id + 1
        prev = existing.get(bet_id)
        if prev is None:
            row = {k: rec.get(k) for k in WRITABLE_FIELDS}
            row["id"] = bet_id
            if not row.get("result"):
                row["result"] = "pending"
            row["created_at"] = now
            row["updated_at"] = now
        else:
            row = {k: prev.get(k) for k in ("id", *WRITABLE_FIELDS, "created_at")}
            for k in WRITABLE_FIELDS:
                if k in rec:
                    row[k] = rec[k]
            row["updated_at"] = now
        payload.append(row)
    if payload:
        client.table(BETS_TABLE).upsert(payload, on_conflict="id").execute()
    return payload


# ----------------------------- public storage -----------------------------

def list_bets() -> list[dict[str, Any]]:
    client = _client()
    if client is not None:
        try:
            return _list_supabase(client)
        except Exception as exc:  # noqa: BLE001
            log.warning("Supabase bets list failed (%s); falling back to JSON.", exc)
    return _list_json()


def upsert_bets(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    client = _client()
    if client is not None:
        return _upsert_supabase(client, records)
    return _upsert_json(records)


def parse_upsert_body(body: Any) -> list[dict[str, Any]]:
    """Accept a single bet, `{bets: [...]}`, or a raw array."""
    if isinstance(body, list):
        items = body
    elif isinstance(body, dict) and "bets" in body:
        items = body["bets"]
        if not isinstance(items, list):
            raise ValueError("bets must be an array")
    elif isinstance(body, dict):
        items = [body]
    else:
        raise ValueError("body must be a bet object, an array of bets, or {bets: [...]}")
    if not items:
        raise ValueError("no bets to upsert")
    if len(items) > 500:
        raise ValueError("batch is limited to 500 bets")
    return items


def prepare_upserts(items: list[dict[str, Any]], existing_ids: set[int]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate each item. Existing ids may be partial; new rows need required fields."""
    prepared: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen: set[int] = set()
    for idx, raw in enumerate(items):
        try:
            if not isinstance(raw, dict):
                raise ValueError("each bet must be an object")
            bet_id = _as_id(raw.get("id")) if "id" in raw else None
            is_update = bet_id is not None and bet_id in existing_ids
            fields = normalize_fields(raw, partial=is_update)
            if not is_update:
                missing = [k for k in INSERT_REQUIRED if k not in fields]
                if missing:
                    raise ValueError("missing required fields: " + ", ".join(missing))
                fields.setdefault("result", "pending")
            rec = dict(fields)
            if bet_id is not None:
                if bet_id in seen:
                    raise ValueError(f"duplicate id {bet_id} in batch")
                seen.add(bet_id)
                rec["id"] = bet_id
            prepared.append(rec)
        except ValueError as exc:
            rejected.append({"index": idx, "id": raw.get("id") if isinstance(raw, dict) else None, "reason": str(exc)})
    return prepared, rejected


def existing_id_set() -> set[int]:
    return {int(r["id"]) for r in list_bets()}


# ----------------------------- filters + summary -----------------------------

def parse_book(value: str | None) -> str:
    text = (value or "all").strip().lower()
    if text in ("real", "placed"):
        return "placed"
    if text in ("paper", "picks"):
        return "paper"
    if text in ("all", ""):
        return "all"
    raise ValueError("book must be all, placed, or paper")


def parse_status(value: str | None) -> str:
    text = (value or "all").strip().lower()
    if text in ("open", "pending"):
        return "pending"
    if text in ("graded", "closed", "settled"):
        return "graded"
    if text in ("all", ""):
        return "all"
    raise ValueError("status must be all, pending, or graded")


def filter_bets(rows: list[dict[str, Any]], book: str = "all", status: str = "all") -> list[dict[str, Any]]:
    out = []
    for row in rows:
        tier = (row.get("tier") or "").lower()
        result = (row.get("result") or "pending").lower()
        if book == "placed" and tier != "placed":
            continue
        if book == "paper" and tier == "placed":
            continue
        if status == "pending" and result != "pending":
            continue
        if status == "graded" and result == "pending":
            continue
        out.append(row)
    return out


def _empty_bucket() -> dict[str, Any]:
    return {
        "wins": 0,
        "losses": 0,
        "pushes": 0,
        "voids": 0,
        "pending": 0,
        "graded": 0,
        "count": 0,
        "record": "0-0-0",
        "total_staked": 0.0,
        "total_profit": 0.0,
        "roi_pct": None,
    }


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    bucket["record"] = f"{bucket['wins']}-{bucket['losses']}-{bucket['pushes']}"
    staked = float(bucket["total_staked"])
    profit = float(bucket["total_profit"])
    bucket["total_staked"] = round(staked, 2)
    bucket["total_profit"] = round(profit, 2)
    bucket["roi_pct"] = None if staked == 0 else round((profit / staked) * 100.0, 2)
    return bucket


def _accumulate(bucket: dict[str, Any], row: dict[str, Any]) -> None:
    bucket["count"] += 1
    result = (row.get("result") or "pending").lower()
    if result == "pending":
        bucket["pending"] += 1
        return
    bucket["graded"] += 1
    if result == "win":
        bucket["wins"] += 1
    elif result == "loss":
        bucket["losses"] += 1
    elif result == "push":
        bucket["pushes"] += 1
    elif result == "void":
        bucket["voids"] += 1
    stake = row.get("stake")
    profit = row.get("profit")
    bucket["total_staked"] += float(stake or 0)
    bucket["total_profit"] += float(profit or 0)


def _mean_pct(rows: list[dict[str, Any]], key: str) -> float | None:
    """Mean of non-null percentage values. Null when no row has the field."""
    vals = []
    for row in rows:
        n = _as_float_or_none(row.get(key))
        if n is not None:
            vals.append(n)
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Record, stake, profit, ROI, and per-bet-type breakdown.

    ROI is total_profit / total_staked on graded bets only. Zero graded
    bets (or zero graded stake) yields roi_pct = null — never a division.
    avg_confidence_pct and avg_ev_pct average the rows that have a value;
    they are null when none of the rows do.
    """
    overall = _empty_bucket()
    by_type = {name: _empty_bucket() for name in BET_TYPES}
    for row in rows:
        _accumulate(overall, row)
        bet_type = (row.get("bet_type") or "").lower()
        if bet_type in by_type:
            _accumulate(by_type[bet_type], row)
    return {
        **_finalize_bucket(overall),
        "avg_confidence_pct": _mean_pct(rows, "confidence_pct"),
        "avg_ev_pct": _mean_pct(rows, "ev_pct"),
        "by_bet_type": {name: _finalize_bucket(bucket) for name, bucket in by_type.items()},
    }


def book_payload(book: str = "all", status: str = "all") -> dict[str, Any]:
    book = parse_book(book)
    status = parse_status(status)
    rows = [public_row(r) for r in list_bets()]
    # Summary follows the real-vs-paper filter and ignores status so the
    # record still shows pending count while the table is filtered.
    summary_rows = filter_bets(rows, book=book, status="all")
    listed = filter_bets(rows, book=book, status=status)
    listed.sort(key=lambda r: (
        0 if (r.get("result") or "pending") == "pending" else 1,
        r.get("start_et") or "",
        int(r["id"]),
    ))
    return {
        "book": book,
        "status": status,
        "summary": summarize(summary_rows),
        "bets": listed,
        "backend": "supabase" if _client() is not None else "json",
    }
