from __future__ import annotations

import base64
import concurrent.futures
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Callable
from urllib.parse import urlencode

import numpy as np
import pandas as pd
import requests
import collections
import yfinance as yf
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# ORB+NTZ strategy module (stdlib-only, lives next to main.py). Aliased
# imports: the module exports `ET` (the US/Eastern ZoneInfo) which would
# shadow xml.etree.ElementTree above.
from orb_ntz_strategy import (
    Bar as OrbBar,
    ORBConfig as OrbConfig,
    ORBEngine as OrbEngine,
    find_pivot_levels as orb_find_pivot_levels,
)
import betting

log = logging.getLogger("uvicorn.error")

app = FastAPI(title="Stock Ticker Analysis")

# dropdown value -> (yfinance period, interval)
PERIOD_MAP: dict[str, tuple[str, str]] = {
    "1wk": ("5d", "1h"),
    "1mo": ("1mo", "1d"),
    "3mo": ("3mo", "1d"),
    "6mo": ("6mo", "1d"),
    "1yr": ("1y", "1d"),
}

PERIOD_LABEL: dict[str, str] = {
    "1wk": "1 week",
    "1mo": "1 month",
    "3mo": "3 months",
    "6mo": "6 months",
    "1yr": "1 year",
}


class AnalyzeRequest(BaseModel):
    ticker: str = Field(..., min_length=1, max_length=10)
    period: str


# ----------------------------- Search history -----------------------------
#
# Two backends selected by env:
#   - Supabase (Postgres) when SUPABASE_URL + SUPABASE_KEY are set — the
#     production path on Render, since Render free-tier disks are ephemeral.
#   - Local JSON file otherwise — keeps `./run.sh` working with no env setup.
#
# The Postgres table is expected to look like:
#   create table search_history (
#     ticker text primary key,
#     count integer not null default 0,
#     last_period text,
#     last_searched timestamptz not null default now(),
#     first_searched timestamptz not null default now()
#   );

HISTORY_FILE = Path(__file__).parent / "history.json"
HISTORY_TABLE = "search_history"
_history_lock = threading.Lock()

_SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
_SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
_supabase_client: Any = None

if _SUPABASE_URL and _SUPABASE_KEY:
    try:
        from supabase import create_client  # type: ignore

        _supabase_client = create_client(_SUPABASE_URL, _SUPABASE_KEY)
        log.info("Search history: using Supabase backend.")
    except Exception as exc:  # noqa: BLE001
        log.warning("Supabase client init failed (%s); falling back to JSON file.", exc)
        _supabase_client = None
else:
    log.info("Search history: using local JSON file (no SUPABASE_URL/SUPABASE_KEY set).")

betting.bind(lambda: _supabase_client)


# --- Supabase egress meter ---------------------------------------------------
# Counts every REST response this process receives from Supabase: requests,
# bytes as they came over the wire (what the egress quota is charged on —
# compressed if the gateway compressed them) and decoded body bytes, grouped
# by table, HTTP method and the function that asked. Passive: an httpx
# response hook that reads the body the client was about to read anyway. It
# never raises and never touches the request. GET /healthz?sb=1 shows it.
_SB_METER: dict[tuple[str, str, str], list[int]] = {}      # (table, method, caller) -> [requests, wire, body]
_SB_METER_ENC: "collections.Counter[str]" = collections.Counter()
_SB_METER_SINCE = time.time()
_SB_METER_ON = False
# Frames that are plumbing, not the function that wanted the rows.
_SB_PLUMBING = frozenset({"_sb_response_hook", "_page_all", "<lambda>", "_run", "_recent", "_read", "_bounded",
                          "_order_rows_by_id", "_slim_order_rows", "_sb_write", "<listcomp>", "<genexpr>",
                          "_cached_by_rev", "_cached_json"})


def _sb_caller() -> str:
    """Name of the nearest function in this app (main.py / betting.py)
    below the HTTP client on the stack, skipping read helpers."""
    try:
        f = sys._getframe(2)
        for _ in range(60):
            if f is None:
                break
            code = f.f_code
            if code.co_filename.endswith(("main.py", "betting.py")) and code.co_name not in _SB_PLUMBING:
                return code.co_name
            f = f.f_back
    except Exception:  # noqa: BLE001
        pass
    return "?"


def _sb_response_hook(response) -> None:
    try:
        response.read()
        req = response.request
        table = req.url.path.rstrip("/").rsplit("/", 1)[-1]
        body = len(response.content)
        wire = int(getattr(response, "num_bytes_downloaded", 0) or 0) or body
        wire += sum(len(k) + len(v) + 4 for k, v in response.headers.raw) + 17      # status line + headers
        slot = _SB_METER.setdefault((table, req.method, _sb_caller()), [0, 0, 0])
        slot[0] += 1; slot[1] += wire; slot[2] += body
        _SB_METER_ENC[response.headers.get("content-encoding") or "identity"] += 1
    except Exception:  # noqa: BLE001
        pass


def _install_sb_meter(client: Any) -> bool:
    """Attach the meter to the client's REST session. Any surprise in the
    client's internals just leaves the meter off."""
    global _SB_METER_ON
    try:
        hooks = client.postgrest.session.event_hooks
        if _sb_response_hook not in hooks["response"]:
            hooks["response"] = [*hooks["response"], _sb_response_hook]
            client.postgrest.session.event_hooks = hooks
        _SB_METER_ON = True
    except Exception as exc:  # noqa: BLE001
        log.info("Supabase egress meter not installed: %s", exc)
        _SB_METER_ON = False
    return _SB_METER_ON


def _sb_meter_report(top: int = 30) -> dict[str, Any]:
    rows = sorted(_SB_METER.items(), key=lambda kv: -kv[1][1])
    elapsed = max(1.0, time.time() - _SB_METER_SINCE)
    wire = sum(v[1] for _, v in rows)
    return {
        "installed": _SB_METER_ON,
        "since": datetime.fromtimestamp(_SB_METER_SINCE, timezone.utc).isoformat(),
        "hours": round(elapsed / 3600.0, 2),
        "requests": sum(v[0] for _, v in rows),
        "wire_bytes": wire,                      # as received (compressed if the gateway compresses)
        "body_bytes": sum(v[2] for _, v in rows),  # after decoding
        "wire_mb_per_hour": round(wire / 1e6 / (elapsed / 3600.0), 3),
        "content_encoding": dict(_SB_METER_ENC),
        "top": [{"table": k[0], "method": k[1], "caller": k[2],
                 "requests": v[0], "wire_bytes": v[1], "body_bytes": v[2]} for k, v in rows[:top]],
    }


if _supabase_client is not None:
    _install_sb_meter(_supabase_client)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- JSON-file backend ---

def _load_history_json() -> dict[str, dict[str, Any]]:
    if not HISTORY_FILE.exists():
        return {}
    try:
        data = json.loads(HISTORY_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _save_history_json(data: dict[str, dict[str, Any]]) -> None:
    tmp = HISTORY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(HISTORY_FILE)


def _record_search_json(ticker: str, period: str) -> None:
    with _history_lock:
        h = _load_history_json()
        entry = h.get(ticker) or {"count": 0, "last_period": None, "last_searched": None}
        now = _now_iso()
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last_period"] = period
        entry["last_searched"] = now
        if not entry.get("first_searched"):
            entry["first_searched"] = now
        h[ticker] = entry
        _save_history_json(h)


def _list_history_json() -> list[dict[str, Any]]:
    h = _load_history_json()
    items = [{"ticker": t, **entry} for t, entry in h.items()]
    items.sort(key=lambda x: (x.get("count", 0), x.get("last_searched") or ""), reverse=True)
    return items


def _clear_history_json() -> None:
    with _history_lock:
        if HISTORY_FILE.exists():
            HISTORY_FILE.unlink()


# --- Supabase backend ---

def _record_search_supabase(ticker: str, period: str) -> None:
    assert _supabase_client is not None
    now = _now_iso()
    existing = (
        _supabase_client.table(HISTORY_TABLE)
        .select("count, first_searched")
        .eq("ticker", ticker)
        .limit(1)
        .execute()
    )
    if existing.data:
        new_count = int(existing.data[0].get("count", 0)) + 1
        first_searched = existing.data[0].get("first_searched") or now
    else:
        new_count = 1
        first_searched = now

    _supabase_client.table(HISTORY_TABLE).upsert(
        {
            "ticker": ticker,
            "count": new_count,
            "last_period": period,
            "last_searched": now,
            "first_searched": first_searched,
        },
        on_conflict="ticker",
    ).execute()


def _list_history_supabase() -> list[dict[str, Any]]:
    assert _supabase_client is not None
    res = (
        _supabase_client.table(HISTORY_TABLE)
        .select("ticker, count, last_period, last_searched, first_searched")
        .order("count", desc=True)
        .order("last_searched", desc=True)
        .execute()
    )
    return list(res.data or [])


def _clear_history_supabase() -> None:
    assert _supabase_client is not None
    # Supabase requires a filter on delete; this matches every row.
    _supabase_client.table(HISTORY_TABLE).delete().gte("count", 0).execute()


# --- Public dispatch ---

def _record_search(ticker: str, period: str) -> None:
    if _supabase_client is not None:
        try:
            _record_search_supabase(ticker, period)
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("Supabase record_search failed (%s); falling back to JSON.", exc)
    _record_search_json(ticker, period)


def _list_history() -> list[dict[str, Any]]:
    if _supabase_client is not None:
        try:
            return _list_history_supabase()
        except Exception as exc:  # noqa: BLE001
            log.warning("Supabase list_history failed (%s); falling back to JSON.", exc)
    return _list_history_json()


def _clear_history_all() -> None:
    if _supabase_client is not None:
        try:
            _clear_history_supabase()
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("Supabase clear_history failed (%s); falling back to JSON.", exc)
    _clear_history_json()


def _clean(series: pd.Series) -> list[float | None]:
    """Convert a pandas series to a JSON-safe list, replacing NaN with None."""
    return [None if (v is None or (isinstance(v, float) and math.isnan(v))) else float(v) for v in series]


def _last_valid(series: pd.Series) -> float | None:
    s = series.dropna()
    return float(s.iloc[-1]) if not s.empty else None


def _rsi(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    # Wilder's smoothing via EMA with alpha = 1/length
    avg_gain = gain.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    avg_loss = loss.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def _macd(close: pd.Series) -> tuple[pd.Series, pd.Series, pd.Series]:
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    signal = macd_line.ewm(span=9, adjust=False).mean()
    hist = macd_line - signal
    return macd_line, signal, hist


def _bollinger(close: pd.Series, length: int = 20, k: float = 2.0):
    mid = close.rolling(length).mean()
    std = close.rolling(length).std(ddof=0)
    return mid + k * std, mid, mid - k * std


def _slope_pct(series: pd.Series) -> float | None:
    """Linear-regression slope normalized as % change per bar over the mean."""
    s = series.dropna()
    if len(s) < 5:
        return None
    x = np.arange(len(s), dtype=float)
    y = s.to_numpy(dtype=float)
    slope = np.polyfit(x, y, 1)[0]
    mean = float(np.mean(y))
    if mean == 0:
        return None
    return float(slope / mean * 100.0)


def _verdict_from_score(score: int) -> str:
    """Map an aggregate signal score to a verdict label."""
    if score >= 3:
        return "bullish"
    if score >= 1:
        return "lean-bullish"
    if score <= -3:
        return "bearish"
    if score <= -1:
        return "lean-bearish"
    return "neutral"


def _quick_verdict_from_close(close: pd.Series) -> dict[str, Any]:
    """Compute a verdict + change% from a daily close series.

    Used by /watchlist and /sectors to score many tickers cheaply.
    Mirrors the same signals as /analyze (price vs SMAs, RSI, MACD, BB)
    but skips bullet-text generation.
    """
    close = close.dropna()
    if len(close) < 2:
        return {"verdict": "neutral", "score": 0, "price": None, "prev_close": None,
                "change_pct": None, "change_abs": None, "indicators": {}}

    last_price = float(close.iloc[-1])
    prev_close = float(close.iloc[-2])
    change_abs = last_price - prev_close
    change_pct = (change_abs / prev_close * 100.0) if prev_close else None

    n = len(close)

    def _change_pct_back(bars: int) -> float | None:
        """% change vs the close `bars` trading days ago."""
        if n <= bars:
            return None
        ref = float(close.iloc[-bars - 1])
        return ((last_price / ref) - 1) * 100.0 if ref else None

    change_pct_1w  = _change_pct_back(5)   # ~1 week (5 trading days)
    change_pct_1mo = _change_pct_back(21)  # ~1 month (21 trading days)

    def _safe_float(v: Any) -> float | None:
        if v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return None if math.isnan(f) else f

    sma20 = _safe_float(close.rolling(20).mean().iloc[-1]) if n >= 20 else None
    sma50 = _safe_float(close.rolling(50).mean().iloc[-1]) if n >= 50 else None
    sma200 = _safe_float(close.rolling(200).mean().iloc[-1]) if n >= 200 else None

    rsi_series = _rsi(close, 14)
    rsi = _safe_float(rsi_series.iloc[-1]) if not rsi_series.dropna().empty else None

    macd_line, macd_signal, _ = _macd(close)
    macd_v = _safe_float(macd_line.iloc[-1])
    macd_sig_v = _safe_float(macd_signal.iloc[-1])
    macd_v_prev = _safe_float(macd_line.iloc[-2]) if len(macd_line) >= 2 else None
    macd_sig_v_prev = _safe_float(macd_signal.iloc[-2]) if len(macd_signal) >= 2 else None

    # Detect a fresh MACD cross on the last bar
    macd_cross: str | None = None
    if all(x is not None for x in [macd_v, macd_sig_v, macd_v_prev, macd_sig_v_prev]):
        if macd_v_prev <= macd_sig_v_prev and macd_v > macd_sig_v:
            macd_cross = "up"
        elif macd_v_prev >= macd_sig_v_prev and macd_v < macd_sig_v:
            macd_cross = "down"

    # Detect a fresh golden/death cross (SMA50 vs SMA200) on the last bar
    ma_cross: str | None = None
    if n >= 201:
        sma50_now = _safe_float(close.rolling(50).mean().iloc[-1])
        sma200_now = _safe_float(close.rolling(200).mean().iloc[-1])
        sma50_prev = _safe_float(close.rolling(50).mean().iloc[-2])
        sma200_prev = _safe_float(close.rolling(200).mean().iloc[-2])
        if all(x is not None for x in [sma50_now, sma200_now, sma50_prev, sma200_prev]):
            if sma50_prev <= sma200_prev and sma50_now > sma200_now:
                ma_cross = "golden"
            elif sma50_prev >= sma200_prev and sma50_now < sma200_now:
                ma_cross = "death"

    bb_upper, bb_mid, bb_lower = _bollinger(close, 20, 2.0)
    bbu = _safe_float(bb_upper.iloc[-1]) if n >= 20 else None
    bbl = _safe_float(bb_lower.iloc[-1]) if n >= 20 else None

    score = 0
    if sma20 is not None:
        score += 1 if last_price > sma20 else -1
    if sma20 is not None and sma50 is not None:
        score += 1 if sma20 > sma50 else -1
    if sma200 is not None:
        score += 1 if last_price > sma200 else -1
    if rsi is not None:
        if rsi >= 70:
            score -= 1
        elif rsi <= 30:
            score += 1
    if macd_v is not None and macd_sig_v is not None:
        score += 1 if macd_v > macd_sig_v else -1
    if bbu is not None and bbl is not None and (bbu - bbl) > 0:
        pos = (last_price - bbl) / (bbu - bbl)
        if pos >= 0.95:
            score -= 1
        elif pos <= 0.05:
            score += 1

    return {
        "verdict": _verdict_from_score(score),
        "score": score,
        "price": last_price,
        "prev_close": prev_close,
        "change_pct": change_pct,
        "change_abs": change_abs,
        "change_pct_1w": change_pct_1w,
        "change_pct_1mo": change_pct_1mo,
        "indicators": {
            "SMA20": sma20, "SMA50": sma50, "SMA200": sma200,
            "RSI": rsi, "MACD": macd_v, "MACD_signal": macd_sig_v,
            "BB_upper": bbu, "BB_lower": bbl,
        },
        "macd_cross": macd_cross,
        "ma_cross":   ma_cross,
    }


def _build_summary(ind: dict[str, Any], price: float, period_label: str, ticker: str) -> tuple[str, list[dict[str, str]], str]:
    """Return (paragraph_summary, bullet_signals, overall_verdict)."""
    bullets: list[dict[str, str]] = []
    score = 0  # bullish positive, bearish negative

    # --- Trend (SMAs) ---
    sma20, sma50, sma200 = ind["SMA20"], ind["SMA50"], ind["SMA200"]
    slope = ind["SMA20_slope_pct"]

    if sma20 is not None:
        if price > sma20:
            score += 1
            bullets.append({
                "tone": "bullish",
                "label": "Price above 20-day SMA",
                "text": f"Price ({price:.2f}) is above its short-term average ({sma20:.2f}), which is typically a near-term bullish sign.",
            })
        else:
            score -= 1
            bullets.append({
                "tone": "bearish",
                "label": "Price below 20-day SMA",
                "text": f"Price ({price:.2f}) is below its short-term average ({sma20:.2f}), suggesting near-term weakness.",
            })

    if sma50 is not None and sma20 is not None:
        if sma20 > sma50:
            score += 1
            bullets.append({
                "tone": "bullish",
                "label": "Short-term SMA above mid-term SMA",
                "text": f"The 20-day average ({sma20:.2f}) is above the 50-day average ({sma50:.2f}), a sign the medium-term trend is up.",
            })
        else:
            score -= 1
            bullets.append({
                "tone": "bearish",
                "label": "Short-term SMA below mid-term SMA",
                "text": f"The 20-day average ({sma20:.2f}) is below the 50-day average ({sma50:.2f}), suggesting a softer medium-term trend.",
            })

    if sma200 is not None:
        if price > sma200:
            score += 1
            bullets.append({
                "tone": "bullish",
                "label": "Price above 200-day SMA",
                "text": f"Price is above the 200-day average ({sma200:.2f}) — the long-term trend is up.",
            })
        else:
            score -= 1
            bullets.append({
                "tone": "bearish",
                "label": "Price below 200-day SMA",
                "text": f"Price is below the 200-day average ({sma200:.2f}) — the long-term trend is down.",
            })

    if slope is not None:
        if slope > 0.05:
            bullets.append({
                "tone": "bullish",
                "label": "20-day SMA sloping up",
                "text": f"The 20-day average is rising (~{slope:+.2f}% per bar), confirming momentum is to the upside.",
            })
        elif slope < -0.05:
            bullets.append({
                "tone": "bearish",
                "label": "20-day SMA sloping down",
                "text": f"The 20-day average is falling (~{slope:+.2f}% per bar), confirming momentum is to the downside.",
            })
        else:
            bullets.append({
                "tone": "neutral",
                "label": "20-day SMA roughly flat",
                "text": "The 20-day average is essentially flat, suggesting the stock is consolidating rather than trending.",
            })

    # --- RSI ---
    rsi = ind["RSI"]
    if rsi is not None:
        if rsi >= 70:
            score -= 1
            bullets.append({
                "tone": "bearish",
                "label": f"RSI overbought ({rsi:.1f})",
                "text": f"RSI is {rsi:.1f}, above the 70 overbought threshold. The stock has run hot and may be due for a pullback.",
            })
        elif rsi <= 30:
            score += 1
            bullets.append({
                "tone": "bullish",
                "label": f"RSI oversold ({rsi:.1f})",
                "text": f"RSI is {rsi:.1f}, below the 30 oversold threshold. The stock looks washed out and could see a bounce.",
            })
        elif rsi >= 55:
            bullets.append({
                "tone": "bullish",
                "label": f"RSI bullish-neutral ({rsi:.1f})",
                "text": f"RSI is {rsi:.1f} — momentum is leaning bullish but not yet stretched.",
            })
        elif rsi <= 45:
            bullets.append({
                "tone": "bearish",
                "label": f"RSI bearish-neutral ({rsi:.1f})",
                "text": f"RSI is {rsi:.1f} — momentum is leaning bearish but not yet washed out.",
            })
        else:
            bullets.append({
                "tone": "neutral",
                "label": f"RSI neutral ({rsi:.1f})",
                "text": f"RSI is {rsi:.1f}, right in the middle of the range — no momentum extreme.",
            })

    # --- MACD ---
    macd_line = ind["MACD"]
    macd_signal = ind["MACD_signal"]
    macd_hist = ind["MACD_hist"]
    macd_hist_prev = ind["MACD_hist_prev"]
    if macd_line is not None and macd_signal is not None:
        if macd_line > macd_signal:
            score += 1
            tone = "bullish"
            cross_note = "MACD is above its signal line"
        else:
            score -= 1
            tone = "bearish"
            cross_note = "MACD is below its signal line"

        hist_txt = ""
        if macd_hist is not None and macd_hist_prev is not None:
            if macd_hist > 0 and macd_hist > macd_hist_prev:
                hist_txt = " and the histogram is expanding upward, suggesting strengthening upside momentum"
            elif macd_hist > 0 and macd_hist < macd_hist_prev:
                hist_txt = " though the histogram is shrinking, hinting upside momentum is fading"
            elif macd_hist < 0 and macd_hist < macd_hist_prev:
                hist_txt = " and the histogram is expanding downward, suggesting strengthening downside momentum"
            elif macd_hist < 0 and macd_hist > macd_hist_prev:
                hist_txt = " though the histogram is shrinking, hinting downside momentum is fading"

        bullets.append({
            "tone": tone,
            "label": "MACD " + ("bullish" if tone == "bullish" else "bearish"),
            "text": f"{cross_note} ({macd_line:.3f} vs {macd_signal:.3f}){hist_txt}.",
        })

    # --- Bollinger Bands ---
    bb_upper = ind["BB_upper"]
    bb_lower = ind["BB_lower"]
    bb_mid = ind["BB_mid"]
    if bb_upper is not None and bb_lower is not None and bb_mid is not None:
        rng = bb_upper - bb_lower
        pos = (price - bb_lower) / rng if rng > 0 else 0.5
        if pos >= 0.95:
            score -= 1
            bullets.append({
                "tone": "bearish",
                "label": "Pinned to upper Bollinger Band",
                "text": f"Price is at or above the upper band ({bb_upper:.2f}). The move is stretched relative to recent volatility.",
            })
        elif pos <= 0.05:
            score += 1
            bullets.append({
                "tone": "bullish",
                "label": "Pinned to lower Bollinger Band",
                "text": f"Price is at or below the lower band ({bb_lower:.2f}). The selloff is stretched relative to recent volatility.",
            })
        else:
            bullets.append({
                "tone": "neutral",
                "label": "Bollinger position normal",
                "text": f"Price is {int(pos * 100)}% of the way between the lower ({bb_lower:.2f}) and upper ({bb_upper:.2f}) bands — no volatility extreme.",
            })

    # --- Volume ---
    vol = ind["volume_last"]
    vol_avg = ind["volume_avg20"]
    if vol is not None and vol_avg is not None and vol_avg > 0:
        ratio = vol / vol_avg
        if ratio >= 1.5:
            bullets.append({
                "tone": "neutral",
                "label": f"Volume {ratio:.1f}× the 20-bar average",
                "text": f"Recent volume ({vol:,.0f}) is well above its 20-bar average ({vol_avg:,.0f}), so today's move carries conviction.",
            })
        elif ratio <= 0.6:
            bullets.append({
                "tone": "neutral",
                "label": f"Volume {ratio:.1f}× the 20-bar average",
                "text": f"Recent volume ({vol:,.0f}) is well below its 20-bar average ({vol_avg:,.0f}) — moves on light volume are less reliable.",
            })
        else:
            bullets.append({
                "tone": "neutral",
                "label": f"Volume {ratio:.1f}× the 20-bar average",
                "text": "Volume is roughly in line with its recent average.",
            })

    # --- Support / Resistance ---
    high = ind["resistance"]
    low = ind["support"]
    if high is not None and low is not None:
        bullets.append({
            "tone": "neutral",
            "label": "Key levels",
            "text": (
                f"Over the last {period_label}, the swing high was {high:.2f} (resistance) and the swing low was "
                f"{low:.2f} (support). Watch these as the next levels where the trend could stall or reverse."
            ),
        })

    # --- Verdict ---
    verdict = _verdict_from_score(score)
    verdict_text = {
        "bullish": "an overall bullish setup",
        "lean-bullish": "a slight bullish lean",
        "bearish": "an overall bearish setup",
        "lean-bearish": "a slight bearish lean",
        "neutral": "a mixed/neutral picture",
    }[verdict]

    paragraph = (
        f"Over the past {period_label}, {ticker.upper()} is showing {verdict_text}. "
        f"It is currently trading at {price:.2f}"
    )
    if sma20 is not None:
        paragraph += f", {'above' if price > sma20 else 'below'} its 20-bar moving average"
    if rsi is not None:
        paragraph += f", with RSI at {rsi:.1f}"
    if macd_line is not None and macd_signal is not None:
        paragraph += f" and MACD {'bullishly' if macd_line > macd_signal else 'bearishly'} crossed against its signal line"
    paragraph += "."

    paragraph += (
        " Note: this is a quick read of the technicals, not investment advice. Indicators can stay stretched or "
        "fail to confirm; always pair this with fundamentals and risk management."
    )

    return paragraph, bullets, verdict


@app.post("/analyze")
def analyze(req: AnalyzeRequest):
    if req.period not in PERIOD_MAP:
        raise HTTPException(status_code=400, detail=f"Invalid period. Must be one of {list(PERIOD_MAP)}.")

    yf_period, interval = PERIOD_MAP[req.period]
    ticker = req.ticker.strip().upper()

    try:
        df = yf.Ticker(ticker).history(period=yf_period, interval=interval, auto_adjust=False)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Failed to fetch data: {exc}") from exc

    if df is None or df.empty:
        raise HTTPException(status_code=404, detail=f"No data returned for ticker '{ticker}'.")

    df = df.dropna(subset=["Close"])
    if df.empty:
        raise HTTPException(status_code=404, detail=f"No usable price data for '{ticker}'.")

    close = df["Close"].astype(float)
    volume = df["Volume"].astype(float)
    n = len(df)

    # --- Compute indicators ---
    sma20 = close.rolling(20).mean()
    sma50 = close.rolling(50).mean() if n >= 50 else pd.Series([np.nan] * n, index=close.index)
    sma200 = close.rolling(200).mean() if n >= 200 else pd.Series([np.nan] * n, index=close.index)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()

    rsi = _rsi(close, 14)
    macd_line, macd_signal, macd_hist = _macd(close)
    bb_upper, bb_mid, bb_lower = _bollinger(close, 20, 2.0)
    vol_avg20 = volume.rolling(20).mean()

    # support/resistance: rolling-window swing highs/lows over the period
    resistance = float(df["High"].max())
    support = float(df["Low"].min())

    sma20_slope = _slope_pct(sma20)

    last_close = float(close.iloc[-1])

    indicators_scalar: dict[str, Any] = {
        "price": last_close,
        "SMA20": _last_valid(sma20),
        "SMA50": _last_valid(sma50) if n >= 50 else None,
        "SMA200": _last_valid(sma200) if n >= 200 else None,
        "EMA12": _last_valid(ema12),
        "EMA26": _last_valid(ema26),
        "RSI": _last_valid(rsi),
        "MACD": _last_valid(macd_line),
        "MACD_signal": _last_valid(macd_signal),
        "MACD_hist": _last_valid(macd_hist),
        "MACD_hist_prev": float(macd_hist.dropna().iloc[-2]) if macd_hist.dropna().size >= 2 else None,
        "BB_upper": _last_valid(bb_upper),
        "BB_mid": _last_valid(bb_mid),
        "BB_lower": _last_valid(bb_lower),
        "volume_last": float(volume.iloc[-1]) if not volume.empty else None,
        "volume_avg20": _last_valid(vol_avg20),
        "support": support,
        "resistance": resistance,
        "SMA20_slope_pct": sma20_slope,
    }

    # --- Build summary ---
    paragraph, bullets, verdict = _build_summary(
        indicators_scalar, last_close, PERIOD_LABEL[req.period], ticker
    )

    # --- Record in search history (only on successful analysis) ---
    _record_search(ticker, req.period)

    # --- Series for chart ---
    labels = [ts.isoformat() for ts in df.index]
    series = {
        "labels": labels,
        "close": _clean(close),
        "SMA20": _clean(sma20),
        "SMA50": _clean(sma50),
        "SMA200": _clean(sma200),
        "EMA12": _clean(ema12),
        "EMA26": _clean(ema26),
        "BB_upper": _clean(bb_upper),
        "BB_mid": _clean(bb_mid),
        "BB_lower": _clean(bb_lower),
        "RSI": _clean(rsi),
        "MACD": _clean(macd_line),
        "MACD_signal": _clean(macd_signal),
        "MACD_hist": _clean(macd_hist),
        "volume": _clean(volume),
    }

    return {
        "ticker": ticker,
        "period": req.period,
        "period_label": PERIOD_LABEL[req.period],
        "interval": interval,
        "bars": n,
        "indicators": indicators_scalar,
        "series": series,
        "summary": {
            "verdict": verdict,
            "paragraph": paragraph,
            "bullets": bullets,
        },
    }


@app.get("/history")
def get_history():
    items = _list_history()
    total = sum(int(item.get("count", 0)) for item in items)
    return {
        "items": items,
        "unique": len(items),
        "total": total,
        "backend": "supabase" if _supabase_client is not None else "json",
    }


@app.delete("/history")
def clear_history():
    _clear_history_all()
    return {"ok": True}


# ----------------------------- Sentiment analysis -----------------------------
#
# VADER (Valence Aware Dictionary and sEntiment Reasoner) — lightweight,
# no API key, ~4MB lexicon. Designed for short social-media-style text,
# which is what news headlines and Reddit titles are. The base lexicon
# misses finance jargon (it scores "bullish" and "bearish" as 0), so we
# extend it with a curated finance vocabulary below.

from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer  # noqa: E402

_VADER = SentimentIntensityAnalyzer()
_VADER.lexicon.update({
    # Direction
    "bullish": 2.5, "bearish": -2.5,
    # Big moves up
    "moon": 3.0, "mooning": 3.0, "rally": 2.0, "rallies": 2.0,
    "surge": 2.0, "surges": 2.0, "soar": 2.5, "soars": 2.5,
    "skyrocket": 3.0, "rip": 2.0, "ripping": 2.0, "rips": 2.0,
    "pump": 1.5, "pumping": 1.5, "pumps": 1.5,
    "spike": 1.5, "spikes": 1.5, "breakout": 2.0, "breakouts": 2.0,
    # Big moves down
    "crash": -3.0, "crashes": -3.0, "crashing": -3.0,
    "tank": -2.5, "tanking": -2.5, "tanks": -2.5,
    "plunge": -2.5, "plunges": -2.5, "plummet": -3.0, "plummets": -3.0,
    "dump": -2.0, "dumping": -2.0, "dumps": -2.0,
    "selloff": -2.0, "bloodbath": -3.5, "rout": -2.5,
    # Earnings / fundamentals
    "beat": 2.0, "beats": 2.0, "exceeded": 2.0, "outperformed": 2.0,
    "miss": -2.0, "misses": -2.0, "missed": -2.0,
    "disappoint": -2.0, "disappointed": -2.0, "disappointing": -2.0,
    "buyback": 1.5, "buybacks": 1.5,
    # Analyst actions
    "upgrade": 2.0, "upgrades": 2.0, "upgraded": 2.0,
    "downgrade": -2.0, "downgrades": -2.0, "downgraded": -2.0,
    # Reddit / WSB jargon
    "yolo": 1.0, "hodl": 1.5, "moonshot": 2.5,
    "bagholder": -2.5, "bagholders": -2.5,
    "tendies": 2.5, "rugpull": -3.0,
    # Trouble
    "lawsuit": -2.0, "fined": -1.5, "investigation": -2.0,
    "subpoena": -2.5, "halt": -2.0, "halted": -2.0,
    "bankrupt": -3.5, "bankruptcy": -3.5, "delisted": -3.0, "fraud": -3.5,
    # Soften words that VADER over-weights in business-news context
    # ("chip war", "price war", "battle for market share" aren't really
    # negative sentiment — they're competitive framing).
    "war": -0.5, "battle": -0.3, "fight": -0.3,
    "weapon": -0.5, "weapons": -0.5,
})


def _strip_news_source(title: str) -> str:
    """Strip Google News' ' - Publisher' suffix before sentiment scoring.
    The publisher name carries no headline sentiment and frequently injects
    irrelevant words into the score."""
    if " - " not in title:
        return title
    # Only strip if what comes after " - " is short (looks like a publisher
    # name) — don't lop off content from headlines that legitimately use
    # dashes mid-sentence.
    head, _, tail = title.rpartition(" - ")
    if len(tail) < 40 and len(head) > 15:
        return head.strip()
    return title


def _score_sentiment(text: str) -> dict[str, Any] | None:
    """Score a single piece of short text. Returns None for empty input."""
    if not text or not text.strip():
        return None
    s = _VADER.polarity_scores(text)
    compound = float(s.get("compound", 0.0))
    return {
        "compound": compound,
        "pos":      float(s.get("pos", 0.0)),
        "neg":      float(s.get("neg", 0.0)),
        "neu":      float(s.get("neu", 0.0)),
        "label":    _sentiment_label(compound),
    }


def _sentiment_label(compound: float) -> str:
    """VADER convention: compound >= 0.05 positive, <= -0.05 negative."""
    if compound >= 0.05:
        return "positive"
    if compound <= -0.05:
        return "negative"
    return "neutral"


def _aggregate_sentiment(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Compute mean compound + label tallies across a list of items each
    carrying a `sentiment` dict from _score_sentiment."""
    scored = [it["sentiment"] for it in items if isinstance(it.get("sentiment"), dict)]
    if not scored:
        return None
    mean_compound = sum(s["compound"] for s in scored) / len(scored)
    labels = [s["label"] for s in scored]
    return {
        "mean_compound": mean_compound,
        "label":         _sentiment_label(mean_compound),
        "positive":      labels.count("positive"),
        "negative":      labels.count("negative"),
        "neutral":       labels.count("neutral"),
        "total":         len(scored),
    }


# ----------------------------- Dashboard widgets -----------------------------
#
# Server-fed widget endpoints. The TradingView mini-chart is fully client-side
# and doesn't need a backend.
#
# Some endpoints prefer Financial Modeling Prep (FMP) when FMP_API_KEY is
# set, falling back to yfinance / public APIs otherwise. FMP gives cleaner
# structured data than yfinance .info, but the free tier is 250 req/day and
# many endpoints are gated to paid plans — so we cache aggressively (hours,
# not minutes) and degrade gracefully on 401/403/429.
#
# All endpoints are wrapped in a tiny in-memory TTL cache.

FMP_API_KEY = os.environ.get("FMP_API_KEY", "").strip()
# FMP retired /api/v3/* for accounts created after Aug 31 2025. The /stable/
# replacement uses a different base, path names, and query-param convention
# (ticker is ?symbol=AAPL, not a path segment).
FMP_BASE = "https://financialmodelingprep.com/stable"


class FMPError(Exception):
    """FMP returned an error we should surface or fall back from."""


def _fmp_enabled() -> bool:
    return bool(FMP_API_KEY)


def _redact_fmp_key(text: str) -> str:
    """Strip the FMP API key from any string before it leaves the server."""
    if FMP_API_KEY and FMP_API_KEY in text:
        text = text.replace(FMP_API_KEY, "<redacted>")
    # Also catch the bare apikey query param in case it leaks via other paths
    return re.sub(r"apikey=[^&\s]+", "apikey=<redacted>", text)


def _fmp_get(endpoint: str, params: dict[str, Any] | None = None, timeout: int = 10) -> Any:
    """Hit an FMP endpoint. Raises FMPError on auth/plan/rate problems so
    callers can decide whether to fall back."""
    if not _fmp_enabled():
        raise FMPError("FMP_API_KEY not configured")
    p = dict(params or {})
    p["apikey"] = FMP_API_KEY
    try:
        r = requests.get(f"{FMP_BASE}{endpoint}", params=p, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise FMPError(_redact_fmp_key(f"FMP request failed: {exc}")) from exc

    # 401 = unauthorized, 402 = payment required, 403 = forbidden.
    # All three mean "this endpoint isn't available on your plan" for our purposes.
    if r.status_code in (401, 402, 403):
        raise FMPError(f"FMP rejected ({r.status_code}) for {endpoint} — endpoint/limit likely requires paid tier")
    if r.status_code == 429:
        raise FMPError("FMP rate limit reached (free tier = 250 req/day)")

    if r.status_code >= 400:
        # Catch all other HTTP errors here so we can redact before raising.
        raise FMPError(_redact_fmp_key(f"FMP HTTP {r.status_code} for {endpoint}: {r.text[:200]}"))

    try:
        data = r.json()
    except ValueError as exc:
        raise FMPError(_redact_fmp_key(f"FMP returned non-JSON: {exc}")) from exc
    # FMP returns {"Error Message": "..."} for some plan-restricted endpoints with HTTP 200
    if isinstance(data, dict) and "Error Message" in data:
        raise FMPError(f"FMP error: {data['Error Message']}")
    return data


_WIDGET_CACHE: dict[tuple, tuple[float, Any]] = {}


def _cache_get(key: tuple) -> Any | None:
    entry = _WIDGET_CACHE.get(key)
    if entry is None:
        return None
    expiry, value = entry
    if time.time() > expiry:
        _WIDGET_CACHE.pop(key, None)
        return None
    return value


def _cache_set(key: tuple, value: Any, ttl: int) -> None:
    _WIDGET_CACHE[key] = (time.time() + ttl, value)


# ----------------------------- Memory hygiene -----------------------------
#
# This instance lives on Render's 512MB free tier. Exceeding the limit gets
# the process OOM-killed and restarted — a few minutes of missed scans, and
# an unattended position if one is open. The scan loop itself is flat
# (profiled: ~114MB steady over 200 passes); the pressure comes from heap
# fragmentation across FastAPI's sync-endpoint threadpool and from expired
# widget-cache entries that _cache_get only evicts on re-read. The scan
# pass calls the three helpers below every minute so Render's logs show
# the RSS trend and freed pages actually return to the OS.
# (Also set MALLOC_ARENA_MAX=2 in the Render env — biggest single lever.)
#
# 2026-10-03 follow-up: RSS reached 435MB after 11 days up (274MB on 9/14).
# Measured cause: the Trading/Alerts tabs poll /pnl, /leaderboard, /stats and
# /stop-study every 60s, and since PR #29 every orders row carries a quote
# path + shadow samples in `raw`, so each poll pulled ~all rows with heavy
# JSON through the threadpool — six rounds moved RSS 435 → 454MB in 50s.
# Fixes: (a) _fetch_all_order_rows selects only the columns the matcher
# reads plus the four `raw` keys it uses, (b) those four endpoints are
# served from a short TTL cache, (c) /healthz trims the heap every ~4 min
# around the clock (the uptime cron hits it every 5 min) and keeps an RSS
# ring buffer; GET /healthz?mem=1 returns it with gc/type counts.

_RSS_RING: "collections.deque[tuple[int, float]]" = collections.deque(maxlen=2016)   # ~7 days @ 5 min
_last_trim_at = 0.0
_DASH_CACHE_TTL_S = int(os.environ.get("DASH_CACHE_TTL_S", "60"))
# The two shadow studies read 30 days of heavy `raw` (quote paths); a lone
# dashboard viewer polling every 60 s recomputed them each time and pushed
# RSS to ~450 MB on 10/16. They change slowly — cache them for 10 min.
_STUDY_CACHE_TTL_S = int(os.environ.get("STUDY_CACHE_TTL_S", "1800"))


def _mem_probe(trim_every_s: float = 240) -> float | None:
    """Trim the heap if it has been >= trim_every_s since the last trim,
    sample RSS into the ring, return RSS (MB). Called from the scan loop
    (always trims) and from /healthz (rate-limited)."""
    global _last_trim_at
    now = time.time()
    if now - _last_trim_at >= trim_every_s:
        _malloc_trim()
        _last_trim_at = now
    rss = _rss_mb()
    if rss is not None:
        _RSS_RING.append((int(now), rss))
    return rss


def _mem_report() -> dict:
    """Diagnostic payload for /healthz?mem=1: RSS history, the sizes of
    every module-level container that can grow, and the dozen most common
    live object types (a Python-level leak shows up here; a flat count with
    rising RSS means allocator fragmentation instead)."""
    import gc
    objs = gc.get_objects()
    top = collections.Counter(type(o).__name__ for o in objs).most_common(12)
    return {
        "rss_ring": list(_RSS_RING)[-288:],
        "widget_cache": len(_WIDGET_CACHE),
        "alerted_keys": len(_purgatory_alerted),
        "signals_mem": len(_purgatory_signals),
        "live_objects": len(objs),
        "threads": threading.active_count(),
        "study_rows_cache": _study_rows_cache_stats(),
        "orders_mirror": {"rows": len(_orders_mirror["old"]), "split": _orders_mirror["split"],
                          "age_s": int(time.time() - _orders_mirror["loaded_at"]) if _orders_mirror["split"] else None},
        "gc_counts": gc.get_count(),
        "top_types": top,
        "last_trim_at": int(_last_trim_at) or None,
        "slim_orders": _slim_orders_ok,
        "malloc_arena_max": os.environ.get("MALLOC_ARENA_MAX"),
        "dash_cache_ttl_s": _DASH_CACHE_TTL_S,
        "study_cache_ttl_s": _STUDY_CACHE_TTL_S,
    }


def _cached_json(key: tuple, compute, ttl: int | None = None):
    """Serve a dashboard payload from the TTL cache. Exceptions propagate
    (never cached). ttl <= 0 disables caching (tests)."""
    ttl = _DASH_CACHE_TTL_S if ttl is None else ttl
    if ttl <= 0:
        return compute()
    hit = _cache_get(key)
    if hit is not None:
        return hit
    val = compute()
    _cache_set(key, val, ttl)
    return val

# --- Dashboard payloads that only change when this process writes ----------
# The browser polls every 60 s while a tab is visible. With the 60 s TTL
# above, each poll re-read its tables from Supabase whether or not anything
# had happened — an open tab cost 2-3 MB a minute. Every write to the
# orders / signals / summaries tables goes through this process, so those
# payloads are now kept until the table they were built from is written
# (_rows_changed bumps its revision) or DASH_REV_CACHE_TTL_S passes,
# whichever comes first. The TTL covers what a revision cannot see: the
# date rolling over, and edits made directly in the Supabase table editor.
# Slow aggregates (30-day stats, the all-time leaderboard) just get a
# longer TTL. DASH_CACHE_TTL_S=0 still switches all of it off.
_DASH_REV_TTL_S = int(os.environ.get("DASH_REV_CACHE_TTL_S", "300"))
_DASH_SLOW_TTL_S = int(os.environ.get("DASH_SLOW_CACHE_TTL_S", "900"))
_LEADERBOARD_CACHE_TTL_S = int(os.environ.get("LEADERBOARD_CACHE_TTL_S", "1800"))
_TABLE_REV: dict[str, int] = {"orders": 0, "signals": 0, "summaries": 0}


def _rows_changed(table: str) -> None:
    """Call after a successful write that a dashboard payload can show."""
    _TABLE_REV[table] = _TABLE_REV.get(table, 0) + 1


def _dash_ttl(seconds: int) -> int:
    """`seconds`, but never below the base TTL, and 0 when dashboard
    caching is switched off (DASH_CACHE_TTL_S<=0)."""
    return 0 if _DASH_CACHE_TTL_S <= 0 else max(_DASH_CACHE_TTL_S, int(seconds))


def _cached_by_rev(key: tuple, tables: tuple[str, ...], compute, ttl: int | None = None, keep=None):
    """Like _cached_json, but the entry is also dropped as soon as one of
    `tables` has been written by this process. The revision is taken
    BEFORE computing, so a write that lands mid-compute invalidates the
    entry on the next call. `keep(value)` False (an empty or failed read)
    is returned but not cached. Exceptions propagate, never cached."""
    ttl = _dash_ttl(_DASH_REV_TTL_S) if ttl is None else ttl
    if ttl <= 0:
        return compute()
    stamp = tuple(_TABLE_REV.get(t, 0) for t in tables)
    hit = _cache_get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    val = compute()
    if keep is None or keep(val):
        _cache_set(key, (stamp, val), ttl)
    return val


def _sweep_widget_cache() -> int:
    """Drop expired widget-cache entries. Without this, a ticker browsed
    once leaves its payloads in memory forever."""
    now = time.time()
    stale = [k for k, (expiry, _) in _WIDGET_CACHE.items() if now > expiry]
    for k in stale:
        _WIDGET_CACHE.pop(k, None)
    return len(stale)


def _malloc_trim() -> None:
    """Hand freed heap pages back to the OS (Linux/glibc only, no-op
    elsewhere). Python frees to its allocator, but glibc rarely shrinks
    arenas on its own — that ratchet is what creeps toward the OOM limit."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001
        pass


def _rss_mb() -> float | None:
    """Current resident set size in MB. Linux reads /proc (true current
    RSS); macOS falls back to peak RSS, which is fine for a trend line."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    try:
        import resource
        import sys
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(ru / (1024 * 1024) if sys.platform == "darwin" else ru / 1024, 1)
    except Exception:  # noqa: BLE001
        return None


def _with_timeout(fn: Callable[[], Any], timeout: float, default: Any = None) -> Any:
    """Run a sync callable with a hard wall-clock timeout. Useful for yfinance
    calls which can hang for tens of seconds when Yahoo throttles datacenter
    IPs — we'd rather return empty data than spin the widget forever.

    NOTE: we can't actually kill the thread in Python — it keeps running in
    the background until it finishes naturally. But we stop *waiting* for it,
    so the request returns promptly. shutdown(wait=False) is critical: the
    default `with ThreadPoolExecutor()` block blocks on exit until the thread
    completes, which would defeat the timeout."""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(fn)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return default
        except Exception:  # noqa: BLE001
            return default
    finally:
        pool.shutdown(wait=False)


def _safe(call: Callable[[], Any], default: Any = None) -> Any:
    try:
        return call()
    except Exception:  # noqa: BLE001
        return default


def _ts_to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:  # noqa: BLE001
            return None
    if isinstance(value, (int, float)) and not math.isnan(value):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    return str(value)


REDDIT_USER_AGENT = os.environ.get(
    "REDDIT_USER_AGENT",
    "web:ticker-tracker:v1.0 (by /u/anonymous)",
)


def _get_reddit_token_with_reason() -> tuple[str | None, str | None]:
    """Get a Reddit OAuth client-credentials token, cached ~23h. Returns
    (token, reason). When token is None, `reason` is a short string
    explaining what went wrong (so the caller can surface it instead of
    blaming env vars for every failure)."""
    cid = os.environ.get("REDDIT_CLIENT_ID", "").strip()
    cs = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
    if not cid:
        return None, "REDDIT_CLIENT_ID env var not set or empty"
    if not cs:
        return None, "REDDIT_CLIENT_SECRET env var not set or empty"

    cache_key = ("reddit_token",)
    cached = _cache_get(cache_key)
    if cached:
        return cached, None

    try:
        auth = base64.b64encode(f"{cid}:{cs}".encode()).decode()
        r = requests.post(
            "https://www.reddit.com/api/v1/access_token",
            data={"grant_type": "client_credentials"},
            headers={
                "Authorization": f"Basic {auth}",
                "User-Agent": REDDIT_USER_AGENT,
            },
            timeout=10,
        )
        if r.status_code != 200:
            # Surface what Reddit actually said — 401 (bad creds) vs 429 (rate limit)
            # vs 403 (blocked user-agent) all need different fixes.
            body_preview = r.text[:200].replace("\n", " ")
            return None, f"Reddit OAuth HTTP {r.status_code}: {body_preview}"
        data = r.json() or {}
        token = data.get("access_token")
        if not token:
            return None, f"Reddit OAuth response missing access_token: {str(data)[:200]}"
        _cache_set(cache_key, token, ttl=23 * 3600)
        return token, None
    except Exception as exc:  # noqa: BLE001
        return None, f"Reddit OAuth exception: {exc}"


def _get_reddit_token() -> str | None:
    """Compatibility shim — returns the token without the reason."""
    token, _ = _get_reddit_token_with_reason()
    return token


# Last successful Reddit result per ticker, any age — the stale fallback
# for when the shared egress IP is being rate-limited.
_reddit_last_good: dict[str, tuple[str, dict]] = {}


def _fetch_reddit_rss_entries(ticker: str) -> list[dict[str, Any]]:
    """Fetch recent posts about the ticker from Reddit's RSS feed.

    Reddit's `.rss` endpoint is treated more leniently than `.json` and
    doesn't require OAuth. The trade-off is that score and comment count
    aren't included in the Atom feed — those will be None in the response.
    Returned shape matches the old JSON-derived shape so the frontend
    doesn't need to change."""
    subs = "wallstreetbets+stocks+investing+StockMarket"
    params = {
        "q":          f'"${ticker}" OR title:{ticker}',
        "restrict_sr": "on",
        "sort":       "new",
        "limit":      "30",
        "t":          "month",
    }
    url = f"https://www.reddit.com/r/{subs}/search.rss?{urlencode(params)}"
    headers = {
        # Reddit checks UA on .rss too; a descriptive UA is required.
        "User-Agent": REDDIT_USER_AGENT,
        "Accept":     "application/atom+xml, application/xml;q=0.9, */*;q=0.8",
    }

    r = requests.get(url, headers=headers, timeout=10)
    r.raise_for_status()
    root = ET.fromstring(r.content)

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entries: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", ns):
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        author_elem = entry.find("atom:author/atom:name", ns)
        author = author_elem.text.strip() if author_elem is not None and author_elem.text else None
        # Strip leading "/u/" that Reddit prepends
        if author and author.startswith("/u/"):
            author = author[3:]

        link_elem = entry.find("atom:link", ns)
        permalink = link_elem.get("href") if link_elem is not None else None

        # Subreddit from the <category term="..."> attribute
        category_elem = entry.find("atom:category", ns)
        subreddit = None
        if category_elem is not None:
            label = category_elem.get("label") or category_elem.get("term") or ""
            subreddit = label[2:] if label.startswith("r/") else label

        updated = (entry.findtext("atom:updated", default="", namespaces=ns) or "").strip()
        created_utc: float | None = None
        try:
            if updated:
                dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                created_utc = dt.timestamp()
        except ValueError:
            pass

        entries.append({
            "title":        title,
            "subreddit":    subreddit,
            "author":       author,
            "score":        None,    # not exposed by RSS
            "num_comments": None,    # not exposed by RSS
            "created_utc":  created_utc,
            "permalink":    permalink,
            "flair":        None,
        })
    return entries


@app.get("/widgets/reddit")
def widget_reddit(ticker: str):
    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(400, "Missing ticker.")

    cache_key = ("reddit", ticker)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    try:
        entries = _fetch_reddit_rss_entries(ticker)
    except Exception as exc:  # noqa: BLE001
        # Reddit rate-limits by IP, and Render's egress IP is shared with
        # other customers — 429s come and go all day through no fault of
        # ours. Serve the last-known-good posts (marked stale) instead of
        # erroring; only fail hard if we've never succeeded for this ticker.
        stale = _reddit_last_good.get(ticker)
        if stale is not None:
            fetched_at, result = stale
            log.info("Reddit RSS failed for %s (%s); serving stale copy from %s",
                     ticker, exc, fetched_at)
            return {**result, "stale": True, "as_of": fetched_at}
        raise HTTPException(502, f"Reddit RSS fetch failed: {exc}") from exc

    # Same relevance filtering as before. RSS doesn't include selftext, so
    # we can only match against the title.
    cashtag_re = re.compile(rf"\${re.escape(ticker)}\b", re.IGNORECASE)
    word_re = re.compile(rf"\b{re.escape(ticker)}\b", re.IGNORECASE)
    cashtag_only = len(ticker) <= 2

    candidates: list[dict[str, Any]] = []
    for e in entries:
        title = e.get("title") or ""
        if cashtag_re.search(title):
            strength = 2
        elif not cashtag_only and word_re.search(title):
            strength = 1
        else:
            continue
        e["_strength"] = strength
        candidates.append(e)

    # Re-rank: stronger matches first, then by recency
    candidates.sort(key=lambda x: (x["_strength"], x.get("created_utc") or 0), reverse=True)

    posts = []
    for c in candidates[:15]:
        c.pop("_strength", None)
        c["sentiment"] = _score_sentiment(c.get("title") or "")
        posts.append(c)

    result = {
        "ticker":    ticker,
        "posts":     posts,
        "sentiment": _aggregate_sentiment(posts),
        "source":    "reddit-rss",
    }
    # 15 min fresh-cache (Reddit chatter doesn't need 5-min freshness, and
    # fewer fetches = fewer chances to trip the shared-IP rate limit), plus
    # an unbounded-age last-good copy for stale fallback on 429s.
    _cache_set(cache_key, result, ttl=900)
    _reddit_last_good[ticker] = (_now_iso(), result)
    return result


@app.get("/widgets/news")
def widget_news(ticker: str):
    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(400, "Missing ticker.")

    cache_key = ("news", ticker)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    url = (
        f"https://news.google.com/rss/search?q={ticker}+stock"
        f"&hl=en-US&gl=US&ceid=US:en"
    )
    try:
        r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"News fetch failed: {exc}") from exc

    items = []
    for it in root.findall(".//item")[:20]:
        title = (it.findtext("title") or "").strip()
        items.append({
            "title":     title,
            "link":      (it.findtext("link") or "").strip(),
            "pub_date":  (it.findtext("pubDate") or "").strip(),
            "source":    (it.findtext("source") or "").strip(),
            "sentiment": _score_sentiment(_strip_news_source(title)),
        })

    result = {
        "ticker": ticker,
        "items": items,
        "sentiment": _aggregate_sentiment(items),
    }
    _cache_set(cache_key, result, ttl=300)  # 5 min
    return result


@app.get("/widgets/fundamentals")
def widget_fundamentals(ticker: str):
    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(400, "Missing ticker.")

    cache_key = ("fundamentals", ticker)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # Prefer FMP — cleaner structured data than yfinance .info
    if _fmp_enabled():
        try:
            profile_arr = _fmp_get("/profile", {"symbol": ticker})
            quote_arr = _fmp_get("/quote", {"symbol": ticker})
            profile = (profile_arr[0] if profile_arr else {}) or {}
            quote = (quote_arr[0] if quote_arr else {}) or {}

            if profile or quote:
                price = quote.get("price")
                last_div = profile.get("lastDiv")
                data = {
                    "longName":   profile.get("companyName") or quote.get("name"),
                    "shortName":  quote.get("name"),
                    "sector":     profile.get("sector"),
                    "industry":   profile.get("industry"),
                    "country":    profile.get("country"),
                    "currency":   profile.get("currency"),
                    "exchange":   profile.get("exchangeShortName") or quote.get("exchange"),
                    "marketCap":  profile.get("mktCap") or quote.get("marketCap"),
                    "trailingPE": quote.get("pe"),
                    "trailingEps": quote.get("eps"),
                    "beta":       profile.get("beta"),
                    "fiftyTwoWeekLow":  quote.get("yearLow"),
                    "fiftyTwoWeekHigh": quote.get("yearHigh"),
                    "fiftyDayAverage":  quote.get("priceAvg50"),
                    "twoHundredDayAverage": quote.get("priceAvg200"),
                    "currentPrice":     price,
                    "regularMarketPrice": price,
                    "previousClose":    quote.get("previousClose"),
                    "regularMarketChange":        quote.get("change"),
                    "regularMarketChangePercent": quote.get("changesPercentage"),
                    "volume":         quote.get("volume"),
                    "averageVolume":  quote.get("avgVolume"),
                    "sharesOutstanding": quote.get("sharesOutstanding"),
                    "dividendRate":   last_div,
                    "dividendYield":  (last_div / price * 100) if (last_div and price) else None,
                }
                # Normalize NaN floats
                for k, v in list(data.items()):
                    if isinstance(v, float) and math.isnan(v):
                        data[k] = None

                result = {"ticker": ticker, "data": data, "source": "fmp"}
                _cache_set(cache_key, result, ttl=21600)  # 6 hours
                return result
        except FMPError as exc:
            log.warning("FMP fundamentals failed for %s: %s; falling back to yfinance", ticker, exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("FMP fundamentals errored for %s: %s; falling back to yfinance", ticker, exc)

    # Fallback 1: yfinance .info (works from residential IPs, often blocked
    # on datacenter IPs like Render)
    info = _safe(lambda: yf.Ticker(ticker).info, default={}) or {}
    fields = [
        "longName", "shortName", "sector", "industry", "country", "currency", "exchange",
        "marketCap", "enterpriseValue",
        "trailingPE", "forwardPE", "priceToBook", "pegRatio",
        "trailingEps", "forwardEps",
        "profitMargins", "operatingMargins", "returnOnEquity",
        "dividendYield", "dividendRate", "payoutRatio",
        "beta",
        "fiftyTwoWeekLow", "fiftyTwoWeekHigh",
        "fiftyDayAverage", "twoHundredDayAverage",
        "currentPrice", "regularMarketPrice", "previousClose",
        "regularMarketChange", "regularMarketChangePercent",
        "volume", "averageVolume", "averageVolume10days",
        "sharesOutstanding", "floatShares",
    ]
    if info:
        data: dict[str, Any] = {}
        for k in fields:
            v = info.get(k)
            if isinstance(v, float) and math.isnan(v):
                v = None
            data[k] = v
        result = {"ticker": ticker, "data": data, "source": "yfinance"}
        _cache_set(cache_key, result, ttl=600)
        return result

    # Fallback 2: yfinance .fast_info — uses Yahoo's chart API instead of
    # the .info scrape, so it works from Render's datacenter IPs. Fewer
    # fields available (no PE/EPS/dividend yield/sector via this path) so
    # we backfill sector from our SECTORS mapping and accept the rest as —.
    fi = _safe(lambda: yf.Ticker(ticker).fast_info)
    if fi is None:
        raise HTTPException(404, f"No fundamentals available for '{ticker}'.")

    def _fi(name: str) -> Any:
        try:
            v = getattr(fi, name)
        except Exception:  # noqa: BLE001
            return None
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return None
        return v

    last_price = _fi("last_price")
    prev_close = _fi("previous_close")
    change_abs = (last_price - prev_close) if (last_price is not None and prev_close is not None) else None
    change_pct = (change_abs / prev_close * 100) if (change_abs is not None and prev_close) else None

    # Backfill sector from our hardcoded SECTORS map (covers ~165 large caps)
    sector = next((sec["name"] for sec in SECTORS if ticker in sec["components"] or ticker == sec["etf"]), None)

    data = {k: None for k in fields}
    data.update({
        "currentPrice":           last_price,
        "regularMarketPrice":     last_price,
        "previousClose":          prev_close,
        "regularMarketChange":    change_abs,
        "regularMarketChangePercent": change_pct,
        "marketCap":              _fi("market_cap"),
        "fiftyTwoWeekHigh":       _fi("year_high"),
        "fiftyTwoWeekLow":        _fi("year_low"),
        "fiftyDayAverage":        _fi("fifty_day_average"),
        "twoHundredDayAverage":   _fi("two_hundred_day_average"),
        "currency":               _fi("currency"),
        "exchange":               _fi("exchange"),
        "volume":                 _fi("last_volume"),
        "averageVolume":          _fi("three_month_average_volume"),
        "sharesOutstanding":      _fi("shares"),
        "longName":               ticker,  # we don't have the company name on this path
        "sector":                 sector,
    })

    # If we don't even have a last price, fail honestly rather than render an empty widget.
    if data["currentPrice"] is None and data["marketCap"] is None:
        raise HTTPException(404, f"No fundamentals available for '{ticker}'.")

    result = {"ticker": ticker, "data": data, "source": "yfinance-fast"}
    _cache_set(cache_key, result, ttl=600)
    return result


@app.get("/widgets/earnings")
def widget_earnings(ticker: str):
    """Per-ticker earnings — next date, estimate range, and recent history
    with surprise %. Prefers FMP's per-ticker earning_calendar (clean shape,
    works from datacenter IPs); falls back to yfinance with a hard timeout
    so the widget can never spin forever."""
    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(400, "Missing ticker.")

    cache_key = ("earnings", ticker)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    calendar: dict[str, Any] = {}
    earnings_dates: list[dict[str, Any]] = []
    source = "empty"

    # --- FMP /stable/earnings: returns earnings entries for the symbol.
    # New shape uses epsActual/revenueActual instead of eps/revenue.
    # We surface any FMP failure on the response (fmp_debug field) so we
    # can diagnose silent fallbacks without needing log access.
    fmp_debug: str | None = None
    if _fmp_enabled():
        try:
            # Free tier caps payload size on /stable/earnings — limit=40
            # returns 402 Payment Required; limit=5 works.
            rows = _fmp_get("/earnings", {"symbol": ticker, "limit": 5}) or []
            if not isinstance(rows, list):
                fmp_debug = f"non-list response: {type(rows).__name__}"
            elif not rows:
                fmp_debug = "empty list"
            else:
                today = datetime.now(timezone.utc).date().isoformat()
                rows.sort(key=lambda r: (r.get("date") or ""))
                upcoming = [r for r in rows if (r.get("date") or "") >= today]
                past = [r for r in rows if (r.get("date") or "") < today]

                if upcoming:
                    nxt = upcoming[0]
                    calendar = {
                        "Earnings Date":      nxt.get("date"),
                        "Earnings Average":   nxt.get("epsEstimated"),
                        "Earnings High":      nxt.get("epsEstimated"),
                        "Earnings Low":       nxt.get("epsEstimated"),
                        "Revenue Average":    nxt.get("revenueEstimated"),
                        "Revenue High":       nxt.get("revenueEstimated"),
                        "Revenue Low":        nxt.get("revenueEstimated"),
                    }

                # Past earnings, newest first, with surprise %. New FMP
                # shape uses epsActual (not eps); fall back to old name in
                # case different endpoints expose either.
                for r in reversed(past[-8:]):
                    eps_actual = r.get("epsActual")
                    if eps_actual is None:
                        eps_actual = r.get("eps")
                    eps_est = r.get("epsEstimated")
                    surprise = None
                    if isinstance(eps_actual, (int, float)) and isinstance(eps_est, (int, float)) and eps_est:
                        surprise = (eps_actual - eps_est) / abs(eps_est) * 100
                    earnings_dates.append({
                        "date":         r.get("date"),
                        "eps_estimate": eps_est,
                        "eps_actual":   eps_actual,
                        "surprise_pct": surprise,
                    })
                source = "fmp"
                fmp_debug = f"rows={len(rows)} upcoming={len(upcoming)} past={len(past)}"
        except FMPError as exc:
            log.info("FMP earnings unavailable for %s (%s); falling back to yfinance", ticker, exc)
            fmp_debug = f"FMPError: {exc}"
        except Exception as exc:  # noqa: BLE001
            log.warning("FMP earnings errored for %s: %s; falling back to yfinance", ticker, exc)
            fmp_debug = f"exception: {type(exc).__name__}: {exc}"

    # --- Fallback: yfinance. Wrapped in a hard timeout because .calendar and
    # .earnings_dates can hang for 30s+ from Render's datacenter IP.
    if source == "empty":
        t = yf.Ticker(ticker)

        raw_cal = _with_timeout(lambda: t.calendar, timeout=6.0)
        if isinstance(raw_cal, dict):
            for k, v in raw_cal.items():
                if isinstance(v, list):
                    calendar[k] = [_ts_to_iso(x) for x in v]
                else:
                    calendar[k] = _ts_to_iso(v) if hasattr(v, "isoformat") else v
        elif isinstance(raw_cal, pd.DataFrame) and not raw_cal.empty:
            for col in raw_cal.columns:
                v = raw_cal[col].iloc[0]
                calendar[col] = _ts_to_iso(v) if hasattr(v, "isoformat") else (None if pd.isna(v) else v)

        raw_ed = _with_timeout(lambda: t.earnings_dates, timeout=6.0)
        if isinstance(raw_ed, pd.DataFrame) and not raw_ed.empty:
            ed = raw_ed.head(8).reset_index()
            date_col = "Earnings Date" if "Earnings Date" in ed.columns else ed.columns[0]
            for _, row in ed.iterrows():
                def _f(col: str) -> float | None:
                    v = row.get(col)
                    if v is None or (isinstance(v, float) and math.isnan(v)):
                        return None
                    return float(v) if isinstance(v, (int, float, np.integer, np.floating)) else None

                earnings_dates.append({
                    "date":         _ts_to_iso(row.get(date_col)),
                    "eps_estimate": _f("EPS Estimate"),
                    "eps_actual":   _f("Reported EPS"),
                    "surprise_pct": _f("Surprise(%)"),
                })
        if calendar or earnings_dates:
            source = "yfinance"

    result = {
        "ticker": ticker,
        "calendar": calendar,
        "earnings_dates": earnings_dates,
        "source": source,
        "fmp_debug": _redact_fmp_key(fmp_debug) if fmp_debug else None,
    }
    _cache_set(cache_key, result, ttl=900)  # 15 min
    return result


@app.get("/widgets/analysts")
def widget_analysts(ticker: str):
    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(400, "Missing ticker.")

    cache_key = ("analysts", ticker)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # Prefer FMP — daily-updated price targets and clean rating breakdown.
    # Some of these endpoints require a paid plan; we degrade to yfinance.
    if _fmp_enabled():
        try:
            tgt_arr = _fmp_get("/price-target-consensus", {"symbol": ticker})
            rec_arr = _fmp_get("/grades-consensus", {"symbol": ticker})
            quote_arr = _fmp_get("/quote", {"symbol": ticker})
            tgt = (tgt_arr[0] if tgt_arr else {}) or {}
            rec = (rec_arr[0] if rec_arr else {}) or {}
            quote = (quote_arr[0] if quote_arr else {}) or {}

            ratings = None
            if rec:
                try:
                    ratings = {
                        "strong_buy":  int(rec.get("strongBuy", 0) or 0),
                        "buy":         int(rec.get("buy", 0) or 0),
                        "hold":        int(rec.get("hold", 0) or 0),
                        "sell":        int(rec.get("sell", 0) or 0),
                        "strong_sell": int(rec.get("strongSell", 0) or 0),
                    }
                except (TypeError, ValueError):
                    ratings = None

            num_analysts = sum(ratings.values()) if ratings else None

            if tgt or rec:
                result = {
                    "ticker":              ticker,
                    "current_price":       quote.get("price"),
                    "target_mean":         tgt.get("targetConsensus"),
                    "target_high":         tgt.get("targetHigh"),
                    "target_low":          tgt.get("targetLow"),
                    "target_median":       tgt.get("targetMedian"),
                    "recommendation_mean": None,  # FMP gives a string consensus, not a 1-5
                    "recommendation_key":  (rec.get("consensus") or "").lower() or None,
                    "num_analysts":        num_analysts,
                    "ratings":             ratings,
                    "source":              "fmp",
                }
                _cache_set(cache_key, result, ttl=21600)  # 6 hours
                return result
        except FMPError as exc:
            log.warning("FMP analysts failed for %s: %s; falling back to yfinance", ticker, exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("FMP analysts errored for %s: %s; falling back to yfinance", ticker, exc)

    # Fallback: yfinance
    t = yf.Ticker(ticker)
    info = _safe(lambda: t.info, default={}) or {}

    ratings: dict[str, int] | None = None
    raw_recs = _safe(lambda: t.recommendations)
    if isinstance(raw_recs, pd.DataFrame) and not raw_recs.empty:
        latest = raw_recs.iloc[0]
        try:
            ratings = {
                "strong_buy":  int(latest.get("strongBuy", 0) or 0),
                "buy":         int(latest.get("buy", 0) or 0),
                "hold":        int(latest.get("hold", 0) or 0),
                "sell":        int(latest.get("sell", 0) or 0),
                "strong_sell": int(latest.get("strongSell", 0) or 0),
            }
        except Exception:  # noqa: BLE001
            ratings = None

    def _num(key: str) -> float | None:
        v = info.get(key)
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    result = {
        "ticker": ticker,
        "current_price": _num("currentPrice") or _num("regularMarketPrice"),
        "target_mean":  _num("targetMeanPrice"),
        "target_high":  _num("targetHighPrice"),
        "target_low":   _num("targetLowPrice"),
        "target_median": _num("targetMedianPrice"),
        "recommendation_mean": _num("recommendationMean"),
        "recommendation_key":  info.get("recommendationKey"),
        "num_analysts": int(info["numberOfAnalystOpinions"]) if isinstance(info.get("numberOfAnalystOpinions"), (int, float)) else None,
        "ratings": ratings,
        "source":  "yfinance",
    }
    _cache_set(cache_key, result, ttl=900)  # 15 min
    return result


# ----------------------------- Watchlist + Sectors -----------------------------
#
# Both endpoints reuse `_quick_verdict_from_close` to score many tickers from
# a single batched yf.download() call instead of one HTTP round-trip per ticker.

# 11 SPDR sector ETFs + their top large-cap components (US-listed, by market
# cap; not strictly NYSE-only since most tech / communication-services giants
# trade on NASDAQ — strict NYSE filtering would gut the most useful sectors).
SECTORS: list[dict[str, Any]] = [
    {"name": "Technology", "etf": "XLK",
     "components": ["AAPL","MSFT","NVDA","AVGO","ORCL","CRM","ADBE","AMD","CSCO","INTC","TXN","QCOM","IBM","NOW","INTU"]},
    {"name": "Financials", "etf": "XLF",
     "components": ["JPM","BAC","WFC","GS","MS","BLK","AXP","C","SCHW","BX","KKR","USB","PNC","COF","MMC"]},
    {"name": "Health Care", "etf": "XLV",
     "components": ["LLY","UNH","JNJ","MRK","ABBV","TMO","PFE","ABT","DHR","ISRG","AMGN","GILD","BMY","CI","MDT"]},
    {"name": "Consumer Discretionary", "etf": "XLY",
     "components": ["AMZN","TSLA","HD","MCD","NKE","LOW","BKNG","TJX","SBUX","CMG","MAR","ABNB","F","GM","ORLY"]},
    {"name": "Consumer Staples", "etf": "XLP",
     "components": ["WMT","COST","PG","KO","PEP","PM","MO","MDLZ","CL","TGT","KHC","MNST","GIS","KMB","KR"]},
    {"name": "Energy", "etf": "XLE",
     "components": ["XOM","CVX","COP","EOG","SLB","MPC","OXY","PSX","VLO","WMB","KMI","OKE","BKR","HAL","FANG"]},
    {"name": "Industrials", "etf": "XLI",
     "components": ["CAT","GE","RTX","HON","UPS","BA","UNP","ETN","DE","LMT","ADP","NOC","TT","GD","EMR"]},
    {"name": "Materials", "etf": "XLB",
     "components": ["LIN","SHW","ECL","APD","FCX","NEM","DOW","DD","CTVA","NUE","MLM","VMC","IFF","PPG","IP"]},
    {"name": "Utilities", "etf": "XLU",
     "components": ["NEE","SO","DUK","AEP","SRE","CEG","D","EXC","XEL","EIX","WEC","PCG","PEG","ED","ETR"]},
    {"name": "Real Estate", "etf": "XLRE",
     "components": ["PLD","AMT","EQIX","WELL","SPG","CCI","PSA","O","DLR","EXR","AVB","EQR","INVH","ARE","VICI"]},
    {"name": "Communication Services", "etf": "XLC",
     "components": ["META","GOOGL","GOOG","NFLX","TMUS","DIS","CMCSA","T","VZ","CHTR","EA","WBD","TTWO","OMC","IPG"]},
]


def _safe_str(v: Any) -> str | None:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    return str(v)


def _score_tickers_bulk(tickers: list[str], period: str = "3mo") -> dict[str, dict[str, Any]]:
    """Batch-fetch closes for many tickers and run _quick_verdict on each.

    Returns {ticker: {price, change_pct, verdict, ...}} or {error} per ticker.
    """
    if not tickers:
        return {}

    # Deduplicate while preserving order.
    seen: set[str] = set()
    unique: list[str] = []
    for t in tickers:
        u = t.strip().upper()
        if u and u not in seen:
            seen.add(u)
            unique.append(u)

    out: dict[str, dict[str, Any]] = {}
    try:
        df = yf.download(
            tickers=unique,
            period=period,
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=True,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Bulk yf.download failed: %s", exc)
        return {t: {"error": f"download failed: {exc}"} for t in unique}

    for t in unique:
        try:
            if len(unique) == 1:
                close = df["Close"] if "Close" in df.columns else None
            else:
                close = df[t]["Close"] if (t in df.columns.get_level_values(0)) else None

            if close is None or close.dropna().empty:
                out[t] = {"error": "no data"}
                continue

            v = _quick_verdict_from_close(close.astype(float))
            out[t] = v
        except Exception as exc:  # noqa: BLE001
            out[t] = {"error": f"compute failed: {exc}"}

    return out


_INSIDER_BUY_TOKENS  = ("buy", "purchase", "acquisition", "acquired")
_INSIDER_SELL_TOKENS = ("sale", "sell", "disposition", "disposed")


def _classify_insider_txn(text: str) -> str | None:
    t = (text or "").lower()
    if any(tok in t for tok in _INSIDER_BUY_TOKENS):
        return "buy"
    if any(tok in t for tok in _INSIDER_SELL_TOKENS):
        return "sell"
    return None


@app.get("/widgets/insider")
def widget_insider(ticker: str):
    """Recent insider transactions for a ticker. Tries FMP first (cleaner
    structured data, but gated to paid plans); falls back to yfinance which
    scrapes Yahoo's insider-transactions table — works without auth."""
    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(400, "Missing ticker.")

    cache_key = ("insider", ticker)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # Prefer FMP when available
    if _fmp_enabled():
        try:
            rows = _fmp_get("/insider-trading", {"symbol": ticker, "limit": 25}) or []
            items: list[dict[str, Any]] = []
            for row in rows[:25]:
                if not isinstance(row, dict):
                    continue
                ttype = (row.get("transactionType") or "").strip()
                side = row.get("acquistionOrDisposition") or row.get("acquisitionOrDisposition")
                items.append({
                    "filing_date":      row.get("filingDate"),
                    "transaction_date": row.get("transactionDate"),
                    "name":             row.get("reportingName"),
                    "title":            row.get("typeOfOwner"),
                    "transaction_type": ttype,
                    "side":             "buy" if side == "A" else ("sell" if side == "D" else None),
                    "shares":           row.get("securitiesTransacted"),
                    "price":            row.get("price"),
                    "value":            (row.get("securitiesTransacted") or 0) * (row.get("price") or 0) if isinstance(row.get("securitiesTransacted"), (int, float)) and isinstance(row.get("price"), (int, float)) else None,
                    "shares_owned_after": row.get("securitiesOwned"),
                    "form_type":        row.get("formType"),
                    "link":             row.get("link"),
                })
            result = {"ticker": ticker, "items": items, "source": "fmp"}
            _cache_set(cache_key, result, ttl=43200)
            return result
        except FMPError as exc:
            log.info("FMP insider unavailable for %s (%s); falling back to yfinance", ticker, exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("FMP insider errored for %s: %s; falling back to yfinance", ticker, exc)

    # Fallback: yfinance .insider_transactions
    df = _safe(lambda: yf.Ticker(ticker).insider_transactions)
    items = []
    if isinstance(df, pd.DataFrame) and not df.empty:
        for _, row in df.head(25).iterrows():
            ttype = str(row.get("Transaction") or row.get("Text") or "").strip()
            shares = row.get("Shares")
            value = row.get("Value")
            shares_f = float(shares) if shares is not None and not pd.isna(shares) else None
            value_f = float(value) if value is not None and not pd.isna(value) else None
            price_f = (value_f / shares_f) if (value_f and shares_f) else None
            items.append({
                "filing_date":      _ts_to_iso(row.get("Start Date")),
                "transaction_date": _ts_to_iso(row.get("Start Date")),
                "name":             row.get("Insider"),
                "title":            row.get("Position"),
                "transaction_type": ttype,
                "side":             _classify_insider_txn(ttype),
                "shares":           shares_f,
                "price":            price_f,
                "value":            value_f,
                "shares_owned_after": None,
                "form_type":        None,
                "link":             row.get("URL"),
            })

    result = {"ticker": ticker, "items": items, "source": "yfinance"}
    _cache_set(cache_key, result, ttl=43200)
    return result


# ----- Economic calendar (no free API exists, so we generate it) -----
#
# FOMC dates are hardcoded from the Fed's published schedule. Recurring BLS
# releases (NFP, Jobless Claims, ISM) follow deterministic monthly patterns
# and are computed algorithmically. CPI/PPI/Retail Sales dates aren't
# strictly periodic so they're omitted (better to omit than mislead with a
# date that's a few days off).
#
# Update FOMC_MEETINGS once a year — the Fed publishes the next year's
# schedule around September.

FOMC_MEETINGS = [
    # 2026 — published by the Fed
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-11-04", "2026-12-16",
]


def _first_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """First date in (year, month) with the given weekday (0=Mon..6=Sun)."""
    d = date(year, month, 1)
    return d + timedelta(days=(weekday - d.weekday()) % 7)


def _nth_business_day(year: int, month: int, n: int) -> date:
    """Nth business day of the month (n>=1, M-F only, no holiday calendar)."""
    d = date(year, month, 1)
    count = 0
    while True:
        if d.weekday() < 5:
            count += 1
            if count == n:
                return d
        d += timedelta(days=1)


def _generate_economic_events(start: date, days: int = 30) -> list[dict[str, Any]]:
    """US economic-event calendar built from hardcoded FOMC dates + algorithmic
    rules for recurring BLS releases. All times ET → expressed in UTC assuming
    EDT (UTC-4); off by one hour during EST. Good enough for "what day".
    """
    end = start + timedelta(days=days)
    events: list[dict[str, Any]] = []

    def add(d: date, time_utc: str, name: str, impact: str) -> None:
        if start <= d <= end:
            events.append({
                "event":    name,
                "date":     f"{d.isoformat()} {time_utc}",
                "country":  "US",
                "impact":   impact,
                "actual":   None,
                "previous": None,
                "estimate": None,
                "currency": "USD",
            })

    # FOMC meetings — rate decision 2 PM ET (= 18:00 UTC during EDT)
    for ds in FOMC_MEETINGS:
        d = date.fromisoformat(ds)
        add(d, "18:00:00", "FOMC Meeting + Rate Decision", "high")
        # Meeting Minutes released exactly 3 weeks later, also 2 PM ET
        add(d + timedelta(days=21), "18:00:00", "FOMC Meeting Minutes", "medium")

    # Walk every month that overlaps [start, end] and add monthly recurring events
    cur_month = date(start.year, start.month, 1)
    while cur_month <= end:
        y, m = cur_month.year, cur_month.month
        # Employment Situation (NFP) — first Friday at 8:30 AM ET (= 12:30 UTC EDT)
        add(_first_weekday_of_month(y, m, 4), "12:30:00", "Employment Situation (NFP)", "high")
        # ISM Manufacturing PMI — first business day at 10:00 AM ET (= 14:00 UTC)
        add(_nth_business_day(y, m, 1), "14:00:00", "ISM Manufacturing PMI", "medium")
        # ISM Services PMI — third business day at 10:00 AM ET
        add(_nth_business_day(y, m, 3), "14:00:00", "ISM Services PMI", "medium")
        # Next month
        cur_month = (date(y, 12, 1) + timedelta(days=32)).replace(day=1) if m == 12 else date(y, m + 1, 1)

    # Initial Jobless Claims — every Thursday at 8:30 AM ET
    cur = start + timedelta(days=(3 - start.weekday()) % 7)
    while cur <= end:
        add(cur, "12:30:00", "Initial Jobless Claims", "medium")
        cur += timedelta(days=7)

    events.sort(key=lambda x: x["date"])
    return events


@app.get("/widgets/economic")
def widget_economic():
    """Generated US economic calendar for the next 30 days. No upstream API
    needed — FMP gates the real /economic_calendar to paid plans."""
    cache_key = ("economic-static", "us-30d")
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    today = datetime.now(timezone.utc).date()
    items = _generate_economic_events(today, days=30)
    result = {"items": items, "as_of": _now_iso(), "source": "static"}
    _cache_set(cache_key, result, ttl=86400)  # 24 hours
    return result


# Performance horizons in (key, label, trading-days-back) tuples
_PERFORMANCE_HORIZONS: list[tuple[str, str, int]] = [
    ("1d",  "1 day",    1),
    ("1w",  "1 week",   5),
    ("1mo", "1 month",  21),
    ("3mo", "3 months", 63),
    ("6mo", "6 months", 126),
    ("1y",  "1 year",   252),
]


@app.get("/widgets/performance")
def widget_performance(ticker: str):
    """% change at 1d / 1w / 1mo / 3mo / 6mo / 1y in a single response, so the
    user can compare horizons without re-pulling /analyze five times."""
    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(400, "Missing ticker.")

    cache_key = ("performance", ticker)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # Pull 2y of bars so the 1-year horizon (252 trading days) is always
    # safely reachable; "1y" period gives ~250 bars which sometimes falls short.
    try:
        df = yf.Ticker(ticker).history(period="2y", interval="1d", auto_adjust=False)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Failed to fetch data: {exc}") from exc
    if df is None or df.empty:
        raise HTTPException(404, f"No data for '{ticker}'.")

    close = df["Close"].dropna().astype(float)
    if len(close) < 2:
        raise HTTPException(404, f"Insufficient data for '{ticker}'.")

    last_price = float(close.iloc[-1])

    periods: list[dict[str, Any]] = []
    for key, label, bars in _PERFORMANCE_HORIZONS:
        if len(close) <= bars:
            periods.append({"key": key, "label": label, "change_pct": None,
                            "change_abs": None, "from_price": None})
            continue
        from_price = float(close.iloc[-bars - 1])
        change_abs = last_price - from_price
        change_pct = (change_abs / from_price * 100) if from_price else None
        periods.append({
            "key": key,
            "label": label,
            "change_pct": change_pct,
            "change_abs": change_abs,
            "from_price": from_price,
        })

    result = {
        "ticker": ticker,
        "price": last_price,
        "periods": periods,
        "as_of": _now_iso(),
    }
    _cache_set(cache_key, result, ttl=300)  # 5 min
    return result


@app.get("/search")
def search(q: str, limit: int = 8):
    """Company-name / ticker search. FMP-powered; degrades to empty results
    + a message if FMP isn't configured or rejects the query."""
    q = (q or "").strip()
    if not q:
        return {"results": [], "source": "none"}
    limit = max(1, min(int(limit), 20))

    cache_key = ("search", q.lower(), limit)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    if not _fmp_enabled():
        return {"results": [], "source": "none", "message": "Search requires FMP_API_KEY"}

    try:
        # /search-symbol is ticker-prefix only; for free-text company-name
        # search (typeahead), /search-name is the right endpoint.
        rows = _fmp_get("/search-name", {"query": q, "limit": limit}) or []
    except FMPError as exc:
        return {"results": [], "source": "none", "message": str(exc)}

    results: list[dict[str, Any]] = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        results.append({
            "symbol":   row.get("symbol"),
            "name":     row.get("name"),
            "exchange": row.get("exchangeShortName") or row.get("stockExchange"),
            "currency": row.get("currency"),
        })

    result = {"results": results, "source": "fmp"}
    _cache_set(cache_key, result, ttl=1800)  # 30 min
    return result


@app.get("/movers")
def movers():
    """Market overview: today's gainers / losers / most active, technical
    signals scanned across our sector universe, and upcoming earnings."""
    cache_key = ("movers",)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # 1) Today's movers from FMP
    gainers: list[dict[str, Any]] = []
    losers: list[dict[str, Any]] = []
    actives: list[dict[str, Any]] = []

    if _fmp_enabled():
        for target, endpoint in [(gainers, "/biggest-gainers"),
                                  (losers,  "/biggest-losers"),
                                  (actives, "/most-actives")]:
            try:
                rows = _fmp_get(endpoint) or []
                for row in rows[:10]:
                    if not isinstance(row, dict):
                        continue
                    target.append({
                        "symbol":     row.get("symbol"),
                        "name":       row.get("name"),
                        "price":      row.get("price"),
                        "change_pct": row.get("changesPercentage"),
                        "change_abs": row.get("change"),
                    })
            except Exception as exc:  # noqa: BLE001
                log.warning("FMP %s failed: %s", endpoint, exc)

    # 2) Technical signals scan across our sector universe (~165 stocks)
    universe = sorted({c for sec in SECTORS for c in sec["components"]})
    scored = _score_tickers_bulk(universe, period="1y")

    signals: dict[str, list[dict[str, Any]]] = {
        "oversold":        [],
        "overbought":      [],
        "macd_cross_up":   [],
        "macd_cross_down": [],
        "golden_cross":    [],
        "death_cross":     [],
    }

    for t, v in scored.items():
        if "error" in v:
            continue
        ind = v.get("indicators", {}) or {}
        rsi = ind.get("RSI")
        common = {
            "symbol":     t,
            "price":      v.get("price"),
            "change_pct": v.get("change_pct"),
            "rsi":        rsi,
            "verdict":    v.get("verdict"),
        }
        if rsi is not None:
            if rsi <= 30:
                signals["oversold"].append(common)
            elif rsi >= 70:
                signals["overbought"].append(common)
        mc = v.get("macd_cross")
        if mc == "up":
            signals["macd_cross_up"].append(common)
        elif mc == "down":
            signals["macd_cross_down"].append(common)
        mac = v.get("ma_cross")
        if mac == "golden":
            signals["golden_cross"].append(common)
        elif mac == "death":
            signals["death_cross"].append(common)

    # Sort signals by extremity / score
    signals["oversold"].sort(key=lambda x: (x.get("rsi") or 100))
    signals["overbought"].sort(key=lambda x: -(x.get("rsi") or 0))
    for k in ("macd_cross_up", "macd_cross_down", "golden_cross", "death_cross"):
        signals[k].sort(key=lambda x: (x.get("change_pct") or 0), reverse=(k.endswith("_up") or k == "golden_cross"))

    # 3) Upcoming earnings within the next 7 days for our universe
    earnings: list[dict[str, Any]] = []
    if _fmp_enabled():
        today = datetime.now(timezone.utc).date()
        next_week = today + timedelta(days=7)
        try:
            rows = _fmp_get("/earnings-calendar", {
                "from": today.isoformat(),
                "to":   next_week.isoformat(),
            }) or []
            uni_set = set(universe) | {sec["etf"] for sec in SECTORS}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sym = row.get("symbol")
                if sym not in uni_set:
                    continue
                earnings.append({
                    "symbol":           sym,
                    "date":             row.get("date"),
                    "time":             row.get("time"),
                    "eps_estimate":     row.get("epsEstimated"),
                    "revenue_estimate": row.get("revenueEstimated"),
                })
            earnings.sort(key=lambda x: (x.get("date") or "", x.get("symbol") or ""))
        except FMPError as exc:
            log.info("FMP /earning_calendar unavailable: %s", exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("FMP earnings calendar errored: %s", exc)

    result = {
        "gainers":  gainers,
        "losers":   losers,
        "actives":  actives,
        "signals":  signals,
        "earnings": earnings,
        "universe_size": len(universe),
        "as_of": _now_iso(),
    }
    _cache_set(cache_key, result, ttl=600)  # 10 min
    return result


@app.get("/watchlist")
def watchlist(tickers: str):
    """Score a list of tickers cheaply for the Watchlist tab.

    Query param: tickers=AAPL,MSFT,NVDA  (max 50)
    Returns: { items: [ {ticker, name, price, change_pct, verdict, ...}, ... ], as_of }
    """
    raw = [t.strip().upper() for t in (tickers or "").split(",") if t.strip()]
    if not raw:
        raise HTTPException(400, "Provide at least one ticker.")
    if len(raw) > 50:
        raise HTTPException(400, "Max 50 tickers per request.")

    cache_key = ("watchlist", tuple(sorted(raw)))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    scored = _score_tickers_bulk(raw, period="3mo")

    # Best-effort name + sector enrichment — yfinance caches .info per
    # Ticker instance, so we only pay the network round-trip once per
    # ticker. Don't fail the whole request if one lookup blows up.
    def _info_pair(tk: str) -> tuple[str | None, str | None]:
        info = yf.Ticker(tk).info or {}
        return (
            info.get("shortName") or info.get("longName"),
            info.get("sector"),
        )

    items: list[dict[str, Any]] = []
    for t in raw:
        v = scored.get(t, {})
        if "error" in v:
            items.append({"ticker": t, "error": v["error"]})
            continue
        name, sector = _safe(lambda t=t: _info_pair(t), default=(None, None))
        items.append({
            "ticker": t,
            "name": name,
            "sector": sector,
            "price": v.get("price"),
            "prev_close": v.get("prev_close"),
            "change_pct": v.get("change_pct"),
            "change_abs": v.get("change_abs"),
            "change_pct_1w": v.get("change_pct_1w"),
            "change_pct_1mo": v.get("change_pct_1mo"),
            "verdict": v.get("verdict"),
            "score": v.get("score"),
        })

    result = {"items": items, "as_of": _now_iso()}
    _cache_set(cache_key, result, ttl=120)  # 2 min — markets move
    return result


@app.get("/sectors")
def sectors():
    """Sector overview: 11 sector ETFs as headlines + top components per sector.

    Heavy: ~225 tickers per cache miss; aggressively cached for 15 min.
    """
    cache_key = ("sectors",)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    all_tickers: list[str] = []
    for sec in SECTORS:
        all_tickers.append(sec["etf"])
        all_tickers.extend(sec["components"])

    scored = _score_tickers_bulk(all_tickers, period="3mo")

    # Optional: overlay FMP's authoritative live intraday sector % on the
    # ETF headlines. Our yfinance bars give yesterday-close-vs-day-before,
    # not today's intraday move. FMP /sectors-performance is one cheap call.
    fmp_sector_pct: dict[str, float] = {}
    if _fmp_enabled():
        try:
            rows = _fmp_get("/sector-performance-snapshot") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = (row.get("sector") or "").strip()
                pct_str = (row.get("changesPercentage") or "").strip().rstrip("%")
                try:
                    fmp_sector_pct[name] = float(pct_str)
                except (TypeError, ValueError):
                    pass
        except Exception as exc:  # noqa: BLE001
            log.warning("FMP /sectors-performance failed: %s", exc)

    sectors_out: list[dict[str, Any]] = []
    for sec in SECTORS:
        etf_v = scored.get(sec["etf"], {})
        components_out: list[dict[str, Any]] = []
        for c in sec["components"]:
            cv = scored.get(c, {})
            if "error" in cv:
                continue
            components_out.append({
                "ticker": c,
                "price": cv.get("price"),
                "change_pct": cv.get("change_pct"),
                "verdict": cv.get("verdict"),
                "score": cv.get("score"),
            })

        # Sector tally — how the components break down
        tally = {"bullish": 0, "lean-bullish": 0, "neutral": 0, "lean-bearish": 0, "bearish": 0}
        for c in components_out:
            v = c.get("verdict")
            if v in tally:
                tally[v] += 1

        # Prefer FMP's live intraday sector % when available (more current than
        # our daily-bar computed change). Yfinance number stays as fallback.
        live_pct = fmp_sector_pct.get(sec["name"])

        sectors_out.append({
            "name": sec["name"],
            "etf": {
                "ticker": sec["etf"],
                "price": etf_v.get("price"),
                "change_pct": live_pct if live_pct is not None else etf_v.get("change_pct"),
                "change_pct_source": "fmp-live" if live_pct is not None else "yfinance-eod",
                "verdict": etf_v.get("verdict"),
            } if "error" not in etf_v else {"ticker": sec["etf"], "error": etf_v.get("error")},
            "components": components_out,
            "tally": tally,
        })

    result = {"sectors": sectors_out, "as_of": _now_iso()}
    _cache_set(cache_key, result, ttl=900)  # 15 min
    return result


# ----------------------------- AI chat (OpenRouter) -----------------------------
#
# Lightweight proxy to openrouter.ai chat completions API with SSE streaming.
# Builds a system prompt that grounds the LLM in everything we know about the
# active ticker (technicals + fundamentals + news/reddit sentiment).

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
DEFAULT_AI_MODEL = "anthropic/claude-sonnet-4"
ALLOWED_AI_MODELS = {
    "anthropic/claude-sonnet-4",
    "anthropic/claude-3.5-sonnet",
    "anthropic/claude-haiku-4",
    "openai/gpt-4o",
    "openai/gpt-4o-mini",
    "google/gemini-2.0-flash-001",
    "meta-llama/llama-3.3-70b-instruct:free",
    "x-ai/grok-2-1212",
}


def _openrouter_enabled() -> bool:
    return bool(OPENROUTER_API_KEY)


def _build_ai_context_for_ticker(ticker: str) -> str:
    """Build a markdown-style context block summarizing everything we know
    about a ticker. Best-effort — each section degrades independently so a
    failure in (say) Reddit doesn't blank out the rest of the context."""
    ticker = ticker.strip().upper()
    if not ticker:
        return ""

    lines: list[str] = [f"# Stock data: {ticker}\n"]

    # Technical analysis (verdict + paragraph + bullets + key indicators)
    try:
        result = analyze(AnalyzeRequest(ticker=ticker, period="3mo"))
        s = result["summary"]
        ind = result["indicators"]
        lines.append("## Technical analysis (3-month read)")
        lines.append(f"- Verdict: **{s['verdict']}**")
        lines.append(f"- Summary: {s['paragraph']}")
        lines.append("- Indicators:")
        ind_keys = [
            ("price", "Price", "{:.2f}"),
            ("SMA20", "SMA20", "{:.2f}"),
            ("SMA50", "SMA50", "{:.2f}"),
            ("SMA200", "SMA200", "{:.2f}"),
            ("RSI", "RSI(14)", "{:.1f}"),
            ("MACD", "MACD", "{:.3f}"),
            ("MACD_signal", "MACD signal", "{:.3f}"),
            ("BB_upper", "BB upper", "{:.2f}"),
            ("BB_lower", "BB lower", "{:.2f}"),
            ("support", "Support (period low)", "{:.2f}"),
            ("resistance", "Resistance (period high)", "{:.2f}"),
            ("SMA20_slope_pct", "SMA20 slope (% / bar)", "{:.3f}"),
        ]
        for k, label, fmt in ind_keys:
            v = ind.get(k)
            if v is not None:
                try:
                    lines.append(f"  - {label}: {fmt.format(v)}")
                except (TypeError, ValueError):
                    lines.append(f"  - {label}: {v}")
        lines.append("- Signal bullets:")
        for b in s.get("bullets", []):
            lines.append(f"  - [{b.get('tone')}] {b.get('label')}: {b.get('text')}")
        lines.append("")
    except Exception as exc:  # noqa: BLE001
        log.info("AI context: analyze failed for %s: %s", ticker, exc)

    # Fundamentals
    try:
        result = widget_fundamentals(ticker)
        data = result.get("data", {}) or {}
        lines.append("## Fundamentals")
        for key, label in [
            ("longName", "Company"), ("sector", "Sector"), ("industry", "Industry"),
            ("marketCap", "Market cap"), ("trailingPE", "P/E (TTM)"),
            ("forwardPE", "Forward P/E"), ("trailingEps", "EPS (TTM)"),
            ("dividendYield", "Dividend yield (%)"),
            ("beta", "Beta"),
            ("fiftyTwoWeekLow", "52w low"), ("fiftyTwoWeekHigh", "52w high"),
            ("fiftyDayAverage", "50-day avg"), ("twoHundredDayAverage", "200-day avg"),
            ("averageVolume", "Avg volume (20d)"),
        ]:
            v = data.get(key)
            if v is not None:
                lines.append(f"- {label}: {v}")
        lines.append("")
    except Exception as exc:  # noqa: BLE001
        log.info("AI context: fundamentals failed for %s: %s", ticker, exc)

    # News + sentiment
    try:
        result = widget_news(ticker)
        agg = result.get("sentiment") or {}
        items = result.get("items", []) or []
        if items:
            lines.append("## Recent news headlines")
            if agg:
                lines.append(
                    f"- Aggregate sentiment: **{agg.get('label')}** "
                    f"(mean compound score {agg.get('mean_compound', 0):+.2f}; "
                    f"{agg.get('positive', 0)} pos / {agg.get('neutral', 0)} neu / "
                    f"{agg.get('negative', 0)} neg across {agg.get('total', 0)} items)"
                )
            for it in items[:8]:
                s = it.get("sentiment") or {}
                lab = s.get("label", "neutral") if s else "neutral"
                lines.append(f"- [{lab}] {it.get('title', '').strip()} ({it.get('source', '').strip()})")
            lines.append("")
    except Exception as exc:  # noqa: BLE001
        log.info("AI context: news failed for %s: %s", ticker, exc)

    # Reddit + sentiment (may be unavailable without OAuth — that's fine)
    try:
        result = widget_reddit(ticker)
        agg = result.get("sentiment") or {}
        posts = result.get("posts", []) or []
        if posts:
            lines.append("## Reddit chatter")
            if agg:
                lines.append(
                    f"- Aggregate sentiment: **{agg.get('label')}** "
                    f"({agg.get('positive', 0)} pos / {agg.get('neutral', 0)} neu / "
                    f"{agg.get('negative', 0)} neg across {agg.get('total', 0)} posts)"
                )
            for p in posts[:8]:
                s = p.get("sentiment") or {}
                lab = s.get("label", "neutral") if s else "neutral"
                lines.append(
                    f"- [{lab}] r/{p.get('subreddit')}: {p.get('title')} "
                    f"(▲{p.get('score', 0)}, 💬{p.get('num_comments', 0)})"
                )
            lines.append("")
    except Exception:  # noqa: BLE001
        pass

    return "\n".join(lines)


_AI_SYSTEM_PREFIX = (
    "You are a financial analyst helping a user understand a stock. Below "
    "is the data we've gathered about the ticker they're asking about. "
    "Use it to answer their questions clearly and specifically.\n\n"
    "Guidelines:\n"
    "- Be concrete: cite the actual indicator values, sentiment, and headlines from the data.\n"
    "- If something isn't in the data, say so plainly — don't guess at recent news, "
    "  earnings results, or analyst targets you weren't given.\n"
    "- You are not giving investment advice. You're helping the user *interpret* signals.\n"
    "- Keep responses concise and structured (markdown is fine).\n"
    "- It's OK to disagree with the verdict label if the underlying signals tell a different story.\n\n"
)


@app.post("/ai/chat")
async def ai_chat(req: Request):
    """Proxy to OpenRouter chat completions with SSE streaming.

    Body: { ticker?: str, model?: str, messages: [{role, content}, ...] }
    """
    if not _openrouter_enabled():
        raise HTTPException(503, "AI chat requires OPENROUTER_API_KEY env var.")

    try:
        body = await req.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Invalid JSON body: {exc}") from exc

    ticker = (body.get("ticker") or "").strip().upper()
    model = (body.get("model") or DEFAULT_AI_MODEL).strip()
    user_messages = body.get("messages") or []

    if model not in ALLOWED_AI_MODELS:
        raise HTTPException(400, f"Model not allowed. Pick one of: {sorted(ALLOWED_AI_MODELS)}")
    if not isinstance(user_messages, list) or not user_messages:
        raise HTTPException(400, "messages must be a non-empty array")
    if len(user_messages) > 30:
        user_messages = user_messages[-30:]

    # Validate / cap each message
    cleaned: list[dict[str, Any]] = []
    for m in user_messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        if len(content) > 8000:
            content = content[:8000]
        cleaned.append({"role": role, "content": content})
    if not cleaned:
        raise HTTPException(400, "no valid messages")

    # Build system prompt with ticker context
    context_block = _build_ai_context_for_ticker(ticker) if ticker else ""
    system_content = _AI_SYSTEM_PREFIX + (context_block or "(No ticker selected — answer general questions only.)")

    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system_content}] + cleaned,
        "stream": True,
        "max_tokens": 2000,
        "temperature": 0.4,
    }

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        # OpenRouter asks for these for analytics + per-app routing
        "HTTP-Referer": "https://stock-ticker-analysis.onrender.com",
        "X-Title": "Ticker Tracker",
    }

    def stream():
        try:
            with requests.post(
                f"{OPENROUTER_BASE}/chat/completions",
                headers=headers,
                json=payload,
                stream=True,
                timeout=120,
            ) as r:
                if r.status_code != 200:
                    try:
                        body = r.json()
                        err_msg = body.get("error", {}).get("message") or body.get("message") or r.text[:300]
                    except Exception:  # noqa: BLE001
                        err_msg = r.text[:300]
                    err = json.dumps({"error": f"OpenRouter HTTP {r.status_code}: {err_msg}"})
                    yield f"data: {err}\n\n".encode("utf-8")
                    yield b"data: [DONE]\n\n"
                    return

                for raw in r.iter_lines(decode_unicode=False):
                    if raw is None:
                        continue
                    if not raw:
                        # blank line — SSE event separator
                        yield b"\n"
                        continue
                    # Pass the SSE line through verbatim, plus the required blank line
                    yield raw + b"\n\n"
        except Exception as exc:  # noqa: BLE001
            err = json.dumps({"error": str(exc)})
            yield f"data: {err}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",  # disable nginx buffering if any
    })


@app.get("/debug/fmp-stable")
def debug_fmp_stable(ticker: str = "AAPL"):
    """Probe every /stable/ FMP path we use and report HTTP status + first
    200 chars of the body. Lets us verify the migration worked for the
    user's account, since stable-tier coverage varies by plan."""
    if not FMP_API_KEY:
        return {"error": "FMP_API_KEY not set"}

    ticker = ticker.strip().upper() or "AAPL"
    today = datetime.now(timezone.utc).date()
    week_ahead = today + timedelta(days=7)
    probes = [
        ("profile",                f"{FMP_BASE}/profile",                    {"symbol": ticker}),
        ("quote",                  f"{FMP_BASE}/quote",                      {"symbol": ticker}),
        ("search-name",            f"{FMP_BASE}/search-name",                {"query": "apple", "limit": 5}),
        ("search-symbol",          f"{FMP_BASE}/search-symbol",              {"query": ticker, "limit": 5}),
        ("price-target-consensus", f"{FMP_BASE}/price-target-consensus",     {"symbol": ticker}),
        ("grades-consensus",       f"{FMP_BASE}/grades-consensus",           {"symbol": ticker}),
        ("earnings",               f"{FMP_BASE}/earnings",                   {"symbol": ticker, "limit": 5}),
        ("earnings-calendar",      f"{FMP_BASE}/earnings-calendar",          {"from": today.isoformat(), "to": week_ahead.isoformat()}),
        ("insider-trading",        f"{FMP_BASE}/insider-trading",            {"symbol": ticker, "limit": 5}),
        ("biggest-gainers",        f"{FMP_BASE}/biggest-gainers",            None),
        ("biggest-losers",         f"{FMP_BASE}/biggest-losers",             None),
        ("most-actives",           f"{FMP_BASE}/most-actives",               None),
        ("sector-performance-snapshot", f"{FMP_BASE}/sector-performance-snapshot", {"date": today.isoformat()}),
    ]
    results = []
    for label, url, params in probes:
        p = dict(params or {})
        p["apikey"] = FMP_API_KEY
        try:
            r = requests.get(url, params=p, timeout=10)
            body = r.text[:200].replace("\n", " ")
            results.append({"endpoint": label, "http": r.status_code, "body": body})
        except Exception as exc:  # noqa: BLE001
            results.append({"endpoint": label, "error": str(exc)})
    return {"ticker": ticker, "base": FMP_BASE, "results": results}


@app.get("/debug/data")
def debug_data(ticker: str = "AAPL"):
    """One-shot diagnostic: probes FMP + yfinance and returns status + raw
    error bodies so we can tell whether the issue is the API key, the
    endpoint path, the plan tier, or yfinance being blocked from this IP."""
    ticker = ticker.strip().upper() or "AAPL"
    out: dict[str, Any] = {
        "ticker": ticker,
        "fmp_api_key_set": bool(FMP_API_KEY),
        "fmp_api_key_length": len(FMP_API_KEY) if FMP_API_KEY else 0,
        "openrouter_set": _openrouter_enabled(),
    }

    # FMP probe — hit /profile directly with raw HTTP to capture the body
    if FMP_API_KEY:
        try:
            r = requests.get(
                f"{FMP_BASE}/profile/{ticker}",
                params={"apikey": FMP_API_KEY},
                timeout=10,
            )
            body_preview = r.text[:500]
            try:
                parsed = r.json()
                if isinstance(parsed, list) and parsed:
                    parsed_summary = f"list of {len(parsed)} item(s); first={list(parsed[0].keys())[:5]}…"
                elif isinstance(parsed, dict):
                    parsed_summary = f"dict; keys={list(parsed.keys())[:8]}"
                else:
                    parsed_summary = str(type(parsed))
            except Exception:  # noqa: BLE001
                parsed_summary = "non-JSON response"
            out["fmp"] = {
                "endpoint":   f"/profile/{ticker}",
                "http":       r.status_code,
                "parsed":     parsed_summary,
                "body":       body_preview,
            }
        except Exception as exc:  # noqa: BLE001
            out["fmp"] = {"error": str(exc)}

        # Also try /quote since that's where PE/EPS come from
        try:
            r = requests.get(
                f"{FMP_BASE}/quote/{ticker}",
                params={"apikey": FMP_API_KEY},
                timeout=10,
            )
            out["fmp_quote"] = {
                "http": r.status_code,
                "body_preview": r.text[:300],
            }
        except Exception as exc:  # noqa: BLE001
            out["fmp_quote"] = {"error": str(exc)}
    else:
        out["fmp"] = {"error": "FMP_API_KEY env var not set"}

    # yfinance probe — .info often returns empty on Render's datacenter IP
    try:
        info = yf.Ticker(ticker).info or {}
        out["yfinance_info"] = {
            "keys_returned": len(info),
            "has_PE":     info.get("trailingPE") is not None,
            "has_EPS":    info.get("trailingEps") is not None,
            "has_beta":   info.get("beta") is not None,
            "has_divYield": info.get("dividendYield") is not None,
            "name":       info.get("longName") or info.get("shortName"),
        }
    except Exception as exc:  # noqa: BLE001
        out["yfinance_info"] = {"error": str(exc)}

    # fast_info as fallback indicator
    try:
        fi = yf.Ticker(ticker).fast_info
        out["yfinance_fast_info"] = {
            "last_price":  getattr(fi, "last_price", None),
            "market_cap":  getattr(fi, "market_cap", None),
            "year_high":   getattr(fi, "year_high", None),
        }
    except Exception as exc:  # noqa: BLE001
        out["yfinance_fast_info"] = {"error": str(exc)}

    return out


@app.get("/ai/models")
def ai_models():
    """Expose the curated allow-list so the frontend doesn't have to hardcode it."""
    return {
        "default": DEFAULT_AI_MODEL,
        "models": sorted(ALLOWED_AI_MODELS),
        "enabled": _openrouter_enabled(),
    }


# ----------------------------- Purgatory Method alerts -----------------------------
#
# Intraday 4-minute strategy from Reddit:
#   CALL = 5 EMA above 9 EMA AND both above VWAP AND both above 30 EMA
#   PUT  = inverse
# Fires only on a *fresh* cross — the previous closed bar did NOT meet the
# condition, the current closed bar does. Stops repeated alerts during sustained
# trends.
#
# Data: Alpaca IEX feed (free real-time for one major exchange).
# Notify: Slack incoming webhook.
# Schedule: external cron pings /purgatory/scan every 4 min during market hours.

ALPACA_API_KEY = os.environ.get("ALPACA_API_KEY", "").strip()
ALPACA_API_SECRET = os.environ.get("ALPACA_API_SECRET", "").strip()
ALPACA_DATA_BASE = "https://data.alpaca.markets/v2"
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "").strip()

PURGATORY_FILE = Path(__file__).parent / "purgatory_state.json"
_purgatory_lock = threading.Lock()
_purgatory_signals: list[dict[str, Any]] = []   # last ~100 signals (in-memory)
_purgatory_alerted: dict[tuple, float] = {}      # (ticker, signal, bar_ts) → fired_at
_PURGATORY_MAX_SIGNALS = 100
_last_scan_at: str | None = None                 # ISO ts of the most recent /purgatory/scan
                                                 # (in-memory; None right after a cold boot)


def _alpaca_enabled() -> bool:
    return bool(ALPACA_API_KEY and ALPACA_API_SECRET)


def _slack_enabled() -> bool:
    return bool(SLACK_WEBHOOK_URL)


_PURGATORY_TABLE = "purgatory_watchlist"


def _load_purgatory_state() -> set[str]:
    """Load the persisted watchlist. Tries Supabase first (survives Render
    redeploys); falls back to JSON file on disk (lost on redeploy)."""
    if _supabase_client is not None:
        try:
            res = (
                _supabase_client.table(_PURGATORY_TABLE)
                .select("ticker")
                .execute()
            )
            tickers = {
                row["ticker"]
                for row in (res.data or [])
                if isinstance(row, dict) and isinstance(row.get("ticker"), str)
            }
            log.info("Purgatory watchlist: loaded %d tickers from Supabase", len(tickers))
            return tickers
        except Exception as exc:  # noqa: BLE001
            log.warning("Supabase purgatory load failed (%s); falling back to JSON", exc)

    # Fallback: local JSON file
    if not PURGATORY_FILE.exists():
        return set()
    try:
        data = json.loads(PURGATORY_FILE.read_text())
        return set(x for x in data.get("watchlist", []) if isinstance(x, str))
    except (json.JSONDecodeError, OSError):
        return set()


def _save_purgatory_state(watchlist: set[str]) -> None:
    """Persist the watchlist. Writes to Supabase when configured (the
    durable path) and also to the JSON file as a local cache. Full
    replace each time — the set is small (< ~50 tickers in practice)."""
    if _supabase_client is not None:
        try:
            # Delete everything then re-insert. Supabase requires a filter
            # on delete; the .neq trick matches every row.
            _supabase_client.table(_PURGATORY_TABLE).delete().neq("ticker", "").execute()
            if watchlist:
                rows = [{"ticker": t} for t in sorted(watchlist)]
                _supabase_client.table(_PURGATORY_TABLE).insert(rows).execute()
        except Exception as exc:  # noqa: BLE001
            log.warning("Supabase purgatory save failed (%s); JSON fallback only", exc)

    # Always also write to JSON — cheap and gives a local cache that
    # works even if Supabase is briefly unreachable on the next read.
    try:
        PURGATORY_FILE.write_text(json.dumps({"watchlist": sorted(watchlist)}, indent=2))
    except OSError as exc:
        log.warning("Local purgatory JSON write failed: %s", exc)


def _fetch_alpaca_bars(symbols: list[str], timeframe: str = "4Min", lookback_hours: int = 12,
                       start: str | None = None, end: str | None = None) -> dict[str, list[dict]]:
    """Fetch recent bars for multiple symbols in one request. Returns
    {ticker: [bar, ...]} where each bar has t, o, h, l, c, v, vw.

    Pass explicit `start`/`end` ISO timestamps to window a historical range
    (the plan scorer replays old signal days); otherwise `lookback_hours`
    back from now.

    Uses IEX feed which is free on Alpaca's basic plan and gives real-time
    data (one exchange, not SIP, but enough for liquid names like SPY/AVGO/TSLA)."""
    if not _alpaca_enabled():
        raise RuntimeError("ALPACA_API_KEY / ALPACA_API_SECRET not set")
    if not symbols:
        return {}

    if start is None:
        start = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).isoformat()
    headers = {
        "APCA-API-KEY-ID": ALPACA_API_KEY,
        "APCA-API-SECRET-KEY": ALPACA_API_SECRET,
    }
    params = {
        "symbols": ",".join(symbols),
        "timeframe": timeframe,
        "start": start,
        "feed": "iex",
        "limit": "10000",
    }
    if end is not None:
        params["end"] = end

    r = requests.get(f"{ALPACA_DATA_BASE}/stocks/bars", headers=headers, params=params, timeout=15)
    r.raise_for_status()
    body = r.json() or {}
    bars_by_sym = body.get("bars") or {}
    out: dict[str, list[dict]] = {}
    for sym in symbols:
        out[sym] = bars_by_sym.get(sym) or []
    return out


# ----------------------------- Purgatory auto-trader (Alpaca options) -----------------------------
#
# When ALPACA_TRADING_ENABLED=1, every fresh Purgatory signal fires a real
# market order against Alpaca. Paper account by default.
#
#   Entry:  ATM call (or put) — earliest listed expiration ≥ today.
#           Sized so premium × 100 × qty ≈ ALPACA_TRADING_NOTIONAL_USD.
#   Exit:   /scan sweeps positions ≥ ALPACA_TRADING_HOLD_MINUTES old and
#           closes them via DELETE /v2/positions/{option_symbol} (safe: 404s
#           if nothing is open instead of accidentally shorting).
#   Log:    entries + exits both written to purgatory_orders keyed by
#           (ticker, direction, bar_time). The EOD retro joins them and
#           reports realized P&L in the Slack summary.

ALPACA_TRADING_ENABLED = os.environ.get("ALPACA_TRADING_ENABLED", "0").strip() == "1"
ALPACA_PAPER = os.environ.get("ALPACA_PAPER", "1").strip() != "0"
ALPACA_TRADING_BASE = (
    "https://paper-api.alpaca.markets" if ALPACA_PAPER
    else "https://api.alpaca.markets"
)
ALPACA_OPTIONS_DATA_BASE = "https://data.alpaca.markets/v1beta1/options"
ALPACA_TRADING_NOTIONAL_USD = float(os.environ.get("ALPACA_TRADING_NOTIONAL_USD", "500"))

# --- Live (real-money) account: an ADDITIVE second trading client. ---
# The primary client above keeps paper-trading every STRATEGIES_TRADING
# signal for data collection. When live keys are set AND a signal's
# (strategy, ticker, direction) is in LIVE_TRADING_PAIRS (defined below,
# after the pair parser), the same signal ALSO places a real order on
# api.alpaca.markets. Every order row is tagged paper=true/false and all
# downstream plumbing (sweeps, stop-losses, fill reconcile, P&L) routes
# by that tag, so the two accounts never cross.
ALPACA_LIVE_API_KEY = os.environ.get("ALPACA_LIVE_API_KEY", "").strip()
ALPACA_LIVE_API_SECRET = os.environ.get("ALPACA_LIVE_API_SECRET", "").strip()
ALPACA_LIVE_TRADING_BASE = "https://api.alpaca.markets"
# Live sizing is deliberately its own knob — real-account bankroll and the
# paper account's fictional $100k should never share a default silently.
ALPACA_LIVE_NOTIONAL_USD = float(os.environ.get("ALPACA_LIVE_NOTIONAL_USD", "500"))
# Sizing floors at 1 contract, so a single expensive contract can overshoot
# the notional target. Cap what one live trade may cost (default 1.5x the
# notional); a pricier signal skips the live leg with a Slack note while
# the paper leg still trades and measures it. <= 0 disables the cap.
ALPACA_LIVE_MAX_TRADE_USD = float(os.environ.get(
    "ALPACA_LIVE_MAX_TRADE_USD", str(1.5 * ALPACA_LIVE_NOTIONAL_USD)))

# --- Live-account circuit breaker (automatic stand-down) ---
# Three triggers, checked before every live entry:
#   1. cumulative live P&L <= -LIVE_HALT_MAX_LOSS_USD  (any trade count)
#   2. drawdown from the equity peak >= LIVE_HALT_MAX_DRAWDOWN_USD
#      once >= LIVE_HALT_MIN_TRADES closed
#   3. average P&L/trade over the last LIVE_HALT_WINDOW trades below
#      LIVE_HALT_MIN_AVG_USD once >= LIVE_HALT_MIN_TRADES closed
# A raw win-rate floor used to be trigger 2, and halted a system that was
# +$1,324 over 16 trades (9/16): small stop-outs clustered and dragged the
# rate under 60% while big wins kept expectancy strongly positive. Win
# rate can't see asymmetric payoffs; drawdown and recent expectancy halt
# when the edge actually decays instead of when variance clusters.
# The state is computed from the closed-trade record in Supabase, never
# stored: it survives restarts, can't silently reset, and latches by
# construction (a halt stops new entries, so the record that tripped it
# never changes). Resuming after review is the one deliberate human act:
# set LIVE_HALT_RESET_AT to an ISO timestamp and only newer trades count.
LIVE_HALT_MIN_TRADES = int(os.environ.get("LIVE_HALT_MIN_TRADES", "10"))
LIVE_HALT_MAX_LOSS_USD = float(os.environ.get("LIVE_HALT_MAX_LOSS_USD", "150"))
# Two max stop-outs' worth of give-back from the peak before standing down.
LIVE_HALT_MAX_DRAWDOWN_USD = float(os.environ.get("LIVE_HALT_MAX_DRAWDOWN_USD", "300"))
LIVE_HALT_WINDOW = int(os.environ.get("LIVE_HALT_WINDOW", "10"))
# -25 (not 0): a recent window hovering a few dollars below breakeven is
# variance on $500 trades; a window averaging worse than -$25/trade is decay.
LIVE_HALT_MIN_AVG_USD = float(os.environ.get("LIVE_HALT_MIN_AVG_USD", "-25"))
LIVE_HALT_RESET_AT = os.environ.get("LIVE_HALT_RESET_AT", "").strip()
_live_halt_cache: tuple[float, dict] = (0.0, {})
_LIVE_HALT_CACHE_TTL = 300
_live_halt_slacked = False


def _live_keys_present() -> bool:
    return bool(ALPACA_LIVE_API_KEY and ALPACA_LIVE_API_SECRET)


def _live_trading_enabled() -> bool:
    """Live orders flow only when trading is on, live keys exist, and at
    least one pair has been explicitly promoted via LIVE_TRADING_PAIRS."""
    return ALPACA_TRADING_ENABLED and _live_keys_present() and bool(LIVE_TRADING_PAIRS)


def _post_slack_text(text: str) -> bool:
    """Plain-text Slack post for trade lifecycle events (live entries/exits).
    Separate from the rich signal-alert formatter."""
    if not _slack_enabled():
        return False
    try:
        r = requests.post(SLACK_WEBHOOK_URL, json={"text": text}, timeout=5)
        return r.status_code < 400
    except Exception:  # noqa: BLE001
        return False
# Default cut 30 → 15 after the 2026-07-08 retro: favorable moves peak at
# 10-15m and mean-revert by 30m (QQQ/IWM/AVGO all gave back gains held past 15m).
ALPACA_TRADING_HOLD_MINUTES = int(os.environ.get("ALPACA_TRADING_HOLD_MINUTES", "15"))
# Paper-only extended-hold experiment (8/31): hold-horizon curves show the
# 7/8 finding is window-dependent — MORNING signals keep developing past the
# 15-min exit (TSLA calls before 10:30 ET: net favorable +0.384% @15m →
# +0.542% @30m, n=17; pooled purgatory morning improves too) while midday
# signals still mean-revert. Paper legs entered before the ET cutoff hold
# this long instead, so every morning signal on a live pair yields a
# live-15min vs paper-extended pairing on identical entries. Live positions
# and post-cutoff paper keep the standard hold; the stop-loss sweep protects
# the extended minutes like any others. Set <= the base hold to disable.
#
# 9/21 sweep verdict on the 8/31 experiment (25 min): the extra 10 minutes
# added nothing to the underlying (morning net_f15 +.049 vs net_f25 +.042)
# while the 30% stop got twice the time to fire — morning stop-out rate
# 18% → 35%, avg leg +$18 → −$7 — and the 25-min legs manufactured every
# "morning MSTR/SMCI" promotion mirage. Default back to the base hold so
# paper and live legs are comparable again; the knob stays for a future,
# stop-aware retest.
PAPER_MORNING_HOLD_MINUTES = int(os.environ.get("PAPER_MORNING_HOLD_MINUTES", "15"))
PAPER_MORNING_HOLD_CUTOFF_ET = os.environ.get("PAPER_MORNING_HOLD_CUTOFF_ET", "10:30").strip()
# Stop-loss: close early when the option's live mid drops this % below the
# entry fill. Caps the -$300 tail losses (AAPL 7/8 put was -35% within 5 min
# and never recovered). Set <= 0 to disable.
# 30 → 15 on 2026-10-03: the shadow-tracked stop study (analysis/README.md,
# "Stop-rule study") replayed 144 paper trades over 30 days — 15% was the only
# threshold that beat the 30% rule on both total P&L (−$2,002 vs −$2,905) and
# worst single trade (−$154 vs −$200). One knob for paper AND live; live is
# halted + auto-disabled, so in effect this changes paper only.
ALPACA_TRADING_STOP_LOSS_PCT = float(os.environ.get("ALPACA_TRADING_STOP_LOSS_PCT", "15"))
# Resting sell-stop at the broker, placed once the fill is known. Alpaca
# accepts type=stop on single-leg options (market and limit only was the
# old options overview; stop / stop_limit have been valid since late 2025).
# The scan sweep stays as the backup: paper often rejects a stop with
# "trade not found" when the contract has no print, and a stop that would
# already be triggered is rejected. Set to 0 to keep the sweep only.
OPTION_BROKER_STOPS = os.environ.get("OPTION_BROKER_STOPS", "1").strip().lower() not in ("0", "false", "no", "off")
_BROKER_STOP_WORKING = {"new", "accepted", "pending_new", "accepted_for_bidding",
                        "held", "pending_cancel", "pending_replace", "partially_filled"}
_broker_stop_not_before: dict[str, float] = {}
# Entry spread gate: skip the trade when the option's quoted spread exceeds
# this % of the mid. Added after the 2026-07-20 QQQ put — the underlying
# moved favorably but a $1.40 fill vs ~$1.00 fair at entry ate the whole
# edge. Wide-spread moments are exactly when market orders get robbed.
# Set <= 0 to disable. No quote available → gate can't run, entry proceeds.
ALPACA_TRADING_MAX_SPREAD_PCT = float(os.environ.get("ALPACA_TRADING_MAX_SPREAD_PCT", "10"))
# Hard debit cap per entry for the paper leg (the live leg has its own,
# LIVE_MAX_TRADE_USD). Added 2026-10-21 after the external review found
# $2,880 and $4,380 paper entries on a $500 book.
PAPER_MAX_TRADE_USD = float(os.environ.get("PAPER_MAX_TRADE_USD", "750"))


def _size_contracts(premium: float | None, notional: float, max_trade_usd: float) -> int:
    """Contracts to buy: notional / premium, floored, never above the debit
    cap, and exactly one when the premium is unknown (never size against
    an estimate — the fill can be 5–10x the estimate)."""
    if not premium or premium <= 0:
        return 1
    qty = max(1, int(notional / (premium * 100)))
    cap_qty = int(max_trade_usd / (premium * 100)) if max_trade_usd > 0 else qty
    return max(1, min(qty, cap_qty))
_PURGATORY_ORDERS_TABLE = "purgatory_orders"


def _alpaca_trading_headers() -> dict[str, str]:
    return {
        "APCA-API-KEY-ID": ALPACA_API_KEY,
        "APCA-API-SECRET-KEY": ALPACA_API_SECRET,
        "Content-Type": "application/json",
    }


def _trading_api(paper: bool) -> tuple[str, dict[str, str]]:
    """(base_url, headers) for the account a given order row lives on.
    paper=True → the primary client (paper-api by default). paper=False →
    the live account when live keys exist, else the primary client's
    legacy ALPACA_PAPER=0 single-account mode."""
    if paper or not _live_keys_present():
        base = "https://paper-api.alpaca.markets" if paper else ALPACA_TRADING_BASE
        return base, _alpaca_trading_headers()
    return ALPACA_LIVE_TRADING_BASE, {
        "APCA-API-KEY-ID": ALPACA_LIVE_API_KEY,
        "APCA-API-SECRET-KEY": ALPACA_LIVE_API_SECRET,
        "Content-Type": "application/json",
    }


def _alpaca_list_option_contracts(
    underlying: str,
    option_type: str,
    expiration_gte: str,
    expiration_lte: str,
    paper: bool = True,
) -> list[dict]:
    """List active option contracts. Returns [] on failure."""
    params = {
        "underlying_symbols":    underlying,
        "type":                  option_type,   # 'call' | 'put'
        "status":                "active",
        "expiration_date_gte":   expiration_gte,
        "expiration_date_lte":   expiration_lte,
        "limit":                 "500",
    }
    base, headers = _trading_api(paper)
    try:
        r = requests.get(
            f"{base}/v2/options/contracts",
            headers=headers,
            params=params,
            timeout=15,
        )
        r.raise_for_status()
        return (r.json() or {}).get("option_contracts") or []
    except Exception as exc:  # noqa: BLE001
        log.warning("Alpaca options contract list failed for %s %s: %s", underlying, option_type, exc)
        return []


def _alpaca_get_option_latest_quote(option_symbol: str) -> dict | None:
    try:
        r = requests.get(
            f"{ALPACA_OPTIONS_DATA_BASE}/quotes/latest",
            headers=_alpaca_trading_headers(),
            params={"symbols": option_symbol},
            timeout=10,
        )
        r.raise_for_status()
        return (r.json() or {}).get("quotes", {}).get(option_symbol)
    except Exception:  # noqa: BLE001
        return None


def _quote_snapshot(option_symbol: str) -> dict | None:
    """Bid/ask/mid/spread% of the option right now, for stamping onto order
    rows (stored under raw.quote_at_submit). Lets realized P&L be compared
    against P&L-at-mid so execution drag is measurable per trade. Returns
    None when no usable quote exists (common on paper accounts)."""
    q = _alpaca_get_option_latest_quote(option_symbol) or {}
    bid = _safe_float(q.get("bp"))
    ask = _safe_float(q.get("ap"))
    if not ask or ask <= 0:
        return None
    have_bid = bool(bid and bid > 0)
    mid = (ask + bid) / 2 if have_bid else ask
    spread_pct = (ask - bid) / mid * 100.0 if (have_bid and mid > 0) else None
    return {
        "bid":        bid if have_bid else None,
        "ask":        ask,
        "mid":        round(mid, 4),
        "spread_pct": round(spread_pct, 2) if spread_pct is not None else None,
        "at":         _now_iso(),
    }


def _select_option_contract(underlying: str, spot: float, direction: str) -> dict | None:
    """Pick the ATM contract for `direction` ('call'|'put') at the earliest
    listed expiration ≥ today (typically 0DTE for SPY/QQQ, otherwise the
    next weekly Fri). Returns the Alpaca contract dict or None."""
    today = datetime.now(timezone.utc).date()
    horizon = today + timedelta(days=8)   # covers weekend + weekly
    contracts = _alpaca_list_option_contracts(
        underlying, direction,
        expiration_gte=today.isoformat(),
        expiration_lte=horizon.isoformat(),
    )
    if not contracts:
        return None

    by_exp: dict[str, list[dict]] = {}
    for c in contracts:
        exp = c.get("expiration_date")
        if exp:
            by_exp.setdefault(exp, []).append(c)
    if not by_exp:
        return None

    same_expiry = by_exp[min(by_exp.keys())]

    def _dist(c):
        try:
            return abs(float(c.get("strike_price", 0)) - spot)
        except (TypeError, ValueError):
            return float("inf")

    return min(same_expiry, key=_dist)


def _estimate_option_premium(contract: dict) -> float | None:
    """Per-share premium estimate for position sizing. Live mid > live ask >
    prior close. Returns None if nothing is usable."""
    sym = contract.get("symbol")
    if sym:
        q = _alpaca_get_option_latest_quote(sym) or {}
        ap, bp = q.get("ap"), q.get("bp")
        if isinstance(ap, (int, float)) and ap > 0:
            if isinstance(bp, (int, float)) and bp > 0:
                return (float(ap) + float(bp)) / 2
            return float(ap)
    close = contract.get("close_price")
    try:
        v = float(close) if close is not None else None
        return v if (v and v > 0) else None
    except (TypeError, ValueError):
        return None


def _persist_order_row(row: dict[str, Any]) -> None:
    if _supabase_client is None:
        return
    try:
        _sb_write(_PURGATORY_ORDERS_TABLE, "insert", row).execute()
        _rows_changed("orders")
    except Exception as exc:  # noqa: BLE001
        log.warning("Order row persist failed: %s", exc)


def _alpaca_submit_stop_order(option_symbol: str, qty: int, stop_price: float,
                              paper: bool = True) -> dict | None:
    """Sell-stop for a single-leg option. Alpaca rejects it when the stop
    is already through the market ('would immediately trigger') or, on
    paper, when the contract has no print ('trade not found'). Callers
    treat None as 'sweep remains the stop'."""
    body = {
        "symbol":         option_symbol,
        "qty":            str(int(qty)),
        "side":           "sell",
        "type":           "stop",
        "stop_price":     f"{stop_price:.2f}",
        "time_in_force":  "day",
    }
    base, headers = _trading_api(paper)
    try:
        r = requests.post(f"{base}/v2/orders", headers=headers, json=body, timeout=15)
        if r.status_code >= 400:
            log.warning("Stop order rejected (%s, %s) for %s x%s @ %.2f: %s",
                        r.status_code, "paper" if paper else "LIVE",
                        option_symbol, qty, stop_price, r.text[:200])
            return None
        return r.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("Stop order submit failed for %s: %s", option_symbol, exc)
        return None


def _alpaca_submit_market_order(option_symbol: str, qty: int, side: str,
                                paper: bool = True) -> dict | None:
    body = {
        "symbol":         option_symbol,
        "qty":            str(qty),
        "side":           side,          # 'buy' | 'sell'
        "type":           "market",
        "time_in_force":  "day",
    }
    base, headers = _trading_api(paper)
    try:
        r = requests.post(
            f"{base}/v2/orders",
            headers=headers,
            json=body,
            timeout=15,
        )
        if r.status_code >= 400:
            log.warning("Order rejected (%s, %s) for %s %s x%s: %s",
                        r.status_code, "paper" if paper else "LIVE",
                        side, option_symbol, qty, r.text[:200])
            return None
        return r.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("Order submit failed: %s", exc)
        return None


def _alpaca_close_position(option_symbol: str, paper: bool = True, qty: int | None = None) -> dict | None:
    """DELETE /v2/positions/{symbol}[?qty=N]. With `qty`, closes only that
    many contracts so two entries in the same contract exit on their own
    timers (the 2026-10-21 review found overlapping entries sharing one
    exit, cutting holds to 9–13 min). If the partial close is rejected
    (position smaller than qty), falls back to closing the whole position.
    Returns a synthetic 'no_position' dict on 404 so callers can log the
    exit attempt without re-trying forever."""
    base, headers = _trading_api(paper)
    params = {"qty": int(qty)} if qty else None
    try:
        r = requests.delete(
            f"{base}/v2/positions/{option_symbol}",
            headers=headers, params=params,
            timeout=15,
        )
        if r.status_code == 404:
            return {"status": "no_position"}
        if r.status_code >= 400 and params:
            log.warning("Partial close (qty %s) rejected for %s: %s — closing whole position",
                        qty, option_symbol, r.text[:120])
            return _alpaca_close_position(option_symbol, paper=paper, qty=None)
        if r.status_code >= 400:
            log.warning("Close position failed (%s, %s) for %s: %s",
                        r.status_code, "paper" if paper else "LIVE",
                        option_symbol, r.text[:200])
            return None
        return r.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("Close position failed: %s", exc)
        return None


def _alpaca_get_order(order_id: str, paper: bool = True) -> dict | None:
    base, headers = _trading_api(paper)
    try:
        r = requests.get(
            f"{base}/v2/orders/{order_id}",
            headers=headers,
            timeout=10,
        )
        r.raise_for_status()
        return r.json()
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Entry execution A/B (pre-registered 2026-11-08, analysis/README.md)
#
# Every entry has been a market order crossing a ~3.5% median option spread;
# that drag was −$1,372 of the week 11/2–6's −$2,844. ENTRY_ORDER_TYPE=limit_mid
# places the PAPER entry as a limit at the quote mid (rounded down to the
# option tick) and cancels it on the first scan pass ≥ ENTRY_LIMIT_TTL_S
# later if still unfilled (the effective TTL is one scan interval, ~1 min).
# Live entries stay market orders whatever the env says. Cancelled entries
# are tagged raw.entry_cancelled and the contract is quoted to entry+30 via
# the hold study, so the trades we MISSED can be compared with the ones we
# filled (GET /purgatory/entry-study) — a limit that only fills when the
# contract is falling would look great on drag and lose on selection.
# ---------------------------------------------------------------------------
_ENTRY_ORDER_TYPES = ("market", "limit_mid")
ENTRY_ORDER_TYPE = (os.environ.get("ENTRY_ORDER_TYPE", "market").strip().lower() or "market")
if ENTRY_ORDER_TYPE not in _ENTRY_ORDER_TYPES:
    log.warning("ENTRY_ORDER_TYPE=%r not in %s; using market", ENTRY_ORDER_TYPE, _ENTRY_ORDER_TYPES)
    ENTRY_ORDER_TYPE = "market"
ENTRY_LIMIT_TTL_S = max(10, int(os.environ.get("ENTRY_LIMIT_TTL_S", "45") or 45))
_ENTRY_TERMINAL_STATUSES = ("canceled", "cancelled", "expired", "rejected")


def _option_tick(price: float) -> float:
    """Listed option price increment: $0.01 under $3, $0.05 at or above."""
    return 0.01 if price < 3.0 else 0.05


def _limit_price_from_quote(quote: dict | None) -> float | None:
    """Quote mid rounded DOWN to the option tick (a buy limit below mid only
    makes the fill less likely, never invalid). None without a usable mid."""
    mid = _safe_float((quote or {}).get("mid"))
    if not mid or mid <= 0:
        return None
    tick = _option_tick(mid)
    px = int(mid / tick + 1e-9) * tick
    px = round(px, 2)
    return px if px > 0 else None


def _alpaca_submit_limit_order(option_symbol: str, qty: int, side: str, limit_price: float,
                               paper: bool = True) -> dict | None:
    body = {
        "symbol":         option_symbol,
        "qty":            str(qty),
        "side":           side,
        "type":           "limit",
        "limit_price":    f"{limit_price:.2f}",
        "time_in_force":  "day",
    }
    base, headers = _trading_api(paper)
    try:
        r = requests.post(f"{base}/v2/orders", headers=headers, json=body, timeout=15)
        if r.status_code >= 400:
            log.warning("Limit order rejected (%s, %s) for %s %s x%s @ %.2f: %s",
                        r.status_code, "paper" if paper else "LIVE",
                        option_symbol, side, qty, limit_price, r.text[:300])
            return None
        return r.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("Limit order submit failed for %s: %s", option_symbol, exc)
        return None


def _alpaca_cancel_order(order_id: str, paper: bool = True) -> bool:
    """DELETE the order. 204 = cancel accepted; 422 = already terminal
    (filled or cancelled meanwhile) — the caller re-reads the order either
    way, so both count as 'done'."""
    base, headers = _trading_api(paper)
    try:
        r = requests.delete(f"{base}/v2/orders/{order_id}", headers=headers, timeout=10)
        if r.status_code in (200, 204, 422):
            return True
        log.warning("Cancel rejected (%s) for %s: %s", r.status_code, order_id, r.text[:200])
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("Cancel failed for %s: %s", order_id, exc)
        return False


def _is_terminal_entry(row: dict) -> bool:
    """An entry whose order died without a position (cancelled / expired /
    rejected). Never 'open': the sweeps and the sampler skip it, so a
    cancelled limit can't become a 404 re-close or a phantom exit row."""
    return (row.get("alpaca_status") or "").lower() in _ENTRY_TERMINAL_STATUSES


def _limit_entry_decision(row: dict, remote: dict | None, now: datetime, ttl_s: int) -> str:
    """Pure. What to do with an unfilled limit entry this pass:
    'skip'     not a limit_mid entry, or already filled / terminal on our row
    'unknown'  Alpaca unreadable — leave it alone, try next pass
    'filled'   filled on Alpaca — the reconcile pass records it
    'terminal' cancelled/expired on Alpaca without us — mark it
    'wait'     younger than the TTL
    'partial'  past TTL, some contracts filled — cancel the rest, keep those
    'cancel'   past TTL, nothing filled — cancel"""
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
    status = (row.get("alpaca_status") or "").lower()
    if raw.get("entry_order_type") != "limit_mid" or status == "filled" or _is_terminal_entry(row):
        return "skip"
    ts = _parse_signal_ts(row.get("submitted_at"))
    if ts is None:
        return "skip"
    if remote is None:
        return "unknown"
    rstatus = (remote.get("status") or "").lower()
    if rstatus == "filled":
        return "filled"
    if rstatus in _ENTRY_TERMINAL_STATUSES:
        return "terminal"
    if (now - ts).total_seconds() < ttl_s:
        return "wait"
    return "partial" if (_safe_float(remote.get("filled_qty")) or 0) > 0 else "cancel"


def _fetch_unfilled_limit_entries(hours_back: int = 2) -> list[dict]:
    """Slim read of recent entries that are not filled yet (full `raw` is
    fetched per row only when we act on it)."""
    if _supabase_client is None:
        return []
    since = (datetime.now(timezone.utc) - timedelta(hours=hours_back)).isoformat()
    try:
        rows = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE)
            .select("id,alpaca_order_id,alpaca_status,qty,paper,option_symbol,submitted_at,"
                    "entry_order_type:raw->entry_order_type")
            .eq("role", "entry")
            .gte("submitted_at", since)
            .neq("alpaca_status", "filled")
            .order("submitted_at", desc=False)
        ))
    except Exception as exc:  # noqa: BLE001
        log.warning("Unfilled-limit query failed: %s", exc)
        return []
    out = []
    for r in rows:
        if r.get("entry_order_type") == "limit_mid" and not _is_terminal_entry(r):
            r["raw"] = {"entry_order_type": "limit_mid"}
            out.append(r)
    return out


def _sweep_unfilled_limit_entries() -> int:
    """Cancel limit_mid entries still unfilled past ENTRY_LIMIT_TTL_S; keep
    partial fills as the position. Returns the number cancelled outright.
    Inert unless ENTRY_ORDER_TYPE=limit_mid (no query otherwise)."""
    if ENTRY_ORDER_TYPE != "limit_mid":
        return 0
    if not ALPACA_TRADING_ENABLED or not _alpaca_enabled() or _supabase_client is None:
        return 0
    now = datetime.now(timezone.utc)
    n_cancelled = 0
    for slim in _fetch_unfilled_limit_entries():
        order_id = slim.get("alpaca_order_id")
        if not order_id:
            continue
        paper = bool(slim.get("paper", True))
        remote = _alpaca_get_order(order_id, paper=paper)
        decision = _limit_entry_decision(slim, remote, now, ENTRY_LIMIT_TTL_S)
        if decision in ("skip", "wait", "unknown", "filled"):
            continue
        if decision in ("cancel", "partial"):
            if not _alpaca_cancel_order(order_id, paper=paper):
                continue
            remote = _alpaca_get_order(order_id, paper=paper) or remote
            if (remote.get("status") or "").lower() == "filled":
                continue        # filled in the race; reconcile records it
        # Act on the FULL row so raw annotations are merged, not clobbered.
        try:
            full = (_supabase_client.table(_PURGATORY_ORDERS_TABLE)
                    .select("*").eq("id", slim["id"]).limit(1).execute().data or [None])[0]
        except Exception as exc:  # noqa: BLE001
            log.warning("Unfilled-limit row read failed for %s: %s", slim.get("id"), exc)
            continue
        if not full:
            continue
        raw = dict(full.get("raw") or {})
        filled_qty = int(_safe_float(remote.get("filled_qty")) or 0)
        quote = _quote_snapshot(full.get("option_symbol")) if full.get("option_symbol") else None
        raw.update({k: v for k, v in remote.items() if k != "raw"})
        raw["entry_cancelled"] = {
            "at": _now_iso(), "decision": decision,
            "requested_qty": full.get("qty"), "filled_qty": filled_qty,
            "limit_price": raw.get("limit_price"), "quote_at_cancel": quote,
        }
        update: dict[str, Any] = {"raw": raw}
        if filled_qty > 0:
            fp = _safe_float(remote.get("filled_avg_price"))
            update.update({"alpaca_status": "filled", "qty": filled_qty, "fill_price": fp,
                           "filled_at": remote.get("filled_at"),
                           "notional": (fp * filled_qty * 100) if fp else None})
        else:
            update["alpaca_status"] = "canceled"
        try:
            _sb_write(_PURGATORY_ORDERS_TABLE, "update", update).eq("id", full["id"]).execute()
            _rows_changed("orders")
        except Exception as exc:  # noqa: BLE001
            log.warning("Unfilled-limit update failed for %s: %s", full.get("id"), exc)
            continue
        if filled_qty > 0:
            log.info("Paper limit entry partial: %s kept %s of %s", full.get("option_symbol"), filled_qty, full.get("qty"))
            continue
        full["raw"] = raw
        _start_hold_study_tracking(full, _safe_float(raw.get("limit_price")))
        n_cancelled += 1
        log.info("Paper limit entry cancelled after TTL: %s %s @ %s (mid now %s)",
                 full.get("signal_ticker"), full.get("option_symbol"), raw.get("limit_price"),
                 (quote or {}).get("mid"))
    return n_cancelled


def _entry_study_aggregate(entries: list[dict], trades: list[dict],
                           hold_minutes: int, tolerance_s: int) -> dict[str, Any]:
    """Pure. Per (order type, account): entries placed / filled / cancelled /
    partial, fill rate, and from the matched trades: realized, at-mid, drag,
    drag per trade. For cancelled entries: hypothetical 15-min P&L had we
    paid the limit price, from the hold-study path (sample nearest
    entry+hold within tolerance), to compare with filled entries' at-mid."""
    key_of = lambda e: (e.get("strategy") or "purgatory", e.get("signal_ticker"),
                        e.get("signal_direction"), e.get("signal_bar_time"), bool(e.get("paper", True)))
    type_of = {key_of(e): ((e.get("raw") or {}).get("entry_order_type") if isinstance(e.get("raw"), dict)
                           else e.get("entry_order_type")) or "market" for e in entries}
    groups: dict[tuple, dict] = {}

    def g(otype: str, acct: str) -> dict:
        return groups.setdefault((otype, acct), {
            "order_type": otype, "account": acct, "entries": 0, "filled": 0, "cancelled": 0, "partial": 0,
            "trades": 0, "realized": 0.0, "at_mid": 0.0, "quoted_trades": 0,
            "missed": 0, "missed_with_path": 0, "missed_hypothetical_at_mid": 0.0,
        })

    for e in entries:
        otype = type_of[key_of(e)]
        acct = "paper" if bool(e.get("paper", True)) else "live"
        row = g(otype, acct)
        row["entries"] += 1
        raw = e.get("raw") if isinstance(e.get("raw"), dict) else {}
        cancelled = raw.get("entry_cancelled") or e.get("entry_cancelled")
        status = (e.get("alpaca_status") or "").lower()
        if cancelled and (cancelled.get("filled_qty") or 0) > 0:
            row["partial"] += 1
            row["filled"] += 1
        elif status == "filled" or _safe_float(e.get("fill_price")) is not None:
            row["filled"] += 1
        elif status in _ENTRY_TERMINAL_STATUSES:
            row["cancelled"] += 1
            row["missed"] += 1
            hs = raw.get("hold_study") or e.get("hold_study") or {}
            limit_px = _safe_float((cancelled or {}).get("limit_price")) or _safe_float(raw.get("limit_price")) or _safe_float(e.get("limit_price"))
            ts = _parse_signal_ts(e.get("submitted_at"))
            if limit_px and ts is not None and isinstance(hs, dict):
                target = ts + timedelta(minutes=hold_minutes)
                best, best_dt = None, None
                for smp in hs.get("samples") or []:
                    st = _parse_signal_ts(smp.get("t"))
                    mid = _safe_float(smp.get("mid"))
                    if st is None or mid is None:
                        continue
                    dt = abs((st - target).total_seconds())
                    if dt <= tolerance_s and (best_dt is None or dt < best_dt):
                        best, best_dt = mid, dt
                if best is not None:
                    qty = int(e.get("qty") or 1)
                    row["missed_with_path"] += 1
                    row["missed_hypothetical_at_mid"] += (best - limit_px) * qty * 100

    for t in trades:
        k = (t.get("strategy") or "purgatory", t.get("ticker"), t.get("direction"), t.get("bar_time"),
             t.get("account") != "live")
        otype = type_of.get(k, "market")
        row = g(otype, t.get("account") or "paper")
        row["trades"] += 1
        row["realized"] += float(t.get("pnl") or 0)
        if t.get("pnl_at_mid") is not None:
            row["quoted_trades"] += 1
            row["at_mid"] += float(t["pnl_at_mid"])

    out = []
    for row in groups.values():
        n_e, n_t, n_q, n_m = row["entries"], row["trades"], row["quoted_trades"], row["missed_with_path"]
        row["fill_rate_pct"] = round(100.0 * row["filled"] / n_e, 1) if n_e else None
        row["drag"] = round(row["realized"] - row["at_mid"], 2) if n_q else None
        row["drag_per_trade"] = round((row["realized"] - row["at_mid"]) / n_q, 2) if n_q else None
        row["at_mid_per_trade"] = round(row["at_mid"] / n_q, 2) if n_q else None
        row["missed_hypothetical_per_entry"] = round(row["missed_hypothetical_at_mid"] / n_m, 2) if n_m else None
        row["realized"] = round(row["realized"], 2)
        row["at_mid"] = round(row["at_mid"], 2)
        row["missed_hypothetical_at_mid"] = round(row["missed_hypothetical_at_mid"], 2)
        out.append(row)
    out.sort(key=lambda r: (r["account"], r["order_type"]))
    return {"groups": out}


def _maybe_place_trade_for_signal(signal: dict[str, Any]) -> dict | None:
    """Enter position(s) for this signal. The primary (paper) account trades
    every STRATEGIES_TRADING signal for data collection; the live account
    additionally trades pairs in LIVE_TRADING_PAIRS. No-op if trading is
    off or Alpaca isn't configured. Returns the primary order on success."""
    if not ALPACA_TRADING_ENABLED:
        return None
    if not _alpaca_enabled():
        log.info("Trading enabled but Alpaca keys missing; skipping entry.")
        return None
    strategy = signal.get("strategy", "purgatory")
    if strategy not in STRATEGIES_TRADING:
        return None   # signals-only strategy — validate before promoting

    ticker = signal["ticker"]
    direction = signal["signal"]     # 'call' | 'put'
    # Paper and live are gated separately. Puts are off by default; the
    # three paper exceptions (orb_ntz puts, vwap_reclaim ORCL puts,
    # purgatory SPCX puts) never open a live leg. AAPL calls are halted
    # on both accounts.
    paper_ok = _paper_direction_allowed(strategy, ticker, direction)
    live_ok = _live_direction_allowed(strategy, ticker, direction)
    if ALPACA_PAPER:
        if not paper_ok and not live_ok:
            return None
    elif not live_ok:
        return None
    spot = float(signal["price"])

    contract = _select_option_contract(ticker, spot, direction)
    if not contract:
        log.info("No option contract available for %s %s @ %s", ticker, direction, spot)
        return None

    quote = _quote_snapshot(contract["symbol"])
    spread = (quote or {}).get("spread_pct")
    if (ALPACA_TRADING_MAX_SPREAD_PCT > 0 and spread is not None
            and spread > ALPACA_TRADING_MAX_SPREAD_PCT):
        log.info("Entry skipped for %s %s: option spread %.1f%% > %.1f%% cap (%s bid %.2f / ask %.2f)",
                 ticker, direction, spread, ALPACA_TRADING_MAX_SPREAD_PCT,
                 contract["symbol"], quote["bid"], quote["ask"])
        return None

    # Size only against a live quote. The prior-close fallback sized two
    # 2026-10-14 puts at 15 lots against a stale $0.33 close that filled at
    # $1.92 / $2.92 ($2,880 / $4,380 debits on a $500 book). Unknown premium
    # now means one contract, and a one-lot debit above the cap is skipped.
    premium = (quote or {}).get("mid")
    if premium and premium > 0 and premium * 100 > PAPER_MAX_TRADE_USD:
        log.info("Entry skipped for %s %s: one contract costs $%.0f > $%.0f cap (%s)",
                 ticker, direction, premium * 100, PAPER_MAX_TRADE_USD, contract["symbol"])
        return None

    def _enter(paper: bool, notional: float) -> dict | None:
        qty = _size_contracts(premium, notional, PAPER_MAX_TRADE_USD)
        # Limit-at-mid is a PAPER experiment: live money always crosses the
        # spread with a market order, whatever ENTRY_ORDER_TYPE says.
        limit_px = _limit_price_from_quote(quote) if (paper and ENTRY_ORDER_TYPE == "limit_mid") else None
        if limit_px:
            order = _alpaca_submit_limit_order(contract["symbol"], qty, "buy", limit_px, paper=paper)
        else:
            order = _alpaca_submit_market_order(contract["symbol"], qty, "buy", paper=paper)
        if not order:
            return None
        raw_extra: dict[str, Any] = {"entry_order_type": "limit_mid" if limit_px else "market"}
        if limit_px:
            raw_extra["limit_price"] = limit_px
            raw_extra["entry_ttl_s"] = ENTRY_LIMIT_TTL_S
        if quote:
            raw_extra["quote_at_submit"] = quote
        _persist_order_row({
            "strategy":          strategy,
            "signal_ticker":     ticker,
            "signal_direction":  direction,
            "signal_bar_time":   signal["bar_time"],
            "option_symbol":     contract["symbol"],
            "option_strike":     _safe_float(contract.get("strike_price")),
            "option_expiration": contract.get("expiration_date"),
            "option_type":       direction,
            "underlying_price":  spot,
            "side":              "buy",
            "role":              "entry",
            "qty":               qty,
            "alpaca_order_id":   order.get("id"),
            "alpaca_status":     order.get("status"),
            "submitted_at":      _now_iso(),
            "paper":             paper,
            "raw":               {**order, **raw_extra},
        })
        log.info("%s ENTRY (%s%s): %s %s %s x%s (order %s)",
                 "Paper" if paper else "LIVE", raw_extra["entry_order_type"],
                 f" @ {limit_px:.2f}" if limit_px else "", ticker, direction,
                 contract["symbol"], qty, order.get("id"))
        return order

    # Primary leg — tagged with the primary account's actual mode, so the
    # legacy ALPACA_PAPER=0 single-account setup keeps working unchanged.
    # When the primary account is paper, a direction the paper gate rejected
    # (a put that isn't one of the three exceptions) does not get an order
    # even if a live pair would.
    order = None
    if (not ALPACA_PAPER and live_ok) or (ALPACA_PAPER and paper_ok):
        order = _enter(paper=ALPACA_PAPER, notional=ALPACA_TRADING_NOTIONAL_USD)

    # Live leg — additive, only when the primary is paper (never double-fire
    # a live account) and this exact pair has been promoted to real money.
    # live_ok is false for the paper-only put exceptions and for halted pairs.
    if (ALPACA_PAPER and live_ok and _live_trading_enabled()
            and (strategy, ticker, direction) in LIVE_TRADING_PAIRS):
        halt = _live_halt_status()
        win_ok, win_why = _live_window_allows(strategy, ticker, direction, signal.get("bar_time"))
        if halt.get("halted"):
            log.warning("LIVE HALTED (%s) — skipping live entry for %s %s",
                        halt.get("reason"), ticker, direction)
            _notify_live_halt_once(halt)
        elif not win_ok:
            # Expected by design several times a day for a windowed pair —
            # log only, no Slack. The paper leg above already took it.
            log.info("LIVE skip (%s %s): %s", ticker, direction, win_why)
        elif not premium or premium <= 0:
            # Real money never trades at an unknown price; the paper leg
            # above already took the signal, so nothing is lost analytically.
            log.info("LIVE skip (%s %s): no usable premium to size against", ticker, direction)
            _post_slack_text(f"⚠️ *LIVE SKIP* — {ticker} {direction.upper()}: no usable "
                             f"quote to size against. Paper leg still trades.")
        elif _has_open_live_entry(contract["symbol"]):
            # No stacking: a second live position in the same contract can't
            # be exited separately (close-by-symbol sells both) and doubles
            # the intended per-trade risk. The 8/19 back-to-back TSLA calls
            # briefly held ~$775 of premium against a $500/trade budget.
            log.info("LIVE skip (%s %s): already holding an open live position in %s",
                     ticker, direction, contract["symbol"])
            _post_slack_text(f"⚠️ *LIVE SKIP* — {ticker} {direction.upper()}: already holding "
                             f"an open live position in {contract['symbol']} (no stacking). "
                             f"Paper leg still trades.")
        else:
            est_qty = max(1, int(ALPACA_LIVE_NOTIONAL_USD / (premium * 100)))
            est_cost = est_qty * premium * 100
            if ALPACA_LIVE_MAX_TRADE_USD > 0 and est_cost > ALPACA_LIVE_MAX_TRADE_USD:
                log.info("LIVE skip (%s %s): est cost $%.0f > $%.0f cap",
                         ticker, direction, est_cost, ALPACA_LIVE_MAX_TRADE_USD)
                _post_slack_text(f"⚠️ *LIVE SKIP* — {ticker} {direction.upper()}: one contract "
                                 f"≈ ${premium * 100:.0f}, over the ${ALPACA_LIVE_MAX_TRADE_USD:.0f} "
                                 f"live cap (ALPACA_LIVE_MAX_TRADE_USD). Paper leg still trades.")
            else:
                live_order = _enter(paper=False, notional=ALPACA_LIVE_NOTIONAL_USD)
                if live_order:
                    _post_slack_text(
                        f"💵 *LIVE ENTRY* — {ticker} {direction.upper()} "
                        f"({contract['symbol']}) x{est_qty}, ~${est_cost:.0f}. "
                        f"Exit in {ALPACA_TRADING_HOLD_MINUTES} min or at -{ALPACA_TRADING_STOP_LOSS_PCT:.0f}% stop.")
    return order


def _safe_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


_SWEEP_LOOKBACK_DAYS = 3     # an entry older than this with no exit is dead, not open
_OPEN_ENTRY_KEY_COLS = "id,strategy,signal_ticker,signal_direction,signal_bar_time,paper,alpaca_status"


def _fetch_open_entries_for_sweep(min_age_minutes: int) -> list[dict]:
    """Entries older than `min_age_minutes` (and younger than
    _SWEEP_LOOKBACK_DAYS) that don't yet have a matching exit row.

    Both reads are PAGED and bounded. Until 2026-10-16 the exits read was a
    bare select capped at PostgREST's 1000 rows: once the orders table held
    >1000 exits (the afternoon of 10/15, after paper widened to three
    strategies) recent exits fell off the end, every recently closed entry
    looked open, and each scan re-"closed" ~175 positions (Alpaca 404 →
    synthetic exit rows), ran ~3 min and got the cron job disabled."""
    if _supabase_client is None:
        return []
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=min_age_minutes)).isoformat()
    since = (now - timedelta(days=_SWEEP_LOOKBACK_DAYS)).isoformat()
    try:
        # Slim first: only the columns that decide "open". Until 2026-12-27
        # this was select("*") — every entry of the last three days with
        # its whole `raw`, twice a scan pass, half of the app's egress —
        # although all but the handful still open were thrown away below.
        entries = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE)
            .select(_OPEN_ENTRY_KEY_COLS)
            .eq("role", "entry")
            .gte("submitted_at", since)
            .lt("submitted_at", cutoff)
            .order("submitted_at", desc=False)
        ))
        if not entries:
            return []
        exit_rows = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE)
            .select("strategy,signal_ticker,signal_direction,signal_bar_time,paper")
            .eq("role", "exit")
            .gte("submitted_at", since)
            .order("submitted_at", desc=False)
        ))
        # paper joins the key: the live and paper legs of one signal are
        # separate positions and must open/close independently.
        closed = {
            (r.get("strategy") or "purgatory", r["signal_ticker"], r["signal_direction"],
             r["signal_bar_time"], bool(r.get("paper", True)))
            for r in exit_rows
        }
        open_ids = [
            e["id"] for e in entries
            if not _is_terminal_entry(e)       # cancelled limit entries never held a position
            and (e.get("strategy") or "purgatory", e["signal_ticker"], e["signal_direction"],
                 e["signal_bar_time"], bool(e.get("paper", True))) not in closed
        ]
        if not open_ids:
            return []
        # Full rows (the sweeps read and rewrite `raw`) for the open ones
        # only, in the same oldest-first order as before. The terminal
        # check is repeated on the fresh row: a limit entry cancelled
        # between the two reads must not come back as open.
        try:
            full = _order_rows_by_id(open_ids, "*")
        except Exception as exc:  # noqa: BLE001
            # Never worse than before: if the by-id read fails, do the old
            # full read once and keep the same ids. (If that fails too, the
            # handler below returns [] exactly as a failed read always has.)
            log.warning("Open-entry row read by id failed (%s); using the full read this pass", exc)
            want = set(open_ids)
            full = [e for e in _page_all(lambda: (
                _supabase_client.table(_PURGATORY_ORDERS_TABLE)
                .select("*")
                .eq("role", "entry")
                .gte("submitted_at", since)
                .lt("submitted_at", cutoff)
                .order("submitted_at", desc=False)
            )) if e.get("id") in want]
        return [e for e in full if not _is_terminal_entry(e)]
    except Exception as exc:  # noqa: BLE001
        log.warning("Sweep query failed: %s", exc)
        return []


def _select_synthetic_exit_ids(exit_rows: list[dict]) -> list:
    """Pure. Given exit rows (id, key fields, paper, alpaca_status,
    fill_price, submitted_at), return ids of the duplicate exits written by
    the re-close loop: for each (strategy, ticker, direction, bar_time,
    paper) keep ONE row — the earliest with a fill_price, else the earliest
    — and mark every other row whose alpaca_status is 'no_position'."""
    groups: dict[tuple, list[dict]] = {}
    for r in exit_rows:
        k = (r.get("strategy") or "purgatory", r.get("signal_ticker"), r.get("signal_direction"),
             r.get("signal_bar_time"), bool(r.get("paper", True)))
        groups.setdefault(k, []).append(r)
    doomed: list = []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows = sorted(rows, key=lambda r: str(r.get("submitted_at") or ""))
        keep = next((r for r in rows if r.get("fill_price") is not None), rows[0])
        for r in rows:
            if r is keep:
                continue
            if (r.get("alpaca_status") or "").lower() == "no_position":
                doomed.append(r.get("id"))
    return [d for d in doomed if d is not None]


@app.post("/purgatory/admin/prune-synthetic-exits")
def purgatory_prune_synthetic_exits(request: Request, days: int = 7, dry_run: int = 1):
    """Delete the duplicate 'no_position' exit rows left by the 10/15–16
    re-close loop. Token-gated (X-Signal-Token). dry_run=1 (default) only
    counts; dry_run=0 deletes in batches of 100."""
    if not EXTERNAL_SIGNAL_TOKEN:
        raise HTTPException(503, "Admin endpoints disabled: set EXTERNAL_SIGNAL_TOKEN.")
    supplied = request.headers.get("X-Signal-Token", "")
    if not hmac.compare_digest(supplied, EXTERNAL_SIGNAL_TOKEN):
        raise HTTPException(401, "Bad or missing X-Signal-Token header.")
    if _supabase_client is None:
        raise HTTPException(503, "Requires Supabase.")
    days = max(1, min(int(days), 60))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        rows = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE)
            .select("id,strategy,signal_ticker,signal_direction,signal_bar_time,paper,alpaca_status,fill_price,submitted_at")
            .eq("role", "exit")
            .gte("submitted_at", since)
            .order("submitted_at", desc=False)
        ))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Query failed: {exc}") from exc
    doomed = _select_synthetic_exit_ids(rows)
    deleted = 0
    if not dry_run:
        for k in range(0, len(doomed), 100):
            batch = doomed[k:k + 100]
            try:
                _supabase_client.table(_PURGATORY_ORDERS_TABLE).delete().in_("id", batch).execute()
                deleted += len(batch)
            except Exception as exc:  # noqa: BLE001
                log.warning("Prune batch failed: %s", exc)
                break
        _orders_mirror_reset()             # deleted rows may sit in the kept (old) part
        _rows_changed("orders")
    return {"days": days, "exit_rows_scanned": len(rows), "synthetic": len(doomed),
            "dry_run": bool(dry_run), "deleted": deleted, "ts": _now_iso()}


def _persist_exit_row(entry: dict, result: dict, raw: dict) -> None:
    """Write the standard exit row for `entry` closed by Alpaca order
    `result`. Shared by the hold sweep, the stop-loss sweep, and sibling
    attribution."""
    _persist_order_row({
        "strategy":          entry.get("strategy") or "purgatory",
        "signal_ticker":     entry["signal_ticker"],
        "signal_direction":  entry["signal_direction"],
        "signal_bar_time":   entry["signal_bar_time"],
        "option_symbol":     entry.get("option_symbol"),
        "option_strike":     entry.get("option_strike"),
        "option_expiration": entry.get("option_expiration"),
        "option_type":       entry.get("option_type"),
        "side":              "sell",
        "role":              "exit",
        "qty":               int(entry.get("qty") or 1),
        "alpaca_order_id":   result.get("id"),
        "alpaca_status":     result.get("status", "accepted"),
        "submitted_at":      _now_iso(),
        "paper":             bool(entry.get("paper", True)),
        "raw":               raw,
    })


def _attribute_sibling_exits(entry: dict, all_open: list[dict], result: dict,
                             quote: dict | None, exit_reason: str) -> set:
    """Alpaca's close-position call liquidates EVERY contract of the symbol
    in that account — including contracts belonging to OTHER open entries
    (two same-pair signals minutes apart pick the same ATM contract, as the
    8/19 live TSLA calls did). Write exit rows for those sibling entries
    too, pointed at the same close order, so the fill reconciler prices
    them from the sell that actually included them. Without this the
    sibling's books never close and its P&L silently disappears.

    Returns the sibling row ids handled (so the caller's loop skips them)."""
    opt = entry.get("option_symbol")
    paper = bool(entry.get("paper", True))
    handled: set = set()
    for sib in all_open:
        if sib is entry or sib.get("id") == entry.get("id"):
            continue
        if sib.get("option_symbol") != opt or bool(sib.get("paper", True)) != paper:
            continue
        raw = {"exit_reason": exit_reason, "attributed": True, **result}
        if quote:
            raw["quote_at_submit"] = quote
        _persist_exit_row(sib, result, raw)
        handled.add(sib.get("id"))
        log.info("%s EXIT (attributed): %s %s %s x%s closed by the same order %s",
                 "Paper" if paper else "LIVE", sib["signal_ticker"],
                 sib["signal_direction"], opt, sib.get("qty") or 1, result.get("id"))
    return handled


def _has_open_live_entry(option_symbol: str) -> bool:
    """True when the live account already holds an open entry in this
    contract. Used to refuse stacking a second live position onto the same
    symbol — the close-by-symbol exit can't separate them, and the combined
    premium can silently exceed the per-trade risk budget."""
    try:
        return any(e.get("option_symbol") == option_symbol and not bool(e.get("paper", True))
                   for e in _fetch_open_entries_for_sweep(0))
    except Exception:  # noqa: BLE001
        return False


def _hold_minutes_for_entry(entry: dict) -> int:
    """Hold timer for one open position. Live positions and post-cutoff
    paper get the standard hold; paper legs entered before the morning
    cutoff (ET) run the extended-hold experiment. Any parsing doubt falls
    back to the standard hold — the experiment must never lengthen a hold
    by accident."""
    if PAPER_MORNING_HOLD_MINUTES <= ALPACA_TRADING_HOLD_MINUTES:
        return ALPACA_TRADING_HOLD_MINUTES
    if not bool(entry.get("paper", True)):
        return ALPACA_TRADING_HOLD_MINUTES
    ts = _parse_signal_ts(entry.get("submitted_at"))
    if ts is None:
        return ALPACA_TRADING_HOLD_MINUTES
    try:
        et = pd.Timestamp(ts).tz_convert("America/New_York")
    except Exception:  # noqa: BLE001
        return ALPACA_TRADING_HOLD_MINUTES
    if et.hour * 60 + et.minute < _PAPER_MORNING_HOLD_CUTOFF_MIN:
        return PAPER_MORNING_HOLD_MINUTES
    return ALPACA_TRADING_HOLD_MINUTES


def _sweep_pending_positions() -> int:
    """Close every entry older than its hold timer (standard hold, or the
    extended paper-morning hold — see _hold_minutes_for_entry). Idempotent —
    404 from Alpaca (no position) still writes an exit row so we don't retry."""
    if not ALPACA_TRADING_ENABLED or not _alpaca_enabled():
        return 0

    all_open = _fetch_open_entries_for_sweep(0)
    now = datetime.now(timezone.utc)
    stale = []
    for e in all_open:
        ts = _parse_signal_ts(e.get("submitted_at"))
        # Unparseable submitted_at closes immediately — same fail-closed
        # behavior as the old string-compare cutoff.
        if ts is None or now - ts >= timedelta(minutes=_hold_minutes_for_entry(e)):
            stale.append(e)
    n_closed = 0
    handled: set = set()
    for entry in stale:
        if entry.get("id") in handled:
            continue   # already closed this pass as a sibling of another entry
        opt = entry.get("option_symbol")
        qty = entry.get("qty") or 1
        if not opt:
            continue
        paper = bool(entry.get("paper", True))

        # A resting broker stop would otherwise sell the same contracts
        # when the hold-timer market close lands.
        _cancel_broker_stop(entry)
        quote = _quote_snapshot(opt)
        result = _alpaca_close_position(opt, paper=paper, qty=int(qty))
        if not result:
            continue

        status = result.get("status", "accepted")
        raw = {"exit_reason": "hold", **result}
        if quote:
            raw["quote_at_submit"] = quote
        _persist_exit_row(entry, result, raw)
        if quote:
            _append_quote_sample(entry, quote)       # the hold-exit quote is the 15-min sample
        _start_hold_study_tracking(entry, _safe_float(entry.get("fill_price")))
        n_closed += 1
        log.info("%s EXIT: %s %s %s x%s (status %s)",
                 "Paper" if paper else "LIVE",
                 entry["signal_ticker"], entry["signal_direction"], opt, qty, status)
        # status "no_position" is the synthetic 404 marker — the position was
        # already gone, this pass only wrote the idempotency exit row. Nothing
        # actually closed, so there is nothing to announce or attribute.
        if status != "no_position":
            handled |= _attribute_sibling_exits(entry, all_open, result, quote, "hold")
            if not paper:
                _post_slack_text(f"💵 *LIVE EXIT* (hold timer) — {entry['signal_ticker']} "
                                 f"{entry['signal_direction'].upper()} ({opt}) closed.")
    return n_closed


def _latest_underlying_closes(tickers: set[str]) -> dict[str, float]:
    """Most recent 1-min close per ticker, for the stop-loss fallback."""
    if not tickers:
        return {}
    try:
        bars = _fetch_alpaca_bars(sorted(tickers), timeframe="1Min", lookback_hours=1)
    except Exception as exc:  # noqa: BLE001
        log.warning("Underlying close fetch failed for stop fallback: %s", exc)
        return {}
    out: dict[str, float] = {}
    for t, rows in bars.items():
        if rows:
            try:
                out[t] = float(rows[-1]["c"])
            except (KeyError, TypeError, ValueError):
                continue
    return out


def _estimate_stop_loss_from_underlying(entry: dict[str, Any],
                                        und_closes: dict[str, float]) -> tuple[float, float] | None:
    """Estimate the current premium loss % from the underlying's move since
    entry, for when the options-quote endpoint returns nothing (common on
    paper accounts). ATM delta ≈ 0.5, so premium leverage ≈ 0.5 * S / P.
    Returns (loss_pct, estimated_mid) or None if inputs are missing."""
    fill = _safe_float(entry.get("fill_price"))
    und0 = _safe_float(entry.get("underlying_price"))
    und1 = und_closes.get(entry.get("signal_ticker"))
    if not (fill and fill > 0 and und0 and und0 > 0 and und1 and und1 > 0):
        return None
    move_pct = (und1 - und0) / und0 * 100.0
    fav = move_pct if entry.get("signal_direction") == "call" else -move_pct
    leverage = 0.5 * und0 / fill
    loss_pct = -fav * leverage           # positive = losing
    est_mid = fill * (1 - loss_pct / 100.0)
    return loss_pct, est_mid


# ---------------------------------------------------------------------------
# Stop-rule study (shadow-tracked, no behaviour change)
#
# The 9/21 sweep found stop exits were the paper book's largest drain
# (98 stops = −$13.8k vs 412 hold exits = +$14.9k) but fills alone can't say
# what a wider/tighter/no stop WOULD have done — a stopped option's price
# after the stop is never observed. So: every scan pass already quotes every
# open position for the stop check; we now keep those quotes on the entry
# row (raw.quote_path). When a position is stopped we keep quoting the
# contract until its original hold deadline (raw.shadow.samples) and record
# the mid it would have been sold at (raw.shadow.hold_mid). Any threshold
# can then be replayed on the real path. Samples are one per scan (~4 min),
# so tighter thresholds are evaluated on a coarse path — stated in the
# endpoint output. Live trading behaviour is untouched.
# ---------------------------------------------------------------------------
_QUOTE_PATH_CAP = 45          # samples kept per entry per key (1-min cron: a 30-min window is ~30). Samples are {t, mid} only since 10/16 — bid/ask doubled raw size and no reader used them.
_STOP_STUDY_THRESHOLDS: list[float | None] = [10, 15, 20, 25, 30, 40, 50, None]

# ---- Hold-length study (shadow-tracked, no behaviour change) --------------
# Added 2026-10-13. The hold is one fixed knob (ALPACA_TRADING_HOLD_MINUTES)
# and the only evidence about longer holds is the reverted 8/31 paper
# experiment plus underlying moves — never the option itself. So: after ANY
# exit (hold or stop) keep quoting the contract until entry + HOLD_STUDY_MINUTES
# (raw.hold_study.samples). The replay then prices exits at 15/20/25/30 min
# on the same real quote path, with the current stop applied along it, so
# every hold is judged on the same trade set. Live trading is untouched.
HOLD_STUDY_MINUTES = int(os.environ.get("HOLD_STUDY_MINUTES", "30"))
_HOLD_STUDY_HOLDS: list[int] = [15, 20, 25, 30]
_HOLD_STUDY_TOLERANCE_S = 300      # a sample within ±5 min of the target counts as "the exit"


def _start_hold_study_tracking(entry: dict, fill: float | None) -> None:
    """Mark a just-closed entry so the sampler keeps quoting its contract
    until entry + HOLD_STUDY_MINUTES. No-op if that moment has passed or
    the row is already tracked."""
    if _supabase_client is None or not entry.get("id") or HOLD_STUDY_MINUTES <= 0:
        return
    try:
        ts = _parse_signal_ts(entry.get("submitted_at"))
        if ts is None:
            return
        until = ts + timedelta(minutes=HOLD_STUDY_MINUTES)
        if datetime.now(timezone.utc) >= until:
            return
        raw = dict(entry.get("raw") or {})
        if isinstance(raw.get("hold_study"), dict):
            return
        raw["hold_study"] = {"until": until.isoformat(), "started_at": _now_iso(),
                             "entry_fill": fill, "samples": [], "done": False}
        entry["raw"] = raw
        _sb_write(_PURGATORY_ORDERS_TABLE, "update", {"raw": raw}).eq("id", entry["id"]).execute()
    except Exception as exc:  # noqa: BLE001
        log.debug("hold-study start failed for %s: %s", entry.get("id"), exc)


def _evaluate_hold_rules(trades: list[dict], holds: list[int] | None = None,
                         stop_pct: float | None = None,
                         tolerance_s: int = _HOLD_STUDY_TOLERANCE_S) -> dict[str, Any]:
    """Pure. Each trade: {fill, qty, entry_t, path: [{t, mid}]}. For each hold
    H the exit mid is the sample nearest entry+H (within tolerance); any
    earlier sample sitting >= stop_pct below the fill stops the trade at
    that mid first. A trade counts only when EVERY hold has an exit sample,
    so all rows are scored on the same trades. P&L is mid-to-mid."""
    holds = list(_HOLD_STUDY_HOLDS if holds is None else holds)
    stop_pct = ALPACA_TRADING_STOP_LOSS_PCT if stop_pct is None else stop_pct
    prepared = []
    for t in trades:
        fill = _safe_float(t.get("fill"))
        t0 = _parse_signal_ts(t.get("entry_t"))
        if not fill or fill <= 0 or t0 is None:
            continue
        samples: list[tuple[float, float]] = []
        for smp in (t.get("path") or []):
            ts = _parse_signal_ts(smp.get("t")); mid = _safe_float(smp.get("mid"))
            if ts is None or mid is None:
                continue
            samples.append(((ts - t0).total_seconds(), mid))
        samples.sort()
        exits: dict[int, tuple[float, float]] = {}
        for h in holds:
            target = h * 60
            cand = [x for x in samples if abs(x[0] - target) <= tolerance_s]
            if not cand:
                break
            exits[h] = min(cand, key=lambda x: abs(x[0] - target))
        if len(exits) != len(holds):
            continue
        prepared.append((fill, int(t.get("qty") or 1), samples, exits))
    rules = []
    for h in holds:
        total = 0.0; stopped = 0; per: list[float] = []
        for fill, qty, samples, exits in prepared:
            ex_off, ex_mid = exits[h]
            hit = None
            if stop_pct and stop_pct > 0:
                for off, mid in samples:
                    if off > ex_off:
                        break
                    if (fill - mid) / fill * 100.0 >= stop_pct:
                        hit = mid
                        break
            if hit is not None:
                stopped += 1
            pnl = ((hit if hit is not None else ex_mid) - fill) * 100 * qty
            total += pnl; per.append(round(pnl, 2))
        n = len(prepared); wins = sum(1 for v in per if v > 0)
        srt = sorted(per)
        rules.append({
            "hold_min": h, "label": f"{h} min", "n": n, "stopped": stopped,
            "pnl": round(total, 2), "avg": round(total / n, 2) if n else None,
            "median": srt[len(srt) // 2] if srt else None,
            "win_rate": round(wins / n, 3) if n else None,
            "worst": srt[0] if srt else None, "best": srt[-1] if srt else None,
        })
    return {"n_trades": len(trades), "n_usable": len(prepared), "stop_pct": stop_pct, "rules": rules}


def _push_sample(raw: dict | None, key: str, sample: dict, cap: int = _QUOTE_PATH_CAP) -> dict:
    """Pure: return a copy of `raw` with `sample` appended to raw[key] (capped)."""
    raw = dict(raw or {})
    path = list(raw.get(key) or [])
    path.append(sample)
    raw[key] = path[-cap:]
    return raw


def _hold_deadline_for_entry(entry: dict) -> datetime | None:
    ts = _parse_signal_ts(entry.get("submitted_at"))
    if ts is None:
        return None
    return ts + timedelta(minutes=_hold_minutes_for_entry(entry))


def _append_quote_sample(entry: dict, quote: dict) -> None:
    """Append one {t, mid, bid, ask} to the entry row's raw.quote_path."""
    if _supabase_client is None or not entry.get("id"):
        return
    try:
        sample = {"t": quote.get("at") or _now_iso(), "mid": quote.get("mid")}
        raw = _push_sample(entry.get("raw"), "quote_path", sample)
        if "hold_deadline" not in raw:
            dl = _hold_deadline_for_entry(entry)
            if dl is not None:
                raw["hold_deadline"] = dl.isoformat()
        entry["raw"] = raw   # keep the in-memory copy current for later steps this pass
        _sb_write(_PURGATORY_ORDERS_TABLE, "update", {"raw": raw}).eq("id", entry["id"]).execute()
    except Exception as exc:  # noqa: BLE001
        log.debug("quote_path append failed for %s: %s", entry.get("id"), exc)


def _start_shadow_tracking(entry: dict, fill: float, quote: dict | None) -> None:
    """Mark a just-stopped entry so the sampler keeps quoting its contract
    until the original hold deadline."""
    if _supabase_client is None or not entry.get("id"):
        return
    try:
        dl = _hold_deadline_for_entry(entry)
        if dl is None:
            return
        raw = dict(entry.get("raw") or {})
        raw["shadow"] = {"until": dl.isoformat(), "started_at": _now_iso(), "entry_fill": fill,
                         "stop_mid": (quote or {}).get("mid"), "samples": [], "done": False}
        entry["raw"] = raw
        _sb_write(_PURGATORY_ORDERS_TABLE, "update", {"raw": raw}).eq("id", entry["id"]).execute()
    except Exception as exc:  # noqa: BLE001
        log.debug("shadow start failed for %s: %s", entry.get("id"), exc)


_TRACKED_ENTRY_COLS = "id, option_symbol, qty, fill_price, raw"
_TRACKED_FLAG_COLS = ("id, option_symbol, "
                      "sh_done:raw->shadow->done, sh_until:raw->shadow->until, "
                      "hs_done:raw->hold_study->done, hs_until:raw->hold_study->until")
_tracked_flags_ok = True     # False once PostgREST rejects the nested-key select (legacy read from then on)


def _may_be_tracked(flag_row: dict) -> bool:
    """Pure. Could this entry still have an unfinished shadow / hold-study
    block? Deliberately generous — the caller re-checks the full row with
    the original rule. The only block this can miss is one with neither
    `done` nor `until`, which the sampler never changes (no `until`, no
    sample)."""
    for done, until in ((flag_row.get("sh_done"), flag_row.get("sh_until")),
                        (flag_row.get("hs_done"), flag_row.get("hs_until"))):
        if (done is not None or until is not None) and not done:
            return True
    return False


def _fetch_tracked_entries() -> list[dict]:
    """Entries of the last two days that may still be shadow / hold-study
    tracked, oldest first, with full `raw`. Two reads: the tracking flags
    of every recent entry (a few bytes a row), then `raw` for the tracked
    ones only — normally none to three rows. Until 2026-12-27 one read
    pulled `raw` for every entry of the last two days on every scan pass.
    Raises on a failed read (the caller skips the pass)."""
    global _tracked_flags_ok
    since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()

    def _recent(columns: str) -> list[dict]:
        return _page_all(lambda: (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE)
            .select(columns)
            .eq("role", "entry")
            .gte("submitted_at", since)
            .order("submitted_at", desc=False)
        ))

    if _tracked_flags_ok:
        try:
            flags = _recent(_TRACKED_FLAG_COLS)
        except Exception as exc:  # noqa: BLE001
            if not _looks_like_schema_rejection(exc):
                raise                      # transient: skip this pass, keep the slim path
            _tracked_flags_ok = False
            log.warning("Tracking-flag select rejected (%s); sampler falls back to the full read for this process", exc)
        else:
            ids = [r["id"] for r in flags if r.get("option_symbol") and _may_be_tracked(r)]
            if not ids:
                return []
            try:
                return _order_rows_by_id(ids, _TRACKED_ENTRY_COLS)
            except Exception as exc:  # noqa: BLE001
                log.warning("Tracked-entry row read by id failed (%s); using the full read this pass", exc)
    return _recent(_TRACKED_ENTRY_COLS)


def _sample_shadow_paths() -> int:
    """Quote every stopped-out entry still inside its hold deadline; when the
    deadline has passed, record the hold-time mid and finish. Returns rows
    touched. Never raises."""
    if _supabase_client is None or not _alpaca_enabled():
        return 0
    try:
        rows = _fetch_tracked_entries()
    except Exception as exc:  # noqa: BLE001
        log.warning("Shadow query failed: %s", exc)
        return 0
    now = datetime.now(timezone.utc)
    n = 0
    quotes: dict[str, dict | None] = {}        # one quote per contract per pass
    for e in rows:
        raw = e.get("raw") or {}
        sh = raw.get("shadow")
        hs = raw.get("hold_study")
        sh_active = isinstance(sh, dict) and not sh.get("done")
        hs_active = isinstance(hs, dict) and not hs.get("done")
        if not (sh_active or hs_active) or not e.get("option_symbol"):
            continue
        opt = e["option_symbol"]
        if opt not in quotes:
            quotes[opt] = _quote_snapshot(opt)
        q = quotes[opt]
        if not q or q.get("mid") is None:
            continue
        sample = {"t": q.get("at") or _now_iso(), "mid": q.get("mid")}
        new_raw = dict(raw)
        if sh_active:
            until = _parse_signal_ts(sh.get("until"))
            if until is not None:
                sh = dict(sh)
                sh["samples"] = (list(sh.get("samples") or []) + [sample])[-_QUOTE_PATH_CAP:]
                if now >= until:
                    fill = _safe_float(e.get("fill_price")) or _safe_float(sh.get("entry_fill"))
                    qty = int(e.get("qty") or 1)
                    sh["hold_mid"] = q.get("mid")
                    sh["hold_pnl_est"] = round((float(q["mid"]) - fill) * 100 * qty, 2) if fill else None
                    sh["finalized_at"] = _now_iso()
                    sh["late_by_s"] = int((now - until).total_seconds())
                    sh["done"] = True
                new_raw["shadow"] = sh
        if hs_active:
            until = _parse_signal_ts(hs.get("until"))
            if until is not None:
                hs = dict(hs)
                hs["samples"] = (list(hs.get("samples") or []) + [sample])[-_QUOTE_PATH_CAP:]
                if now >= until:
                    hs["finalized_at"] = _now_iso()
                    hs["late_by_s"] = int((now - until).total_seconds())
                    hs["done"] = True
                new_raw["hold_study"] = hs
        try:
            _sb_write(_PURGATORY_ORDERS_TABLE, "update", {"raw": new_raw}).eq("id", e["id"]).execute()
            n += 1
        except Exception as exc:  # noqa: BLE001
            log.debug("shadow update failed for %s: %s", e.get("id"), exc)
    return n


_sampler_lock = threading.Lock()


def _run_shadow_sampler_async() -> bool:
    """Start _sample_shadow_paths in a daemon thread; False if one is still
    running (that pass is skipped — the next scan picks the samples up)."""
    if not _sampler_lock.acquire(blocking=False):
        log.info("Shadow sampler still running from the previous pass; skipping this one")
        return False

    def _go():
        try:
            _sample_shadow_paths()
        except Exception as exc:  # noqa: BLE001
            log.warning("Shadow sampler failed: %s", exc)
        finally:
            _sampler_lock.release()

    threading.Thread(target=_go, name="shadow-sampler", daemon=True).start()
    return True


def _evaluate_stop_rules(trades: list[dict], thresholds: list[float | None] | None = None) -> dict[str, Any]:
    """Pure. Each trade: {fill, qty, actual_pnl, exit_reason, path: [{t, mid}],
    hold_mid}. `path` is the quote path from entry to the hold deadline
    (quote_path + shadow samples); `hold_mid` is the mid at the deadline
    (None if unknown). For each threshold, the first sample whose mid sits
    >= thr% below the fill triggers a stop at that mid; otherwise the trade
    exits at the hold: actual_pnl if it really held, else hold_mid.
    Trades that were stopped in reality and have no hold_mid are excluded
    (no counterfactual possible). None threshold = no stop at all."""
    thresholds = _STOP_STUDY_THRESHOLDS if thresholds is None else thresholds
    usable = []
    for t in trades:
        fill = _safe_float(t.get("fill"))
        if not fill or fill <= 0:
            continue
        if t.get("exit_reason") == "stop_loss" and t.get("hold_mid") is None:
            continue
        usable.append(t)
    out = []
    for thr in thresholds:
        total = 0.0
        stopped = 0
        per = []
        for t in usable:
            fill = float(t["fill"]); qty = int(t.get("qty") or 1)
            hit = None
            if thr is not None:
                for smp in (t.get("path") or []):
                    mid = _safe_float(smp.get("mid"))
                    if mid is None:
                        continue
                    if (fill - mid) / fill * 100.0 >= thr:
                        hit = mid
                        break
            if hit is not None:
                pnl = (hit - fill) * 100 * qty
                stopped += 1
            elif t.get("exit_reason") == "stop_loss":
                pnl = (float(t["hold_mid"]) - fill) * 100 * qty
            else:
                pnl = float(t.get("actual_pnl") or 0.0)
            total += pnl
            per.append(round(pnl, 2))
        n = len(usable)
        wins = sum(1 for v in per if v > 0)
        out.append({
            "threshold_pct": thr, "label": "no stop" if thr is None else f"{thr:g}%",
            "n": n, "stopped": stopped, "pnl": round(total, 2),
            "avg": round(total / n, 2) if n else None,
            "win_rate": round(wins / n, 3) if n else None,
            "worst": min(per) if per else None,
        })
    return {"n_trades": len(trades), "n_usable": len(usable), "rules": out}


# --- Study row cache (egress) ---
# Both shadow studies read every order row in the window WITH `raw` (quote
# paths): ~20 MB per 30-day read, recomputed every STUDY_CACHE_TTL_S while
# the Trading tab is open. That was ~7 GB of Supabase egress in October
# against a 5 GB free allowance. Rows older than a couple of hours never
# change (paths stop at the hold deadline, hold-study samples at entry+30),
# so keep them in-process and only re-read the recent slice.
_STUDY_RECENT_HOURS = 3
_STUDY_ROW_COLS = "id, strategy, signal_ticker, signal_direction, signal_bar_time, paper, role, qty, fill_price, submitted_at, raw"
_study_rows_cache: dict[bool, dict[str, dict]] = {True: {}, False: {}}   # paper_flag -> {id: row}
_study_rows_floor: dict[bool, str | None] = {True: None, False: None}    # oldest submitted_at fully loaded
_study_rows_lock = threading.Lock()


def _slim_study_row(r: dict) -> dict:
    raw = r.get("raw") or {}
    keep = {k: raw.get(k) for k in ("quote_path", "shadow", "hold_study", "exit_reason", "hold_deadline") if k in raw}
    return {**{k: r.get(k) for k in ("id", "strategy", "signal_ticker", "signal_direction", "signal_bar_time",
                                       "paper", "role", "qty", "fill_price", "submitted_at")}, "raw": keep}


def _study_rows(since_iso: str, paper_flag: bool) -> list[dict]:
    """Order rows (entries + exits) with submitted_at >= since_iso, served
    from the in-process cache plus one small read of the recent slice."""
    if _supabase_client is None:
        raise HTTPException(503, "Requires Supabase.")
    now = datetime.now(timezone.utc)
    recent_since = (now - timedelta(hours=_STUDY_RECENT_HOURS)).isoformat()
    with _study_rows_lock:
        cache = _study_rows_cache[paper_flag]
        floor = _study_rows_floor[paper_flag]
        # 1. older range not yet loaded (first call, or a longer window than before)
        if floor is None or since_iso < floor:
            upper = floor or recent_since
            older = _page_all(lambda: (
                _supabase_client.table(_PURGATORY_ORDERS_TABLE).select(_STUDY_ROW_COLS)
                .gte("submitted_at", since_iso).lt("submitted_at", upper)
                .eq("paper", paper_flag).order("submitted_at", desc=False)))
            for r in older:
                cache[r["id"]] = _slim_study_row(r)
            _study_rows_floor[paper_flag] = since_iso
        # 2. the recent slice always comes fresh (paths/samples still being appended)
        recent = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE).select(_STUDY_ROW_COLS)
            .gte("submitted_at", max(since_iso, recent_since))
            .eq("paper", paper_flag).order("submitted_at", desc=False)))
        for r in recent:
            cache[r["id"]] = _slim_study_row(r)
        # 3. drop rows older than a year so the cache never grows unbounded
        cutoff = (now - timedelta(days=366)).isoformat()
        for rid in [k for k, v in cache.items() if (v.get("submitted_at") or "") < cutoff]:
            cache.pop(rid, None)
        rows = [v for v in cache.values() if (v.get("submitted_at") or "") >= since_iso]
    rows.sort(key=lambda r: r.get("submitted_at") or "")
    return rows


def _study_rows_cache_stats() -> dict[str, Any]:
    return {"paper_rows": len(_study_rows_cache[True]), "live_rows": len(_study_rows_cache[False]),
            "floor_paper": _study_rows_floor[True], "recent_hours": _STUDY_RECENT_HOURS}


@app.get("/purgatory/stop-study")
def purgatory_stop_study(days: int = 30, account: str = "paper", strategy: str | None = None,
                         ticker: str | None = None, direction: str | None = None, detail: int = 0):
    return _cached_json(("dash", "stop-study", int(days), account, strategy, ticker, direction, int(detail)),
                        lambda: _stop_study_payload(days, account, strategy, ticker, direction, bool(detail)),
                        ttl=_STUDY_CACHE_TTL_S)


_STOP_STUDY_DEADLINE_SLACK_S = 0    # the hold sweep closes at the deadline; nothing after it can stop in reality


def _cap_path_at_deadline(path: list[dict], deadline) -> list[dict]:
    """Drop quote samples taken after the hold deadline.
    `deadline` may be an ISO string or a datetime; unknown deadline keeps
    the path as is. Samples without a parseable `t` are dropped too."""
    if not path or deadline is None:
        return path
    dl = _parse_signal_ts(deadline) if isinstance(deadline, str) else deadline
    if dl is None:
        return path
    limit = dl + timedelta(seconds=_STOP_STUDY_DEADLINE_SLACK_S)
    out = []
    for smp in path:
        ts = _parse_signal_ts(smp.get("t")) if smp.get("t") else None
        if ts is not None and ts <= limit:
            out.append(smp)
    return out


def _stop_study_trade_detail(t: dict, stop_pct: float) -> dict:
    """One audit row per replayed trade: the lowest mid on its path, where
    the current stop rule would have fired in the replay, and what really
    happened. Lets a replay/realized disagreement be traced to a sample."""
    fill = float(t["fill"]); qty = int(t.get("qty") or 1)
    mids = [(_safe_float(p.get("mid")), p.get("t")) for p in (t.get("path") or [])]
    mids = [(m, at) for m, at in mids if m is not None]
    min_mid, min_at = (min(mids, key=lambda x: x[0]) if mids else (None, None))
    hit = next(((m, at) for m, at in mids if (fill - m) / fill * 100.0 >= stop_pct), None)
    if hit is not None:
        replay_pnl = (hit[0] - fill) * 100 * qty
    elif t.get("exit_reason") == "stop_loss":
        replay_pnl = ((float(t["hold_mid"]) - fill) * 100 * qty) if t.get("hold_mid") is not None else None
    else:
        replay_pnl = float(t.get("actual_pnl") or 0.0)
    return {
        "ticker": t.get("ticker"), "direction": t.get("direction"), "bar_time": t.get("bar_time"),
        "fill": fill, "qty": qty, "samples": len(mids),
        "min_mid": min_mid, "min_mid_at": min_at,
        "min_mid_pct": round((min_mid - fill) / fill * 100.0, 1) if min_mid is not None else None,
        "replay_stop_at": hit[1] if hit else None,
        "replay_stop_mid": hit[0] if hit else None,
        "replay_pnl": round(replay_pnl, 2) if replay_pnl is not None else None,
        "actual_exit": t.get("exit_reason"), "actual_pnl": t.get("actual_pnl"),
        "hold_mid": t.get("hold_mid"),
        "disagree": bool(hit) != (t.get("exit_reason") == "stop_loss"),
    }


def _stop_study_payload(days: int = 30, account: str = "paper", strategy: str | None = None,
                        ticker: str | None = None, direction: str | None = None, detail: bool = False):
    """Replay every stop threshold (10% … 50%, and none) over the real
    option quote paths recorded on paper positions since `days` ago.
    Only trades with a complete path count; stopped trades need their
    shadow hold_mid. Also returns the realized split (stop exits vs hold
    exits) for the same window as context."""
    if _supabase_client is None:
        raise HTTPException(503, "Stop study requires Supabase.")
    days = max(1, min(int(days), 365))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    paper_flag = account != "live"
    try:
        rows = _study_rows(since, paper_flag)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Stop-study query failed: {exc}") from exc
    strategy = (strategy or "").strip().lower() or None
    ticker = (ticker or "").strip().upper() or None
    direction = (direction or "").strip().lower() or None
    entries: dict[tuple, dict] = {}
    exits: dict[tuple, dict] = {}
    for r in rows:
        k = (r.get("strategy") or "purgatory", r.get("signal_ticker"), r.get("signal_direction"), r.get("signal_bar_time"))
        if strategy and k[0] != strategy:
            continue
        if ticker and (k[1] or "").upper() != ticker:
            continue
        if direction and (k[2] or "").lower() != direction:
            continue
        if r.get("role") == "entry":
            entries[k] = r
        elif r.get("role") == "exit":
            prev = exits.get(k)
            if prev is None or (prev.get("fill_price") is None and r.get("fill_price") is not None):
                exits[k] = r
    trades, realized = [], {"stop": {"n": 0, "pnl": 0.0}, "hold": {"n": 0, "pnl": 0.0}}
    tracked = 0
    for k, e in entries.items():
        x = exits.get(k)
        if not x:
            continue
        fill = _safe_float(e.get("fill_price")); xfill = _safe_float(x.get("fill_price"))
        if fill is None or xfill is None:
            continue
        qty = int(e.get("qty") or 1)
        pnl = (xfill - fill) * 100 * qty
        reason = ((x.get("raw") or {}).get("exit_reason")) or "hold"
        bucket = "stop" if reason == "stop_loss" else "hold"
        realized[bucket]["n"] += 1; realized[bucket]["pnl"] += pnl
        raw = e.get("raw") or {}
        path = list(raw.get("quote_path") or [])
        sh = raw.get("shadow") or {}
        if path:
            tracked += 1
        path += list(sh.get("samples") or [])
        # Only samples inside the hold window can trigger a stop. Samples at
        # or after the deadline are the hold exit itself (same price, wrong
        # label) or quotes recorded after the position was already closed
        # (pending-exit rows kept being quoted, and some of those quotes are
        # garbage). Found 2026-10-21 via ?detail=1; cap the replay path here.
        path = _cap_path_at_deadline(path, raw.get("hold_deadline") or _hold_deadline_for_entry(e))
        trades.append({
            "ticker": e.get("signal_ticker"), "direction": e.get("signal_direction"),
            "bar_time": e.get("signal_bar_time"),
            "fill": fill, "qty": qty, "actual_pnl": round(pnl, 2), "exit_reason": reason,
            "path": [{"t": p.get("t"), "mid": p.get("mid")} for p in path],
            "hold_mid": sh.get("hold_mid") if reason == "stop_loss" else None,
            "samples": len(path),
        })
    evaluated = _evaluate_stop_rules([t for t in trades if t["path"]])
    for b in realized.values():
        b["pnl"] = round(b["pnl"], 2)
    detail_rows = None
    if detail:
        detail_rows = [_stop_study_trade_detail(t, ALPACA_TRADING_STOP_LOSS_PCT)
                       for t in trades if t["path"] and not (t["exit_reason"] == "stop_loss" and t["hold_mid"] is None)]
        detail_rows.sort(key=lambda r: (not r["disagree"], r["bar_time"] or ""))
    return {
        **({"trades": detail_rows} if detail_rows is not None else {}),
        "days": days, "account": "paper" if paper_flag else "live",
        "filter": {"strategy": strategy, "ticker": ticker, "direction": direction},
        "current_stop_pct": ALPACA_TRADING_STOP_LOSS_PCT,
        "realized": realized,
        "coverage": {"trades": len(trades), "with_path": tracked,
                     "shadow_pending": sum(1 for t in trades if t["exit_reason"] == "stop_loss" and t["hold_mid"] is None and t["path"]),
                     "note": "quote paths are sampled once per scan (~1 min since 2026-10-16, ~4 min before); thresholds tighter than the realized stop are evaluated on that grid. Held trades exit at their real fill; stopped trades exit at the recorded hold-time mid"},
        "study": evaluated,
        "ts": _now_iso(),
    }


@app.get("/purgatory/entry-study")
def purgatory_entry_study(days: int = 14):
    """Entry execution A/B read (pre-registered 2026-11-08): per order type
    and account, entries placed / filled / cancelled, fill rate, realized vs
    at-mid P&L and drag per trade on matched trades, and for cancelled
    limit entries the hypothetical 15-min P&L at the limit price from the
    hold-study path. Compare `drag_per_trade` (market vs limit_mid) and
    `missed_hypothetical_per_entry` vs `at_mid_per_trade` (selection bias)."""
    if _supabase_client is None:
        raise HTTPException(503, "Entry study requires Supabase.")
    days = max(1, min(int(days), 90))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        entries = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE)
            .select("id,strategy,signal_ticker,signal_direction,signal_bar_time,paper,qty,"
                    "alpaca_status,fill_price,submitted_at,"
                    "entry_order_type:raw->entry_order_type,limit_price:raw->limit_price,"
                    "entry_cancelled:raw->entry_cancelled,hold_study:raw->hold_study")
            .eq("role", "entry")
            .gte("submitted_at", since)
            .order("submitted_at", desc=False)
        ))
        trades = _match_order_rows(_fetch_all_order_rows(since, None))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Supabase query failed: {exc}") from exc
    agg = _entry_study_aggregate(entries, trades, ALPACA_TRADING_HOLD_MINUTES, _HOLD_STUDY_TOLERANCE_S)
    return {
        "days": days, "since": since,
        "entry_order_type": ENTRY_ORDER_TYPE, "entry_limit_ttl_s": ENTRY_LIMIT_TTL_S,
        "rule": ("Pre-registered 2026-11-08: paper only. Read at ≥150 limit_mid entries or 10 sessions. "
                 "Pass = limit_mid drag_per_trade ≤ 0.6 × market drag_per_trade (same window), "
                 "fill_rate ≥ 60%, and missed_hypothetical_per_entry ≤ at_mid_per_trade + $10."),
        **agg,
    }


@app.get("/purgatory/hold-study")
def purgatory_hold_study(days: int = 30, account: str = "paper", strategy: str | None = None,
                         ticker: str | None = None, direction: str | None = None,
                         morning: int = 0, min_pair_n: int = 5):
    return _cached_json(("dash", "hold-study", int(days), account, strategy, ticker, direction, int(morning), int(min_pair_n)),
                        lambda: _hold_study_payload(days, account, strategy, ticker, direction, bool(morning), min_pair_n),
                        ttl=_STUDY_CACHE_TTL_S)


def _hold_study_payload(days: int = 30, account: str = "paper", strategy: str | None = None,
                        ticker: str | None = None, direction: str | None = None,
                        morning: bool = False, min_pair_n: int = 5):
    """Replay 15/20/25/30-minute holds (current stop applied) over the real
    option quote paths: quote_path (during the hold) + shadow samples (after a
    stop, to the hold deadline) + hold_study samples (after any exit, to
    entry + HOLD_STUDY_MINUTES). `morning=1` keeps signals with bar_time in
    the 09:45–11:30 ET live window. Per-pair rows for pairs with >= min_pair_n
    usable trades."""
    if _supabase_client is None:
        raise HTTPException(503, "Hold study requires Supabase.")
    days = max(1, min(int(days), 365))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    paper_flag = account != "live"
    try:
        rows = [r for r in _study_rows(since, paper_flag) if r.get("role") == "entry"]
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Hold-study query failed: {exc}") from exc
    strategy = (strategy or "").strip().lower() or None
    ticker = (ticker or "").strip().upper() or None
    direction = (direction or "").strip().lower() or None
    trades, pending, with_path = [], 0, 0
    for e in rows:
        st = e.get("strategy") or "purgatory"
        if strategy and st != strategy:
            continue
        if ticker and e.get("signal_ticker") != ticker:
            continue
        if direction and e.get("signal_direction") != direction:
            continue
        if morning:
            try:
                bt = pd.Timestamp(e.get("signal_bar_time")).tz_convert("America/New_York")
                if pd.isna(bt) or not (585 <= bt.hour * 60 + bt.minute <= 690):
                    continue
            except Exception:  # noqa: BLE001
                continue
        fill = _safe_float(e.get("fill_price"))
        if fill is None:
            continue
        raw = e.get("raw") or {}
        hs = raw.get("hold_study") or {}
        if isinstance(hs, dict) and hs and not hs.get("done"):
            pending += 1
        path = list(raw.get("quote_path") or []) + list((raw.get("shadow") or {}).get("samples") or []) \
            + list(hs.get("samples") or [])
        if path:
            with_path += 1
        trades.append({
            "pair": f"{st}:{e.get('signal_ticker')}:{e.get('signal_direction')}",
            "fill": fill, "qty": int(e.get("qty") or 1), "entry_t": e.get("submitted_at"),
            "path": [{"t": p.get("t"), "mid": p.get("mid")} for p in path],
        })
    study = _evaluate_hold_rules(trades)
    by_pair: dict[str, list[dict]] = {}
    for t in trades:
        by_pair.setdefault(t["pair"], []).append(t)
    pairs = []
    for pair, ts in sorted(by_pair.items()):
        ev = _evaluate_hold_rules(ts)
        if ev["n_usable"] < max(1, int(min_pair_n)):
            continue
        pairs.append({"pair": pair, "n": ev["n_usable"],
                      "pnl": {r["label"]: r["pnl"] for r in ev["rules"]},
                      "stopped": {r["label"]: r["stopped"] for r in ev["rules"]},
                      "worst": {r["label"]: r["worst"] for r in ev["rules"]}})
    pairs.sort(key=lambda x: -x["n"])
    return {
        "days": days, "account": "paper" if paper_flag else "live",
        "filters": {"strategy": strategy, "ticker": ticker, "direction": direction, "morning": morning},
        "current_hold_minutes": ALPACA_TRADING_HOLD_MINUTES, "study_minutes": HOLD_STUDY_MINUTES,
        "coverage": {"trades": len(trades), "with_path": with_path, "hold_study_pending": pending,
                     "note": "exit mids are the sample nearest each hold (±5 min, one sample per scan); "
                             "a trade counts only when every hold has one — rows share the same trade set; "
                             "P&L is mid-to-mid (no execution drag)"},
        "study": study,
        "pairs": pairs,
        "ts": _now_iso(),
    }


def _option_stop_price(fill: float, stop_pct: float) -> float | None:
    """Sell-stop price at `stop_pct` below `fill`, rounded up to the option
    tick. A lower stop price is a looser stop, so the tick step goes up:
    the resting order triggers at or above the 15% line, never past it."""
    if not fill or fill <= 0 or not stop_pct or stop_pct <= 0:
        return None
    raw = fill * (1.0 - stop_pct / 100.0)
    if raw <= 0:
        return None
    tick = _option_tick(raw)
    px = round(math.ceil(raw / tick - 1e-9) * tick, 2)
    return px if px > 0 else None


def _stop_action(fill: float, bid: float | None, ask: float | None,
                 stop_pct: float) -> tuple[str, float | None, float | None, str]:
    """What to do with one open option given the quote we have now.

    Returns (action, loss_pct, mark, basis):
      'market'  the price we can sell (the bid) is already through the
                line — close now, don't wait for the next scan and don't
                submit a stop Alpaca would reject as already triggered.
      'rest'    bid is still above the stop price — a broker sell-stop
                can sit there. Only when we have a real bid; paper stops
                without a print are rejected.
      'skip'    not through the line, and no bid to anchor a resting stop.
    The mark used for 'market'/'rest' is the bid, not the mid. Triggering
    on the mid waited until the executable price was already another
    half-spread (~2 points) past the line."""
    if not fill or fill <= 0 or not stop_pct or stop_pct <= 0:
        return "skip", None, None, ""
    stop_px = _option_stop_price(fill, stop_pct)
    if bid and bid > 0:
        loss = (fill - bid) / fill * 100.0
        # Bid at or through the (tick-rounded) stop is already unsellable
        # as a resting order — Alpaca rejects a stop that would trigger
        # immediately — so close at market instead of leaving a gap.
        if loss >= stop_pct or (stop_px is not None and bid <= stop_px):
            return "market", loss, bid, "option_bid"
        return "rest", loss, bid, "option_bid"
    if ask and ask > 0:
        loss = (fill - ask) / fill * 100.0
        if loss >= stop_pct or (stop_px is not None and ask <= stop_px):
            return "market", loss, ask, "option_quote"
        return "skip", loss, ask, "option_quote"
    return "skip", None, None, ""


def _broker_stop_info(entry: dict) -> dict:
    raw = entry.get("raw") if isinstance(entry.get("raw"), dict) else {}
    info = raw.get("broker_stop")
    return info if isinstance(info, dict) else {}


def _save_entry_raw(entry: dict, raw: dict) -> None:
    entry["raw"] = raw
    if _supabase_client is None or not entry.get("id"):
        return
    try:
        _sb_write(_PURGATORY_ORDERS_TABLE, "update", {"raw": raw}).eq("id", entry["id"]).execute()
    except Exception as exc:  # noqa: BLE001
        log.warning("entry raw update failed for %s: %s", entry.get("id"), exc)


def _cancel_broker_stop(entry: dict) -> None:
    """Cancel a resting sell-stop before a market close, so the two can't
    both sell the position. No-op when there isn't one."""
    info = _broker_stop_info(entry)
    oid = info.get("order_id")
    status = (info.get("status") or "").lower()
    if not oid or status in ("filled", "canceled", "cancelled", "expired", "rejected"):
        return
    if _alpaca_cancel_order(str(oid), paper=bool(entry.get("paper", True))):
        raw = dict(entry.get("raw") or {})
        raw["broker_stop"] = {**info, "status": "canceled", "canceled_at": _now_iso()}
        _save_entry_raw(entry, raw)


def _broker_stop_fill(entry: dict) -> dict | None:
    """The Alpaca order, if our resting stop has filled."""
    info = _broker_stop_info(entry)
    oid = info.get("order_id")
    if not oid:
        return None
    order = _alpaca_get_order(str(oid), paper=bool(entry.get("paper", True)))
    if not order:
        return None
    if (order.get("status") or "").lower() == "filled":
        return order
    return None


def _ensure_broker_stop(entry: dict, stop_px: float) -> None:
    """Place a day sell-stop at stop_px if we don't already have a working
    one. Failures back off for 60s (in memory) so a paper 'trade not found'
    rejection isn't retried every scan."""
    if not OPTION_BROKER_STOPS:
        return
    info = _broker_stop_info(entry)
    status = (info.get("status") or "").lower()
    if info.get("order_id") and status in _BROKER_STOP_WORKING:
        return
    eid = str(entry.get("id") or "")
    if eid and time.time() < _broker_stop_not_before.get(eid, 0):
        return
    opt = entry.get("option_symbol")
    qty = int(entry.get("qty") or 1)
    if not opt or qty <= 0:
        return
    order = _alpaca_submit_stop_order(opt, qty, stop_px, paper=bool(entry.get("paper", True)))
    if not order:
        if eid:
            _broker_stop_not_before[eid] = time.time() + 60
        return
    raw = dict(entry.get("raw") or {})
    raw["broker_stop"] = {
        "order_id": order.get("id"),
        "stop_price": stop_px,
        "status": order.get("status"),
        "at": _now_iso(),
    }
    _save_entry_raw(entry, raw)
    if eid:
        _broker_stop_not_before.pop(eid, None)
    log.info("%s BROKER STOP resting: %s %s @ %.2f (order %s)",
             "Paper" if entry.get("paper", True) else "LIVE",
             entry.get("signal_ticker"), opt, stop_px, order.get("id"))


def _sweep_stop_losses() -> int:
    """Close any open entry whose option is ALPACA_TRADING_STOP_LOSS_PCT
    or more below the entry fill.

    Two layers, because neither one covers every failure:
      1. A resting broker sell-stop at the 15% line, placed once the fill
         is known. Alpaca watches it continuously, including while this
         process is between cron ticks. Single-leg option stops are a
         supported order type; stop-limit is not used, because a gap
         through the limit would leave the position open.
      2. This sweep, every scan. It market-sells immediately when the bid
         is already through the line (the broker stop is missing, was
         rejected, or hasn't elected yet) and is the only stop when the
         broker rejects the order — common on paper when the contract has
         no print. The trigger is the bid, not the mid, so we don't wait
         until the price we can actually sell is another half-spread past
         the line.

    Entries without a reconciled fill_price yet are skipped — the fill
    reconcile runs immediately before this. When no option quote is
    available the loss is estimated from the underlying's move instead
    (that path has no bid, so it only market-exits; it does not rest a
    stop)."""
    if not ALPACA_TRADING_ENABLED or not _alpaca_enabled():
        return 0
    if ALPACA_TRADING_STOP_LOSS_PCT <= 0:
        return 0

    open_entries = _fetch_open_entries_for_sweep(0)   # all open, any age
    n_stopped = 0
    handled: set = set()
    und_closes: dict[str, float] | None = None        # fetched lazily, once
    for entry in open_entries:
        if entry.get("id") in handled:
            continue   # already closed this pass as a sibling of another entry
        opt = entry.get("option_symbol")
        fill = _safe_float(entry.get("fill_price"))
        qty = entry.get("qty") or 1
        if not opt or fill is None or fill <= 0:
            continue

        filled_stop = _broker_stop_fill(entry)
        if filled_stop:
            _start_shadow_tracking(entry, fill, None)
            _start_hold_study_tracking(entry, fill)
            _persist_exit_row(entry, filled_stop, {
                "exit_reason": "stop_loss", "stop_basis": "broker_stop",
                "entry_fill": fill,
                "stop_price": _broker_stop_info(entry).get("stop_price"),
                **filled_stop,
            })
            n_stopped += 1
            log.info("%s STOP-LOSS EXIT (broker stop filled): %s %s %s x%s",
                     "Paper" if entry.get("paper", True) else "LIVE",
                     entry["signal_ticker"], entry["signal_direction"], opt, qty)
            if (filled_stop.get("status") or "").lower() != "no_position":
                handled |= _attribute_sibling_exits(entry, open_entries, filled_stop, None, "stop_loss")
                if not entry.get("paper", True):
                    _post_slack_text(f"🛑 *LIVE STOP-LOSS* — {entry['signal_ticker']} "
                                     f"{entry['signal_direction'].upper()} ({opt}) broker stop filled.")
            continue

        q = _alpaca_get_option_latest_quote(opt) or {}
        ap, bp = _safe_float(q.get("ap")), _safe_float(q.get("bp"))
        quote = None
        action = "skip"
        loss_pct = mid = None
        stop_basis = "option_quote"
        if ap and ap > 0:
            have_bid = bool(bp and bp > 0)
            mid_q = (ap + bp) / 2 if have_bid else ap
            quote = {
                "bid":        bp if have_bid else None,
                "ask":        ap,
                "mid":        round(mid_q, 4),
                "spread_pct": round((ap - bp) / mid_q * 100.0, 2) if (have_bid and mid_q > 0) else None,
                "at":         _now_iso(),
            }
            action, loss_pct, mid, stop_basis = _stop_action(
                fill, bp if have_bid else None, ap, ALPACA_TRADING_STOP_LOSS_PCT)
        else:
            if und_closes is None:
                und_closes = _latest_underlying_closes(
                    {e.get("signal_ticker") for e in open_entries if e.get("signal_ticker")})
            est = _estimate_stop_loss_from_underlying(entry, und_closes)
            if est is None:
                continue
            loss_pct, mid = est
            stop_basis = "underlying_est"
            action = "market" if loss_pct >= ALPACA_TRADING_STOP_LOSS_PCT else "skip"

        # Stop-rule study: keep the option's quote path on the entry row so any
        # stop threshold can be evaluated against real prices later.
        if quote:
            _append_quote_sample(entry, quote)

        if action == "rest":
            stop_px = _option_stop_price(fill, ALPACA_TRADING_STOP_LOSS_PCT)
            if stop_px:
                _ensure_broker_stop(entry, stop_px)
            continue
        if action != "market" or loss_pct is None or mid is None:
            continue

        paper = bool(entry.get("paper", True))
        _cancel_broker_stop(entry)
        result = _alpaca_close_position(opt, paper=paper, qty=int(entry.get("qty") or 1))
        if not result:
            continue
        _start_shadow_tracking(entry, fill, quote)
        _start_hold_study_tracking(entry, fill)
        _persist_exit_row(entry, result, {"exit_reason": "stop_loss",
                                          "stop_basis": stop_basis,
                                          "loss_pct_at_trigger": round(loss_pct, 2),
                                          "entry_fill": fill, "mid_at_trigger": round(mid, 4),
                                          "stop_price": _option_stop_price(fill, ALPACA_TRADING_STOP_LOSS_PCT),
                                          **({"quote_at_submit": quote} if quote else {}),
                                          **(result or {})})
        n_stopped += 1
        log.info("%s STOP-LOSS EXIT: %s %s %s x%s (-%.1f%% vs entry, basis %s)",
                 "Paper" if paper else "LIVE",
                 entry["signal_ticker"], entry["signal_direction"], opt, qty, loss_pct, stop_basis)
        # Same no_position guard as the hold sweep: a synthetic 404 close
        # means the position was already gone — don't announce or attribute.
        if result.get("status") != "no_position":
            handled |= _attribute_sibling_exits(entry, open_entries, result, quote, "stop_loss")
            if not paper:
                _post_slack_text(f"🛑 *LIVE STOP-LOSS* — {entry['signal_ticker']} "
                                 f"{entry['signal_direction'].upper()} ({opt}) closed at "
                                 f"-{loss_pct:.1f}% vs entry (basis: {stop_basis}).")
    return n_stopped


def _reconcile_open_order_fills(hours_back: int = 6) -> int:
    """Update fill_price / status on any of our recent orders that aren't
    marked 'filled' yet. Returns count updated."""
    if _supabase_client is None or not _alpaca_enabled():
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours_back)).isoformat()
    try:
        res = (
            _supabase_client.table(_PURGATORY_ORDERS_TABLE)
            .select("id,alpaca_order_id,alpaca_status,qty,paper")     # `raw` is read per row, only when merging
            .gte("submitted_at", cutoff)
            .execute()
        )
        rows = res.data or []
    except Exception as exc:  # noqa: BLE001
        log.warning("Reconcile query failed: %s", exc)
        return 0

    updates = 0
    fallback_raw: dict[Any, Any] | None = None     # id -> raw from the old-style list read; built only if a row read fails
    for row in rows:
        if (row.get("alpaca_status") or "").lower() == "filled" or _is_terminal_entry(row):
            continue
        order_id = row.get("alpaca_order_id")
        if not order_id:
            continue
        remote = _alpaca_get_order(order_id, paper=bool(row.get("paper", True)))
        if not remote:
            continue
        fill_price = _safe_float(remote.get("filled_avg_price"))
        qty = row.get("qty") or 1
        notional = (fill_price * qty * 100) if fill_price is not None else None
        # Merge, don't replace: raw carries our own annotations (exit_reason,
        # stop_basis, quote_at_submit) that the remote order JSON would clobber.
        # The row's raw is read here, for this row only (the list read above
        # no longer carries it). If that read fails the row is left for the
        # next pass — writing without the prior raw would wipe the annotations.
        try:
            got = (_supabase_client.table(_PURGATORY_ORDERS_TABLE)
                   .select("raw").eq("id", row["id"]).limit(1).execute().data or [])
        except Exception as exc:  # noqa: BLE001
            # Never worse than before: fall back to the old list read (raw
            # for every recent row, one request) and take this row's raw
            # from it. If that fails too, the row waits for the next pass.
            log.warning("Reconcile raw read failed for %s: %s", order_id, exc)
            if fallback_raw is None:
                try:
                    fb = (_supabase_client.table(_PURGATORY_ORDERS_TABLE)
                          .select("id,raw").gte("submitted_at", cutoff).execute().data or [])
                    fallback_raw = {r.get("id"): r.get("raw") for r in fb}
                except Exception as exc2:  # noqa: BLE001
                    log.warning("Reconcile fallback read failed: %s", exc2)
                    fallback_raw = {}
            if row["id"] not in fallback_raw:
                continue
            got = [{"raw": fallback_raw[row["id"]]}]
        if not got:
            continue                       # row deleted since the list read
        prior_raw = got[0].get("raw") if isinstance(got[0].get("raw"), dict) else {}
        try:
            _sb_write(_PURGATORY_ORDERS_TABLE, "update", {
                "alpaca_status": remote.get("status"),
                "fill_price":    fill_price,
                "notional":      notional,
                "filled_at":     remote.get("filled_at"),
                "raw":           {**prior_raw, **remote},
            }).eq("id", row["id"]).execute()
            updates += 1
            _rows_changed("orders")
        except Exception as exc:  # noqa: BLE001
            log.warning("Reconcile update failed for %s: %s", order_id, exc)
    return updates


# ---------------------------------------------------------------------------
# Supabase egress discipline (2026-12-27)
#
# The free plan allows ~5 GB of egress a month across the whole org, and
# this app spent all of it: the one-minute scan loop read every recent
# entry with its full `raw` (quote path + shadow + hold-study samples,
# several KB a row) three or four times a pass, and re-read the whole
# orders table after every fill. Rules for anything that touches Supabase
# from the scan loop or a polled endpoint:
#   * read the columns the caller uses; `raw` only for the rows acted on
#     (slim read first, full row by id second);
#   * a write whose response is not read goes through _sb_write
#     (Prefer: return=minimal), so the row is not echoed back;
#   * data only this process changes is cached and dropped on the write.
# `python analysis/egress/measure_egress.py` replays a market day against a
# byte-counting fake client and prints the per-call-site table; GET
# /healthz?sb=1 shows the same counters for the live process.
# ---------------------------------------------------------------------------
_SB_ID_CHUNK = 50          # ids per `in.(...)` filter — keeps the URL well under gateway limits


def _sb_write(table: str, op: str, payload, **kwargs):
    """Builder for an insert/update/upsert whose response body nobody reads:
    asks PostgREST not to send the written row back. A client too old to
    know `returning` raises TypeError while building the request (nothing
    has been sent yet), and the plain call is used instead."""
    tbl = _supabase_client.table(table)
    try:
        return getattr(tbl, op)(payload, returning="minimal", **kwargs)
    except TypeError:
        return getattr(tbl, op)(payload, **kwargs)


def _order_rows_by_id(ids: list, columns: str) -> list[dict]:
    """`columns` of the order rows with these ids, in the order of `ids`
    (ids that no longer exist are dropped). Raises on a failed read."""
    found: dict[Any, dict] = {}
    for k in range(0, len(ids), _SB_ID_CHUNK):
        chunk = ids[k:k + _SB_ID_CHUNK]
        res = (_supabase_client.table(_PURGATORY_ORDERS_TABLE)
               .select(columns).in_("id", chunk).execute())
        for r in (res.data or []):
            found[r.get("id")] = r
    return [found[i] for i in ids if i in found]


_ORDERS_PAGE_SIZE = 1000   # PostgREST/Supabase caps any single select at 1000 rows


def _page_all(build_query, page_size: int = _ORDERS_PAGE_SIZE) -> list[dict]:
    """Run a Supabase select in `page_size` pages until a short page comes
    back, so growing tables don't silently truncate at PostgREST's 1000-row
    cap. `build_query` must return a FRESH filtered+ordered query each call
    (builders are mutable; re-using one would stack range headers). Every
    all-rows / N-day read over signals or orders goes through here — the
    orders cap hid four losing live trades from the P&L view and the
    circuit breaker (2026-09-11 → 09-21); the signals tables crossed 1000
    rows per 30 days the same month, quietly shrinking the stats table,
    the strategy health block and the auto-disable gate to ~9 sessions."""
    rows: list[dict] = []
    start = 0
    while True:
        res = build_query().range(start, start + page_size - 1).execute()
        page = list(res.data or [])
        rows.extend(page)
        if len(page) < page_size:
            return rows
        start += page_size


# Columns _match_order_rows actually reads, plus the four `raw` keys it uses
# (PostgREST `alias:col->key` pulls one JSON key without the rest of `raw`,
# which since PR #29 carries up to 60 quote-path samples per position).
_ORDER_ROW_COLUMNS = (
    "id, strategy, signal_ticker, signal_direction, signal_bar_time, paper, role, side, qty, "
    "option_symbol, alpaca_order_id, alpaca_status, fill_price, filled_at, submitted_at, notional, "
    "quote_at_submit:raw->quote_at_submit, attributed:raw->attributed, "
    "exit_reason:raw->exit_reason, stop_basis:raw->stop_basis"
)
_ORDER_RAW_ALIASES = ("quote_at_submit", "attributed", "exit_reason", "stop_basis")
_slim_orders_ok = True


def _slim_order_row(r: dict) -> dict:
    """Fold the aliased raw->key columns back into r['raw'] so every reader
    sees the same shape as a select('*') row."""
    raw = {}
    for k in _ORDER_RAW_ALIASES:
        v = r.pop(k, None)
        if v is not None:
            raw[k] = v
    r["raw"] = raw
    return r


def _looks_like_schema_rejection(exc: BaseException) -> bool:
    """True only for errors that mean the `alias:raw->key` select itself is
    invalid (PostgREST 400 / undefined column). Timeouts, 5xx and network
    errors must NOT latch the slim path off — on 2026-10-14 a transient
    error did exactly that and the per-day summary then timed out on
    select('*') for the rest of the process."""
    msg = str(exc).lower()
    return any(k in msg for k in ("42703", "does not exist", "undefined column", "pgrst", "400", "bad request",
                                  "could not find", "invalid", "parse"))


def _slim_order_rows(since: str | None, until: str | None) -> list[dict]:
    """The slim select itself: rows with submitted_at in [since, until),
    oldest first, paged. Raises on a failed read."""
    def _bounded(q):
        if since:
            q = q.gte("submitted_at", since)
        if until:
            q = q.lt("submitted_at", until)
        return q

    rows = _page_all(lambda: _bounded(
        _supabase_client.table(_PURGATORY_ORDERS_TABLE)
        .select(_ORDER_ROW_COLUMNS)
    ).order("submitted_at", desc=False))
    return [_slim_order_row(r) for r in rows]


# --- All-orders mirror -------------------------------------------------------
# The unbounded read (every order row ever) feeds the all-time P&L view, the
# leaderboard and the live circuit breaker, and the breaker re-runs it after
# every pass in which an order changed. At ~4,300 rows that was ~3 MB a call,
# dozens of calls a market day. Nothing in this process writes to an order
# row once it is older than the sweep lookback (reconcile looks back 6 h,
# the sweeps and the sampler at most _SWEEP_LOOKBACK_DAYS; new rows are
# always stamped "now"), so the old part of the table is read once and kept,
# and each call re-reads only the rows at or after a fixed split point.
# Because both parts are cut at the same `submitted_at` and each comes back
# oldest-first, old + fresh is exactly the row order of the single read.
# The kept part is dropped and re-read every _ORDERS_MIRROR_MAX_AGE_S (and
# on any admin delete), which also bounds how long a manual edit made in the
# Supabase table editor to an old row can go unseen. ORDERS_MIRROR_MAX_AGE_S=0
# turns the mirror off (every call reads the whole table again).
_ORDERS_MIRROR_FRESH_DAYS = _SWEEP_LOOKBACK_DAYS + 1
_ORDERS_MIRROR_MAX_AGE_S = int(os.environ.get("ORDERS_MIRROR_MAX_AGE_S", "43200"))
_orders_mirror: dict[str, Any] = {"split": None, "loaded_at": 0.0, "old": []}
_orders_mirror_lock = threading.Lock()


def _orders_mirror_reset() -> None:
    """Forget the kept rows; the next unbounded read loads the table again."""
    with _orders_mirror_lock:
        _orders_mirror.update({"split": None, "loaded_at": 0.0, "old": []})


def _all_order_rows_mirrored() -> list[dict]:
    """Every order row, oldest first — the same rows in the same order as
    _slim_order_rows(None, None). Callers get their own row dicts."""
    now = time.time()
    with _orders_mirror_lock:
        if (_orders_mirror["split"] is None
                or now - _orders_mirror["loaded_at"] > _ORDERS_MIRROR_MAX_AGE_S
                or now < _orders_mirror["loaded_at"]):
            split = (datetime.now(timezone.utc) - timedelta(days=_ORDERS_MIRROR_FRESH_DAYS)).isoformat()
            old = _slim_order_rows(None, split)       # raises -> state untouched, next call retries
            _orders_mirror.update({"split": split, "loaded_at": now, "old": old})
        split, old = _orders_mirror["split"], _orders_mirror["old"]
    fresh = _slim_order_rows(split, None)
    return [{**r, "raw": dict(r["raw"])} for r in old] + fresh


def _fetch_all_order_rows(since: str | None = None, until: str | None = None) -> list[dict]:
    """Rows of the orders table, oldest first (paged), with `raw` reduced to
    the keys the matcher reads; `since`/`until` bound submitted_at
    ([since, until) ISO strings). Falls back to select('*') once if the slim
    select is rejected (schema drift), and stays there. Since 10/14 the
    per-day summary uses this too: with quote_path + shadow + hold_study
    samples on every entry, a select('*') day query timed out. The
    unbounded call is served by the all-orders mirror above."""
    global _slim_orders_ok
    if _supabase_client is None:
        return []

    def _bounded(q):
        if since:
            q = q.gte("submitted_at", since)
        if until:
            q = q.lt("submitted_at", until)
        return q

    if _slim_orders_ok:
        try:
            if since is None and until is None and _ORDERS_MIRROR_MAX_AGE_S > 0:
                return _all_order_rows_mirrored()
            return _slim_order_rows(since, until)
        except Exception as exc:  # noqa: BLE001
            if not _looks_like_schema_rejection(exc):
                raise                      # transient (timeout, 5xx): don't poison the slim path
            _slim_orders_ok = False
            _orders_mirror_reset()
            log.warning("Slim orders select rejected by schema (%s); falling back to select(*) for this process", exc)
    return _page_all(lambda: _bounded(
        _supabase_client.table(_PURGATORY_ORDERS_TABLE)
        .select("*")
    ).order("submitted_at", desc=False))


def _match_order_rows(rows: list[dict]) -> list[dict]:
    """Pair entry↔exit order rows by (strategy, ticker, direction, bar_time,
    account) and compute per-trade realized P&L. Shared by the daily summary
    and the all-time P&L series. The account joins the key because one
    signal can carry both a paper leg and a live leg — separate positions
    with separate fills that must never cross-match."""
    entries: dict[tuple, dict] = {}
    exits: dict[tuple, dict] = {}
    for r in rows:
        key = (r.get("strategy") or "purgatory",
               r["signal_ticker"], r["signal_direction"], r["signal_bar_time"],
               bool(r.get("paper", True)))
        if r["role"] == "entry":
            entries[key] = r
        elif r["role"] == "exit":
            # Duplicate exits can exist for one key (the sweep's idempotency
            # rows land on 404 re-closes and carry no fill). Keep the row
            # with a real fill_price so the trade's P&L survives the dupes.
            prev = exits.get(key)
            if prev is None or (prev.get("fill_price") is None and r.get("fill_price") is not None):
                exits[key] = r

    # Filled exits per (option symbol, account) — the attribution fallback
    # below borrows from these when a pair's own exit rows are all no-fill
    # 404 phantoms (pre-attribution data: the sibling's contracts were sold
    # inside another entry's close order and never got their own exit row).
    filled_exits: dict[tuple, list[dict]] = {}
    for r in rows:
        if (r["role"] == "exit" and r.get("option_symbol")
                and _safe_float(r.get("fill_price")) is not None):
            filled_exits.setdefault(
                (r["option_symbol"], bool(r.get("paper", True))), []).append(r)

    def _borrow_attributed_exit(entry: dict, ex: dict) -> dict | None:
        """The sell order that actually included this entry's contracts:
        the nearest prior filled exit on the same symbol+account, within
        30 minutes of the phantom. Only used when the pair's own exit is
        the synthetic no_position marker."""
        if (ex.get("alpaca_status") or "") != "no_position":
            return None
        cands = filled_exits.get((entry.get("option_symbol"), bool(entry.get("paper", True))), [])
        phantom_t = _parse_signal_ts(ex.get("submitted_at"))
        if phantom_t is None:
            return None
        best = None
        for c in cands:
            ct = _parse_signal_ts(c.get("submitted_at"))
            if ct is None or ct > phantom_t or (phantom_t - ct).total_seconds() > 1800:
                continue
            if best is None or ct > _parse_signal_ts(best.get("submitted_at")):
                best = c
        return best

    # Execution-drag accounting: compare fills against the quote mid
    # captured when each order was submitted. pnl_at_mid is what the
    # trade returns with frictionless mid fills; drag = realized - mid.
    def _slim_quote(raw: dict) -> dict | None:
        q = raw.get("quote_at_submit")
        if not isinstance(q, dict):
            return None
        return {"bid": q.get("bid"), "ask": q.get("ask"),
                "mid": q.get("mid"), "spread_pct": q.get("spread_pct")}

    trades: list[dict] = []
    for key, entry in entries.items():
        ex = exits.get(key)
        if not ex:
            continue
        ep = _safe_float(entry.get("fill_price"))
        xp = _safe_float(ex.get("fill_price"))
        attributed = bool((ex.get("raw") or {}).get("attributed")) if isinstance(ex.get("raw"), dict) else False
        if xp is None:
            borrowed = _borrow_attributed_exit(entry, ex)
            if borrowed is not None:
                ex = borrowed
                xp = _safe_float(ex.get("fill_price"))
                attributed = True
        qty = entry.get("qty") or 1
        if ep is None or xp is None:
            continue
        pnl = (xp - ep) * qty * 100
        entry_raw = entry.get("raw") if isinstance(entry.get("raw"), dict) else {}
        exit_raw = ex.get("raw") if isinstance(ex.get("raw"), dict) else {}
        eq, xq = _slim_quote(entry_raw), _slim_quote(exit_raw)
        entry_mid = _safe_float((eq or {}).get("mid"))
        exit_mid = _safe_float((xq or {}).get("mid"))
        pnl_at_mid = None
        if entry_mid and exit_mid:
            pnl_at_mid = (exit_mid - entry_mid) * qty * 100

        trades.append({
            "strategy":           key[0],
            "account":            "paper" if key[4] else "live",
            "ticker":             entry["signal_ticker"],
            "direction":          entry["signal_direction"],
            "bar_time":           entry["signal_bar_time"],
            "date":               (entry.get("submitted_at") or "")[:10],   # UTC day
            "qty":                qty,
            "entry":              ep,
            "exit":               xp,
            "pnl":                pnl,
            "pnl_at_mid":         round(pnl_at_mid, 2) if pnl_at_mid is not None else None,
            "execution_drag":     round(pnl - pnl_at_mid, 2) if pnl_at_mid is not None else None,
            "entry_quote":        eq,
            "exit_quote":         xq,
            "entry_submitted_at": entry.get("submitted_at"),
            "entry_filled_at":    entry.get("filled_at"),
            "exit_submitted_at":  ex.get("submitted_at"),
            "exit_filled_at":     ex.get("filled_at"),
            "exit_reason":        exit_raw.get("exit_reason") or "hold",
            "stop_basis":         exit_raw.get("stop_basis"),
            "exit_attributed":    attributed or None,
        })
    return trades


def _compute_daily_realized_pnl(date_str: str, account: str | None = None) -> dict[str, Any] | None:
    """Match entry→exit pairs submitted on `date_str` (UTC day window; the
    US session sits entirely inside one UTC day) and compute realized P&L.
    `account` filters to 'live' or 'paper'; None includes both (with a
    by_account breakdown)."""
    if _supabase_client is None:
        return None
    try:
        day = datetime.strptime(date_str, "%Y-%m-%d")
        start = day.strftime("%Y-%m-%dT00:00:00Z")
        end = (day + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
        rows = _fetch_all_order_rows(start, end)     # slim + paged (raw is heavy now)
    except Exception as exc:  # noqa: BLE001
        log.warning("P&L query failed: %s", exc)
        return None

    trades = _match_order_rows(rows)
    if account in ("live", "paper"):
        trades = [t for t in trades if t["account"] == account]
    if not trades:
        return None

    # Join each trade to its signal's scored outcome so signal-says-win /
    # trade-lost-money divergences (execution problems) surface instead of
    # hiding between two tabs. Key mirrors the order-row pairing key.
    outcome_by_key: dict[tuple, str | None] = {}
    try:
        sig_rows = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("strategy,ticker,signal,bar_time,outcome")
            .gte("bar_time", start)
            .lt("bar_time", end)
            .order("bar_time", desc=False)
        ))
        for s in sig_rows:
            k = (s.get("strategy") or "purgatory", s.get("ticker"),
                 s.get("signal"), s.get("bar_time"))
            outcome_by_key[k] = s.get("outcome")
    except Exception as exc:  # noqa: BLE001
        log.warning("Signal-outcome join failed: %s", exc)

    divergences = []
    for t in trades:
        t["signal_outcome"] = outcome_by_key.get(
            (t["strategy"], t["ticker"], t["direction"], t["bar_time"]))
        if ((t["signal_outcome"] == "win" and t["pnl"] < 0)
                or (t["signal_outcome"] == "loss" and t["pnl"] > 0)):
            divergences.append(t)

    wins = sum(1 for t in trades if t["pnl"] > 0)
    losses = sum(1 for t in trades if t["pnl"] < 0)
    total = sum(t["pnl"] for t in trades)
    best = max(trades, key=lambda t: t["pnl"])
    worst = min(trades, key=lambda t: t["pnl"])
    n = len(trades)
    with_mid = [t for t in trades if t["pnl_at_mid"] is not None]
    total_at_mid = sum(t["pnl_at_mid"] for t in with_mid) if with_mid else None

    by_account: dict[str, dict[str, Any]] = {}
    for acct in ("live", "paper"):
        sub = [t for t in trades if t["account"] == acct]
        if sub:
            by_account[acct] = {
                "closed_trades": len(sub),
                "wins":          sum(1 for t in sub if t["pnl"] > 0),
                "losses":        sum(1 for t in sub if t["pnl"] < 0),
                "stopped":       sum(1 for t in sub if t["exit_reason"] == "stop_loss"),
                "total_pnl":     round(sum(t["pnl"] for t in sub), 2),
            }

    return {
        "closed_trades":  n,
        "stopped":        sum(1 for t in trades if t["exit_reason"] == "stop_loss"),
        "wins":           wins,
        "losses":         losses,
        "flats":          n - wins - losses,
        "win_rate_pct":   round(100 * wins / n, 1),
        "total_pnl":      round(total, 2),
        "avg_pnl":        round(total / n, 2),
        "total_pnl_at_mid":     round(total_at_mid, 2) if total_at_mid is not None else None,
        "total_execution_drag": round(sum(t["execution_drag"] for t in with_mid), 2) if with_mid else None,
        "trades_with_quotes":   len(with_mid),
        "divergences":    divergences,
        "best":           {"ticker": best["ticker"], "pnl": round(best["pnl"], 2)},
        "worst":          {"ticker": worst["ticker"], "pnl": round(worst["pnl"], 2)},
        "trades":         trades,
        "by_account":     by_account,
        "paper":          ALPACA_PAPER,
    }


def _evaluate_live_halt(trades: list[dict]) -> dict[str, Any]:
    """Pure circuit-breaker evaluation over closed live trades. Split from
    the fetch so the tripwire logic is testable with synthetic trades.

    Halts on decay of the actual edge — cumulative loss, give-back from the
    equity peak, or negative recent expectancy — never on raw win rate,
    which punishes asymmetric-payoff systems for normal loss clustering."""
    if LIVE_HALT_RESET_AT:
        trades = [t for t in trades
                  if (t.get("entry_submitted_at") or "") >= LIVE_HALT_RESET_AT]
    trades = sorted(trades, key=lambda t: t.get("entry_submitted_at") or "")
    n = len(trades)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    total = round(sum(t["pnl"] for t in trades), 2)
    wr = round(wins / n * 100, 1) if n else None

    # Current drawdown: how far cumulative P&L sits below its running peak.
    run = peak = 0.0
    for t in trades:
        run += t["pnl"]
        peak = max(peak, run)
    drawdown = round(peak - run, 2)

    recent = trades[-LIVE_HALT_WINDOW:] if LIVE_HALT_WINDOW > 0 else []
    recent_avg = round(sum(t["pnl"] for t in recent) / len(recent), 2) if recent else None

    halted, reason = False, None
    if LIVE_HALT_MAX_LOSS_USD > 0 and total <= -LIVE_HALT_MAX_LOSS_USD:
        halted = True
        reason = (f"cumulative live P&L ${total:+,.2f} breached the "
                  f"-${LIVE_HALT_MAX_LOSS_USD:,.0f} loss breaker")
    elif (n >= LIVE_HALT_MIN_TRADES and LIVE_HALT_MAX_DRAWDOWN_USD > 0
            and drawdown >= LIVE_HALT_MAX_DRAWDOWN_USD):
        halted = True
        reason = (f"drawdown ${drawdown:,.2f} from the ${peak:,.2f} equity peak "
                  f"breached the ${LIVE_HALT_MAX_DRAWDOWN_USD:,.0f} give-back breaker")
    elif (n >= LIVE_HALT_MIN_TRADES and recent_avg is not None
            and recent_avg < LIVE_HALT_MIN_AVG_USD):
        halted = True
        reason = (f"average P&L ${recent_avg:+,.2f}/trade over the last {len(recent)} "
                  f"live trades is below the ${LIVE_HALT_MIN_AVG_USD:+,.0f} expectancy floor")
    return {
        "halted":         halted,
        "reason":         reason,
        "n_trades":       n,
        "wins":           wins,
        "win_rate_pct":   wr,          # informational only — never a trigger
        "total_pnl":      total,
        "peak_pnl":       round(peak, 2),
        "drawdown_usd":   drawdown,
        "recent_n":       len(recent),
        "recent_avg_usd": recent_avg,
        "thresholds":     {"min_trades":       LIVE_HALT_MIN_TRADES,
                           "max_loss_usd":     LIVE_HALT_MAX_LOSS_USD,
                           "max_drawdown_usd": LIVE_HALT_MAX_DRAWDOWN_USD,
                           "window":           LIVE_HALT_WINDOW,
                           "min_avg_usd":      LIVE_HALT_MIN_AVG_USD},
        "reset_at":       LIVE_HALT_RESET_AT or None,
    }


def _live_halt_status(force: bool = False) -> dict[str, Any]:
    """Current circuit-breaker state, cached 5 min. Real money fails SAFE:
    if the record can't be read and there's no cached state, live entries
    are treated as halted rather than trading blind."""
    global _live_halt_cache
    now = time.time()
    ts, val = _live_halt_cache
    if not force and val and now - ts < _LIVE_HALT_CACHE_TTL:
        return val
    try:
        if _supabase_client is None:
            raise RuntimeError("Supabase unavailable")
        # Load ALL rows and let _match_order_rows classify accounts — the
        # same path /purgatory/pnl takes. Filtering to paper=false in SQL
        # produced a different trade set than the P&L view (rows with a
        # null flag classify as live in the pairing but were excluded by
        # the eq filter), so the breaker and the dashboard disagreed
        # (16 trades/+$1,324 vs 14/+$1,505 on 9/16). One data path now.
        trades = [t for t in _match_order_rows(_fetch_all_order_rows())
                  if t["account"] == "live"]
    except Exception as exc:  # noqa: BLE001
        log.warning("Live-halt record query failed: %s", exc)
        if val:
            return val   # stale-on-error beats trading blind or flapping
        return {"halted": True, "reason": "live trade record unavailable — failing safe",
                "n_trades": None, "wins": None, "win_rate_pct": None, "total_pnl": None,
                "thresholds": None, "reset_at": LIVE_HALT_RESET_AT or None}
    status = _evaluate_live_halt(trades)
    _live_halt_cache = (now, status)
    return status


# --- Persistent one-shot markers (app_state) ---
# Slack "once" guards used to be process globals; a redeploy reset them and
# re-posted the live-halt alert and the retros. Markers now live in the
# app_state table (supabase_app_state.sql) with an in-memory mirror, so a
# missing table degrades to the old behaviour instead of failing.
_APP_STATE_TABLE = "app_state"
_app_state_mem: dict[str, Any] = {}
_app_state_lock = threading.Lock()


def _state_get(key: str) -> Any:
    with _app_state_lock:
        if key in _app_state_mem:
            return _app_state_mem[key]
    if _supabase_client is None:
        return None
    try:
        res = _supabase_client.table(_APP_STATE_TABLE).select("value").eq("key", key).limit(1).execute()
        val = (res.data or [{}])[0].get("value") if res.data else None
    except Exception as exc:  # noqa: BLE001
        log.debug("app_state read failed for %s: %s", key, exc)
        return None
    with _app_state_lock:
        _app_state_mem[key] = val
    return val


def _state_set(key: str, value: Any) -> None:
    with _app_state_lock:
        _app_state_mem[key] = value
    if _supabase_client is None:
        return
    try:
        _supabase_client.table(_APP_STATE_TABLE).upsert({"key": key, "value": value, "updated_at": _now_iso()}).execute()
    except Exception as exc:  # noqa: BLE001
        log.warning("app_state write failed for %s: %s", key, exc)


def _notify_live_halt_once(status: dict[str, Any]) -> None:
    """One Slack alert per halt episode. An episode is identified by the
    breaker's reset_at (a LIVE_HALT_RESET_AT resume starts a new one), so
    the marker survives redeploys and never re-fires for the same halt."""
    global _live_halt_slacked
    if not status.get("halted"):
        _live_halt_slacked = False
        if _state_get("live_halt_notified") is not None:
            _state_set("live_halt_notified", None)
        return
    episode = str(status.get("reset_at") or "no-reset")
    if _state_get("live_halt_notified") == episode:
        _live_halt_slacked = True
        return
    _post_slack_text(
        f"🛑 *LIVE TRADING HALTED* — {status.get('reason')}. "
        f"Live entries are suspended (open positions still close normally); "
        f"paper trading and scoring continue. To resume after review, set "
        f"LIVE_HALT_RESET_AT to now so only newer trades count.")
    _live_halt_slacked = True
    _state_set("live_halt_notified", episode)


# Filter thresholds (env-overridable so we can tighten/loosen without redeploy)
# Default raised 0.05 → 0.10 after one week of data showed signals with
# breakout depth < 0.10% had only 32% win rate vs 49% for 0.10-0.20%.
PURGATORY_MIN_BREAKOUT_PCT = float(os.environ.get("PURGATORY_MIN_BREAKOUT_PCT", "0.10"))   # %
PURGATORY_TREND_FILTER_PCT = float(os.environ.get("PURGATORY_TREND_FILTER_PCT", "0.5"))    # %

# Time-of-day windows in ET. Windows with consistently bad outcomes are
# skipped (open-noise, lunch-chop, end-of-day-chaos). early_afternoon_chop
# (13:00-14:30) added after the 2026-07-08 retro: all three signals in that
# window lost, -$718 of the day's -$809. Note 7/7 had one winner there, so
# revisit once there's more data.
_CHOP_WINDOWS = {"open_first_15", "lunch_chop", "early_afternoon_chop", "close_chop"}

# Auto-disable thresholds for (ticker, direction) pairs
_AUTO_DISABLE_MIN_N = 10
_AUTO_DISABLE_MAX_WIN_RATE = 30.0     # %
_AUTO_DISABLE_MIN_AVG_FAV = -0.20     # %  (any pair worse than this avg is disabled)


def _parse_manual_disabled_pairs(raw: str) -> set[tuple[str, str, str]]:
    """Parse manual disable entries into (strategy, ticker, direction) triples.
    Accepts both 'strategy:TICKER:direction' and the legacy 2-part
    'TICKER:direction' form (which implies strategy='purgatory')."""
    out: set[tuple[str, str, str]] = set()
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk:
            continue
        parts = [p.strip() for p in chunk.split(":")]
        if len(parts) == 2:
            strat, t, d = "purgatory", parts[0].upper(), parts[1].lower()
        elif len(parts) == 3:
            strat, t, d = parts[0].lower(), parts[1].upper(), parts[2].lower()
        else:
            continue
        if strat and t and d in ("call", "put"):
            out.add((strat, t, d))
    return out


def _parse_live_pairs(raw: str) -> tuple[set[tuple[str, str, str]], dict[tuple[str, str, str], tuple[int, int]]]:
    """Parse LIVE_TRADING_PAIRS. Each entry is 'strategy:TICKER:direction'
    (or legacy 'TICKER:direction'), optionally followed by a time-of-day
    window '@HH:MM-HH:MM' in ET, inclusive at both ends, e.g.
    'purgatory:AAPL:call@09:45-11:30'. Returns (pairs, windows). A pair with
    a malformed window is DROPPED (not traded all day) — real money fails
    safe. Added 2026-10-06 so a pre-registered morning slice can go live
    without trading the pair's afternoon record."""
    pairs: set[tuple[str, str, str]] = set()
    windows: dict[tuple[str, str, str], tuple[int, int]] = {}
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        spec, _, win = chunk.partition("@")
        triples = _parse_manual_disabled_pairs(spec)
        if len(triples) != 1:
            if spec.strip():
                log.warning("LIVE_TRADING_PAIRS: unparseable entry %r ignored", chunk)
            continue
        triple = next(iter(triples))
        if win:
            m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", win)
            if not m:
                log.warning("LIVE_TRADING_PAIRS: bad window in %r — pair dropped (fail safe)", chunk)
                continue
            h1, m1, h2, m2 = (int(x) for x in m.groups())
            start, end = h1 * 60 + m1, h2 * 60 + m2
            if not (0 <= start < end <= 24 * 60 and m1 < 60 and m2 < 60):
                log.warning("LIVE_TRADING_PAIRS: inverted/invalid window in %r — pair dropped (fail safe)", chunk)
                continue
            windows[triple] = (start, end)
        pairs.add(triple)
    return pairs, windows


def _fmt_window(w: tuple[int, int] | None) -> str | None:
    if not w:
        return None
    return f"{w[0] // 60:02d}:{w[0] % 60:02d}-{w[1] // 60:02d}:{w[1] % 60:02d}"


def _live_window_allows(strategy: str, ticker: str, direction: str,
                        bar_time_iso: str | None) -> tuple[bool, str]:
    """Time-of-day gate for the live leg. No window configured → allowed.
    Otherwise the SIGNAL BAR time (ET) must fall inside the window,
    inclusive at both ends — the same convention the promotion sweep and
    the pre-registration used (minutes-since-midnight between start and
    end). Unparseable bar time → not allowed (fail safe)."""
    w = LIVE_TRADING_WINDOWS.get((strategy, ticker, direction))
    if not w:
        return True, "no window"
    try:
        bt = pd.Timestamp(bar_time_iso).tz_convert("America/New_York")
        if pd.isna(bt):
            raise ValueError("NaT")
    except Exception:  # noqa: BLE001
        return False, f"bar time {bar_time_iso!r} unparseable; window {_fmt_window(w)} not verifiable"
    mins = bt.hour * 60 + bt.minute
    if w[0] <= mins <= w[1]:
        return True, f"bar {bt:%H:%M} ET inside window {_fmt_window(w)}"
    return False, f"bar {bt:%H:%M} ET outside live window {_fmt_window(w)}"


# Manually disabled pairs, on top of the automatic 30-day-record rule.
# AVGO:call added 2026-07-08: -$363 on the day, 30d avg favorable -0.16%
# (sits just above the -0.20% auto cutoff but has been a chronic drag).
# AVGO:put added 2026-08-13: 36.4% wr on n=11 honest-scored, net -0.066 —
# both AVGO sides now benched; the name chops through purgatory's levels.
PURGATORY_DISABLED_PAIRS = _parse_manual_disabled_pairs(
    os.environ.get("PURGATORY_DISABLED_PAIRS", "AVGO:call,AVGO:put,AAPL:call")
)

# Pairs promoted to the live (real-money) account, e.g. "purgatory:TSLA:call".
# The paper account keeps trading every STRATEGIES_TRADING signal regardless —
# live is additive, scoped to exactly these triples, and inert while empty.
# (Supersedes the short-lived TRADING_PAIRS_ALLOWLIST, which gated the single
# shared client before the accounts were separated.)
# Optional per-pair time-of-day window: "purgatory:AAPL:call@09:45-11:30"
# (ET, inclusive). Paper still trades the pair all day; only the live leg
# is gated. See _parse_live_pairs / _live_window_allows and GOING_LIVE.md.
LIVE_TRADING_PAIRS, LIVE_TRADING_WINDOWS = _parse_live_pairs(
    os.environ.get("LIVE_TRADING_PAIRS", "")
)

# Slack signal-alert scope: "all" (every signal), "trading" (only
# STRATEGIES_TRADING signals), or "live" (only signals that map to a
# LIVE_TRADING_PAIRS entry). Paper data collection keeps running silently
# in the narrower scopes; retros and live trade notifications always post.
# Default flipped all → live 8/31: with market_wave/orb_ntz/bb_squeeze
# un-muted for data collection the signal stream runs ~20+/day, and the
# owner asked for Slack to carry live-money traffic only.
SLACK_SIGNAL_SCOPE = os.environ.get("SLACK_SIGNAL_SCOPE", "live").strip().lower()


def _slack_scope_allows(sig: dict[str, Any]) -> bool:
    if SLACK_SIGNAL_SCOPE == "trading":
        return sig["strategy"] in STRATEGIES_TRADING
    if SLACK_SIGNAL_SCOPE == "live":
        return (sig["strategy"], sig["ticker"], sig["signal"]) in LIVE_TRADING_PAIRS
    return True


def _bar_window_category(bar_time_iso: str) -> str:
    """Classify a bar close time into a session window. Used both to filter
    out chop-zone signals and to annotate Slack alerts with the context."""
    try:
        bt = pd.Timestamp(bar_time_iso).tz_convert("America/New_York")
    except Exception:  # noqa: BLE001
        return "unknown"
    mins = bt.hour * 60 + bt.minute
    if mins < 570:        return "pre_market"          # before 9:30 ET
    if mins < 585:        return "open_first_15"       # 9:30 - 9:45 (chop)
    if mins < 600:        return "open_settle"         # 9:45 - 10:00
    if mins < 660:        return "prime_morning"       # 10:00 - 11:00 ⭐ 76% wr in data
    if mins < 690:        return "pre_lunch"           # 11:00 - 11:30
    if mins < 750:        return "lunch_chop"          # 11:30 - 12:30 (chop, 18% wr)
    if mins < 780:        return "post_lunch"          # 12:30 - 13:00
    if mins < 870:        return "early_afternoon_chop"  # 13:00 - 14:30 (chop, 7/8 retro)
    if mins < 900:        return "prime_afternoon"     # 14:30 - 15:00
    if mins < 915:        return "pre_close"           # 15:00 - 15:15
    if mins < 960:        return "close_chop"          # 15:15 - 16:00 (chop, 25% wr)
    return "after_hours"


_PRIME_WINDOWS = {"prime_morning", "prime_afternoon"}

_WINDOW_LABELS = {
    "pre_market":       "pre-market",
    "open_first_15":    "9:30–9:45 ET open",
    "open_settle":      "9:45–10:00 ET settle",
    "prime_morning":    "10:00–11:00 ET",
    "pre_lunch":        "11:00–11:30 ET",
    "lunch_chop":       "11:30–12:30 ET lunch",
    "post_lunch":       "12:30–13:00 ET",
    "early_afternoon_chop": "13:00–14:30 ET",
    "prime_afternoon":  "14:30–15:00 ET",
    "pre_close":        "15:00–15:15 ET",
    "close_chop":       "15:15–16:00 ET close",
    "after_hours":      "after hours",
    "unknown":          "unknown",
}


def _window_label(w: str) -> str:
    return _WINDOW_LABELS.get(w, w)


# Disabled-pairs cache. Recomputed every N minutes (cheap query).
_disabled_pairs_cache: tuple[float, set[tuple[str, str]]] = (0.0, set())
_DISABLED_CACHE_TTL = 600  # 10 min


def _get_disabled_pairs() -> set[tuple[str, str, str]]:
    """Return (strategy, ticker, direction) triples that consistently
    underperform over the last 30 days. Cached for 10 min so we don't
    re-query Supabase on every scan. Pairs are disabled when N >= 10 scored
    signals AND (win_rate <= 30% OR avg_favorable_15m < -0.20%)."""
    global _disabled_pairs_cache
    now = time.time()
    last_ts, last_val = _disabled_pairs_cache
    if now - last_ts < _DISABLED_CACHE_TTL:
        return last_val
    if _supabase_client is None:
        disabled = set(PURGATORY_DISABLED_PAIRS) | set(_HALTED_PAIRS)
        _disabled_pairs_cache = (now, disabled)
        return set(disabled)
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        rows = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("strategy, ticker, signal, outcome, favorable_15m")
            .gte("bar_time", since)
            .not_.is_("outcome", "null")
            .order("bar_time", desc=False)
        ))
    except Exception as exc:  # noqa: BLE001
        log.warning("Disabled-pairs query failed: %s", exc)
        disabled = set(PURGATORY_DISABLED_PAIRS) | set(_HALTED_PAIRS)
        _disabled_pairs_cache = (now, disabled)
        return set(disabled)

    buckets: dict[tuple[str, str, str], list[dict]] = {}
    for r in rows:
        k = (r.get("strategy") or "purgatory", r.get("ticker"), r.get("signal"))
        if not all(k):
            continue
        buckets.setdefault(k, []).append(r)

    disabled: set[tuple[str, str, str]] = set()
    for key, group in buckets.items():
        if len(group) < _AUTO_DISABLE_MIN_N:
            continue
        wins = sum(1 for r in group if r.get("outcome") == "win")
        win_rate = wins / len(group) * 100.0
        f15s = [float(r["favorable_15m"]) for r in group if r.get("favorable_15m") is not None]
        avg_fav = sum(f15s) / len(f15s) if f15s else 0.0
        if win_rate <= _AUTO_DISABLE_MAX_WIN_RATE or avg_fav < _AUTO_DISABLE_MIN_AVG_FAV:
            disabled.add(key)

    disabled |= PURGATORY_DISABLED_PAIRS
    disabled |= _HALTED_PAIRS
    _disabled_pairs_cache = (now, disabled)
    return disabled


def _check_purgatory_signal(ticker: str, bars: list[dict]) -> dict[str, Any] | None:
    """Detect a fresh Purgatory CALL or PUT signal on the latest closed bar.

    Conditions (CALL):
      ema5 > ema9 AND ema5 > vwap AND ema5 > ema30
                  AND ema9 > vwap AND ema9 > ema30
    PUT is the inverse. "Fresh" = previous bar did NOT satisfy the condition.

    Two extra filters applied on top of the raw condition (added after day-1
    retro showed ~44% of signals were noise during chop):

      • Breakout-depth filter: require |EMA5 − nearest opposing line
        (VWAP / EMA30)| / price >= PURGATORY_MIN_BREAKOUT_PCT. Kills signals
        where all four lines are clustered within a few cents.

      • Trend filter: skip CALL if the day's net move (open → current close)
        is below −PURGATORY_TREND_FILTER_PCT. Skip PUT if above
        +PURGATORY_TREND_FILTER_PCT. Don't fade strong one-way days.

    VWAP is intraday-only (resets each day). EMAs use the whole window so
    they're well-converged."""
    if not bars or len(bars) < 31:
        return None

    df = pd.DataFrame(bars)
    if df.empty:
        return None
    df["t"] = pd.to_datetime(df["t"], utc=True)
    df = df.sort_values("t").reset_index(drop=True)
    df["c"] = df["c"].astype(float)
    df["h"] = df["h"].astype(float)
    df["l"] = df["l"].astype(float)
    df["v"] = df["v"].astype(float)

    # EMAs across the whole window — gives stable values
    df["ema5"]  = df["c"].ewm(span=5,  adjust=False).mean()
    df["ema9"]  = df["c"].ewm(span=9,  adjust=False).mean()
    df["ema30"] = df["c"].ewm(span=30, adjust=False).mean()

    # Intraday VWAP — group by trading day, cumulative sum within each day.
    # Uses ET to define the day so a 9:30 ET open isn't split across UTC days.
    et_t = df["t"].dt.tz_convert("America/New_York")
    df["date"] = et_t.dt.date
    typ_price = (df["h"] + df["l"] + df["c"]) / 3
    df["tpv"] = typ_price * df["v"]
    df["cum_tpv"] = df.groupby("date")["tpv"].cumsum()
    df["cum_v"] = df.groupby("date")["v"].cumsum()
    df["vwap"] = df["cum_tpv"] / df["cum_v"].replace(0, np.nan)

    today_date = df["date"].iloc[-1]
    today_bars = df[df["date"] == today_date].reset_index(drop=True)
    if len(today_bars) < 2:
        return None

    prev = today_bars.iloc[-2]
    cur = today_bars.iloc[-1]

    def is_call(b: pd.Series) -> bool:
        try:
            return bool(
                b["ema5"] > b["ema9"]
                and b["ema5"] > b["vwap"] and b["ema5"] > b["ema30"]
                and b["ema9"] > b["vwap"] and b["ema9"] > b["ema30"]
            )
        except (TypeError, ValueError):
            return False

    def is_put(b: pd.Series) -> bool:
        try:
            return bool(
                b["ema5"] < b["ema9"]
                and b["ema5"] < b["vwap"] and b["ema5"] < b["ema30"]
                and b["ema9"] < b["vwap"] and b["ema9"] < b["ema30"]
            )
        except (TypeError, ValueError):
            return False

    signal_type: str | None = None
    if is_call(cur) and not is_call(prev):
        signal_type = "call"
    elif is_put(cur) and not is_put(prev):
        signal_type = "put"
    if not signal_type:
        return None

    cur_price = float(cur["c"])
    cur_ema5  = float(cur["ema5"])
    cur_ema30 = float(cur["ema30"])
    cur_vwap  = float(cur["vwap"])

    # --- Filter B: breakout depth ---
    # For CALL: how far is EMA5 above the highest "purgatory line" (VWAP/EMA30)?
    # For PUT: how far below the lowest? Express as % of current price.
    if signal_type == "call":
        opposing = max(cur_vwap, cur_ema30)
        depth_pct = (cur_ema5 - opposing) / cur_price * 100.0
    else:  # put
        opposing = min(cur_vwap, cur_ema30)
        depth_pct = (opposing - cur_ema5) / cur_price * 100.0

    if depth_pct < PURGATORY_MIN_BREAKOUT_PCT:
        log.info("Purgatory filter (%s): breakout depth %.3f%% < %.3f%% threshold — skipping",
                 ticker, depth_pct, PURGATORY_MIN_BREAKOUT_PCT)
        return None

    # --- Filter E: trend filter ---
    # Skip CALL if day is clearly down; skip PUT if day is clearly up.
    day_open = float(today_bars.iloc[0]["o"])
    day_move_pct = (cur_price - day_open) / day_open * 100.0 if day_open else 0.0
    if signal_type == "call" and day_move_pct < -PURGATORY_TREND_FILTER_PCT:
        log.info("Purgatory filter (%s CALL): day move %.2f%% too bearish — skipping",
                 ticker, day_move_pct)
        return None
    if signal_type == "put" and day_move_pct > PURGATORY_TREND_FILTER_PCT:
        log.info("Purgatory filter (%s PUT): day move %.2f%% too bullish — skipping",
                 ticker, day_move_pct)
        return None

    bar_time_iso = cur["t"].isoformat()

    # --- Filter: time-of-day chop windows ---
    window = _bar_window_category(bar_time_iso)
    if window in _CHOP_WINDOWS:
        log.info("Purgatory filter (%s %s): bar in chop window '%s' — skipping",
                 ticker, signal_type, window)
        return None

    # --- Filter: auto-disabled (strategy, ticker, direction) pairs ---
    if ("purgatory", ticker, signal_type) in _get_disabled_pairs():
        log.info("Purgatory filter (%s %s): pair auto-disabled (poor 30d record) — skipping",
                 ticker, signal_type)
        return None

    return {
        "ticker":       ticker,
        "signal":       signal_type,
        "bar_time":     bar_time_iso,
        "price":        cur_price,
        "ema5":         cur_ema5,
        "ema9":         float(cur["ema9"]),
        "ema30":        cur_ema30,
        "vwap":         cur_vwap,
        "depth_pct":    depth_pct,
        "day_move_pct": day_move_pct,
        "window":       window,
    }


# ----------------------------- Multi-strategy registry -----------------------------
#
# Four detectors run alongside Purgatory, signals-only: they log + alert but
# place no orders until promoted into STRATEGIES_TRADING after ~2 weeks of
# scored outcomes show an edge (promotion gate: >=30 scored, >=50% wr,
# avg favorable_15m > +0.05%).
#
# Purgatory keeps its 4-min bars and internal filters untouched. The new
# detectors share one 1-min indicator frame per ticker per pass
# (_build_intraday_context) — computed once, passed to all four.

_ALL_STRATEGIES = ("purgatory", "orb", "vwap_reversion", "ema_pullback", "bb_squeeze", "orb_ntz", "pd_level", "vwap_reclaim", "market_wave", "kronos")

_STRATEGY_LABELS = {
    "purgatory":      "PURG",
    "orb":            "ORB",
    "vwap_reversion": "VWAP-R",
    "ema_pullback":   "EMA-PB",
    "bb_squeeze":     "BB-SQZ",
    "orb_ntz":        "ORB-NTZ",
    "pd_level":       "PD-LVL",
    "vwap_reclaim":   "VWAP-RC",
    "market_wave":    "MWAVE",
    "kronos":         "KRONOS",
}

# Per-strategy chop-window skips. Deliberately NOT the global _CHOP_WINDOWS:
# VWAP reversion's prime window is exactly the midday chop Purgatory avoids.
_STRATEGY_SKIP_WINDOWS: dict[str, set[str]] = {
    "purgatory":      set(),   # detector applies _CHOP_WINDOWS internally
    "orb":            set(),   # active window 9:45-11:00 is the constraint
    "vwap_reversion": set(),   # active window 11:00-14:30 is the constraint
    "ema_pullback":   {"open_first_15", "close_chop"},
    # bb_squeeze: 8/13 retro (n=106 honest-scored) — lunch ran 32.5% wr
    # (n=40) and 13:00-14:30 ran 32.3% (n=31), while the windows around
    # them ran 66.7% (11:00-11:30) and 75.0% (12:30-13:00). Squeeze
    # breakouts during the dead zones are overwhelmingly false starts.
    "bb_squeeze":     {"open_first_15", "lunch_chop", "early_afternoon_chop", "close_chop"},
    "orb_ntz":        set(),   # engine enforces its own 9:45-11:00 window
    "pd_level":       {"open_first_15", "close_chop"},
    "vwap_reclaim":   {"open_first_15", "close_chop"},
    # market_wave: waves haven't formed in the opening 15 min, and the
    # closing-cliff rule applies to any 15-min-horizon reversion entry.
    "market_wave":    {"open_first_15", "close_chop"},
    # kronos: an off-box ML forecaster posting via /purgatory/external-signal.
    # Opening chaos and the last-minutes scoring cliff apply to it like any
    # other 15-min-horizon signal.
    "kronos":         {"open_first_15", "close_chop"},
}

# Cooldown between signals, per (strategy, ticker, direction) — except
# bb_squeeze which cools down per ticker regardless of direction.
# Purgatory gets 0 to preserve its existing fresh-cross-only behavior.
_STRATEGY_COOLDOWN_MIN = {
    "purgatory": 0, "orb": 30, "vwap_reversion": 30, "ema_pullback": 30, "bb_squeeze": 60,
    # orb_ntz: the engine allows one signal per direction per day and the
    # bar_time dedupe kills replays, so no extra cooldown is needed.
    "orb_ntz": 0,
    # pd_level: first-break-per-direction-per-day logic makes it stateless.
    "pd_level": 0,
    # vwap_reclaim: "a couple failed attempts before it actually breaks" is
    # normal for this setup, so re-fires are allowed — throttled, not blocked.
    "vwap_reclaim": 30,
    # market_wave: a wave that keeps sliding re-arms the trigger every green
    # bar; the cooldown keeps one wave from spamming a ladder of entries.
    "market_wave": 30,
    # kronos: the runner has its own cadence, but a server-side throttle
    # protects against a buggy or duplicate runner spamming alerts.
    "kronos": 30,
}
_STRATEGY_TICKER_SCOPE_COOLDOWN = {"bb_squeeze"}
_strategy_last_fired: dict[tuple, float] = {}


def _parse_strategy_csv(env_name: str, default: tuple[str, ...] | set[str]) -> set[str]:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return set(default)
    vals = {x.strip().lower() for x in raw.split(",") if x.strip()}
    unknown = vals - set(_ALL_STRATEGIES)
    if unknown:
        log.warning("%s contains unknown strategies %s — ignored", env_name, sorted(unknown))
    return vals & set(_ALL_STRATEGIES)


# Raw ORB dropped from the default roster 7/16: 17% wr on its 30d record
# while ORB-NTZ (break + retest) ran 50% — the retest variant supersedes it.
# 2026-12-16: ema_pullback, vwap_reversion, bb_squeeze and market_wave are
# off the paper roster (detectors don't run). vwap_reclaim stays enabled
# but only ORCL puts fire (see _signal_suppressed). Re-enable a name via
# STRATEGIES_ENABLED — that env replaces this default entirely.
_DEFAULT_DISABLED = {"orb", "ema_pullback", "vwap_reversion", "bb_squeeze", "market_wave"}
_DEFAULT_ENABLED = tuple(k for k in _ALL_STRATEGIES if k not in _DEFAULT_DISABLED)
STRATEGIES_ENABLED = _parse_strategy_csv("STRATEGIES_ENABLED", _DEFAULT_ENABLED)
# Paper orders: purgatory (calls, plus the SPCX put exception), pd_level
# calls, orb_ntz (calls, plus puts), and vwap_reclaim (ORCL puts only).
# STRATEGIES_TRADING on Render replaces this set entirely.
STRATEGIES_TRADING = _parse_strategy_csv(
    "STRATEGIES_TRADING", {"purgatory", "pd_level", "orb_ntz", "vwap_reclaim"}) & STRATEGIES_ENABLED


def _parse_direction_csv(env_name: str = "TRADING_DIRECTIONS") -> set[str]:
    """Which signal directions may place orders. Default is calls only.
    Signals of a switched-off direction are still detected and scored —
    they just never become positions, except the paper-only put exceptions
    in _paper_direction_allowed. Puts were the 90-day loser (purgatory
    puts −$7.3k vs calls +$3.4k) and lose under every stop rule.
    An unset or all-unknown value falls back to calls, not to both:
    a bad env must not turn puts back on."""
    raw = os.environ.get(env_name, "").strip().lower()
    if not raw:
        return {"call"}
    vals = {x.strip() for x in raw.split(",") if x.strip()}
    unknown = vals - {"call", "put"}
    if unknown:
        log.warning("%s contains unknown directions %s — ignored", env_name, sorted(unknown))
    return (vals & {"call", "put"}) or {"call"}


TRADING_DIRECTIONS = _parse_direction_csv()

# Hard halt. Applied on top of PURGATORY_DISABLED_PAIRS and the auto-disable
# window, so an env override of the pair list cannot re-open it. Re-enable
# is a code change. AAPL calls were the live pair and are halted.
_HALTED_PAIRS = {("purgatory", "AAPL", "call")}


def _paper_direction_allowed(strategy: str, ticker: str, direction: str) -> bool:
    """Paper orders only. Puts are off unless listed here, and two strategies
    stay narrowed even when TRADING_DIRECTIONS includes put:
      orb_ntz puts (any ticker), vwap_reclaim ORCL puts, purgatory SPCX puts.
    vwap_reclaim is otherwise off (no calls, no other puts). Live never uses
    this function — those three puts are paper-only."""
    if (strategy, ticker, direction) in _HALTED_PAIRS:
        return False
    if strategy not in STRATEGIES_TRADING:
        return False
    if strategy == "vwap_reclaim":
        return direction == "put" and ticker.upper() == "ORCL"
    if strategy == "purgatory" and direction == "put":
        return ticker.upper() == "SPCX"
    if strategy == "orb_ntz" and direction == "put":
        return True
    return direction in TRADING_DIRECTIONS


def _live_direction_allowed(strategy: str, ticker: str, direction: str) -> bool:
    """Live orders follow TRADING_DIRECTIONS only. The paper put exceptions
    and the vwap_reclaim / purgatory-put narrowing do not open a live leg."""
    if (strategy, ticker, direction) in _HALTED_PAIRS:
        return False
    if direction not in TRADING_DIRECTIONS:
        return False
    if strategy == "vwap_reclaim":
        return False
    if strategy == "purgatory" and direction == "put":
        return False
    return strategy in STRATEGIES_TRADING


def _signal_suppressed(sig: dict[str, Any]) -> bool:
    """Drop a signal before alert/persist. vwap_reclaim is off except ORCL
    puts; halted pairs never alert. Other put signals still score — they
    just don't trade (see _paper_direction_allowed)."""
    strategy, ticker, direction = sig.get("strategy"), sig.get("ticker"), sig.get("signal")
    if (strategy, ticker, direction) in _HALTED_PAIRS:
        return True
    if strategy == "vwap_reclaim" and not (direction == "put" and str(ticker or "").upper() == "ORCL"):
        return True
    return False

# --- Strategy kill gate (auto-mute) ---
#
# The rollout plan's "< 35% win rate after 30 scored signals → disable"
# rule, enforced by the system instead of a weekly human review. A
# signals-only strategy whose trailing-30d honest-scored record (scored
# from alerted_at, i.e. post-scorer-fix rows only) breaches the gate is
# benched: its detector stops running until the record recovers or an env
# override rescues it. Trading strategies are never auto-muted — demoting
# live trading is a human decision.
STRATEGY_MUTE_MIN_N = int(os.environ.get("STRATEGY_MUTE_MIN_N", "30"))
STRATEGY_MUTE_MAX_WIN_RATE = float(os.environ.get("STRATEGY_MUTE_MAX_WIN_RATE", "35"))
STRATEGY_MUTE_MIN_NET_F15 = float(os.environ.get("STRATEGY_MUTE_MIN_NET_F15", "-0.05"))
# Default never-mute roster (8/31): strategies whose kill-gate verdicts are
# frozen on evidence we already know is incomplete or unfair, kept firing for
# data collection (they remain signals-only and cannot trade):
#   market_wave — benched at n=79 / 57.0% wr / net -0.055, 0.005 past the
#     gate, after 6 sessions; the best signals-only win rate on the board
#     deserves a real sample before a verdict sticks.
#   orb_ntz — benched on the generic +15m metric (net -0.052) that the plan
#     branch above exists to replace; plan verdicts are still backfilling.
#   bb_squeeze — its muted record (30.6% wr) is mostly pre-8/13 signals from
#     windows the 8/13 skip-window config no longer allows; the new config
#     never got a clean run.
# The four genuinely-dead strategies (vwap_reversion, ema_pullback, pd_level,
# vwap_reclaim) stay gate-managed. Env override replaces this list entirely.
STRATEGIES_NEVER_MUTE = _parse_strategy_csv(
    "STRATEGIES_NEVER_MUTE", {"market_wave", "orb_ntz", "bb_squeeze"})
_muted_strategies_cache: tuple[float, dict[str, dict]] = (0.0, {})


def _breaches_kill_gate(n: int, win_rate_pct: float, net_avg_f15: float | None) -> bool:
    """Mute when the record is both large enough to mean something and
    shows either a sub-threshold win rate or persistently negative net
    expectancy (no path to promotion)."""
    if n < STRATEGY_MUTE_MIN_N:
        return False
    if win_rate_pct < STRATEGY_MUTE_MAX_WIN_RATE:
        return True
    return net_avg_f15 is not None and net_avg_f15 < STRATEGY_MUTE_MIN_NET_F15


_kill_gate_plan_select_ok = True    # False once PostgREST rejects `plan:meta->plan` (legacy select from then on)


def _kill_gate_rows() -> list[dict]:
    """The kill gate's 30 days of scored signals. Same filters and the same
    single (unpaged) request as always; only the projection changed on
    2026-12-27: the gate reads nothing of `meta` but `meta.plan`, so that
    one key is selected and handed on as meta={"plan": ...}. Raises on a
    failed read."""
    global _kill_gate_plan_select_ok
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

    def _run(columns: str) -> list[dict]:
        res = (
            _supabase_client.table("purgatory_signals")
            .select(columns)
            .gte("bar_time", since)
            .not_.is_("outcome", "null")
            .eq("scored_from", "alerted_at")
            .execute()
        )
        return list(res.data or [])

    if _kill_gate_plan_select_ok:
        try:
            rows = _run("strategy, outcome, favorable_15m, plan:meta->plan")
        except Exception as exc:  # noqa: BLE001
            if not _looks_like_schema_rejection(exc):
                raise
            _kill_gate_plan_select_ok = False
            log.warning("Kill-gate plan select rejected (%s); using the full meta select for this process", exc)
        else:
            for r in rows:
                r["meta"] = {"plan": r.pop("plan", None)}
            return rows
    return _run("strategy, outcome, favorable_15m, meta")


def _get_muted_strategies() -> dict[str, dict[str, Any]]:
    """Return {strategy: {n, win_rate_pct, net_avg_f15}} for every
    signals-only strategy currently benched by the kill gate. Cached for
    10 min (same TTL as the disabled-pairs check)."""
    global _muted_strategies_cache
    now = time.time()
    ts, val = _muted_strategies_cache
    if now - ts < _DISABLED_CACHE_TTL:
        return val
    if _supabase_client is None:
        _muted_strategies_cache = (now, {})
        return {}
    try:
        rows = _kill_gate_rows()
    except Exception as exc:  # noqa: BLE001
        log.warning("Muted-strategies query failed: %s", exc)
        _muted_strategies_cache = (now, {})
        return {}

    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r.get("strategy") or "purgatory", []).append(r)

    muted: dict[str, dict[str, Any]] = {}
    for k, g in groups.items():
        if k in STRATEGIES_TRADING or k in STRATEGIES_NEVER_MUTE:
            continue
        if k in _PLAN_SCORED_STRATEGIES:
            # Judge on the strategy's own exit plan (meta.plan), not the
            # +15m checkpoint — the checkpoint grades a hold style these
            # signals were never designed for. Until enough plan scores
            # exist, fall back to the generic numbers below.
            plans = [r["meta"]["plan"] for r in g
                     if isinstance(r.get("meta"), dict) and isinstance(r["meta"].get("plan"), dict)]
            if len(plans) >= STRATEGY_MUTE_MIN_N:
                n = len(plans)
                wr = sum(1 for p in plans if p.get("outcome") == "win") / n * 100.0
                nets = [float(p["net_pct"]) for p in plans if p.get("net_pct") is not None]
                net = sum(nets) / len(nets) if nets else None
                if _breaches_kill_gate(n, wr, net):
                    muted[k] = {"n": n, "win_rate_pct": round(wr, 1),
                                "net_avg_f15": round(net, 3) if net is not None else None,
                                "scoring": "plan"}
                continue
        n = len(g)
        wins = sum(1 for r in g if r.get("outcome") == "win")
        wr = wins / n * 100.0
        f15 = [float(r["favorable_15m"]) for r in g if r.get("favorable_15m") is not None]
        net = (sum(f15) / len(f15) - _signal_round_trip_cost_pct()) if f15 else None
        if _breaches_kill_gate(n, wr, net):
            muted[k] = {"n": n, "win_rate_pct": round(wr, 1),
                        "net_avg_f15": round(net, 3) if net is not None else None}
    if muted != val:
        log.info("Strategy kill gate: muted=%s", sorted(muted) or "none")
    _muted_strategies_cache = (now, muted)
    return muted

# Strategy tuning knobs (env-overridable)
ORB_RANGE_MINUTES = int(os.environ.get("ORB_RANGE_MINUTES", "15"))
ORB_VOL_MULT = float(os.environ.get("ORB_VOL_MULT", "1.5"))
ORB_CUTOFF_ET = os.environ.get("ORB_CUTOFF_ET", "11:00").strip()
VWAPR_SIGMA = float(os.environ.get("VWAPR_SIGMA", "2.0"))
VWAPR_WINDOW_ET = os.environ.get("VWAPR_WINDOW_ET", "11:00-14:30").strip()
# Default raised 15 → 30 after 7/9-7/10 data (n=66): signals in trends
# >= 30 bars old ran 38% wr with +0.065% avg favorable vs 35% / -0.052%
# for younger trends. Also cuts signal volume ~40% (it was 55% of all
# signals). Small sample — revisit after the validation window.
EMA_PB_TREND_BARS = int(os.environ.get("EMA_PB_TREND_BARS", "30"))
BB_SQUEEZE_PCTILE = float(os.environ.get("BB_SQUEEZE_PCTILE", "25"))
BB_VOL_MULT = float(os.environ.get("BB_VOL_MULT", "1.5"))
# Lighter than ORB's 1.5x — the prev-day level itself is the main filter.
PD_LEVEL_VOL_MULT = float(os.environ.get("PD_LEVEL_VOL_MULT", "1.2"))

# VWAP reclaim knobs. The margin filter is the "wait for a real CLOSE
# across, not a wick-through" rule: a reclaim only counts when the close
# clears VWAP by this % of price. Retest tolerance bounds how close the
# pullback must come back to VWAP (and how much closing violation it may
# show) before the bounce bar triggers the second entry.
VWAPX_VOL_MULT = float(os.environ.get("VWAPX_VOL_MULT", "1.2"))
VWAPX_MARGIN_PCT = float(os.environ.get("VWAPX_MARGIN_PCT", "0.05"))
VWAPX_RETEST_TOL_PCT = float(os.environ.get("VWAPX_RETEST_TOL_PCT", "0.05"))
VWAPX_MIN_BARS_HELD = int(os.environ.get("VWAPX_MIN_BARS_HELD", "10"))
# Market Wave (intraday adaptation of Arch Public's laddered swing-reversion
# "recipes", signals-only trial 8/22). Scope = trailing wave lookback in
# 1-min bars; swing = how far price must still sit beyond the wave extreme
# when the turn bar prints. Their per-recipe knobs (buffers, thresholds,
# trade-size ladders) collapse into these two — the honest scorer decides
# whether the entry has any edge before sizing ever matters. Swing default
# calibrated on an 8/12-8/21 1-min replay across the 10-ticker watchlist:
# 0.50% → 31 signals/day, 0.60% → 26/day, 0.75% → ~19/day mostly in the
# names that move (MSTR/SMCI/INTC/TSLA), 1.0% → 11/day.
MW_SCOPE_BARS = int(os.environ.get("MW_SCOPE_BARS", "60"))
MW_SWING_PCT = float(os.environ.get("MW_SWING_PCT", "0.75"))

# ORB+NTZ (break + retest + next-candle entry; see orb_ntz_strategy.py)
ORB_NTZ_MIN_CONFLUENCE = int(os.environ.get("ORB_NTZ_MIN_CONFLUENCE", "0"))
ORB_NTZ_REQUIRE_TREND = os.environ.get("ORB_NTZ_REQUIRE_TREND", "").strip() in ("1", "true", "yes")

# Estimated round-trip spread cost in % of the UNDERLYING's move, applied
# when classifying signal outcomes (win/flat/loss) so the promotion gate
# approximates tradeable P&L rather than frictionless moves. ~0.05% covers
# a liquid ATM option's bid/ask crossed twice, delta-adjusted; wider-spread
# names cost more, so this default is deliberately on the punitive side.
SIGNAL_SPREAD_COST_PCT = float(os.environ.get("SIGNAL_SPREAD_COST_PCT", "0.05"))
# Regulatory round-trip on a long option, same units (percent of the
# underlying, delta-adjusted). Alpaca's option commission is $0. OCC
# clearing is $0.02/contract and the options regulatory fee is about
# $0.02/contract, both charged per side → ~$0.08 round trip. On a
# reference ATM contract (premium $1.50, spot $150, delta 0.5, leverage
# ≈ 50) that is $0.08 / $150 / 50 ≈ 0.001% of the underlying. Small next
# to the spread and the ±0.10 win/flat band; included so the label matches
# a real ticket instead of a frictionless print.
SIGNAL_FEE_COST_PCT = float(os.environ.get("SIGNAL_FEE_COST_PCT", "0.001"))
# Outcome rule id stored on purgatory_signals.meta so rows scored as
# "best favourable print inside 30 minutes" can be relabeled to the
# 15-minute exit without a schema change.
_OUTCOME_RULE = "hold15_spread_fee"
_OUTCOME_WIN_ABOVE = 0.10    # net % of underlying; strictly above → win
_OUTCOME_FLAT_ABOVE = -0.10  # net % above this (and not a win) → flat


def _signal_round_trip_cost_pct() -> float:
    """Spread + regulatory fees, in percent of the underlying."""
    return SIGNAL_SPREAD_COST_PCT + SIGNAL_FEE_COST_PCT


def _classify_hold_outcome(favorable_15m: float | None,
                           spread_pct: float | None = None,
                           fee_pct: float | None = None) -> str | None:
    """Win/flat/loss for a 15-minute exit, net of the option spread and
    fees. None when the +15m price is missing — callers must not fall
    back to an earlier or later horizon (that best-of-30 rule is what
    inflated the leaderboard)."""
    if favorable_15m is None:
        return None
    spread = SIGNAL_SPREAD_COST_PCT if spread_pct is None else spread_pct
    fee = SIGNAL_FEE_COST_PCT if fee_pct is None else fee_pct
    net = float(favorable_15m) - spread - fee
    if net > _OUTCOME_WIN_ABOVE:
        return "win"
    if net > _OUTCOME_FLAT_ABOVE:
        return "flat"
    return "loss"


def _outcome_win_def() -> str:
    return (
        "15-minute underlying move, net of the option spread "
        f"({SIGNAL_SPREAD_COST_PCT:g}%) and regulatory fees "
        f"({SIGNAL_FEE_COST_PCT:g}%), clears +0.10%"
    )


def _parse_hhmm_to_mins(s: str, default_mins: int) -> int:
    try:
        h, m = s.strip().split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return default_mins


_ORB_CUTOFF_MIN = _parse_hhmm_to_mins(ORB_CUTOFF_ET, 660)
_PAPER_MORNING_HOLD_CUTOFF_MIN = _parse_hhmm_to_mins(PAPER_MORNING_HOLD_CUTOFF_ET, 630)
_vwapr_parts = VWAPR_WINDOW_ET.split("-")
_VWAPR_START_MIN = _parse_hhmm_to_mins(_vwapr_parts[0] if _vwapr_parts else "", 660)
_VWAPR_END_MIN = _parse_hhmm_to_mins(_vwapr_parts[1] if len(_vwapr_parts) > 1 else "", 870)


def _strategy_cooldown_ok(strategy: str, ticker: str, direction: str) -> bool:
    cd = _STRATEGY_COOLDOWN_MIN.get(strategy, 30)
    if cd <= 0:
        return True
    key = (strategy, ticker) if strategy in _STRATEGY_TICKER_SCOPE_COOLDOWN \
        else (strategy, ticker, direction)
    last = _strategy_last_fired.get(key)
    return last is None or (time.time() - last) >= cd * 60


def _strategy_mark_fired(strategy: str, ticker: str, direction: str) -> None:
    key = (strategy, ticker) if strategy in _STRATEGY_TICKER_SCOPE_COOLDOWN \
        else (strategy, ticker, direction)
    _strategy_last_fired[key] = time.time()


def _passes_common_strategy_filters(sig: dict[str, Any]) -> bool:
    """Window-skip + disabled-pairs + cooldown for the registry strategies.
    Purgatory self-filters windows and disabled pairs inside its detector,
    so only the (no-op) cooldown applies to it here."""
    strat = sig["strategy"]
    if strat != "purgatory":
        if sig.get("window") in _STRATEGY_SKIP_WINDOWS.get(strat, set()):
            return False
        if (strat, sig["ticker"], sig["signal"]) in _get_disabled_pairs():
            log.info("%s filter (%s %s): pair disabled — skipping",
                     strat, sig["ticker"], sig["signal"])
            return False
    return _strategy_cooldown_ok(strat, sig["ticker"], sig["signal"])


def _build_intraday_context(bars: list[dict]) -> dict[str, Any] | None:
    """One shared 1-min indicator frame per ticker per scan pass, consumed
    by every non-purgatory detector. Column conventions mirror the purgatory
    detector: EMAs warm up over the whole fetched window, VWAP resets per ET
    day using typical price. The volume-weighted band sigma uses the
    identity Var = E[p²] − E[p]² (both expectations volume-weighted), which
    keeps it O(n) instead of re-scanning the session per bar.

    `today` keeps the frame's positional index labels so detectors can do
    trailing-window arithmetic against the full frame (BB squeeze needs
    yesterday's bars in its 120-bar percentile window)."""
    if not bars or len(bars) < 30:
        return None
    df = pd.DataFrame(bars)
    df["t"] = pd.to_datetime(df["t"], utc=True)
    df = df.sort_values("t").reset_index(drop=True)
    for col in ("o", "h", "l", "c", "v"):
        df[col] = df[col].astype(float)
    et_t = df["t"].dt.tz_convert("America/New_York")
    df["date"] = et_t.dt.date
    df["mins"] = et_t.dt.hour * 60 + et_t.dt.minute

    df["ema9"] = df["c"].ewm(span=9, adjust=False).mean()
    df["ema21"] = df["c"].ewm(span=21, adjust=False).mean()
    df["ema30"] = df["c"].ewm(span=30, adjust=False).mean()

    typ = (df["h"] + df["l"] + df["c"]) / 3
    df["_tpv"] = typ * df["v"]
    df["_cv"] = df["c"] * df["v"]
    df["_c2v"] = df["c"] * df["c"] * df["v"]
    g = df.groupby("date")
    cum_v = g["v"].cumsum().replace(0, np.nan)
    df["vwap"] = g["_tpv"].cumsum() / cum_v
    # Band sigma from CLOSE dispersion (not typical price): the reversion
    # trigger compares closes to the band, and closes are noisier than
    # typical prices — a typ-based sigma makes the band too tight and
    # "prev bar inside band" rarely holds.
    ec = g["_cv"].cumsum() / cum_v
    ec2 = g["_c2v"].cumsum() / cum_v
    df["vwap_sigma"] = np.sqrt((ec2 - ec ** 2).clip(lower=0))

    mid = df["c"].rolling(20).mean()
    sd = df["c"].rolling(20).std(ddof=0)
    df["bb_up"] = mid + 2 * sd
    df["bb_lo"] = mid - 2 * sd
    df["bb_bw"] = (df["bb_up"] - df["bb_lo"]) / mid.replace(0, np.nan)
    # Trailing percentile threshold, excluding the current bar. min_periods
    # lets the squeeze test work from ~bar 90 of a session instead of
    # requiring the full 120-bar history (a fresh day plus sparse pre-market
    # IEX bars often won't have 140 bars until midday).
    df["bb_bw_thresh"] = (df["bb_bw"].shift(1)
                          .rolling(120, min_periods=60)
                          .quantile(BB_SQUEEZE_PCTILE / 100.0))
    # 75th percentile guards against a degenerate flat-bandwidth history:
    # a real squeeze must also be compressed vs the wider distribution,
    # not just "lowest quartile of values that are all identical".
    df["bb_bw_q75"] = (df["bb_bw"].shift(1)
                       .rolling(120, min_periods=60)
                       .quantile(0.75))

    # Trailing 20-bar average volume, excluding the current bar
    df["vol20"] = df["v"].shift(1).rolling(20).mean()

    today_date = df["date"].iloc[-1]
    today = df[(df["date"] == today_date) & (df["mins"] >= 570) & (df["mins"] < 960)]
    if len(today) < 2:
        return None
    return {"df": df, "today": today}


def _mk_strategy_signal(strategy: str, ticker: str, direction: str,
                        cur: Any, meta: dict[str, Any]) -> dict[str, Any]:
    bar_time_iso = cur["t"].isoformat()
    return {
        "strategy": strategy,
        "ticker":   ticker,
        "signal":   direction,
        "bar_time": bar_time_iso,
        "price":    float(cur["c"]),
        "window":   _bar_window_category(bar_time_iso),
        "meta":     meta,
    }


def _check_orb_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Opening Range Breakout: first 1-min close beyond the 9:30-9:45 ET
    range on >=1.5x volume, entries 9:45-11:00 ET only. The first-breakout
    requirement makes it stateless: at most one chance per direction per
    day, and a breakout bar that fails the volume filter forfeits it."""
    today = ctx["today"]
    or_end = 570 + ORB_RANGE_MINUTES
    cur = today.iloc[-1]
    if not (or_end <= cur["mins"] < _ORB_CUTOFF_MIN):
        return None
    or_bars = today[today["mins"] < or_end]
    # IEX can miss quiet minutes; accept a mostly-complete range
    if len(or_bars) < max(3, ORB_RANGE_MINUTES - 5):
        return None
    or_high = float(or_bars["h"].max())
    or_low = float(or_bars["l"].min())
    rng_pct = (or_high - or_low) / float(cur["c"]) * 100.0
    if not (0.10 <= rng_pct <= 1.50):
        return None

    post = today[today["mins"] >= or_end].reset_index(drop=True)
    if len(post) < 1:
        return None
    last = len(post) - 1
    above = post.index[post["c"] > or_high]
    below = post.index[post["c"] < or_low]
    direction = None
    if len(above) and above[0] == last:
        direction = "call"
    elif len(below) and below[0] == last:
        direction = "put"
    if not direction:
        return None

    vol20 = float(cur["vol20"]) if cur["vol20"] == cur["vol20"] else 0.0  # NaN guard
    if vol20 <= 0:
        return None
    vol_ratio = float(cur["v"]) / vol20
    if vol_ratio < ORB_VOL_MULT:
        return None

    return _mk_strategy_signal("orb", ticker, direction, cur, {
        "or_high":      round(or_high, 4),
        "or_low":       round(or_low, 4),
        "or_range_pct": round(rng_pct, 3),
        "vol_ratio":    round(vol_ratio, 2),
    })


def _check_vwap_reversion_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Fade a fresh close beyond the VWAP ± 2σ band, back toward VWAP.
    Only in the 11:00-14:30 ET chop, and never on trend days (reversion's
    documented failure mode) — reuses the Purgatory trend threshold."""
    today = ctx["today"]
    if len(today) < 5:
        return None
    cur, prev = today.iloc[-1], today.iloc[-2]
    if not (_VWAPR_START_MIN <= cur["mins"] < _VWAPR_END_MIN):
        return None
    sigma, psigma = float(cur["vwap_sigma"]), float(prev["vwap_sigma"])
    if not (sigma > 0 and psigma > 0):   # also rejects NaN
        return None

    day_open = float(today.iloc[0]["o"])
    day_move_pct = (float(cur["c"]) - day_open) / day_open * 100.0
    if abs(day_move_pct) > PURGATORY_TREND_FILTER_PCT:
        return None

    up_cur = float(cur["vwap"]) + VWAPR_SIGMA * sigma
    lo_cur = float(cur["vwap"]) - VWAPR_SIGMA * sigma
    up_prev = float(prev["vwap"]) + VWAPR_SIGMA * psigma
    lo_prev = float(prev["vwap"]) - VWAPR_SIGMA * psigma

    direction = None
    if float(cur["c"]) >= up_cur and float(prev["c"]) < up_prev:
        direction = "put"    # fade the up-stretch
    elif float(cur["c"]) <= lo_cur and float(prev["c"]) > lo_prev:
        direction = "call"   # fade the down-stretch
    if not direction:
        return None

    return _mk_strategy_signal("vwap_reversion", ticker, direction, cur, {
        "deviation_sigma": round((float(cur["c"]) - float(cur["vwap"])) / sigma, 2),
        "vwap":            round(float(cur["vwap"]), 4),
        "band_upper":      round(up_cur, 4),
        "band_lower":      round(lo_cur, 4),
        "day_move_pct":    round(day_move_pct, 3),
    })


def _check_ema_pullback_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Trend-continuation: established EMA9>EMA30>VWAP trend, an orderly
    low-volume pullback below EMA9 (holding EMA30) in the last 5 bars, then
    a recross above EMA9 that also takes out the prior bar's high."""
    today = ctx["today"]
    if len(today) < EMA_PB_TREND_BARS + 2:
        return None
    cur, prev = today.iloc[-1], today.iloc[-2]
    trend = today.iloc[-EMA_PB_TREND_BARS:]
    call_trend = bool(((trend["ema9"] > trend["ema30"]) & (trend["ema30"] > trend["vwap"])).all())
    put_trend = bool(((trend["ema9"] < trend["ema30"]) & (trend["ema30"] < trend["vwap"])).all())
    if not (call_trend or put_trend):
        return None

    lookback = today.iloc[-6:-1]   # the 5 bars before cur
    direction = None
    if call_trend:
        pb = lookback[(lookback["c"] < lookback["ema9"]) & (lookback["c"] > lookback["ema30"])
                      & (lookback["v"] < lookback["vol20"])]
        if len(pb) and float(cur["c"]) > float(cur["ema9"]) \
                and float(prev["c"]) < float(prev["ema9"]) and float(cur["c"]) > float(prev["h"]):
            direction = "call"
            depth_pct = float(((pb["ema9"] - pb["c"]) / pb["c"]).max() * 100.0)
            vol_ratio = float((pb["v"] / pb["vol20"]).min())
    elif put_trend:
        pb = lookback[(lookback["c"] > lookback["ema9"]) & (lookback["c"] < lookback["ema30"])
                      & (lookback["v"] < lookback["vol20"])]
        if len(pb) and float(cur["c"]) < float(cur["ema9"]) \
                and float(prev["c"]) > float(prev["ema9"]) and float(cur["c"]) < float(prev["l"]):
            direction = "put"
            depth_pct = float(((pb["c"] - pb["ema9"]) / pb["c"]).max() * 100.0)
            vol_ratio = float((pb["v"] / pb["vol20"]).min())
    if not direction:
        return None

    # Count how long the trend has actually been in place (may exceed the minimum)
    trend_bars = 0
    for i in range(len(today) - 1, -1, -1):
        row = today.iloc[i]
        if call_trend and row["ema9"] > row["ema30"] and row["ema30"] > row["vwap"]:
            trend_bars += 1
        elif put_trend and row["ema9"] < row["ema30"] and row["ema30"] < row["vwap"]:
            trend_bars += 1
        else:
            break

    return _mk_strategy_signal("ema_pullback", ticker, direction, cur, {
        "trend_bars":        trend_bars,
        "pullback_depth_pct": round(depth_pct, 3),
        "pullback_vol_ratio": round(vol_ratio, 2),
    })


def _check_bb_squeeze_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Volatility-compression breakout: BB(20,2) bandwidth pinned in the
    lowest 25th percentile of the trailing 120 bars for >=10 consecutive
    bars, then a volume-confirmed close outside the band, agreeing with the
    VWAP side. Weakest evidence of the four — strictest filters."""
    df, today = ctx["df"], ctx["today"]
    if len(today) < 2:
        return None
    cur, prev = today.iloc[-1], today.iloc[-2]
    cur_pos = int(today.index[-1])
    if cur_pos < 91:   # 20 BB warmup + 60 min percentile window + 10 squeeze + breakout
        return None

    sq = df.iloc[cur_pos - 10:cur_pos]
    sq_ok = (sq["bb_bw"] <= sq["bb_bw_thresh"]) & (sq["bb_bw"] <= 0.5 * sq["bb_bw_q75"])
    if sq_ok.isna().any() or not bool(sq_ok.all()):
        return None

    vol20 = float(cur["vol20"]) if cur["vol20"] == cur["vol20"] else 0.0
    if vol20 <= 0:
        return None
    vol_ratio = float(cur["v"]) / vol20
    if vol_ratio < BB_VOL_MULT:
        return None

    direction = None
    if float(cur["c"]) > float(cur["bb_up"]) and float(prev["c"]) <= float(prev["bb_up"]) \
            and float(cur["c"]) > float(cur["vwap"]):
        direction = "call"
    elif float(cur["c"]) < float(cur["bb_lo"]) and float(prev["c"]) >= float(prev["bb_lo"]) \
            and float(cur["c"]) < float(cur["vwap"]):
        direction = "put"
    if not direction:
        return None

    squeeze_bars = 0
    for i in range(cur_pos - 1, -1, -1):
        bw, th = df["bb_bw"].iloc[i], df["bb_bw_thresh"].iloc[i]
        if bw == bw and th == th and bw <= th:
            squeeze_bars += 1
        else:
            break

    return _mk_strategy_signal("bb_squeeze", ticker, direction, cur, {
        "bandwidth":        round(float(cur["bb_bw"]), 5),
        "bandwidth_pctile": BB_SQUEEZE_PCTILE,
        "squeeze_bars":     squeeze_bars,
        "vol_ratio":        round(vol_ratio, 2),
    })


# --- ORB+NTZ: break + retest + next-candle entry (orb_ntz_strategy.py) ---
#
# Unlike the other 1-min detectors, the engine is a stateful stream machine,
# so each scan pass rebuilds it and replays today's bars from the shared
# 1-min frame. The replay is deterministic: the same session prefix always
# yields the same signal with the same entry-bar time, so the standard
# (strategy, ticker, signal, bar_time) dedupe collapses repeats. A freshness
# check (entry bar within the last few minutes) stops a mid-day restart from
# re-alerting a morning signal.

# Session context (prev-day RTH high/low + hourly pivot levels) changes once
# per day — cached per (ticker, ET date) so the extra Alpaca calls happen
# once each morning, not every minute.
_orb_ntz_day_ctx: dict[tuple[str, str], dict[str, Any] | None] = {}


def _orb_ntz_day_context(ticker: str, et_date: str) -> dict[str, Any] | None:
    key = (ticker, et_date)
    if key in _orb_ntz_day_ctx:
        return _orb_ntz_day_ctx[key]
    ctx: dict[str, Any] | None = None
    try:
        daily = (_fetch_alpaca_bars([ticker], timeframe="1Day", lookback_hours=24 * 10)
                 .get(ticker) or [])
        prev = [b for b in daily
                if str(pd.Timestamp(b["t"]).tz_convert("America/New_York").date()) < et_date]
        hourly = (_fetch_alpaca_bars([ticker], timeframe="1Hour", lookback_hours=24 * 8)
                  .get(ticker) or [])
        hourly_bars = [
            OrbBar(ts=pd.Timestamp(b["t"]).to_pydatetime(),
                   open=float(b["o"]), high=float(b["h"]), low=float(b["l"]),
                   close=float(b["c"]), volume=float(b.get("v") or 0.0))
            for b in hourly
        ]
        if prev:
            ctx = {
                "prev_day_high": float(prev[-1]["h"]),
                "prev_day_low":  float(prev[-1]["l"]),
                "exit_levels":   orb_find_pivot_levels(hourly_bars),
            }
    except Exception as exc:  # noqa: BLE001
        log.warning("ORB-NTZ day context fetch failed for %s: %s", ticker, exc)
        return None   # not cached — retried next pass
    _orb_ntz_day_ctx[key] = ctx
    # GC stale entries (previous days)
    for k in [k for k in _orb_ntz_day_ctx if k[1] != et_date]:
        del _orb_ntz_day_ctx[k]
    return ctx


def _orb_ntz_replay(ticker: str, ctx: dict[str, Any]) -> tuple[Any, list[Any]]:
    """Rebuild the engine and replay today's bars (premarket included).
    Returns (engine, signals) — the engine is also used for the NTZ box."""
    df = ctx["df"]
    today_date = df["date"].iloc[-1]
    et_date = str(today_date)
    day_ctx = _orb_ntz_day_context(ticker, et_date)
    if day_ctx is None:
        return None, []

    eng = OrbEngine(ticker, OrbConfig(
        min_confluence=ORB_NTZ_MIN_CONFLUENCE,
        allow_without_trend_filter=not ORB_NTZ_REQUIRE_TREND,
    ))
    prior = df[df["date"] < today_date]
    eng.set_session_context(
        prev_day_high=day_ctx["prev_day_high"],
        prev_day_low=day_ctx["prev_day_low"],
        exit_levels=day_ctx["exit_levels"],
        seed_closes=[float(c) for c in prior["c"]],   # pre-warms 200 SMA (1-min)
    )

    signals = []
    for row in df[df["date"] == today_date].itertuples():
        bar = OrbBar(ts=row.t.to_pydatetime(), open=float(row.o), high=float(row.h),
                     low=float(row.l), close=float(row.c), volume=float(row.v))
        s = eng.on_bar(bar)
        if s:
            signals.append(s)
    return eng, signals


def _check_orb_ntz_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    _, signals = _orb_ntz_replay(ticker, ctx)
    if not signals:
        return None
    s = signals[-1]
    # Freshness: only alert when the entry bar just happened; older replayed
    # signals were either already alerted (deduped) or missed for good.
    age_s = (datetime.now(timezone.utc) - s.ts.astimezone(timezone.utc)).total_seconds()
    if age_s > 360:
        return None
    direction = "call" if s.direction.value == "calls" else "put"
    bar_time_iso = s.ts.isoformat()
    return {
        "strategy": "orb_ntz",
        "ticker":   ticker,
        "signal":   direction,
        "bar_time": bar_time_iso,
        "price":    float(s.entry_price),
        "window":   _bar_window_category(bar_time_iso),
        "meta": {
            "stop":        round(float(s.stop_price), 4),
            "targets":     [round(float(t), 2) for t in s.targets[:3]],
            "orb_high":    round(float(s.orb_high), 4),
            "orb_low":     round(float(s.orb_low), 4),
            "confluence":  f"{s.confluence_score}/3" + (f" ({'; '.join(s.confluence_reasons)})" if s.confluence_reasons else ""),
            "size_tier":   s.size_tier.value,
            "note":        s.note,
        },
    }


def _purgatory_inside_ntz(ticker: str, ctx: dict[str, Any] | None, price: float) -> bool | None:
    """NTZ tag for Purgatory signals — the A/B the June backtest asked for
    (13/25 Purgatory signals went flat; the hypothesis is most were inside
    the box). Tags only; nothing is suppressed until the data says so."""
    if ctx is None:
        return None
    try:
        eng, _ = _orb_ntz_replay(ticker, ctx)
        if eng is None or eng.ntz is None:
            return None
        return bool(eng.price_inside_ntz(price))
    except Exception as exc:  # noqa: BLE001
        log.warning("NTZ tag failed for %s: %s", ticker, exc)
        return None


# Previous-day RTH high/low per ticker, cached per ET trading day. The 1-min
# scan window (12h lookback) never reaches back to yesterday's session, so
# these come from daily bars — one batched call per day for the watchlist.
_pd_levels_cache: tuple[str, dict[str, tuple[float, float]]] = ("", {})


def _get_prev_day_levels() -> dict[str, tuple[float, float]]:
    """{ticker: (prev_day_high, prev_day_low)} for the watchlist, from the
    most recent COMPLETED session's daily bar. Weekends/holidays resolve to
    the last session, which is what "previous day" means to a trader."""
    global _pd_levels_cache
    today_et = pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")
    cached_day, cached = _pd_levels_cache
    if cached_day == today_et:
        return cached
    tickers = sorted(_purgatory_watchlist)
    if not tickers or not _alpaca_enabled():
        return {}
    try:
        bars = _fetch_alpaca_bars(tickers, timeframe="1Day", lookback_hours=24 * 8)
    except Exception as exc:  # noqa: BLE001
        log.warning("Prev-day level fetch failed: %s", exc)
        return cached  # stale is better than nothing intraday
    levels: dict[str, tuple[float, float]] = {}
    for t, rows in bars.items():
        prev = None
        for b in rows:
            try:
                b_day = pd.Timestamp(b["t"]).tz_convert("America/New_York").strftime("%Y-%m-%d")
            except (KeyError, TypeError, ValueError):
                continue
            if b_day < today_et:
                prev = b  # rows are chronological; keep the latest completed day
        if prev is not None:
            try:
                levels[t] = (float(prev["h"]), float(prev["l"]))
            except (KeyError, TypeError, ValueError):
                continue
    _pd_levels_cache = (today_et, levels)
    return levels


def _check_pd_level_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Previous-day-level break + hold (the mechanical core of the
    'PDH/PDL retest' setup): the first 1-min close of the day beyond
    yesterday's high (or low), with trend agreement (close vs VWAP, EMA9 vs
    EMA21) and a volume confirm. First-break-only makes it one shot per
    direction per day — later re-crosses of a chopped level don't chase."""
    levels = _get_prev_day_levels().get(ticker)
    if not levels:
        return None
    pdh, pdl = levels
    today = ctx["today"]
    if len(today) < 21:   # EMA21 warmup inside the session
        return None
    cur, prev = today.iloc[-1], today.iloc[-2]

    vol20 = float(cur["vol20"]) if cur["vol20"] == cur["vol20"] else 0.0
    if vol20 <= 0:
        return None
    vol_ratio = float(cur["v"]) / vol20

    direction = None
    level = None
    if float(cur["c"]) > pdh and float(prev["c"]) <= pdh:
        # First close above PDH today must be this bar (no chasing re-crosses)
        above = today.index[today["c"] > pdh]
        if len(above) and above[0] == today.index[-1] \
                and float(cur["c"]) > float(cur["vwap"]) and float(cur["ema9"]) > float(cur["ema21"]) \
                and vol_ratio >= PD_LEVEL_VOL_MULT:
            direction, level = "call", pdh
    elif float(cur["c"]) < pdl and float(prev["c"]) >= pdl:
        below = today.index[today["c"] < pdl]
        if len(below) and below[0] == today.index[-1] \
                and float(cur["c"]) < float(cur["vwap"]) and float(cur["ema9"]) < float(cur["ema21"]) \
                and vol_ratio >= PD_LEVEL_VOL_MULT:
            direction, level = "put", pdl
    if not direction:
        return None

    return _mk_strategy_signal("pd_level", ticker, direction, cur, {
        "pdh":       round(pdh, 4),
        "pdl":       round(pdl, 4),
        "level":     round(level, 4),
        "dist_pct":  round((float(cur["c"]) - level) / level * 100.0, 3),
        "vol_ratio": round(vol_ratio, 2),
    })


def _check_vwap_reclaim_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """VWAP reclaim + retest continuation, two entries per the setup:

    1. RECLAIM — a 1-min close crossing VWAP with momentum: the close must
       clear VWAP by VWAPX_MARGIN_PCT (a real close-through, not a wick), on
       a directional bar with >= VWAPX_VOL_MULT volume. Failed attempts are
       expected for this setup, so re-fires are cooldown-throttled rather
       than first-only.
    2. RETEST — price has held the VWAP side for >= VWAPX_MIN_BARS_HELD
       closes, pulls back to touch VWAP (wicks through are fine, closes must
       hold within tolerance), then a bounce bar closes away from VWAP and
       takes out the prior bar's extreme.

    PUT side is the full mirror (lose VWAP / retest from below)."""
    today = ctx["today"]
    if len(today) < VWAPX_MIN_BARS_HELD + 3:
        return None
    cur, prev = today.iloc[-1], today.iloc[-2]
    c, o, vwap = float(cur["c"]), float(cur["o"]), float(cur["vwap"])
    prev_c, prev_vwap = float(prev["c"]), float(prev["vwap"])

    vol20 = float(cur["vol20"]) if cur["vol20"] == cur["vol20"] else 0.0
    if vol20 <= 0:
        return None
    vol_ratio = float(cur["v"]) / vol20

    margin_pct = (c - vwap) / vwap * 100.0        # signed: + above, - below
    tol = VWAPX_RETEST_TOL_PCT

    direction = None
    entry_type = None

    # --- Entry 1: the reclaim cross ---
    if vol_ratio >= VWAPX_VOL_MULT:
        if prev_c <= prev_vwap and margin_pct >= VWAPX_MARGIN_PCT and c > o:
            direction, entry_type = "call", "reclaim"
        elif prev_c >= prev_vwap and margin_pct <= -VWAPX_MARGIN_PCT and c < o:
            direction, entry_type = "put", "reclaim"

    # --- Entry 2: the retest bounce ---
    if direction is None:
        held = today.iloc[-(VWAPX_MIN_BARS_HELD + 3):]
        closes_above = bool((held["c"] >= held["vwap"] * (1 - tol / 100.0)).all())
        closes_below = bool((held["c"] <= held["vwap"] * (1 + tol / 100.0)).all())
        recent = today.iloc[-4:-1]   # the 3 bars before cur: the pullback
        if closes_above and margin_pct >= VWAPX_MARGIN_PCT and c > o and float(c) > float(prev["h"]):
            touched = bool((recent["l"] <= recent["vwap"] * (1 + tol / 100.0)).any())
            if touched:
                direction, entry_type = "call", "retest"
        elif closes_below and margin_pct <= -VWAPX_MARGIN_PCT and c < o and float(c) < float(prev["l"]):
            touched = bool((recent["h"] >= recent["vwap"] * (1 - tol / 100.0)).any())
            if touched:
                direction, entry_type = "put", "retest"

    if not direction:
        return None

    return _mk_strategy_signal("vwap_reclaim", ticker, direction, cur, {
        "entry_type": entry_type,
        "vwap":       round(vwap, 4),
        "margin_pct": round(margin_pct, 3),
        "vol_ratio":  round(vol_ratio, 2),
    })


def _check_market_wave_signal(ticker: str, ctx: dict[str, Any]) -> dict[str, Any] | None:
    """Wave-turn reversion: price is still >= MW_SWING_PCT below the trailing
    MW_SCOPE_BARS swing high (call) / above the swing low (put) when a bar
    prints against the wave (green close ticking up / red close ticking down).
    Measuring depth at the CURRENT close — not the wave extreme — means a
    bounce that already retraced the swing stops qualifying, so entries stay
    near the turn instead of chasing. Trend days are excluded: fading a
    one-way tape is the documented failure mode of every reversion detector
    in this file. Waves are built from today's bars only — an overnight gap
    is not a wave."""
    today = ctx["today"]
    if len(today) < 20 + 2:   # a meaningful wave needs some session behind it
        return None
    cur, prev = today.iloc[-1], today.iloc[-2]

    day_open = float(today.iloc[0]["o"])
    day_move_pct = (float(cur["c"]) - day_open) / day_open * 100.0
    if abs(day_move_pct) > PURGATORY_TREND_FILTER_PCT:
        return None

    window = today.iloc[-(MW_SCOPE_BARS + 1):-1]   # trailing wave, current bar excluded
    swing_high = float(window["h"].max())
    swing_low = float(window["l"].min())
    if not (swing_high > 0 and swing_low > 0):
        return None
    c, o, pc = float(cur["c"]), float(cur["o"]), float(prev["c"])

    drop_pct = (swing_high - c) / swing_high * 100.0
    rise_pct = (c - swing_low) / swing_low * 100.0
    direction = depth = None
    if drop_pct >= MW_SWING_PCT and c > o and c > pc:
        direction, depth = "call", drop_pct
    elif rise_pct >= MW_SWING_PCT and c < o and c < pc:
        direction, depth = "put", rise_pct
    if not direction:
        return None

    return _mk_strategy_signal("market_wave", ticker, direction, cur, {
        "swing_high":     round(swing_high, 4),
        "swing_low":      round(swing_low, 4),
        "wave_depth_pct": round(depth, 3),
        "scope_bars":     int(len(window)),
        "day_move_pct":   round(day_move_pct, 3),
    })


# 1-min detectors, dispatched from the scan loop. Purgatory is handled
# separately (4-min bars, legacy signature).
_STRATEGY_DETECTORS_1MIN = {
    "orb":            _check_orb_signal,
    "vwap_reversion": _check_vwap_reversion_signal,
    "ema_pullback":   _check_ema_pullback_signal,
    "bb_squeeze":     _check_bb_squeeze_signal,
    "orb_ntz":        _check_orb_ntz_signal,
    "pd_level":       _check_pd_level_signal,
    "vwap_reclaim":   _check_vwap_reclaim_signal,
    "market_wave":    _check_market_wave_signal,
}


# --- Signal persistence + outcome back-fill (Supabase) ---

_PURGATORY_SIGNALS_TABLE = "purgatory_signals"


def _persist_signal(signal: dict[str, Any]) -> str | None:
    """Insert a signal into Supabase. Returns the new row id (or None if
    Supabase unavailable / insert failed). Idempotent via the unique
    (strategy, ticker, signal, bar_time) constraint — re-inserts return
    existing row."""
    if _supabase_client is None:
        return None
    try:
        res = _supabase_client.table(_PURGATORY_SIGNALS_TABLE).upsert({
            "strategy":    signal.get("strategy", "purgatory"),
            "ticker":      signal["ticker"],
            "signal":      signal["signal"],
            "bar_time":    signal["bar_time"],
            "entry_price": signal["price"],
            "ema5":        signal.get("ema5"),
            "ema9":        signal.get("ema9"),
            "ema30":       signal.get("ema30"),
            "vwap":        signal.get("vwap"),
            "meta":        signal.get("meta"),
            "alerted_at":  signal.get("alerted_at"),
            "slack_sent":  signal.get("slack_sent", False),
        }, on_conflict="strategy,ticker,signal,bar_time").execute()
        _rows_changed("signals")
        if res.data and isinstance(res.data, list) and res.data:
            return res.data[0].get("id")
    except Exception as exc:  # noqa: BLE001
        log.warning("Supabase signal persist failed: %s", exc)
    return None


def _fetch_persisted_signals(limit: int = 100, strategy: str | None = None,
                             offset: int = 0) -> list[dict[str, Any]]:
    """Pull recent signals from Supabase. Returns newest first. `offset`
    enables paging through the full history for retro analysis."""
    if _supabase_client is None:
        return []
    try:
        q = (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("*")
            .order("alerted_at", desc=True)
            .range(offset, offset + limit - 1)
        )
        if strategy:
            q = q.eq("strategy", strategy)
        res = q.execute()
        return list(res.data or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("Supabase signal fetch failed: %s", exc)
        return []


def _parse_signal_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _backfill_outcomes_for_matured_signals() -> int:
    """Find signals that are >= 35 min old, have null outcome, and have
    enough bars available to score. Compute their favorable at +5/+10/+15/
    +20/+25/+30m and an overall outcome, then update the row.

    Scoring anchors at `alerted_at` (falling back to `bar_time` for legacy
    rows) with entry = the first 1-min close at/after the anchor — the
    price a trader acting on the alert could actually get, not the
    bar-close price the detector saw.

    The outcome mirrors a real ticket: exit at +15 minutes (the hold),
    net of the option bid/ask spread and regulatory fees. It is NOT the
    best favourable print inside 30 minutes — that rule marked a win
    whenever price ticked the right way and then gave it back, which is
    why the leaderboard ran ~66% while fills ran ~16%. The stored
    favorable_* values stay gross (they're market measurements). A missing
    +15m print leaves outcome null so the next pass can retry; earlier
    horizons are not a substitute.

    Also relabels already-scored rows that still carry the old rule, so
    the leaderboard and the auto-disable gate (both read `outcome`) pick
    up the 15-minute definition without waiting for the window to age out.
    favorable_15m itself is unchanged, so the auto-disable average-move
    leg (−0.20%) is the same number it was.

    Returns the number of signals newly scored this pass (relabels are
    extra and not included)."""
    if _supabase_client is None or not _alpaca_enabled():
        return 0

    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=35)).isoformat()
        res = (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("id, ticker, signal, bar_time, alerted_at, entry_price")   # meta is read per row when scoring
            .is_("outcome", "null")
            .lt("bar_time", cutoff)
            .order("bar_time", desc=False)
            .limit(50)
            .execute()
        )
        pending = list(res.data or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("Outcome backfill query failed: %s", exc)
        return 0

    if not pending:
        return 0

    # Batch one Alpaca call covering all tickers + time range needed.
    # Window spans from the earliest anchor (alerted_at may trail bar_time
    # by a cron interval) through the latest anchor + the longest horizon.
    tickers = sorted({s["ticker"] for s in pending})
    anchors = []
    for s in pending:
        anchor = _parse_signal_ts(s.get("alerted_at")) or _parse_signal_ts(s.get("bar_time"))
        if anchor:
            anchors.append(anchor)
    if not anchors:
        return 0
    earliest = min(anchors)
    latest = max(anchors) + timedelta(minutes=32)
    try:
        r = requests.get(
            f"{ALPACA_DATA_BASE}/stocks/bars",
            headers={
                "APCA-API-KEY-ID":     ALPACA_API_KEY,
                "APCA-API-SECRET-KEY": ALPACA_API_SECRET,
            },
            params={
                "symbols":   ",".join(tickers),
                "timeframe": "1Min",
                "start":     earliest.isoformat(),
                "end":       latest.isoformat(),
                "feed":      "iex",
                "limit":     "10000",
            },
            timeout=20,
        )
        r.raise_for_status()
        body = r.json() or {}
        bars_by_sym = body.get("bars") or {}
    except Exception as exc:  # noqa: BLE001
        log.warning("Outcome backfill Alpaca fetch failed: %s", exc)
        return 0

    # Index parsed bars per ticker for fast lookup
    indexed: dict[str, list[tuple[datetime, float]]] = {}
    for t in tickers:
        rows = []
        for b in (bars_by_sym.get(t) or []):
            try:
                ts = datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
                rows.append((ts, float(b["c"])))
            except (KeyError, ValueError, TypeError):
                continue
        rows.sort(key=lambda x: x[0])
        indexed[t] = rows

    def close_at_or_after(ticker: str, target: datetime) -> float | None:
        for ts, c in indexed.get(ticker, []):
            if ts >= target:
                return c
        return None

    n_backfilled = 0
    fallback_meta: dict[Any, Any] | None = None    # id -> meta from the old-style list read; built only if a row read fails
    for s in pending:
        try:
            signal_price = float(s["entry_price"])
            side = s["signal"]
        except (KeyError, ValueError, TypeError):
            continue
        alerted = _parse_signal_ts(s.get("alerted_at"))
        anchor = alerted or _parse_signal_ts(s.get("bar_time"))
        if anchor is None:
            continue
        scored_from = "alerted_at" if alerted else "bar_time"

        # Entry = first tradeable price after the alert, not the bar close
        # the detector saw. If no bar exists yet, retry next scan.
        exec_price = close_at_or_after(s["ticker"], anchor)
        if exec_price is None or exec_price <= 0:
            continue

        favorables: dict[str, float | None] = {}
        for h in (5, 10, 15, 20, 25, 30):
            price = close_at_or_after(s["ticker"], anchor + timedelta(minutes=h))
            if price is None:
                favorables[f"favorable_{h}m"] = None
            else:
                move_pct = (price - exec_price) / exec_price * 100.0
                fav = move_pct if side == "call" else -move_pct
                favorables[f"favorable_{h}m"] = fav

        # +15m only. A missing print is retried next pass — do not promote
        # the best of the other horizons into a win.
        outcome = _classify_hold_outcome(favorables.get("favorable_15m"))
        if outcome is None:
            continue

        # Slippage diagnostic: favorable-direction move between the bar
        # close the detector saw and the first tradeable price. Positive =
        # the move ran before entry was possible (the alert delay cost).
        raw_slip = (exec_price - signal_price) / signal_price * 100.0
        slippage_pct = raw_slip if side == "call" else -raw_slip

        # meta is merged, so read this row's current meta now (the list
        # read above no longer carries it). No meta, no write: the row
        # stays unscored and the next pass retries.
        try:
            got = (_supabase_client.table(_PURGATORY_SIGNALS_TABLE)
                   .select("meta").eq("id", s["id"]).limit(1).execute().data or [])
        except Exception as exc:  # noqa: BLE001
            # Never worse than before: one old-style list read with meta.
            log.warning("Outcome meta read failed for signal %s: %s", s.get("id"), exc)
            if fallback_meta is None:
                try:
                    fb = (_supabase_client.table(_PURGATORY_SIGNALS_TABLE)
                          .select("id, meta").is_("outcome", "null").lt("bar_time", cutoff)
                          .order("bar_time", desc=False).limit(50).execute().data or [])
                    fallback_meta = {r.get("id"): r.get("meta") for r in fb}
                except Exception as exc2:  # noqa: BLE001
                    log.warning("Outcome meta fallback read failed: %s", exc2)
                    fallback_meta = {}
            if s["id"] not in fallback_meta:
                continue
            got = [{"meta": fallback_meta[s["id"]]}]
        if not got:
            continue
        meta = got[0].get("meta") if isinstance(got[0].get("meta"), dict) else {}
        try:
            _sb_write(_PURGATORY_SIGNALS_TABLE, "update", {
                **favorables,
                "outcome":            outcome,
                "scored_from":        scored_from,
                "entry_exec_price":   exec_price,
                "entry_slippage_pct": round(slippage_pct, 4),
                "spread_cost_pct":    SIGNAL_SPREAD_COST_PCT,
                "meta":               {**meta, "outcome_rule": _OUTCOME_RULE,
                                       "fee_cost_pct": SIGNAL_FEE_COST_PCT},
            }).eq("id", s["id"]).execute()
            n_backfilled += 1
            _rows_changed("signals")
        except Exception as exc:  # noqa: BLE001
            log.warning("Outcome update failed for signal %s: %s", s.get("id"), exc)

    try:
        n_relabeled = _relabel_stored_outcomes()
        if n_relabeled:
            log.info("Outcome relabel: %d signal(s) moved to the 15-minute rule", n_relabeled)
    except Exception as exc:  # noqa: BLE001
        log.warning("Outcome relabel failed: %s", exc)

    return n_backfilled


def _relabel_stored_outcomes(limit: int = 40) -> int:
    """Rewrite outcome on rows scored before _OUTCOME_RULE, using the
    favorable_15m already stored. Gross favorables are not touched. Rows
    with no +15m print are left alone (their old label stands). Bounded
    per pass so a full history catch-up doesn't stall the scan."""
    if _supabase_client is None:
        return 0
    try:
        res = (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("id, outcome, favorable_15m, meta")
            .not_.is_("outcome", "null")
            .not_.is_("favorable_15m", "null")
            .is_("meta->outcome_rule", "null")
            .order("bar_time", desc=True)
            .limit(limit)
            .execute()
        )
        rows = list(res.data or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("Outcome relabel query failed: %s", exc)
        return 0
    n = 0
    for s in rows:
        outcome = _classify_hold_outcome(_safe_float(s.get("favorable_15m")))
        if outcome is None:
            continue
        meta = s.get("meta") if isinstance(s.get("meta"), dict) else {}
        try:
            _sb_write(_PURGATORY_SIGNALS_TABLE, "update", {
                "outcome": outcome,
                "meta": {**meta, "outcome_rule": _OUTCOME_RULE,
                         "fee_cost_pct": SIGNAL_FEE_COST_PCT,
                         "relabeled_from": s.get("outcome")},
            }).eq("id", s["id"]).execute()
            n += 1
            _rows_changed("signals")
        except Exception as exc:  # noqa: BLE001
            log.warning("Outcome relabel failed for %s: %s", s.get("id"), exc)
    return n


# --- Plan-based scoring (strategies that ship their own exit plan) ---
#
# The generic scorer grades every signal at fixed +5..30m checkpoints —
# fair for detectors traded with the standard hold, but ORB-NTZ signals
# carry their own stop + pivot targets in meta and are designed to develop
# over 30-60+ minutes. Grading those at +15m muted a 56.7%-win-rate
# strategy for "negative expectancy" it may not have. This pass replays
# each signal against its own plan (stop / first target / end-of-day
# close, whichever comes first) and stores the verdict in meta.plan;
# the kill gate judges plan-scored strategies on these numbers instead.

_PLAN_SCORED_STRATEGIES = {"orb_ntz"}
_PLAN_BACKFILL_PER_PASS = 10       # signals per scan pass — keeps the
                                   # historical catch-up gentle on a 512MB box


def _simulate_signal_plan(side: str, entry: float, stop: float, target: float,
                          bars: list[dict], eod_passed: bool) -> dict[str, Any] | None:
    """Walk 1-min bars (strictly after the entry bar) until the plan
    resolves: stop hit, first target hit, or end-of-day close. Conservative
    same-bar rule: when one bar spans both levels, the stop wins. Gaps fill
    at the worse of the level and the bar open for stops; targets never get
    gap credit. Returns None while unresolved and the session is still
    open (retry next scan)."""
    fav = 1.0 if side == "call" else -1.0   # favorable direction multiplier
    exit_price = exit_reason = exit_t = None
    for b in bars:
        o, h, l = float(b["o"]), float(b["h"]), float(b["l"])
        stop_hit = (l <= stop) if side == "call" else (h >= stop)
        tgt_hit = (h >= target) if side == "call" else (l <= target)
        if stop_hit:
            exit_price = min(stop, o) if side == "call" else max(stop, o)
            exit_reason = "stop"
        elif tgt_hit:
            exit_price = target
            exit_reason = "target"
        if exit_price is not None:
            exit_t = b["t"]
            break
    if exit_price is None:
        if not eod_passed:
            return None                    # still live — score next pass
        if not bars:
            return None                    # no data at all; give up next GC
        exit_price = float(bars[-1]["c"])
        exit_reason = "eod"
        exit_t = bars[-1]["t"]
    pct = fav * (exit_price - entry) / entry * 100.0
    # Same spread + fee haircut as the 15-minute label. The exit itself
    # is still this strategy's own stop/target/EOD, not a 15-minute hold.
    net = pct - _signal_round_trip_cost_pct()
    outcome = "win" if net > _OUTCOME_WIN_ABOVE else ("flat" if net > _OUTCOME_FLAT_ABOVE else "loss")
    return {
        "outcome":     outcome,
        "exit_reason": exit_reason,
        "exit_price":  round(exit_price, 4),
        "exit_t":      exit_t,
        "pct":         round(pct, 4),
        "net_pct":     round(net, 4),
        "scored_at":   _now_iso(),
    }


def _backfill_plan_outcomes() -> int:
    """Score up to _PLAN_BACKFILL_PER_PASS plan-strategy signals that don't
    have meta.plan yet, newest first (fills the kill gate's 30d window
    fastest). One bar fetch per (ticker, ET day) covers every signal in
    that group. Returns the number scored this pass."""
    if _supabase_client is None or not _alpaca_enabled():
        return 0
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=35)).isoformat()
        res = (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("id, ticker, signal, bar_time, alerted_at, meta")
            .in_("strategy", sorted(_PLAN_SCORED_STRATEGIES))
            .gte("bar_time", since)
            .is_("meta->plan", "null")
            .order("bar_time", desc=True)
            .limit(_PLAN_BACKFILL_PER_PASS)
            .execute()
        )
        pending = list(res.data or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("Plan-outcome query failed: %s", exc)
        return 0
    if not pending:
        return 0

    et_now = datetime.now(ZoneInfo("America/New_York"))
    n_scored = 0
    bars_cache: dict[tuple[str, str], list[dict]] = {}
    for s in pending:
        meta = s.get("meta") if isinstance(s.get("meta"), dict) else {}
        stop = _safe_float(meta.get("stop"))
        targets = meta.get("targets") or []
        target = _safe_float(targets[0]) if targets else None
        anchor = _parse_signal_ts(s.get("alerted_at")) or _parse_signal_ts(s.get("bar_time"))
        if stop is None or target is None or anchor is None:
            continue

        anchor_et = anchor.astimezone(ZoneInfo("America/New_York"))
        day_key = (s["ticker"], anchor_et.date().isoformat())
        if day_key not in bars_cache:
            eod_utc = anchor_et.replace(hour=16, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            try:
                fetched = _fetch_alpaca_bars(
                    [s["ticker"]], timeframe="1Min",
                    start=anchor.isoformat(),
                    end=min(eod_utc, datetime.now(timezone.utc)).isoformat(),
                )
                bars_cache[day_key] = fetched.get(s["ticker"]) or []
            except Exception as exc:  # noqa: BLE001
                log.warning("Plan-outcome bar fetch failed for %s: %s", day_key, exc)
                bars_cache[day_key] = []

        day_bars = [b for b in bars_cache[day_key]
                    if (_parse_signal_ts(b["t"]) or anchor) > anchor]
        if not day_bars:
            continue
        entry = float(day_bars[0]["c"])   # first tradeable close after the alert

        eod_passed = (anchor_et.date() < et_now.date()
                      or et_now.hour * 60 + et_now.minute >= 965)   # 16:05 ET
        plan = _simulate_signal_plan(s["signal"], entry, stop, target,
                                     day_bars[1:], eod_passed)
        if plan is None:
            continue                       # unresolved, session still open
        plan["entry_exec"] = round(entry, 4)
        try:
            _sb_write(_PURGATORY_SIGNALS_TABLE, "update",
                      {"meta": {**meta, "plan": plan}}
                      ).eq("id", s["id"]).execute()
            n_scored += 1
            _rows_changed("signals")
        except Exception as exc:  # noqa: BLE001
            log.warning("Plan-outcome update failed for signal %s: %s", s.get("id"), exc)
    return n_scored


def _recent_stats_for_ticker_direction(ticker: str, direction: str, n: int = 10,
                                       strategy: str = "purgatory") -> dict[str, Any] | None:
    """Return win-rate + average favorable for the last N signals on
    (strategy, ticker, direction). Only counts signals where outcome has
    been scored (i.e., not the brand-new one we're currently firing)."""
    if _supabase_client is None:
        return None
    try:
        res = (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("outcome, favorable_10m, favorable_15m")
            .eq("strategy", strategy)
            .eq("ticker", ticker)
            .eq("signal", direction)
            .not_.is_("outcome", "null")
            .order("bar_time", desc=True)
            .limit(n)
            .execute()
        )
        rows = list(res.data or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("Recent-stats query failed: %s", exc)
        return None

    if not rows:
        return None
    wins = sum(1 for r in rows if r.get("outcome") == "win")
    avg_15 = [float(r["favorable_15m"]) for r in rows if r.get("favorable_15m") is not None]
    return {
        "n":             len(rows),
        "wins":          wins,
        "win_rate_pct":  wins / len(rows) * 100.0,
        "avg_favorable_15m": (sum(avg_15) / len(avg_15)) if avg_15 else None,
    }


def _send_slack_alert(signal: dict[str, Any], stats: dict[str, Any] | None = None) -> bool:
    """POST the signal to the configured Slack incoming webhook. Returns
    True on success, False otherwise (does not raise). Optionally appends
    a 'last N {ticker} {direction}: X wins / Y losses, avg favorable Z%'
    context line so the user can gauge confidence at a glance."""
    if not _slack_enabled():
        return False
    emoji = "🟢" if signal["signal"] == "call" else "🔴"
    direction = "BUY CALLS" if signal["signal"] == "call" else "BUY PUTS"
    ticker = signal["ticker"]
    price = signal["price"]

    # Time-of-day context (lights up vs. cautions on the alert)
    window = signal.get("window") or "unknown"
    if window in _PRIME_WINDOWS:
        window_note = f"🟢 *Prime window* ({_window_label(window)}) — strongest historical win rate"
    elif window in {"open_settle", "pre_lunch", "post_lunch", "pre_close"}:
        window_note = f"⚪ *Mid-range window* ({_window_label(window)}) — mediocre historical performance"
    else:
        window_note = f"⚠️ *Soft window* ({_window_label(window)}) — outside the strongest windows"

    strategy = signal.get("strategy", "purgatory")
    label = _STRATEGY_LABELS.get(strategy, strategy.upper())

    if strategy == "purgatory":
        # Legacy rich format — EMA stack + breakout depth
        fields = [
            {"type": "mrkdwn", "text": f"*EMA 5/9/30*\n{signal['ema5']:.2f} / {signal['ema9']:.2f} / {signal['ema30']:.2f}"},
            {"type": "mrkdwn", "text": f"*VWAP*\n{signal['vwap']:.2f}"},
            {"type": "mrkdwn", "text": f"*Bar time*\n{signal['bar_time']}"},
        ]
        if "depth_pct" in signal and "day_move_pct" in signal:
            fields.append({"type": "mrkdwn",
                "text": f"*Breakout depth*\n{signal['depth_pct']:.3f}% · day {signal['day_move_pct']:+.2f}%"})
    else:
        # Generic format — render each strategy's meta dict
        fields = [{"type": "mrkdwn", "text": f"*Bar time*\n{signal['bar_time']}"}]
        for k, v in (signal.get("meta") or {}).items():
            pretty = k.replace("_", " ").capitalize()
            v_str = f"{v:g}" if isinstance(v, (int, float)) else str(v)
            fields.append({"type": "mrkdwn", "text": f"*{pretty}*\n{v_str}"})
        fields = fields[:10]   # Slack caps section fields at 10

    tag = "" if strategy in STRATEGIES_TRADING else " (signals-only — no auto-trade yet)"
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn",
            "text": f"{emoji} *[{label}]* *{ticker}* — *{direction}*  @  *${price:.2f}*{tag}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": window_note}]},
        {"type": "section", "fields": fields},
    ]

    if stats and stats.get("n"):
        avg_str = f"avg +0.00%" if stats.get("avg_favorable_15m") is None else f"avg {stats['avg_favorable_15m']:+.2f}%"
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn",
                "text": (f"📊 *Last {stats['n']} {label} {ticker} {signal['signal'].upper()}s*: "
                         f"{stats['wins']}/{stats['n']} wins ({stats['win_rate_pct']:.0f}%) · "
                         f"{avg_str} favorable @ +15m")}
        ]})

    if strategy in STRATEGIES_TRADING:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": "Hold target: ~20–25 min from signal close (42% of winners peak at +20m). Not investment advice."}
        ]})
    else:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": "Validation phase — outcome scoring only, promotion gate at ≥30 scored signals. Not investment advice."}
        ]})

    payload = {"text": f"{emoji} [{label}] {ticker} — {direction} @ ${price:.2f}", "blocks": blocks}
    try:
        r = requests.post(SLACK_WEBHOOK_URL, json=payload, timeout=5)
        return 200 <= r.status_code < 300
    except Exception as exc:  # noqa: BLE001
        log.warning("Slack alert post failed: %s", exc)
        return False


# Initialize the watchlist. The load hits Supabase over the network, so run
# it in a background thread — a slow or unreachable Supabase must never delay
# app startup. A long boot makes Render's edge return 503 to the scan cron,
# which then auto-disables the job (and silences notifications). The watchlist
# is empty for at most a second or two after boot, until this completes.
_purgatory_watchlist: set[str] = set()


def _init_purgatory_state() -> None:
    global _purgatory_watchlist
    loaded = _load_purgatory_state()
    with _purgatory_lock:
        _purgatory_watchlist = loaded


threading.Thread(target=_init_purgatory_state, name="purgatory-init", daemon=True).start()


@app.get("/purgatory/watchlist")
def purgatory_watchlist_get():
    return {
        "watchlist": sorted(_purgatory_watchlist),
        "alpaca_enabled": _alpaca_enabled(),
        "slack_enabled": _slack_enabled(),
    }


class _PurgatoryAddRequest(BaseModel):
    ticker: str = Field(..., min_length=1, max_length=10)


@app.post("/purgatory/watchlist")
def purgatory_watchlist_add(req: _PurgatoryAddRequest):
    t = req.ticker.strip().upper()
    if not t:
        raise HTTPException(400, "ticker required")
    with _purgatory_lock:
        _purgatory_watchlist.add(t)
        _save_purgatory_state(_purgatory_watchlist)
    return {"watchlist": sorted(_purgatory_watchlist)}


@app.delete("/purgatory/watchlist/{ticker}")
def purgatory_watchlist_remove(ticker: str):
    t = ticker.strip().upper()
    with _purgatory_lock:
        _purgatory_watchlist.discard(t)
        _save_purgatory_state(_purgatory_watchlist)
    return {"watchlist": sorted(_purgatory_watchlist)}


def _fire_signal(sig: dict[str, Any]) -> bool:
    """The common fire path, shared by the scan loop and the external-signal
    endpoint: window/pair/cooldown filters, bar-time dedupe, Slack alert,
    auto-trade hook (self-gated on STRATEGIES_TRADING), in-memory ring
    buffer, Supabase persist. Returns True if the signal alerted."""
    t = sig["ticker"]
    if _signal_suppressed(sig):
        return False
    if not _passes_common_strategy_filters(sig):
        return False
    # Dedupe by (strategy, ticker, signal-type, bar_time)
    key = (sig["strategy"], t, sig["signal"], sig["bar_time"])
    if key in _purgatory_alerted:
        return False
    _purgatory_alerted[key] = time.time()
    _strategy_mark_fired(sig["strategy"], t, sig["signal"])
    sig["alerted_at"] = _now_iso()

    # Recent stats for this strategy+ticker+direction enrich the alert
    stats = _recent_stats_for_ticker_direction(t, sig["signal"], n=10,
                                               strategy=sig["strategy"])
    sig["recent_stats"] = stats

    # SLACK_SIGNAL_SCOPE can quiet data-collection alerts (paper/signals-only)
    # while live-pair signals still ping. Muted signals persist + score as usual.
    sig["slack_sent"] = _send_slack_alert(sig, stats=stats) if _slack_scope_allows(sig) else False

    # Auto-trade the signal (paper by default; only strategies in
    # STRATEGIES_TRADING place orders). Wrapped so a broker error
    # can't block persistence or the rest of the scan.
    try:
        _maybe_place_trade_for_signal(sig)
    except Exception as exc:  # noqa: BLE001
        log.warning("Auto-trade entry failed for %s %s %s: %s",
                    sig["strategy"], t, sig["signal"], exc)

    _purgatory_signals.append(sig)
    if len(_purgatory_signals) > _PURGATORY_MAX_SIGNALS:
        del _purgatory_signals[:-_PURGATORY_MAX_SIGNALS]

    # Persist to Supabase
    _persist_signal(sig)
    return True


# Scan execution model (changed 2026-10-16). A scan pass now takes ~30 s
# (three paper strategies, quote paths on every open position, two shadow
# studies) — right at cron-job.org's 30 s request timeout, which counts a
# slow 200 as a failure and disables the job after 25 of them (9/11 and
# 10/15 outages). So the endpoint acknowledges immediately and runs the
# pass in a daemon thread; a pass still running makes the next poke a no-op.
# ?sync=1 (or SCAN_ASYNC=0) keeps the old in-line behaviour for manual runs.
SCAN_ASYNC = os.environ.get("SCAN_ASYNC", "1").strip().lower() not in ("0", "false", "no")
_scan_lock = threading.Lock()
_last_scan_result: dict[str, Any] | None = None


@app.post("/purgatory/scan")
def purgatory_scan(sync: int = 0):
    """Poke the scanner. Default: start one pass in the background and return
    at once (`accepted`, `running`, `last` = previous pass summary). With
    ?sync=1 run the pass in-line and return its full result."""
    if not _alpaca_enabled():
        raise HTTPException(503, "Purgatory scan requires ALPACA_API_KEY and ALPACA_API_SECRET env vars.")
    if sync or not SCAN_ASYNC:
        return _run_scan_pass()
    if not _scan_lock.acquire(blocking=False):
        return {"accepted": False, "running": True, "last": _last_scan_result, "ts": _now_iso()}

    def _go():
        global _last_scan_result
        try:
            _last_scan_result = _run_scan_pass()
        except Exception as exc:  # noqa: BLE001
            log.warning("Scan pass failed: %s", exc)
            _last_scan_result = {"error": f"{type(exc).__name__}: {exc}"[:200], "ts": _now_iso()}
        finally:
            _scan_lock.release()

    threading.Thread(target=_go, name="scan-pass", daemon=True).start()
    return {"accepted": True, "running": True, "last": _last_scan_result, "ts": _now_iso()}


def _run_scan_pass() -> dict[str, Any]:
    """One scan pass for every watched ticker, then back-fill outcomes on
    matured signals, sweep positions, run the studies. Returns the summary
    (with duration_s)."""
    t_start = time.monotonic()

    # Heartbeat for the UI: lets the Alerts tab show "scanner alive, last
    # scan Xs ago" instead of leaving cron health a guessing game.
    global _last_scan_at
    _last_scan_at = _now_iso()

    tickers = sorted(_purgatory_watchlist)
    new_signals: list[dict[str, Any]] = []
    by_strategy: dict[str, int] = {}

    if tickers:
        # One batched API call for all watched symbols (Purgatory, 4-min)
        try:
            bars_by_sym = _fetch_alpaca_bars(tickers, timeframe="4Min", lookback_hours=24)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Alpaca fetch failed: {exc}") from exc

        # Second batched call for the 1-min registry strategies. A failure
        # here degrades to purgatory-only rather than failing the scan.
        # Strategies benched by the kill gate don't run at all.
        muted = set()
        try:
            muted = set(_get_muted_strategies())
        except Exception as exc:  # noqa: BLE001
            log.warning("Kill-gate check failed (running all strategies): %s", exc)
        active_1min = [k for k in _STRATEGY_DETECTORS_1MIN
                       if k in STRATEGIES_ENABLED and k not in muted]
        ctx_by_sym: dict[str, dict[str, Any] | None] = {}
        if active_1min:
            try:
                bars1_by_sym = _fetch_alpaca_bars(tickers, timeframe="1Min", lookback_hours=12)
                for t in tickers:
                    try:
                        ctx_by_sym[t] = _build_intraday_context(bars1_by_sym.get(t) or [])
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Intraday context build failed for %s: %s", t, exc)
                        ctx_by_sym[t] = None
            except Exception as exc:  # noqa: BLE001
                log.warning("1-min bar fetch failed (%s); registry strategies skipped this pass", exc)
                active_1min = []

        for t in tickers:
            # Collect candidates from every enabled detector for this ticker
            candidates: list[dict[str, Any]] = []
            ctx = ctx_by_sym.get(t)
            if "purgatory" in STRATEGIES_ENABLED:
                sig = _check_purgatory_signal(t, bars_by_sym.get(t) or [])
                if sig:
                    sig["strategy"] = "purgatory"
                    # NTZ A/B tag: record whether the signal fired inside the
                    # no-trade zone so the flat-rate hypothesis can be tested
                    # against real outcomes. Tag only — never suppress here.
                    inside = _purgatory_inside_ntz(t, ctx, sig["price"])
                    if inside is not None:
                        sig.setdefault("meta", {})["inside_ntz"] = inside
                    candidates.append(sig)
            if ctx is not None:
                for skey in active_1min:
                    try:
                        s2 = _STRATEGY_DETECTORS_1MIN[skey](t, ctx)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Detector %s failed for %s: %s", skey, t, exc)
                        s2 = None
                    if s2:
                        candidates.append(s2)

            for sig in candidates:
                if not _fire_signal(sig):
                    continue
                new_signals.append(sig)
                by_strategy[sig["strategy"]] = by_strategy.get(sig["strategy"], 0) + 1

    # Back-fill outcomes for matured signals (>= 25 min old, no outcome yet).
    # Runs every scan so the data piles up over the trading day.
    n_backfilled = _backfill_outcomes_for_matured_signals()

    # Plan-based scoring for strategies that carry their own exit plan
    # (stop/target/EOD replay — see _backfill_plan_outcomes)
    try:
        n_plan_scored = _backfill_plan_outcomes()
        if n_plan_scored:
            log.info("Plan scorer: %d signal(s) scored this pass", n_plan_scored)
    except Exception as exc:  # noqa: BLE001
        log.warning("Plan-outcome backfill failed: %s", exc)

    # Daily (multi-day horizon) predictions from off-box models, scored
    # against realized closes. Throttles itself to one pass per 30 min.
    try:
        _score_matured_daily_predictions()
    except Exception as exc:  # noqa: BLE001
        log.warning("Daily-prediction scorer failed: %s", exc)

    # Auto-trader housekeeping: pull fresh fill statuses, then close any
    # positions past the hold-time cutoff. Both no-ops when trading is off.
    n_reconciled = 0
    n_closed = 0
    try:
        n_reconciled = _reconcile_open_order_fills()
        _sweep_unfilled_limit_entries()      # inert unless ENTRY_ORDER_TYPE=limit_mid
        n_closed = _sweep_stop_losses()      # stop-outs first (checks live quote)
        n_closed += _sweep_pending_positions()
    except Exception as exc:  # noqa: BLE001
        log.warning("Auto-trade sweep failed: %s", exc)
    # Stop-rule + hold-length studies: quote closed contracts off the request
    # path. Since 10/16 this runs in a daemon thread — in-line it pushed the
    # scan to ~33 s against cron-job.org's 30 s limit. Skips if the previous
    # pass is still sampling, so threads never pile up.
    _run_shadow_sampler_async()

    # Weekly swing book (pre-registered 2026-10-27): inert unless SWING_ENABLED.
    try:
        _maybe_run_swing_rebalance()
    except Exception as exc:  # noqa: BLE001
        log.warning("Swing hook failed: %s", exc)
    # PEAD book (pre-registered 2026-11-08): inert unless PEAD_ENABLED.
    try:
        _maybe_run_pead()
    except Exception as exc:  # noqa: BLE001
        # Loud, once a day: a log-only warning here hid a crashing exit hook
        # for five weeks (2026-11-09 → 12-11).
        log.warning("PEAD hook failed: %s", exc)
        _pead_notify_error_once(f"hook crashed: {type(exc).__name__}: {str(exc)[:160]}")

    # Re-check the live circuit breaker when order state changed this pass,
    # so a breach alerts within one scan of the closing trade instead of
    # waiting for the next live entry attempt.
    try:
        if _live_trading_enabled() and (n_reconciled or n_closed):
            _notify_live_halt_once(_live_halt_status(force=True))
    except Exception as exc:  # noqa: BLE001
        log.warning("Live-halt check failed: %s", exc)

    # Garbage-collect dedupe entries older than 24h
    cutoff = time.time() - 86400
    for k, fired_at in list(_purgatory_alerted.items()):
        if fired_at < cutoff:
            del _purgatory_alerted[k]

    # End-of-day retro: fires once at the first scan >= 16:05 ET on weekdays
    # if today's retro hasn't been posted yet. Computes + Slack + AI analysis.
    retro_fired = False
    try:
        retro = _run_daily_retro_if_due()
        retro_fired = retro is not None
    except Exception as exc:  # noqa: BLE001
        log.warning("Daily retro auto-trigger failed: %s", exc)

    # Weekly retro: Fridays, first scan >= 16:20 ET (after the daily slot)
    weekly_fired = False
    try:
        weekly_fired = _run_weekly_retro_if_due()
    except Exception as exc:  # noqa: BLE001
        log.warning("Weekly retro auto-trigger failed: %s", exc)

    # Memory hygiene + probe (see the Memory hygiene section for why)
    n_evicted = _sweep_widget_cache()
    rss = _mem_probe(trim_every_s=0)
    if rss is not None:
        log.info("Scan memory: rss=%.1fMB · widget cache %d entries (%d evicted)",
                 rss, len(_WIDGET_CACHE), n_evicted)

    return {
        "scanned":         len(tickers),
        "tickers":         tickers,
        "signals":         new_signals,
        "by_strategy":     by_strategy,
        "backfilled":      n_backfilled,
        "trades_closed":   n_closed,
        "trades_updated":  n_reconciled,
        "retro_fired":     retro_fired,
        "weekly_retro_fired": weekly_fired,
        "rss_mb":          rss,
        "duration_s":      round(time.monotonic() - t_start, 1),
        "ts":              _now_iso(),
    }


# --- External signal ingest ---
#
# Off-box signal sources (currently the Kronos forecaster running on the
# user's Mac — see kronos_runner.py) POST here instead of living inside
# the scan loop. Ingested signals ride the exact same _fire_signal path as
# server-side detectors: same skip windows, cooldowns, kill gate, honest
# scorer, and promotion criteria. Auth is a shared secret because this
# endpoint can trigger Slack alerts and (if ever promoted) real orders.
EXTERNAL_SIGNAL_TOKEN = os.environ.get("EXTERNAL_SIGNAL_TOKEN", "").strip()

# Strategies whose signals are produced off-box. Server-side detector
# strategies can't be injected externally — that would bypass their
# detectors' own filters and poison their scored records.
_EXTERNAL_STRATEGIES = {"kronos"}


class _ExternalSignalRequest(BaseModel):
    strategy: str
    ticker: str
    signal: str                                  # "call" | "put"
    price: float
    bar_time: str | None = None                  # ISO; defaults to now (minute floor)
    meta: dict[str, Any] | None = None


def _soft_reject(reason: str) -> dict[str, Any]:
    return {"accepted": False, "reason": reason}


@app.post("/purgatory/external-signal")
def purgatory_external_signal(req: _ExternalSignalRequest, request: Request):
    """Ingest one signal from an external runner. Hard 4xx = client bug
    (bad token, malformed signal); 200 with accepted=false = valid signal
    filtered by normal gates (cooldown, kill gate, off-hours, ...) — the
    runner logs those without alarming."""
    if not EXTERNAL_SIGNAL_TOKEN:
        raise HTTPException(503, "External signals disabled: set EXTERNAL_SIGNAL_TOKEN.")
    supplied = request.headers.get("x-signal-token", "")
    if not hmac.compare_digest(supplied, EXTERNAL_SIGNAL_TOKEN):
        raise HTTPException(401, "Bad or missing X-Signal-Token header.")

    strategy = req.strategy.strip().lower()
    ticker = req.ticker.strip().upper()
    direction = req.signal.strip().lower()
    if strategy not in _EXTERNAL_STRATEGIES:
        raise HTTPException(400, f"Unknown external strategy '{strategy}'. Allowed: {sorted(_EXTERNAL_STRATEGIES)}")
    if direction not in ("call", "put"):
        raise HTTPException(400, "signal must be 'call' or 'put'.")
    if not math.isfinite(req.price) or req.price <= 0:
        raise HTTPException(400, "price must be a positive number.")

    now = pd.Timestamp.now(tz="UTC")
    if req.bar_time:
        try:
            bt = pd.Timestamp(req.bar_time)
            bt = bt.tz_localize("UTC") if bt.tzinfo is None else bt.tz_convert("UTC")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"Unparseable bar_time: {exc}") from exc
    else:
        bt = now.floor("min")
    # Freshness guard: a replayed/backfilled signal must not alert Slack
    # as if it were live, and the scorer's entry anchor would be fiction.
    if (now - bt) > pd.Timedelta(minutes=10):
        return _soft_reject("stale bar_time (>10 min old)")
    if (bt - now) > pd.Timedelta(minutes=2):
        return _soft_reject("bar_time is in the future")

    bar_time_iso = bt.isoformat()
    window = _bar_window_category(bar_time_iso)
    if window in ("pre_market", "after_hours", "unknown"):
        return _soft_reject(f"outside regular trading hours ({window})")

    if strategy not in STRATEGIES_ENABLED:
        return _soft_reject(f"strategy '{strategy}' not in STRATEGIES_ENABLED")
    try:
        muted = _get_muted_strategies()
    except Exception:  # noqa: BLE001
        muted = {}
    if strategy in muted:
        return _soft_reject(f"strategy '{strategy}' is benched by the kill gate")
    if ticker not in _purgatory_watchlist:
        return _soft_reject(f"{ticker} is not on the watchlist")

    meta = dict(list((req.meta or {}).items())[:12])   # Slack caps fields; keep rows sane
    sig = {
        "strategy": strategy,
        "ticker":   ticker,
        "signal":   direction,
        "bar_time": bar_time_iso,
        "price":    float(req.price),
        "window":   window,
        "meta":     meta,
    }
    if not _fire_signal(sig):
        return _soft_reject("filtered (skip window, disabled pair, cooldown, or duplicate bar_time)")
    return {
        "accepted":   True,
        "reason":     None,
        "strategy":   strategy,
        "ticker":     ticker,
        "signal":     direction,
        "bar_time":   bar_time_iso,
        "window":     window,
        "slack_sent": sig.get("slack_sent", False),
    }


# --- External daily predictions (bullseye) ---
#
# A second class of off-box model: daily BUY/HOLD/SELL calls on stocks with
# a multi-day horizon (bullseye — a HistGradientBoosting classifier over 40
# days of daily OHLCV forecasting the 5-business-day-ahead return). These
# are NOT intraday option signals, so they don't ride _fire_signal: no
# Slack, no kill gate, no orders. They land in their own table and are
# scored against realized daily closes once target_date has printed, so the
# model's hit rate is measured on this platform before any paper equity
# book is built on top of it.
#
# Auth reuses EXTERNAL_SIGNAL_TOKEN: same runner box, same trust domain.
_DAILY_PREDICTIONS_TABLE = "daily_predictions"
_EXTERNAL_PREDICTION_SOURCES = {"bullseye"}

# Label cut-offs mirror bullseye's training labels: a forward return above
# BUY_PCT was labelled BUY, below SELL_PCT was SELL, else HOLD. Scoring with
# the same cut-offs makes "correct" mean what the model was trained to mean.
DAILY_PRED_BUY_PCT = float(os.environ.get("DAILY_PRED_BUY_PCT", "1.65"))
DAILY_PRED_SELL_PCT = float(os.environ.get("DAILY_PRED_SELL_PCT", "-1.05"))
DAILY_PRED_HORIZON_BDAYS = int(os.environ.get("DAILY_PRED_HORIZON_BDAYS", "5"))
_DAILY_PRED_SCORE_INTERVAL_S = 30 * 60
_daily_pred_last_score_at = 0.0
_DAILY_PRED_FORCE_INTERVAL_S = 5 * 60     # floor between forced (endpoint-driven) passes
_daily_pred_last_force_at = 0.0
_daily_pred_last_run: dict[str, Any] = {"at": None, "scored": 0, "pending_due": 0}  # surfaced in /purgatory/status

# bullseye's base_labels order: 0=SELL, 1=HOLD, 2=BUY (asset-tracking's
# core.Prediction.Forecast uses the same ints).
_FORECAST_NAMES = {0: "sell", 1: "hold", 2: "buy"}
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")

# ---- Bullseye pull-side API (asset-tracking Go server) -------------------
# Added 2026-10-09. The author's asset-tracking server exposes the same
# forecasts the Windows runner posts, behind a single `x-auth-token` header
# (a per-user token; there is no request-side secret). Pulling from it lets
# this service be the source of daily_predictions rows instead of the
# Task-Scheduler box. Secrets live in env only and are never echoed: the
# probe below reports host/status/ticker, nothing else.
# Off by default (2026-12-16). The Mac runner and this ingest endpoint are
# a measurement feed, not orders; turning it off stops new rows. Set
# BULLSEYE_ENABLED=1 to accept batches again. Already-stored rows stay
# readable at GET /purgatory/external-predictions.
BULLSEYE_ENABLED = os.environ.get("BULLSEYE_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
BULLSEYE_API_URL = os.environ.get("BULLSEYE_API_URL", "").strip().rstrip("/")
# Either name works: BULLSEYE_API_KEY was the name first suggested to the owner.
BULLSEYE_API_TOKEN = (os.environ.get("BULLSEYE_API_TOKEN", "") or os.environ.get("BULLSEYE_API_KEY", "")).strip()
BULLSEYE_API_SECRET = os.environ.get("BULLSEYE_API_SECRET", "").strip()   # presence only; unused by the API


def _bullseye_api_configured() -> bool:
    return bool(BULLSEYE_API_URL and BULLSEYE_API_TOKEN)


def _bullseye_api_host() -> str | None:
    if not BULLSEYE_API_URL:
        return None
    try:
        from urllib.parse import urlparse
        return urlparse(BULLSEYE_API_URL).netloc or None
    except Exception:  # noqa: BLE001
        return None


def _bullseye_api_headers() -> dict[str, str]:
    """asset-tracking's trader auth (middleware/auth.go, Oct 2026): the API
    key rides in `x-auth-token`, the secret in `x-secret-token`. A user token
    (older scheme) is just `x-auth-token` alone — still works if no secret."""
    h = {"x-auth-token": BULLSEYE_API_TOKEN, "Accept": "application/json"}
    if BULLSEYE_API_SECRET:
        h["x-secret-token"] = BULLSEYE_API_SECRET
    return h


def _bullseye_api_get(path: str, timeout: float = 15) -> tuple[int, Any]:
    """One authenticated GET; returns (status_code, parsed JSON or text)."""
    if not _bullseye_api_configured():
        raise RuntimeError("Bullseye API not configured: set BULLSEYE_API_URL and BULLSEYE_API_TOKEN.")
    r = requests.get(f"{BULLSEYE_API_URL}{path}", headers=_bullseye_api_headers(), timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = (r.text or "")[:200]
    return r.status_code, body


def _bullseye_api_probe(stock_id: int) -> dict:
    """Fetch /api/predictions/{stock_id} and summarise without leaking
    anything secret. Safe to expose: the dashboard already shows these calls."""
    def _shape(v: str) -> dict:
        # Non-secret metadata only: a valid asset-tracking token is the hex
        # encoding of an AES-GCM blob, so length + hex-ness tells us whether
        # the supplied value is even the right kind of thing.
        return {"len": len(v), "hex": bool(v) and all(c in "0123456789abcdefABCDEF" for c in v),
                "quoted": v[:1] in ("'", '"') or v[-1:] in ("'", '"')}
    out: dict[str, Any] = {
        "configured": _bullseye_api_configured(),
        "host": _bullseye_api_host(),
        "secret_present": bool(BULLSEYE_API_SECRET),
        "token_shape": _shape(BULLSEYE_API_TOKEN),
        "secret_shape": _shape(BULLSEYE_API_SECRET),
        "stock_id": int(stock_id), "auth": "key+secret" if BULLSEYE_API_SECRET else "token",
        "ok": False, "status_code": None, "ticker": None,
        "n_predictions": 0, "latest": None, "error": None,
    }
    if not out["configured"]:
        out["error"] = "not configured"
        return out
    try:
        code, body = _bullseye_api_get(f"/api/predictions/{int(stock_id)}")
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return out
    out["status_code"] = code
    if code == 403:
        out["error"] = "403 forbidden: token rejected"
        return out
    if code != 200 or not isinstance(body, dict):
        out["error"] = f"unexpected response ({code})"
        return out
    data = body.get("data") or {}
    stock = data.get("stock") or {}
    preds = data.get("predictions") or []
    out["ok"] = bool(body.get("success", True))
    # asset-tracking's Stock serialises the symbol as `name` (long_name is the company).
    out["ticker"] = (stock.get("name") or stock.get("symbol") or stock.get("ticker"))
    out["long_name"] = stock.get("long_name")
    out["n_predictions"] = len(preds)
    if preds:
        p0 = preds[0]
        out["latest"] = {
            "forecast":    _normalize_forecast(p0.get("forecast")),
            "target_date": p0.get("target_date"),
            "created_at":  p0.get("created_at"),
        }
    if not out["ticker"]:
        # Public stock metadata only (no predictions, no auth) — enough to see
        # where the symbol actually lives in this deployment's serialisation.
        out["stock_raw"] = json.dumps({k: stock.get(k) for k in ("id", "name", "long_name", "url", "data")},
                                      default=str)[:600]
    return out


def _normalize_forecast(raw: Any) -> str | None:
    """Accept the int class (0/1/2) or a case-insensitive name; return
    'sell' | 'hold' | 'buy', or None when unrecognisable."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return _FORECAST_NAMES.get(int(raw)) if float(raw).is_integer() else None
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("sell", "hold", "buy"):
            return s
        if s.isdigit():
            return _FORECAST_NAMES.get(int(s))
    return None


def _label_from_return(pct: float) -> str:
    if pct > DAILY_PRED_BUY_PCT:
        return "buy"
    if pct < DAILY_PRED_SELL_PCT:
        return "sell"
    return "hold"


def _add_business_days(d: date, n: int) -> date:
    """Weekday-only add (no holiday calendar) — mirrors bullseye's
    date_add_bus so target_date agrees with what the model was trained on."""
    step = 1 if n >= 0 else -1
    remaining = abs(n)
    while remaining:
        d += timedelta(days=step)
        if d.weekday() < 5:
            remaining -= 1
    return d


def _score_prediction_row(row: dict[str, Any], closes: dict[date, float]) -> dict[str, Any] | None:
    """Pure scorer. Given a prediction row and that ticker's daily closes
    (completed sessions only), return the update payload — or None when
    the target session hasn't printed yet. Entry = close on as_of_date
    (first at/after, for holidays); exit = first close at/after target_date."""
    try:
        as_of = date.fromisoformat(str(row["as_of_date"])[:10])
        target = date.fromisoformat(str(row["target_date"])[:10])
    except (KeyError, ValueError, TypeError):
        return None
    if not closes:
        return None
    days = sorted(closes)

    def close_at_or_after(d: date) -> tuple[date, float] | None:
        for k in days:
            if k >= d:
                return k, closes[k]
        return None

    entry = close_at_or_after(as_of)
    exit_ = close_at_or_after(target)
    if entry is None or exit_ is None:
        return None
    entry_day, entry_close = entry
    exit_day, exit_close = exit_
    if entry_day >= exit_day or entry_close <= 0:
        return None

    realized = (exit_close - entry_close) / entry_close * 100.0
    actual = _label_from_return(realized)
    forecast = row.get("forecast")
    correct = actual == forecast
    if forecast == "buy":
        direction_correct = realized > 0
    elif forecast == "sell":
        direction_correct = realized < 0
    else:
        direction_correct = correct
    return {
        "entry_close":       round(entry_close, 4),
        "entry_close_date":  entry_day.isoformat(),
        "target_close":      round(exit_close, 4),
        "target_close_date": exit_day.isoformat(),
        "realized_pct":      round(realized, 4),
        "actual":            actual,
        "correct":           correct,
        "direction_correct": direction_correct,
        "scored_at":         _now_iso(),
    }


def _fetch_daily_closes(tickers: list[str], start: date, end_exclusive: date) -> dict[str, dict[date, float]]:
    """Daily closes per ticker from yfinance — the same source bullseye
    trains on, so the label cut-offs apply to like-for-like prices.
    `end_exclusive` follows yfinance semantics (the bar on that date is
    NOT included)."""
    out: dict[str, dict[date, float]] = {t: {} for t in tickers}
    if not tickers or start >= end_exclusive:
        return out
    try:
        df = yf.download(
            tickers,
            start=start.isoformat(),
            end=end_exclusive.isoformat(),
            interval="1d",
            auto_adjust=False,
            group_by="ticker",
            threads=False,
            progress=False,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Daily-prediction close fetch failed: %s", exc)
        return out
    if df is None or df.empty:
        return out
    for t in tickers:
        try:
            if isinstance(df.columns, pd.MultiIndex):
                if t not in df.columns.get_level_values(0):
                    continue
                series = df[t]["Close"]
            else:
                series = df["Close"]
            for idx, val in series.dropna().items():
                v = float(val)
                if math.isfinite(v) and v > 0:
                    out[t][pd.Timestamp(idx).date()] = v
        except Exception as exc:  # noqa: BLE001
            log.warning("Daily close parse failed for %s: %s", t, exc)
    return out


def _score_matured_daily_predictions(force: bool = False) -> int:
    """Score rows whose target session has completed. Throttled to one
    pass per 30 min (the data only changes once a day). Returns rows
    scored this pass. No-op while Bullseye ingestion is off — already
    stored rows are left as they are."""
    global _daily_pred_last_score_at
    if not BULLSEYE_ENABLED or _supabase_client is None:
        return 0
    if not force and (time.time() - _daily_pred_last_score_at) < _DAILY_PRED_SCORE_INTERVAL_S:
        return 0
    _daily_pred_last_score_at = time.time()
    _daily_pred_last_run.update({"at": _now_iso(), "scored": 0, "pending_due": 0})

    # Only fully printed sessions count: today's bar joins the usable set
    # after the close, otherwise a live partial bar would be scored as the
    # settle.
    now_et = pd.Timestamp.now(tz=_ET)
    today_et = now_et.date()
    after_close = (now_et.hour, now_et.minute) >= (16, 10)
    end_exclusive = today_et + timedelta(days=1) if after_close else today_et
    last_complete = end_exclusive - timedelta(days=1)

    try:
        res = (
            _supabase_client.table(_DAILY_PREDICTIONS_TABLE)
            .select("id, ticker, as_of_date, target_date, forecast")
            .is_("scored_at", "null")
            .lte("target_date", last_complete.isoformat())
            .order("target_date", desc=False)
            .limit(200)
            .execute()
        )
        pending = list(res.data or [])
    except Exception as exc:  # noqa: BLE001
        log.warning("Daily-prediction score query failed: %s", exc)
        return 0
    _daily_pred_last_run["pending_due"] = len(pending)
    if not pending:
        return 0

    as_ofs = []
    for p in pending:
        try:
            as_ofs.append(date.fromisoformat(str(p["as_of_date"])[:10]))
        except (KeyError, ValueError, TypeError):
            continue
    if not as_ofs:
        return 0
    tickers = sorted({str(p.get("ticker") or "") for p in pending if p.get("ticker")})
    closes_by = _fetch_daily_closes(tickers, min(as_ofs) - timedelta(days=3), end_exclusive)

    n = 0
    for p in pending:
        closes = closes_by.get(p.get("ticker"), {})
        upd = _score_prediction_row(p, closes)
        if upd is None:
            # Data extends well past the target yet no entry/exit pair could
            # be formed (delisted ticker, bad dates): park it instead of
            # re-querying forever.
            try:
                target = date.fromisoformat(str(p["target_date"])[:10])
            except (KeyError, ValueError, TypeError):
                target = None
            if closes and target is not None and max(closes) > target + timedelta(days=7):
                upd = {"scored_at": _now_iso(), "score_note": "unscorable: no entry/exit close pair"}
            else:
                continue
        try:
            _supabase_client.table(_DAILY_PREDICTIONS_TABLE).update(upd).eq("id", p["id"]).execute()
            n += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("Daily-prediction update failed for %s: %s", p.get("id"), exc)
    _daily_pred_last_run["scored"] = n
    if n:
        log.info("Daily-prediction scorer: %d row(s) scored", n)
    return n


@app.post("/purgatory/score-daily-predictions")
def score_daily_predictions():
    """Grade every daily prediction whose target session has closed, right
    now, independent of the market-hours scan cron. Meant to be hit once per
    weekday evening (~16:45 ET) by a second cron so grades land the same day
    even if the scan cron died or the instance restarted. Open like /scan;
    abuse is bounded by a 5-minute floor between forced passes and by the
    fact that it only ever writes scores the scan loop would have written
    anyway."""
    global _daily_pred_last_force_at
    if _supabase_client is None:
        raise HTTPException(503, "Daily-prediction scoring requires SUPABASE_URL and SUPABASE_KEY.")
    wait = _DAILY_PRED_FORCE_INTERVAL_S - (time.time() - _daily_pred_last_force_at)
    if wait > 0:
        return {"scored": 0, "throttled": True, "retry_after_s": int(wait), "last_run": _daily_pred_last_run}
    _daily_pred_last_force_at = time.time()
    try:
        n = _score_matured_daily_predictions(force=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("Forced daily-prediction scorer failed: %s", exc)
        raise HTTPException(502, f"Scorer failed: {exc}") from exc
    return {"scored": n, "throttled": False, "last_run": _daily_pred_last_run}


def _summarize_predictions(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Hit-rate summary over prediction rows (scored + pending). Pure."""
    scored = [r for r in rows if r.get("actual") in ("buy", "hold", "sell")]
    unscorable = sum(1 for r in rows if r.get("scored_at") and r.get("actual") not in ("buy", "hold", "sell"))
    pending = len(rows) - len(scored) - unscorable
    n = len(scored)

    def _mean(vals: list[float]) -> float | None:
        return round(sum(vals) / len(vals), 4) if vals else None

    by_class: dict[str, dict[str, Any]] = {}
    confusion: dict[str, dict[str, int]] = {}
    for cls in ("buy", "hold", "sell"):
        sub = [r for r in scored if r.get("forecast") == cls]
        rets = [float(r["realized_pct"]) for r in sub if r.get("realized_pct") is not None]
        by_class[cls] = {
            "n":              len(sub),
            "accuracy":       _mean([1.0 if r.get("correct") else 0.0 for r in sub]),
            "direction_hit":  _mean([1.0 if r.get("direction_correct") else 0.0 for r in sub]),
            "avg_realized_pct": _mean(rets),
            "median_realized_pct": (round(float(np.median(rets)), 4) if rets else None),
        }
        confusion[cls] = {a: sum(1 for r in sub if r.get("actual") == a) for a in ("buy", "hold", "sell")}

    actual_counts = {a: sum(1 for r in scored if r.get("actual") == a) for a in ("buy", "hold", "sell")}
    by_ticker: dict[str, dict[str, Any]] = {}
    for r in scored:
        t = r.get("ticker") or "?"
        b = by_ticker.setdefault(t, {"n": 0, "correct": 0})
        b["n"] += 1
        b["correct"] += 1 if r.get("correct") else 0
    for b in by_ticker.values():
        b["accuracy"] = round(b["correct"] / b["n"], 4) if b["n"] else None

    return {
        "n_total":     len(rows),
        "n_scored":    n,
        "n_pending":   pending,
        "n_unscorable": unscorable,
        "accuracy":    _mean([1.0 if r.get("correct") else 0.0 for r in scored]),
        "direction_hit": _mean([1.0 if r.get("direction_correct") else 0.0 for r in scored]),
        # What a model that learned nothing would score: always-HOLD, and
        # the single most common realized class.
        "baseline_always_hold": (round(actual_counts["hold"] / n, 4) if n else None),
        "baseline_majority":    (round(max(actual_counts.values()) / n, 4) if n else None),
        "actual_counts": actual_counts,
        "by_forecast":   by_class,
        "confusion":     confusion,      # forecast -> actual -> count
        "by_ticker":     dict(sorted(by_ticker.items(), key=lambda kv: (-kv[1]["n"], kv[0]))),
    }


class _ExternalPrediction(BaseModel):
    ticker: str
    as_of_date: str                      # YYYY-MM-DD: last daily bar the features saw
    forecast: Any                        # 0/1/2 or 'sell'/'hold'/'buy'
    target_date: str | None = None       # defaults to as_of + DAILY_PRED_HORIZON_BDAYS business days
    conf_buy: float | None = None
    conf_hold: float | None = None
    conf_sell: float | None = None
    ref_price: float | None = None       # close on as_of_date as the runner saw it
    model: str | None = None
    backfilled: bool | None = None       # runner may state it; else inferred from as_of_date
    meta: dict[str, Any] | None = None


class _ExternalPredictionBatch(BaseModel):
    source: str = "bullseye"
    predictions: list[_ExternalPrediction] = Field(default_factory=list)


@app.post("/purgatory/external-predictions")
def purgatory_external_predictions_post(batch: _ExternalPredictionBatch, request: Request):
    """Ingest a batch of daily predictions. Hard 4xx = client bug (bad
    token / empty batch); per-row problems come back in `rejected` with a
    200 so one bad ticker doesn't sink the run. Rows are insert-once:
    re-posting an existing (source, ticker, as_of_date) is a no-op."""
    if not EXTERNAL_SIGNAL_TOKEN:
        raise HTTPException(503, "External predictions disabled: set EXTERNAL_SIGNAL_TOKEN.")
    supplied = request.headers.get("x-signal-token", "")
    if not hmac.compare_digest(supplied, EXTERNAL_SIGNAL_TOKEN):
        raise HTTPException(401, "Bad or missing X-Signal-Token header.")
    if _supabase_client is None:
        raise HTTPException(503, "Daily predictions need Supabase (SUPABASE_URL/SUPABASE_KEY).")
    source = batch.source.strip().lower()
    if source not in _EXTERNAL_PREDICTION_SOURCES:
        raise HTTPException(400, f"Unknown source '{source}'. Allowed: {sorted(_EXTERNAL_PREDICTION_SOURCES)}")
    if source == "bullseye" and not BULLSEYE_ENABLED:
        raise HTTPException(503, "Bullseye ingestion is off. Set BULLSEYE_ENABLED=1 to accept batches.")
    if not batch.predictions:
        raise HTTPException(400, "predictions is empty.")
    if len(batch.predictions) > 500:
        raise HTTPException(400, "Max 500 predictions per request.")

    today_et = _now_et_date()
    prev_bday = _add_business_days(today_et, -1)
    submitted_at = _now_iso()
    rows: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    def reject(ticker: str, reason: str) -> None:
        rejected.append({"ticker": ticker, "reason": reason})

    for p in batch.predictions:
        ticker = (p.ticker or "").strip().upper()
        if not _TICKER_RE.match(ticker):
            reject(p.ticker, "bad ticker")
            continue
        forecast = _normalize_forecast(p.forecast)
        if forecast is None:
            reject(ticker, f"bad forecast {p.forecast!r}")
            continue
        try:
            as_of = date.fromisoformat(p.as_of_date.strip()[:10])
        except (ValueError, AttributeError):
            reject(ticker, "bad as_of_date (want YYYY-MM-DD)")
            continue
        if as_of > today_et:
            reject(ticker, "as_of_date is in the future")
            continue
        if p.target_date:
            try:
                target = date.fromisoformat(p.target_date.strip()[:10])
            except ValueError:
                reject(ticker, "bad target_date (want YYYY-MM-DD)")
                continue
            if target <= as_of:
                reject(ticker, "target_date must be after as_of_date")
                continue
        else:
            target = _add_business_days(as_of, DAILY_PRED_HORIZON_BDAYS)
        confs: dict[str, float | None] = {}
        bad_conf = False
        for k in ("conf_buy", "conf_hold", "conf_sell"):
            v = getattr(p, k)
            if v is not None and (not math.isfinite(v) or v < 0.0 or v > 1.0):
                bad_conf = True
                break
            confs[k] = v
        if bad_conf:
            reject(ticker, "confidences must be in [0, 1]")
            continue
        ref = p.ref_price if (p.ref_price is not None and math.isfinite(p.ref_price) and p.ref_price > 0) else None
        # A prediction whose as_of session is older than the previous
        # business day wasn't a forward call at post time — flag it so
        # honest forward-only views can exclude replays.
        backfilled = p.backfilled if p.backfilled is not None else (as_of < prev_bday)
        rows.append({
            "source":       source,
            "ticker":       ticker,
            "as_of_date":   as_of.isoformat(),
            "target_date":  target.isoformat(),
            "forecast":     forecast,
            **confs,
            "ref_price":    ref,
            "model":        ((p.model or "").strip()[:64] or None),
            "backfilled":   bool(backfilled),
            "meta":         (dict(list((p.meta or {}).items())[:20]) or None),
            "submitted_at": submitted_at,
        })

    inserted = 0
    if rows:
        try:
            res = (
                _supabase_client.table(_DAILY_PREDICTIONS_TABLE)
                .upsert(rows, on_conflict="source,ticker,as_of_date", ignore_duplicates=True)
                .execute()
            )
            inserted = len(res.data or [])
        except Exception as exc:  # noqa: BLE001
            log.warning("Daily-prediction insert failed: %s", exc)
            raise HTTPException(502, f"Insert failed: {exc}") from exc
    return {
        "source":     source,
        "accepted":   inserted,
        "duplicates": max(0, len(rows) - inserted),
        "rejected":   rejected,
    }


@app.get("/purgatory/external-predictions")
def purgatory_external_predictions_get(
    source: str = "bullseye",
    days: int = 90,
    ticker: str | None = None,
    include_backfilled: bool = True,
    limit: int = 2000,
):
    """Prediction rows + hit-rate summary for the dashboard and for
    verification. `days` counts back from today (ET) on as_of_date."""
    if _supabase_client is None:
        raise HTTPException(503, "Daily predictions need Supabase (SUPABASE_URL/SUPABASE_KEY).")
    source = source.strip().lower()
    days = max(1, min(int(days), 3650))
    since = (_now_et_date() - timedelta(days=days)).isoformat()
    q = (
        _supabase_client.table(_DAILY_PREDICTIONS_TABLE)
        .select("*")
        .eq("source", source)
        .gte("as_of_date", since)
    )
    if ticker:
        q = q.eq("ticker", ticker.strip().upper())
    if not include_backfilled:
        q = q.eq("backfilled", False)
    try:
        res = q.order("as_of_date", desc=True).order("ticker").limit(max(1, min(int(limit), 5000))).execute()
        rows = list(res.data or [])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Query failed: {exc}") from exc
    return {
        "source":   source,
        "since":    since,
        "thresholds": {
            "buy_pct":       DAILY_PRED_BUY_PCT,
            "sell_pct":      DAILY_PRED_SELL_PCT,
            "horizon_bdays": DAILY_PRED_HORIZON_BDAYS,
        },
        "summary":  _summarize_predictions(rows),
        "rows":     rows,
        "ts":       _now_iso(),
    }



@app.get("/purgatory/bullseye-api/probe")
def purgatory_bullseye_api_probe(stock_id: int = 7):
    """One authenticated read against the Bullseye/asset-tracking API.
    Verifies the Render-side key/secret without exposing them."""
    return _bullseye_api_probe(stock_id)

@app.get("/purgatory/signals")
def purgatory_signals_get(limit: int = 50, strategy: str | None = None, offset: int = 0):
    """Recent signals. Prefers Supabase (survives redeploys, includes
    back-filled outcomes); falls back to in-memory list. Optional
    ?strategy= narrows to one strategy; ?offset= pages through history
    (Supabase path only) for retro analysis."""
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    if offset == 0 and limit <= 200:
        # The log the Alerts tab polls: kept until a signal is written or
        # scored (an empty/failed read is never kept). Deep history pages
        # (retro tooling) are read straight through.
        persisted = _cached_by_rev(("dash", "signals", limit, strategy), ("signals",),
                                   lambda: _fetch_persisted_signals(limit=limit, strategy=strategy), keep=bool)
    else:
        persisted = _fetch_persisted_signals(limit=limit, strategy=strategy, offset=offset)
    if persisted:
        # Normalize keys to match the frontend's expectations
        normalized = []
        for s in persisted:
            normalized.append({
                "strategy":      s.get("strategy") or "purgatory",
                "ticker":        s.get("ticker"),
                "signal":        s.get("signal"),
                "bar_time":      s.get("bar_time"),
                "price":         s.get("entry_price"),
                "ema5":          s.get("ema5"),
                "ema9":          s.get("ema9"),
                "ema30":         s.get("ema30"),
                "vwap":          s.get("vwap"),
                "meta":          s.get("meta"),
                "alerted_at":    s.get("alerted_at"),
                "slack_sent":    s.get("slack_sent"),
                "scored_from":   s.get("scored_from"),
                "outcome":       s.get("outcome"),
                "favorable_5m":  s.get("favorable_5m"),
                "favorable_10m": s.get("favorable_10m"),
                "favorable_15m": s.get("favorable_15m"),
                "favorable_20m": s.get("favorable_20m"),
                "favorable_25m": s.get("favorable_25m"),
                "favorable_30m": s.get("favorable_30m"),
            })
        return {"signals": normalized, "source": "supabase"}
    mem = _purgatory_signals
    if strategy:
        mem = [s for s in mem if (s.get("strategy") or "purgatory") == strategy]
    return {
        "signals": list(reversed(mem[-limit:])),
        "source": "memory",
    }


@app.get("/purgatory/stats")
def purgatory_stats(days: int = 30, strategy: str | None = None):
    return _cached_json(("dash", "stats", int(days), strategy), lambda: _stats_payload(days, strategy),
                        ttl=_dash_ttl(_DASH_SLOW_TTL_S))


def _stats_payload(days: int = 30, strategy: str | None = None):
    """Per-(strategy, ticker, direction) win rate + average favorable move
    at +15m over the last `days` days of signals with computed outcomes.
    Optional ?strategy= narrows to one strategy."""
    if _supabase_client is None:
        raise HTTPException(503, "Stats require Supabase (SUPABASE_URL / SUPABASE_KEY env vars).")

    days = max(1, min(int(days), 365))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        def _q():
            q = (
                _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
                .select("strategy, ticker, signal, outcome, favorable_10m, favorable_15m, favorable_20m")
                .gte("bar_time", since)
                .not_.is_("outcome", "null")
                .order("bar_time", desc=False)
            )
            return q.eq("strategy", strategy) if strategy else q
        rows = _page_all(_q)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Supabase stats query failed: {exc}") from exc

    # Bucket by (strategy, ticker, direction)
    buckets: dict[tuple, list[dict]] = {}
    for r in rows:
        k = (r.get("strategy") or "purgatory", r.get("ticker"), r.get("signal"))
        buckets.setdefault(k, []).append(r)

    out = []
    for (strat, ticker, direction), bucket in sorted(buckets.items()):
        wins = sum(1 for r in bucket if r.get("outcome") == "win")
        losses = sum(1 for r in bucket if r.get("outcome") == "loss")
        flats = sum(1 for r in bucket if r.get("outcome") == "flat")
        f15 = [float(r["favorable_15m"]) for r in bucket if r.get("favorable_15m") is not None]
        avg_f15 = (sum(f15) / len(f15)) if f15 else None
        out.append({
            "strategy":            strat,
            "ticker":              ticker,
            "direction":           direction,
            "n":                   len(bucket),
            "wins":                wins,
            "losses":              losses,
            "flats":               flats,
            "win_rate_pct":        wins / len(bucket) * 100.0 if bucket else 0.0,
            "avg_favorable_15m":   avg_f15,
            "avg_favorable_15m_net": (avg_f15 - _signal_round_trip_cost_pct()) if avg_f15 is not None else None,
        })
    return {
        "days":             days,
        "n_total":          len(rows),
        "spread_cost_pct":  SIGNAL_SPREAD_COST_PCT,
        "buckets":          out,
        "ts":               _now_iso(),
    }



# ---------------------------------------------------------------------------
# Signal leaderboard — every (strategy, ticker, direction) pair ranked with
# all-time and N-day records side by side, a Wilson lower bound so small-n
# rows can't fake an edge, and a momentum read (is the edge improving or
# decaying right now?) built from the pair's own signal sequence.
# ---------------------------------------------------------------------------
_LEADERBOARD_EWMA_HALF_LIFE = 8       # signals; ten straight losses pull a 100% pair to ~42%
_LEADERBOARD_RECENT_N = 10
_LEADERBOARD_SPARK_POINTS = 30


def _wilson_lower(k: int, n: int, z: float = 1.96) -> float | None:
    if not n:
        return None
    p = k / n
    z2 = z * z
    return (p + z2 / (2 * n) - z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))) / (1 + z2 / n)


def _pair_record(rows: list[dict]) -> dict[str, Any]:
    """W/L/F, win rate, Wilson lower bound, net favourable stats for a list
    of scored signal rows (already filtered to one pair / window)."""
    n = len(rows)
    wins = sum(1 for r in rows if r.get("outcome") == "win")
    losses = sum(1 for r in rows if r.get("outcome") == "loss")
    flats = n - wins - losses
    cost = _signal_round_trip_cost_pct()
    f15 = sorted(float(r["favorable_15m"]) - cost
                 for r in rows if r.get("favorable_15m") is not None)
    f30 = [float(r["favorable_30m"]) - cost
           for r in rows if r.get("favorable_30m") is not None]
    med = None
    if f15:
        m = len(f15) // 2
        med = f15[m] if len(f15) % 2 else (f15[m - 1] + f15[m]) / 2
    return {
        "n": n, "wins": wins, "losses": losses, "flats": flats,
        "win_rate": round(wins / n, 4) if n else None,
        "wilson_lo": round(_wilson_lower(wins, n), 4) if n else None,
        "avg_net_f15": round(sum(f15) / len(f15), 4) if f15 else None,
        "median_net_f15": round(med, 4) if med is not None else None,
        "avg_net_f30": round(sum(f30) / len(f30), 4) if f30 else None,
        "sessions": len({str(r.get("bar_time") or "")[:10] for r in rows}),
    }


def _pair_momentum(rows_sorted: list[dict]) -> dict[str, Any]:
    """Is this pair's edge improving or decaying? Three independent reads
    over the pair's chronological win/loss sequence:
      ewma_wr    exponentially weighted win rate (half-life 8 signals) —
                 "what the pair has been doing lately", smoothly
      recent vs prior  last 10 signals vs the 10 before them
      spark      rolling-10 win rate sampled along the sequence (for a
                 sparkline), so the shape (grind / spike / decay) is visible
    momentum = ewma_wr − all-time win rate, in win-rate points: positive
    means the recent record beats the pair's own history."""
    seq = [1.0 if r.get("outcome") == "win" else 0.0 for r in rows_sorted]
    n = len(seq)
    if not n:
        return {"ewma_wr": None, "momentum": None, "recent_wr": None, "prior_wr": None,
                "recent_n": 0, "streak": 0, "spark": [], "last_bar_time": None}
    alpha = 1 - 0.5 ** (1 / _LEADERBOARD_EWMA_HALF_LIFE)
    ew = seq[0]
    for v in seq[1:]:
        ew = alpha * v + (1 - alpha) * ew
    allwr = sum(seq) / n
    recent = seq[-_LEADERBOARD_RECENT_N:]
    prior = seq[-2 * _LEADERBOARD_RECENT_N:-_LEADERBOARD_RECENT_N]
    streak = 0
    last = seq[-1]
    for v in reversed(seq):
        if v != last:
            break
        streak += 1
    streak = streak if last == 1.0 else -streak
    roll: list[float] = []
    w = _LEADERBOARD_RECENT_N
    for i in range(n):
        lo = max(0, i - w + 1)
        roll.append(sum(seq[lo:i + 1]) / (i + 1 - lo))
    if len(roll) > _LEADERBOARD_SPARK_POINTS:
        step = len(roll) / _LEADERBOARD_SPARK_POINTS
        roll = [roll[min(n - 1, int(i * step))] for i in range(_LEADERBOARD_SPARK_POINTS)]
    return {
        "ewma_wr":   round(ew, 4),
        "momentum":  round(ew - allwr, 4),
        "recent_wr": round(sum(recent) / len(recent), 4) if recent else None,
        "prior_wr":  round(sum(prior) / len(prior), 4) if prior else None,
        "recent_n":  len(recent),
        "streak":    streak,
        "spark":     [round(v, 3) for v in roll],
        "last_bar_time": rows_sorted[-1].get("bar_time"),
    }


def _build_leaderboard(signal_rows: list[dict], trades: list[dict], days: int,
                       min_n: int, now: datetime | None = None,
                       live_pairs: set | None = None, disabled: set | None = None,
                       trading_strategies: set | None = None) -> list[dict[str, Any]]:
    """Pure: rows → ranked leaderboard. `trades` are matched paper round-trips
    (from _match_order_rows). Window = last `days` days from `now`."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    live_pairs = live_pairs or set()
    disabled = disabled or set()
    trading_strategies = trading_strategies or set()
    by_pair: dict[tuple, list[dict]] = {}
    for r in signal_rows:
        if r.get("outcome") not in ("win", "loss", "flat"):
            continue
        k = (r.get("strategy") or "purgatory", r.get("ticker"), r.get("signal"))
        if not k[1] or k[2] not in ("call", "put"):
            continue
        by_pair.setdefault(k, []).append(r)
    fills: dict[tuple, list[dict]] = {}
    for t in trades:
        if t.get("account") != "paper":
            continue
        k = (t.get("strategy") or "purgatory", t.get("ticker"), t.get("direction"))
        fills.setdefault(k, []).append(t)

    out = []
    for k, rows in by_pair.items():
        rows.sort(key=lambda r: str(r.get("bar_time") or ""))
        allrec = _pair_record(rows)
        if allrec["n"] < min_n:
            continue
        win_rows = [r for r in rows if str(r.get("bar_time") or "") >= since]
        winrec = _pair_record(win_rows)
        mom = _pair_momentum(rows)
        pf = fills.get(k, [])
        pf_win = [t for t in pf if str(t.get("entry_submitted_at") or "") >= since]
        strat, ticker, direction = k
        out.append({
            "strategy": strat, "ticker": ticker, "direction": direction,
            "all": allrec,
            "window": winrec,
            "momentum": mom,
            "paper": {
                "fills": len(pf),
                "pnl": round(sum(float(t.get("pnl") or 0) for t in pf), 2),
                "stops": sum(1 for t in pf if t.get("exit_reason") == "stop_loss"),
                "fills_window": len(pf_win),
                "pnl_window": round(sum(float(t.get("pnl") or 0) for t in pf_win), 2),
            },
            "flags": {
                "live":     k in live_pairs,
                "disabled": k in disabled,
                "trading":  strat in trading_strategies,
            },
        })
    out.sort(key=lambda x: ((x["all"]["wilson_lo"] or 0), x["all"]["n"]), reverse=True)
    return out


@app.get("/purgatory/leaderboard")
def purgatory_leaderboard(days: int = 30, min_n: int = 5):
    return _cached_json(("dash", "leaderboard", int(days), int(min_n)), lambda: _leaderboard_payload(days, min_n),
                        ttl=_dash_ttl(_LEADERBOARD_CACHE_TTL_S))


def _leaderboard_payload(days: int = 30, min_n: int = 5):
    """Every scored pair, all-time and last-`days` records side by side,
    Wilson lower bound, momentum (EWMA vs history, last-10 vs prior-10,
    rolling sparkline), paper fill P&L, and live/disabled flags. Honest
    rows only (scored_from == 'alerted_at')."""
    if _supabase_client is None:
        raise HTTPException(503, "Leaderboard requires Supabase.")
    days = max(1, min(int(days), 365))
    min_n = max(1, min(int(min_n), 500))
    try:
        sig_rows = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("strategy, ticker, signal, bar_time, outcome, favorable_15m, favorable_30m")
            .eq("scored_from", "alerted_at")
            .not_.is_("outcome", "null")
            .order("bar_time", desc=False)
        ))
        trades = _match_order_rows(_fetch_all_order_rows())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Leaderboard query failed: {exc}") from exc
    try:
        auto_disabled = set(_get_disabled_pairs())
    except Exception:  # noqa: BLE001
        auto_disabled = set()
    rows = _build_leaderboard(
        sig_rows, trades, days, min_n,
        live_pairs=set(LIVE_TRADING_PAIRS),
        disabled=set(PURGATORY_DISABLED_PAIRS) | auto_disabled,
        trading_strategies=set(STRATEGIES_TRADING),
    )
    return {
        "days": days, "min_n": min_n,
        "n_signals": len(sig_rows), "n_pairs": len(rows),
        "spread_cost_pct": SIGNAL_SPREAD_COST_PCT,
        "fee_cost_pct": SIGNAL_FEE_COST_PCT,
        "outcome_rule": _OUTCOME_RULE,
        "win_def": _outcome_win_def(),
        "momentum_def": f"EWMA win rate (half-life {_LEADERBOARD_EWMA_HALF_LIFE} signals) minus all-time win rate",
        "rows": rows,
        "ts": _now_iso(),
    }


@app.get("/purgatory/orders")
def purgatory_orders_get(date: str | None = None, account: str | None = None):
    """Auto-trader results for a UTC date (defaults to today). Reconciles
    open fill statuses first, then returns matched entry/exit pairs with
    per-trade P&L. ?account=live|paper narrows to one account. Empty
    payload if the trader hasn't done anything yet."""
    if not date:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    n_updated = 0
    try:
        n_updated = _reconcile_open_order_fills()
    except Exception as exc:  # noqa: BLE001
        log.warning("Reconcile before /purgatory/orders failed: %s", exc)
    # Kept until an order row or a signal is written (the reconcile just
    # above bumps the revision when it records a fill). Empty/failed reads
    # are not kept.
    pnl = _cached_by_rev(("dash", "orders-day", date, account), ("orders", "signals"),
                         lambda: _compute_daily_realized_pnl(date, account=account), keep=bool)
    if not pnl:
        return {
            "date":            date,
            "paper":           ALPACA_PAPER,
            "trading_enabled": ALPACA_TRADING_ENABLED,
            "closed_trades":   0,
            "updated":         n_updated,
            "message":         "No matched entry/exit pairs for this date.",
        }
    return {"date": date, "updated": n_updated, "trading_enabled": ALPACA_TRADING_ENABLED, **pnl}


@app.get("/purgatory/pnl")
def purgatory_pnl(account: str | None = None):
    return _cached_by_rev(("dash", "pnl", account), ("orders",), lambda: _pnl_payload(account))


def _pnl_payload(account: str | None = None):
    """All-time realized P&L: per-day series (with running cumulative) plus
    rollups for today / trailing 7d / 30d / 180d / all time. Drives the
    Trading tab's performance chart and stat tiles. ?account=live|paper
    narrows to one account (default: both)."""
    if _supabase_client is None:
        raise HTTPException(503, "P&L history requires Supabase.")
    try:
        rows = _fetch_all_order_rows()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Supabase P&L query failed: {exc}") from exc

    trades = _match_order_rows(rows)
    if account in ("live", "paper"):
        trades = [t for t in trades if t["account"] == account]

    by_day: dict[str, dict[str, Any]] = {}
    for t in trades:
        d = t["date"]
        if not d:
            continue
        b = by_day.setdefault(d, {"date": d, "pnl": 0.0, "trades": 0, "wins": 0})
        b["pnl"] += t["pnl"]
        b["trades"] += 1
        if t["pnl"] > 0:
            b["wins"] += 1

    days = sorted(by_day.values(), key=lambda b: b["date"])
    cum = 0.0
    for b in days:
        b["pnl"] = round(b["pnl"], 2)
        cum += b["pnl"]
        b["cumulative"] = round(cum, 2)

    # "Today" = the ET trading day. Keying on UTC would zero the tile at
    # 8 PM ET when UTC rolls over, even though the session just closed.
    # (Per-trade dates stay UTC-grouped — the session sits inside one UTC day.)
    today = pd.Timestamp.now(tz=_ET).strftime("%Y-%m-%d")

    def _rollup(days_back: int | None) -> float:
        if days_back is None:
            return round(sum(b["pnl"] for b in days), 2)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
        return round(sum(b["pnl"] for b in days if b["date"] > cutoff), 2)

    return {
        "days": days,
        "totals": {
            "today":      round(by_day.get(today, {}).get("pnl", 0.0), 2),
            "week":       _rollup(7),
            "month":      _rollup(30),
            "six_months": _rollup(180),
            "all_time":   _rollup(None),
        },
        "total_trades": len(trades),
        "paper":        (account != "live") if account in ("live", "paper") else ALPACA_PAPER,
        "account":      account or ("paper" if ALPACA_PAPER else "live"),
        "ts":           _now_iso(),
    }


def _strategy_counts_30d() -> dict[str, dict[str, int]]:
    """{strategy: {n, wins}} over the last 30 days of scored signals.
    Raises on a failed read (so a failure is never cached)."""
    counts: dict[str, dict[str, int]] = {}
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    rows = _page_all(lambda: (
        _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
        .select("strategy, outcome")
        .gte("bar_time", since)
        .not_.is_("outcome", "null")
        .order("bar_time", desc=False)
    ))
    for r in rows:
        k = r.get("strategy") or "purgatory"
        c = counts.setdefault(k, {"n": 0, "wins": 0})
        c["n"] += 1
        if r.get("outcome") == "win":
            c["wins"] += 1
    return counts


def _strategy_status_block() -> list[dict[str, Any]]:
    """Per-strategy health for /purgatory/status: enabled/trading flags and
    30-day scored-signal record. One grouped query; degrades to flags-only
    if Supabase is unavailable (or pre-migration)."""
    counts: dict[str, dict[str, int]] = {}
    if _supabase_client is not None:
        try:
            # /purgatory/status is polled by both tabs; the 30-day record
            # moves by a few signals an hour, so it is counted at most once
            # per DASH_SLOW_CACHE_TTL_S instead of on every poll.
            counts = _cached_json(("dash", "strategy-counts"), _strategy_counts_30d,
                                  ttl=_dash_ttl(_DASH_SLOW_TTL_S))
        except Exception as exc:  # noqa: BLE001
            log.warning("Strategy status query failed: %s", exc)

    muted = _get_muted_strategies()
    out = []
    for key in _ALL_STRATEGIES:
        c = counts.get(key)
        out.append({
            "strategy":     key,
            "label":        _STRATEGY_LABELS.get(key, key),
            "enabled":      key in STRATEGIES_ENABLED,
            "trading":      key in STRATEGIES_TRADING,
            "muted":        key in muted,
            "mute_stats":   muted.get(key),
            "signals_30d":  c["n"] if c else 0,
            "win_rate_30d": round(c["wins"] / c["n"] * 100.0, 1) if c and c["n"] else None,
        })
    return out


@app.get("/purgatory/status")
def purgatory_status():
    disabled = sorted(_get_disabled_pairs())
    return {
        "alpaca_enabled":          _alpaca_enabled(),
        "slack_enabled":           _slack_enabled(),
        "trading_enabled":         ALPACA_TRADING_ENABLED,
        "trading_paper":           ALPACA_PAPER,
        "trading_notional_usd":    ALPACA_TRADING_NOTIONAL_USD,
        "trading_hold_minutes":    ALPACA_TRADING_HOLD_MINUTES,
        "trading_stop_loss_pct":   ALPACA_TRADING_STOP_LOSS_PCT,
        "trading_directions":      sorted(TRADING_DIRECTIONS),
        "entry_order_type":        ENTRY_ORDER_TYPE,          # paper entries only; live is always market
        "entry_limit_ttl_s":       ENTRY_LIMIT_TTL_S,
        "hold_study":              {"minutes": HOLD_STUDY_MINUTES, "holds": _HOLD_STUDY_HOLDS},
        "paper_morning_hold": {
            "minutes":   PAPER_MORNING_HOLD_MINUTES,
            "cutoff_et": PAPER_MORNING_HOLD_CUTOFF_ET,
            "active":    PAPER_MORNING_HOLD_MINUTES > ALPACA_TRADING_HOLD_MINUTES,
        },
        "live_trading": {
            "keys_configured": _live_keys_present(),
            "active":          ALPACA_PAPER and _live_trading_enabled(),
            "pairs":           [{"strategy": s, "ticker": t, "direction": d,
                                 "window": _fmt_window(LIVE_TRADING_WINDOWS.get((s, t, d)))}
                                for s, t, d in sorted(LIVE_TRADING_PAIRS)],
            "notional_usd":    ALPACA_LIVE_NOTIONAL_USD,
            "max_trade_usd":   ALPACA_LIVE_MAX_TRADE_USD,
            "halt":            _live_halt_status() if _live_trading_enabled() else None,
        },
        "slack_signal_scope":      SLACK_SIGNAL_SCOPE,
        "signal_spread_cost_pct":  SIGNAL_SPREAD_COST_PCT,
        "signal_fee_cost_pct":     SIGNAL_FEE_COST_PCT,
        "outcome_rule":            _OUTCOME_RULE,
        "broker_stops":            OPTION_BROKER_STOPS,
        "paper_put_exceptions":    ["orb_ntz:*:put", "vwap_reclaim:ORCL:put", "purgatory:SPCX:put"],
        "halted_pairs":            [{"strategy": s, "ticker": t, "direction": d}
                                    for s, t, d in sorted(_HALTED_PAIRS)],
        "daily_predictions": {
            "enabled":       BULLSEYE_ENABLED and bool(EXTERNAL_SIGNAL_TOKEN) and _supabase_client is not None,
            "sources":       sorted(_EXTERNAL_PREDICTION_SOURCES),
            "horizon_bdays": DAILY_PRED_HORIZON_BDAYS,
            "buy_pct":       DAILY_PRED_BUY_PCT,
            "sell_pct":      DAILY_PRED_SELL_PCT,
            "last_score_run": _daily_pred_last_run,   # at / scored / pending_due of the most recent scorer pass
            "api": {"configured": _bullseye_api_configured(), "host": _bullseye_api_host()},
        },
        "strategies":              _strategy_status_block(),
        "manual_disabled_pairs":   [{"strategy": s, "ticker": t, "direction": d}
                                    for s, t, d in sorted(PURGATORY_DISABLED_PAIRS)],
        "watchlist_count":         len(_purgatory_watchlist),
        "watchlist":               sorted(_purgatory_watchlist),
        "signals_logged":          len(_purgatory_signals),
        "min_breakout_pct":        PURGATORY_MIN_BREAKOUT_PCT,
        "trend_filter_pct":        PURGATORY_TREND_FILTER_PCT,
        "auto_disabled_pairs":     [{"strategy": s, "ticker": t, "direction": d}
                                    for s, t, d in disabled],
        "supabase_signals":        _supabase_client is not None,
        "last_scan_at":            _last_scan_at,
        "scan":                    {"async": SCAN_ASYNC, "running": _scan_lock.locked(),
                                    "last_duration_s": (_last_scan_result or {}).get("duration_s"),
                                    "last_error": (_last_scan_result or {}).get("error")},
        "ts":                      _now_iso(),
    }


# ----------------------------- Daily retro + AI analysis -----------------------------

_PURGATORY_SUMMARIES_TABLE = "purgatory_daily_summaries"
_ET = "America/New_York"


def _now_et_date():
    """Current date in ET — used to define a 'trading day'."""
    return pd.Timestamp.now(tz=_ET).date()


def _retro_already_posted(date_str: str) -> bool:
    """Check if the daily retro for this date has already been pushed to Slack."""
    if _supabase_client is None:
        return False
    try:
        res = (
            _supabase_client.table(_PURGATORY_SUMMARIES_TABLE)
            .select("slack_posted")
            .eq("date", date_str)
            .limit(1)
            .execute()
        )
        if res.data:
            return bool(res.data[0].get("slack_posted"))
    except Exception as exc:  # noqa: BLE001
        log.warning("Retro check query failed: %s", exc)
    return False


def _should_run_retro_now() -> bool:
    """Run retro if it's >= 16:05 ET on a weekday and today hasn't posted yet."""
    now_et = pd.Timestamp.now(tz=_ET)
    if now_et.weekday() >= 5:  # Sat/Sun
        return False
    if (now_et.hour, now_et.minute) < (16, 5):
        return False
    return not _retro_already_posted(now_et.date().isoformat())


def _compute_daily_retro(date_str: str) -> dict[str, Any] | None:
    """Aggregate signals for one date. Returns a dict suitable for storing
    in purgatory_daily_summaries + posting to Slack."""
    if _supabase_client is None:
        return None

    start = f"{date_str}T00:00:00+00:00"
    end = f"{date_str}T23:59:59+00:00"
    try:
        signals = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("*")
            .gte("bar_time", start)
            .lte("bar_time", end)
            .order("bar_time", desc=False)
        ))
    except Exception as exc:  # noqa: BLE001
        log.warning("Retro query failed: %s", exc)
        return None

    if not signals:
        return {
            "date": date_str, "total_signals": 0,
            "wins": 0, "losses": 0, "flats": 0, "pending": 0,
            "win_rate_pct": None, "avg_favorable_15m": None,
            "best_signal": None, "worst_signal": None,
            "per_ticker": {}, "per_direction": {},
        }

    def _best_favorable(s: dict) -> float | None:
        vals = [s.get(k) for k in ("favorable_5m", "favorable_10m", "favorable_15m", "favorable_20m") if s.get(k) is not None]
        vals = [float(v) for v in vals]
        return max(vals) if vals else None

    wins = sum(1 for s in signals if s.get("outcome") == "win")
    losses = sum(1 for s in signals if s.get("outcome") == "loss")
    flats = sum(1 for s in signals if s.get("outcome") == "flat")
    pending = sum(1 for s in signals if not s.get("outcome"))
    scored = wins + losses + flats

    f15s = [float(s["favorable_15m"]) for s in signals if s.get("favorable_15m") is not None]

    # Best and worst — based on peak favorable (best across horizons)
    enriched = [(s, _best_favorable(s)) for s in signals]
    enriched = [(s, b) for s, b in enriched if b is not None]
    best = max(enriched, key=lambda x: x[1])[0] if enriched else None
    worst = min(enriched, key=lambda x: x[1])[0] if enriched else None

    def _slim(s: dict | None) -> dict | None:
        if not s:
            return None
        return {
            "ticker":          s.get("ticker"),
            "signal":          s.get("signal"),
            "bar_time":        s.get("bar_time"),
            "entry_price":     float(s.get("entry_price")) if s.get("entry_price") is not None else None,
            "favorable_5m":    float(s["favorable_5m"]) if s.get("favorable_5m") is not None else None,
            "favorable_10m":   float(s["favorable_10m"]) if s.get("favorable_10m") is not None else None,
            "favorable_15m":   float(s["favorable_15m"]) if s.get("favorable_15m") is not None else None,
            "favorable_20m":   float(s["favorable_20m"]) if s.get("favorable_20m") is not None else None,
            "outcome":         s.get("outcome"),
        }

    # Per-ticker breakdown
    per_ticker: dict[str, dict] = {}
    for s in signals:
        t = s.get("ticker") or "—"
        d = s.get("signal") or "—"
        bucket = per_ticker.setdefault(t, {"call": {"n": 0, "wins": 0, "losses": 0, "flats": 0, "pending": 0},
                                            "put":  {"n": 0, "wins": 0, "losses": 0, "flats": 0, "pending": 0}})
        if d not in bucket:
            continue
        bucket[d]["n"] += 1
        oc = s.get("outcome")
        if oc == "win":
            bucket[d]["wins"] += 1
        elif oc == "loss":
            bucket[d]["losses"] += 1
        elif oc == "flat":
            bucket[d]["flats"] += 1
        else:
            bucket[d]["pending"] += 1

    # Per-direction summary
    per_direction = {}
    for direction in ("call", "put"):
        rows = [s for s in signals if s.get("signal") == direction]
        if not rows:
            continue
        d_wins = sum(1 for s in rows if s.get("outcome") == "win")
        d_losses = sum(1 for s in rows if s.get("outcome") == "loss")
        d_flats = sum(1 for s in rows if s.get("outcome") == "flat")
        per_direction[direction] = {
            "n":              len(rows),
            "wins":           d_wins,
            "losses":         d_losses,
            "flats":          d_flats,
            "pending":        len(rows) - d_wins - d_losses - d_flats,
            "win_rate_pct":   (d_wins / max(d_wins + d_losses + d_flats, 1)) * 100.0,
        }

    # Per-strategy summary
    per_strategy: dict[str, dict[str, Any]] = {}
    for s in signals:
        k = s.get("strategy") or "purgatory"
        b = per_strategy.setdefault(k, {"n": 0, "wins": 0, "losses": 0, "flats": 0,
                                        "pending": 0, "_f15": []})
        b["n"] += 1
        oc = s.get("outcome")
        if oc == "win":
            b["wins"] += 1
        elif oc == "loss":
            b["losses"] += 1
        elif oc == "flat":
            b["flats"] += 1
        else:
            b["pending"] += 1
        if s.get("favorable_15m") is not None:
            b["_f15"].append(float(s["favorable_15m"]))
    for b in per_strategy.values():
        s_scored = b["wins"] + b["losses"] + b["flats"]
        b["win_rate_pct"] = (b["wins"] / s_scored * 100.0) if s_scored else None
        f15 = b.pop("_f15")
        avg_f15 = (sum(f15) / len(f15)) if f15 else None
        b["avg_favorable_15m"] = avg_f15
        b["avg_favorable_15m_net"] = (avg_f15 - _signal_round_trip_cost_pct()) if avg_f15 is not None else None

    # Daily P&L estimate — sum of favorables (in %), summed over scored
    # signals. A positive sum means hypothetical net-positive day if you
    # took every signal at uniform size and exited at +15m. Doesn't account
    # for option premium decay or slippage, so the real number is worse.
    sum_favorable_15m = sum(f15s) if f15s else None

    return {
        "date":              date_str,
        "total_signals":     len(signals),
        "wins":              wins,
        "losses":            losses,
        "flats":             flats,
        "pending":           pending,
        "win_rate_pct":      (wins / scored * 100.0) if scored else None,
        "avg_favorable_15m": (sum(f15s) / len(f15s)) if f15s else None,
        "sum_favorable_15m": sum_favorable_15m,
        "best_signal":       _slim(best),
        "worst_signal":      _slim(worst),
        "per_ticker":        per_ticker,
        "per_direction":     per_direction,
        "per_strategy":      per_strategy,
    }


def _fills_summary(pnl: dict[str, Any]) -> dict[str, Any]:
    """Fill-based stats from a _compute_daily_realized_pnl payload."""
    trades = pnl.get("trades") or []
    holds = [t for t in trades if "stop" not in str(t.get("exit_reason") or "")]
    stops = [t for t in trades if "stop" in str(t.get("exit_reason") or "")]
    fill_wins = sum(1 for t in trades if (t.get("pnl") or 0) > 0)
    at_mid = pnl.get("total_pnl_at_mid")
    total = pnl.get("total_pnl")
    if total is None:
        total = sum((t.get("pnl") or 0) for t in trades)
    return {
        "holds": len(holds),
        "hold_pnl": sum((t.get("pnl") or 0) for t in holds),
        "stops": len(stops),
        "stop_pnl": sum((t.get("pnl") or 0) for t in stops),
        "fill_wins": fill_wins,
        "fill_win_rate_pct": (fill_wins / len(trades) * 100.0) if trades else None,
        "at_mid": at_mid,
        "drag": (total - at_mid) if at_mid is not None else None,
    }


def _daily_fills_blocks(pnl: dict[str, Any] | None) -> list[dict]:
    """Slack blocks headlining what actually traded."""
    if not pnl or not pnl.get("closed_trades"):
        return [{"type": "context", "elements": [{"type": "mrkdwn", "text": "Fills: no closed trades"}]}]
    f = _fills_summary(pnl)
    by_acct = pnl.get("by_account") or {}
    both = "live" in by_acct and "paper" in by_acct
    tag = "Live + Paper" if both else ("LIVE" if "live" in by_acct else "Paper")
    emoji = "🟢" if pnl["total_pnl"] > 0 else ("🔴" if pnl["total_pnl"] < 0 else "⚪")
    wr = f"{f['fill_win_rate_pct']:.0f}%" if f["fill_win_rate_pct"] is not None else "—"
    lines = [f"*Fills (what actually traded)* ({tag})",
             f"{emoji} *${pnl['total_pnl']:+,.2f}* realized · {pnl['closed_trades']} closed · fill wr {wr}",
             f"• holds {f['holds']} ${f['hold_pnl']:+,.2f} · stops {f['stops']} ${f['stop_pnl']:+,.2f}"]
    if f["at_mid"] is not None:
        lines.append(f"• at mid ${f['at_mid']:+,.2f} · spread drag ${f['drag']:+,.2f}")
    if both:
        lv, pp = by_acct["live"], by_acct["paper"]
        lines.append(f"• 💵 Live: *${lv['total_pnl']:+,.2f}* ({lv['closed_trades']} closed, {lv['wins']}W/{lv['losses']}L)"
                     f"   📋 Paper: ${pp['total_pnl']:+,.2f} ({pp['closed_trades']} closed, {pp['wins']}W/{pp['losses']}L)")
    return [{"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}]


def _post_daily_retro_to_slack(summary: dict[str, Any]) -> bool:
    """Format and POST the daily retro to the Slack webhook."""
    if not _slack_enabled():
        return False
    if summary["total_signals"] == 0:
        # Skip — no point announcing a no-signal day
        return False

    date_pretty = summary["date"]
    try:
        date_pretty = pd.Timestamp(summary["date"]).strftime("%a %b %d")
    except Exception:  # noqa: BLE001
        pass

    win_rate = f"{summary['win_rate_pct']:.0f}%" if summary.get("win_rate_pct") is not None else "—"
    avg_fav = f"{summary['avg_favorable_15m']:+.2f}%" if summary.get("avg_favorable_15m") is not None else "—"
    sum_fav = summary.get("sum_favorable_15m")
    pnl_str = "—" if sum_fav is None else f"{sum_fav:+.2f}%"
    pnl_emoji = "⚪" if sum_fav is None else ("🟢" if sum_fav > 0 else "🔴")

    try:
        pnl = _compute_daily_realized_pnl(summary["date"])
    except Exception as exc:  # noqa: BLE001
        log.warning("Realized P&L computation failed: %s", exc)
        pnl = None

    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"📊 Purgatory Daily Retro — {date_pretty}"}},
        *_daily_fills_blocks(pnl),
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*Total signals*\n{summary['total_signals']}"},
            {"type": "mrkdwn", "text": f"*Signal outcomes (label)*\n🟢 {summary['wins']} W · 🔴 {summary['losses']} L · ⚫ {summary['flats']} flat" + (f" · ⏳ {summary['pending']}" if summary["pending"] else "")},
            {"type": "mrkdwn", "text": f"*Signal label wr (15-min exit, not fills)*\n{win_rate}"},
            {"type": "mrkdwn", "text": f"*Avg favorable @ +15m*\n{avg_fav}"},
            {"type": "mrkdwn", "text": f"*Expected total move*\n{pnl_emoji} {pnl_str} sum @ +15m"},
        ]},
    ]

    # Surface what's currently auto-disabled
    disabled = _get_disabled_pairs()
    if disabled:
        d_str = ", ".join(
            f"{t} {d.upper()}" if s == "purgatory" else f"{_STRATEGY_LABELS.get(s, s)} {t} {d.upper()}"
            for s, t, d in sorted(disabled))
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
            "text": f"🚫 Auto-disabled (≥10 scored signals, ≤30% wr or ≤−0.20% avg): `{d_str}`"}]})

    # Per-strategy breakdown — shown once more than one strategy has signals
    ps = summary.get("per_strategy") or {}
    if len(ps) > 1:
        ps_lines = []
        for k in sorted(ps, key=lambda x: -ps[x]["n"]):
            v = ps[k]
            wr = f"{v['win_rate_pct']:.0f}%" if v.get("win_rate_pct") is not None else "—"
            avg = ""
            if v.get("avg_favorable_15m_net") is not None:
                avg = f" · net {v['avg_favorable_15m_net']:+.2f}%@15m"
            elif v.get("avg_favorable_15m") is not None:
                avg = f" · avg {v['avg_favorable_15m']:+.2f}%@15m"
            ps_lines.append(f"• *{_STRATEGY_LABELS.get(k, k)}*: {v['n']} signals · "
                            f"{v['wins']}W/{v['losses']}L/{v['flats']}F · wr {wr}{avg}")
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
            "text": "*By strategy*\n" + "\n".join(ps_lines)}})

    if summary.get("best_signal"):
        b = summary["best_signal"]
        best_pct = b.get("favorable_15m") or b.get("favorable_10m") or b.get("favorable_20m") or 0
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
            "text": f"🏆 *Best*: `{b['ticker']}` *{b['signal'].upper()}* — peak +{best_pct:.2f}% favorable"}})
    if summary.get("worst_signal"):
        w = summary["worst_signal"]
        worst_vals = [w.get(k) for k in ("favorable_5m", "favorable_10m", "favorable_15m", "favorable_20m") if w.get(k) is not None]
        worst_low = min(worst_vals) if worst_vals else 0
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
            "text": f"💀 *Worst*: `{w['ticker']}` *{w['signal'].upper()}* — drawdown {worst_low:+.2f}% favorable"}})

    # Per-ticker mini-table
    if summary.get("per_ticker"):
        lines = []
        for t in sorted(summary["per_ticker"]):
            buckets = summary["per_ticker"][t]
            parts = []
            for d in ("call", "put"):
                b = buckets.get(d, {})
                if b.get("n"):
                    parts.append(f"{d.upper()} {b['wins']}/{b['n']}")
            if parts:
                lines.append(f"• `{t}`: " + " · ".join(parts))
        if lines:
            blocks.append({"type": "section", "text": {"type": "mrkdwn",
                "text": "*By ticker* (wins / total)\n" + "\n".join(lines)}})

    # Per-direction
    if summary.get("per_direction"):
        pd_lines = []
        for direction in ("call", "put"):
            d = summary["per_direction"].get(direction)
            if d:
                pd_lines.append(f"• *{direction.upper()}*: {d['wins']}/{d['n']} ({d['win_rate_pct']:.0f}%)")
        if pd_lines:
            blocks.append({"type": "section", "text": {"type": "mrkdwn",
                "text": "*By direction*\n" + "\n".join(pd_lines)}})

    # Execution divergences (fills headline moved to the top of the retro).
    if pnl and pnl["closed_trades"] > 0:
        # Execution divergences: signal scored one way, the trade paid the
        # other. Almost always a fill-quality problem — surface it with the
        # quotes so the drag is visible without any forensics.
        divs = pnl.get("divergences") or []
        if divs:
            d_lines = []
            for t in divs:
                q_bits = []
                if t.get("entry_quote") and t["entry_quote"].get("mid") is not None:
                    q_bits.append(f"entry ${t['entry']:.2f} vs mid ${t['entry_quote']['mid']:.2f}")
                if t.get("exit_quote") and t["exit_quote"].get("mid") is not None:
                    q_bits.append(f"exit ${t['exit']:.2f} vs mid ${t['exit_quote']['mid']:.2f}")
                q_str = f" ({' · '.join(q_bits)})" if q_bits else ""
                d_lines.append(f"• `{t['ticker']}` {t['direction'].upper()} — signal "
                               f"*{t['signal_outcome'].upper()}* but trade ${t['pnl']:+,.2f}{q_str}")
            blocks.append({"type": "section", "text": {"type": "mrkdwn",
                "text": "⚠️ *Signal vs P&L divergence* — check fills\n" + "\n".join(d_lines)}})

    blocks.append({"type": "context", "elements": [
        {"type": "mrkdwn", "text": "🧠 AI analysis follows in the next message…"}
    ]})

    payload = {"text": f"📊 Purgatory Daily Retro — {date_pretty}", "blocks": blocks}
    try:
        r = requests.post(SLACK_WEBHOOK_URL, json=payload, timeout=10)
        return 200 <= r.status_code < 300
    except Exception as exc:  # noqa: BLE001
        log.warning("Daily retro Slack post failed: %s", exc)
        return False


def _save_daily_summary(summary: dict[str, Any], slack_posted: bool) -> None:
    """Persist (upsert by date) the daily summary."""
    if _supabase_client is None:
        return
    try:
        _supabase_client.table(_PURGATORY_SUMMARIES_TABLE).upsert({
            "date":              summary["date"],
            "total_signals":     summary["total_signals"],
            "wins":              summary["wins"],
            "losses":            summary["losses"],
            "flats":             summary["flats"],
            "pending":           summary["pending"],
            "win_rate_pct":      summary.get("win_rate_pct"),
            "avg_favorable_15m": summary.get("avg_favorable_15m"),
            "best_signal":       summary.get("best_signal"),
            "worst_signal":      summary.get("worst_signal"),
            "per_ticker":        summary.get("per_ticker"),
            "per_direction":     summary.get("per_direction"),
            "per_strategy":      summary.get("per_strategy"),
            "slack_posted":      slack_posted,
        }, on_conflict="date").execute()
        _rows_changed("summaries")
    except Exception as exc:  # noqa: BLE001
        log.warning("Save daily summary failed: %s", exc)


def _ai_analyze_daily_summary(summary: dict[str, Any]) -> str | None:
    """Send the daily summary to OpenRouter (Claude Sonnet 4) and get back
    2-3 specific tuning suggestions. Returns the model's text response, or
    None if disabled/failed."""
    if not _openrouter_enabled():
        return None
    if summary["total_signals"] == 0 or summary["wins"] + summary["losses"] == 0:
        return None  # not enough data to analyze

    # Compact context so we don't waste tokens on full signal-by-signal data
    compact = {
        "date":                summary["date"],
        "total":               summary["total_signals"],
        "wins":                summary["wins"],
        "losses":              summary["losses"],
        "flats":               summary["flats"],
        "pending":             summary["pending"],
        "win_rate_pct":        summary.get("win_rate_pct"),
        "avg_favorable_15m":   summary.get("avg_favorable_15m"),
        "best":                summary.get("best_signal"),
        "worst":               summary.get("worst_signal"),
        "per_ticker":          summary.get("per_ticker"),
        "per_direction":       summary.get("per_direction"),
        "filters_in_use": {
            "min_breakout_pct":  PURGATORY_MIN_BREAKOUT_PCT,
            "trend_filter_pct":  PURGATORY_TREND_FILTER_PCT,
        },
    }

    system_prompt = (
        "You are tuning a 4-minute intraday options-signal generator called the "
        "Purgatory Method. The signal fires when 5-EMA and 9-EMA cross above (CALL) "
        "or below (PUT) both VWAP and 30-EMA, with two configurable filters: "
        "(1) breakout-depth threshold — EMA5 must be at least N% beyond the nearest "
        "purgatory line; (2) trend filter — skip CALL if day is down >X% (or PUT "
        "if up). Outcomes are scored by 'favorable %' move at +5/+10/+15/+20 min "
        "after the signal bar's close (positive favorable = trade direction was right).\n\n"
        "The user wants concrete, specific tuning suggestions — not generic trading "
        "advice. Be ruthless. Cite the actual numbers. Keep it under 200 words."
    )

    user_prompt = (
        "Here's today's data:\n\n"
        + json.dumps(compact, indent=2, default=str)
        + "\n\nGive me 2–3 specific tweaks for tomorrow. Examples of the right shape:\n"
        "• 'Raise min_breakout_pct from 0.05 to 0.08 — it would have killed N "
        "noise signals that all ended flat.'\n"
        "• 'Disable {TICKER} CALL signals — 0/N wins this week.'\n"
        "• 'Hold target should be +12m not +8m — best favorable shifted further out.'\n\n"
        "If today doesn't have enough signal to justify a change, say so. "
        "Don't invent a recommendation just to have one."
    )

    try:
        r = requests.post(
            f"{OPENROUTER_BASE}/chat/completions",
            headers={
                "Authorization":   f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type":    "application/json",
                "HTTP-Referer":    "https://stock-ticker-analysis.onrender.com",
                "X-Title":         "Ticker Tracker — Daily Retro",
            },
            json={
                "model": DEFAULT_AI_MODEL,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user",   "content": user_prompt},
                ],
                "max_tokens":  600,
                "temperature": 0.3,
            },
            timeout=45,
        )
        if r.status_code != 200:
            log.warning("OpenRouter analysis HTTP %d: %s", r.status_code, r.text[:300])
            return None
        body = r.json() or {}
        choice = (body.get("choices") or [{}])[0]
        return (choice.get("message") or {}).get("content")
    except Exception as exc:  # noqa: BLE001
        log.warning("OpenRouter analysis call failed: %s", exc)
        return None


def _post_ai_analysis_to_slack(text: str) -> bool:
    if not _slack_enabled() or not text:
        return False
    payload = {
        "text": "🧠 AI analysis of today's signals",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "🧠 AI tuning suggestions"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}},
            {"type": "context", "elements": [
                {"type": "mrkdwn",
                 "text": f"Generated by {DEFAULT_AI_MODEL} from today's signal data. Apply at your discretion — set env vars in Render to change filters."}
            ]},
        ],
    }
    try:
        r = requests.post(SLACK_WEBHOOK_URL, json=payload, timeout=10)
        return 200 <= r.status_code < 300
    except Exception as exc:  # noqa: BLE001
        log.warning("AI analysis Slack post failed: %s", exc)
        return False


def _run_daily_retro_if_due(force_date: str | None = None) -> dict[str, Any] | None:
    """Compute + post the daily retro + AI analysis. Returns the summary dict
    (or None if skipped). When force_date is provided, runs unconditionally
    for that date (used by the manual /purgatory/retro trigger)."""
    if force_date is None:
        if not _should_run_retro_now():
            return None
        date_str = pd.Timestamp.now(tz=_ET).date().isoformat()
    else:
        date_str = force_date

    if not force_date and _state_get("daily_retro_posted") == date_str:
        return None   # already posted today (marker survives redeploys and a failed summary save)
    summary = _compute_daily_retro(date_str)
    if summary is None:
        return None

    slack_ok = _post_daily_retro_to_slack(summary) if summary["total_signals"] > 0 else False
    if slack_ok:
        _state_set("daily_retro_posted", date_str)
    _save_daily_summary(summary, slack_ok)

    # Phase 2: AI analysis. Only run if Slack post landed (otherwise no point).
    ai_text = None
    if slack_ok:
        ai_text = _ai_analyze_daily_summary(summary)
        if ai_text:
            ai_posted = _post_ai_analysis_to_slack(ai_text)
            if _supabase_client is not None:
                try:
                    _supabase_client.table(_PURGATORY_SUMMARIES_TABLE).update({
                        "ai_analysis":  ai_text,
                        "ai_posted_at": _now_iso() if ai_posted else None,
                    }).eq("date", date_str).execute()
                    _rows_changed("summaries")
                except Exception as exc:  # noqa: BLE001
                    log.warning("AI analysis save failed: %s", exc)

    summary["slack_posted"] = slack_ok
    summary["ai_analysis"]  = ai_text
    return summary


# --- Weekly retro (Fridays after close) ---
#
# The daily retro answers "how was today"; this answers "which strategies
# are earning promotion". Cross-strategy scoreboard, the week's real P&L
# with stop-out counts, and the Purgatory call-vs-put split (flagged in the
# 7/6-7/10 review: calls bled while puts paid — watching for recurrence).

_weekly_retro_posted: str | None = None   # ISO year-week of last post (in-memory;
                                          # a Friday-afternoon redeploy may repost once)


def _compute_weekly_retro(dates: list[str]) -> dict[str, Any] | None:
    """Aggregate signal + trade record for the given trading dates."""
    if _supabase_client is None:
        return None
    start, end = dates[0], dates[-1]
    try:
        rows = _page_all(lambda: (
            _supabase_client.table(_PURGATORY_SIGNALS_TABLE)
            .select("strategy, signal, outcome, favorable_15m")
            .gte("bar_time", f"{start}T00:00:00+00:00")
            .lte("bar_time", f"{end}T23:59:59+00:00")
            .order("bar_time", desc=False)
        ))
    except Exception as exc:  # noqa: BLE001
        log.warning("Weekly retro signals query failed: %s", exc)
        rows = []

    def _agg(group: list[dict]) -> dict[str, Any]:
        wins = sum(1 for r in group if r.get("outcome") == "win")
        losses = sum(1 for r in group if r.get("outcome") == "loss")
        flats = sum(1 for r in group if r.get("outcome") == "flat")
        scored = wins + losses + flats
        f15 = [float(r["favorable_15m"]) for r in group if r.get("favorable_15m") is not None]
        avg = (sum(f15) / len(f15)) if f15 else None
        return {
            "n": len(group), "wins": wins, "losses": losses, "flats": flats,
            "win_rate_pct": (wins / scored * 100.0) if scored else None,
            "avg_favorable_15m_net": (avg - _signal_round_trip_cost_pct()) if avg is not None else None,
        }

    per_strategy = {
        k: _agg([r for r in rows if (r.get("strategy") or "purgatory") == k])
        for k in {(r.get("strategy") or "purgatory") for r in rows}
    }
    prg = [r for r in rows if (r.get("strategy") or "purgatory") == "purgatory"]
    purgatory_by_dir = {
        d: _agg([r for r in prg if r.get("signal") == d]) for d in ("call", "put")
    }

    day_pnls = []
    total_pnl, total_trades, total_wins, total_stopped = 0.0, 0, 0, 0
    t_holds, t_hold_pnl, t_stops, t_stop_pnl, t_fill_wins = 0, 0.0, 0, 0.0, 0
    t_at_mid: float | None = None
    t_drag: float | None = None
    for d in dates:
        p = _compute_daily_realized_pnl(d)
        if not p:
            continue
        day_pnls.append({"date": d, "pnl": p["total_pnl"], "trades": p["closed_trades"]})
        total_pnl += p["total_pnl"]
        total_trades += p["closed_trades"]
        total_wins += p["wins"]
        total_stopped += p.get("stopped", 0)
        fs = _fills_summary(p)
        t_holds += fs["holds"]; t_hold_pnl += fs["hold_pnl"]
        t_stops += fs["stops"]; t_stop_pnl += fs["stop_pnl"]
        t_fill_wins += fs["fill_wins"]
        if fs["at_mid"] is not None:
            t_at_mid = (t_at_mid or 0.0) + fs["at_mid"]
            t_drag = (t_drag or 0.0) + (p["total_pnl"] - fs["at_mid"])   # quoted days only

    return {
        "start": start, "end": end,
        "total_signals": len(rows),
        "per_strategy": per_strategy,
        "purgatory_by_dir": purgatory_by_dir,
        "pnl": {"total": round(total_pnl, 2), "trades": total_trades,
                "wins": total_wins, "stopped": total_stopped, "days": day_pnls,
                "holds": t_holds, "hold_pnl": round(t_hold_pnl, 2),
                "stops": t_stops, "stop_pnl": round(t_stop_pnl, 2),
                "at_mid": round(t_at_mid, 2) if t_at_mid is not None else None,
                "drag": round(t_drag, 2) if t_drag is not None else None,
                "fill_win_rate_pct": (t_fill_wins / total_trades * 100.0) if total_trades else None},
    }


def _post_weekly_retro_to_slack(w: dict[str, Any]) -> bool:
    if not _slack_enabled():
        return False
    pretty = f"{pd.Timestamp(w['start']).strftime('%b %d')} – {pd.Timestamp(w['end']).strftime('%b %d')}"
    p = w["pnl"]
    pnl_emoji = "🟢" if p["total"] > 0 else ("🔴" if p["total"] < 0 else "⚪")
    fparts = [f"holds {p.get('holds', 0)} ${p.get('hold_pnl', 0):+,.0f}",
              f"stops {p.get('stops', p.get('stopped', 0))} ${p.get('stop_pnl', 0):+,.0f}"]
    if p.get("at_mid") is not None:
        drag = p.get("drag")
        if drag is None:
            drag = p["total"] - p["at_mid"]
        fparts += [f"at mid ${p['at_mid']:+,.0f}", f"drag ${drag:+,.0f}"]
    fwr = p.get("fill_win_rate_pct")
    fparts.append(f"fill wr {fwr:.0f}%" if fwr is not None else "fill wr —")
    fills_line = " · ".join(fparts)
    day_str = " · ".join(f"{d['date'][5:]}: ${d['pnl']:+,.0f}" for d in p["days"]) or "no trades"

    strat_lines = []
    for k in sorted(w["per_strategy"], key=lambda x: -w["per_strategy"][x]["n"]):
        v = w["per_strategy"][k]
        wr = f"{v['win_rate_pct']:.0f}%" if v.get("win_rate_pct") is not None else "—"
        net = f" · net {v['avg_favorable_15m_net']:+.3f}%@15m" if v.get("avg_favorable_15m_net") is not None else ""
        strat_lines.append(f"• *{_STRATEGY_LABELS.get(k, k)}*: {v['n']} signals · "
                           f"{v['wins']}W/{v['losses']}L/{v['flats']}F · wr {wr}{net}")

    dir_parts = []
    for d in ("call", "put"):
        v = w["purgatory_by_dir"].get(d) or {}
        if v.get("n"):
            wr = f"{v['win_rate_pct']:.0f}%" if v.get("win_rate_pct") is not None else "—"
            net = f"{v['avg_favorable_15m_net']:+.3f}%" if v.get("avg_favorable_15m_net") is not None else "—"
            dir_parts.append(f"{d.upper()}s {v['n']} · wr {wr} · net {net}")

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"📅 Weekly Retro — {pretty}"}},
        {"type": "section", "text": {"type": "mrkdwn", "text":
            f"💰 *Real P&L*  {pnl_emoji} *${p['total']:+,.2f}* · {p['trades']} trades · "
            f"{p['wins']} wins · ⛔ {p.get('stopped', 0)} stopped\n{fills_line}\n{day_str}"}},
        {"type": "section", "text": {"type": "mrkdwn",
            "text": "*Signal scoreboard* (15-min exit label, not fills)\n" + ("\n".join(strat_lines) or "no signals")}},
    ]
    if dir_parts:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
            "text": "🧭 Purgatory direction split: " + "  |  ".join(dir_parts)}]})
    muted = _get_muted_strategies()
    if muted:
        m_str = ", ".join(
            f"{_STRATEGY_LABELS.get(k, k)} (wr {v['win_rate_pct']:.0f}%"
            + (f", net {v['net_avg_f15']:+.3f}%" if v.get("net_avg_f15") is not None else "")
            + f" over {v['n']})"
            for k, v in sorted(muted.items()))
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
            "text": f"⛔ Auto-muted by the kill gate: {m_str}"}]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
        "text": "Promotion gate: ≥30 scored · ≥50% wr · net avg > +0.05% @15m. Not investment advice."}]})

    try:
        r = requests.post(SLACK_WEBHOOK_URL,
                          json={"text": f"📅 Weekly Retro — {pretty}", "blocks": blocks}, timeout=10)
        return 200 <= r.status_code < 300
    except Exception as exc:  # noqa: BLE001
        log.warning("Weekly retro Slack post failed: %s", exc)
        return False


def _run_weekly_retro_if_due(force: bool = False) -> bool:
    """Post the weekly retro on Fridays at the first scan >= 16:20 ET
    (after the daily retro's 16:05 slot). Once per ISO week."""
    global _weekly_retro_posted
    if not _slack_enabled():
        return False
    now_et = pd.Timestamp.now(tz=_ET)
    week_key = now_et.strftime("%G-W%V")
    if not force:
        if now_et.weekday() != 4:                      # Friday
            return False
        if now_et.hour * 60 + now_et.minute < 16 * 60 + 20:
            return False
        if _weekly_retro_posted == week_key or _state_get("weekly_retro_posted") == week_key:
            _weekly_retro_posted = week_key
            return False
    dates = [(now_et - pd.Timedelta(days=i)).strftime("%Y-%m-%d") for i in range(4, -1, -1)]
    w = _compute_weekly_retro(dates)
    _weekly_retro_posted = week_key
    _state_set("weekly_retro_posted", week_key)
    if not w or not w.get("total_signals"):
        return False
    return _post_weekly_retro_to_slack(w)


@app.post("/purgatory/retro")
def purgatory_retro(date: str | None = None):
    """Manually trigger today's retro + AI analysis. Useful for testing and
    for re-running if the auto-trigger missed (e.g., cron didn't run after
    16:05 ET)."""
    target = date or pd.Timestamp.now(tz=_ET).date().isoformat()
    result = _run_daily_retro_if_due(force_date=target)
    if result is None:
        raise HTTPException(503, "Retro could not be computed (Supabase or Slack not configured?)")
    return result


@app.post("/purgatory/retro/weekly")
def purgatory_retro_weekly():
    """Manually trigger the weekly retro for the trailing 5 trading days."""
    ok = _run_weekly_retro_if_due(force=True)
    if not ok:
        raise HTTPException(503, "Weekly retro not posted (no signals this week, or Slack/Supabase not configured).")
    return {"posted": True, "ts": _now_iso()}


@app.get("/purgatory/summaries")
def purgatory_summaries(days: int = 30, strategy: str | None = None):
    """Return the last N days of daily summaries. Optional ?strategy=
    narrows each row's per_strategy breakdown to that one strategy."""
    if _supabase_client is None:
        raise HTTPException(503, "Summaries require Supabase.")
    days = max(1, min(int(days), 365))

    def _read() -> list[dict]:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
        res = (
            _supabase_client.table(_PURGATORY_SUMMARIES_TABLE)
            .select("*")
            .gte("date", since)
            .order("date", desc=True)
            .execute()
        )
        return list(res.data or [])

    try:
        # Summary rows are written once a day (retro) — kept until then.
        rows = [dict(r) for r in _cached_by_rev(("dash", "summaries", days), ("summaries",), _read)]
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Supabase query failed: {exc}") from exc
    if strategy:
        for row in rows:
            ps = row.get("per_strategy") or {}
            row["per_strategy"] = {strategy: ps.get(strategy)} if strategy in ps else {}
    return {"days": days, "summaries": rows}


class _ReplaySignal(BaseModel):
    ticker:   str
    signal:   str  # "call" | "put"
    bar_time: str  # ISO timestamp
    price:    float


class _PurgatoryReplayRequest(BaseModel):
    signals: list[_ReplaySignal]
    horizons_min: list[int] = Field(default_factory=lambda: [5, 10, 15, 20])


@app.post("/purgatory/replay")
def purgatory_replay(req: _PurgatoryReplayRequest):
    """Given a list of past signals (ticker, side, bar_time, entry price),
    pull 1-minute bars from Alpaca around each signal and compute the
    realized % move + win/loss at each requested horizon. Used to measure
    how much time you actually have before/after a signal goes stale."""
    if not _alpaca_enabled():
        raise HTTPException(503, "Replay requires ALPACA_API_KEY and ALPACA_API_SECRET")
    if not req.signals:
        return {"results": [], "aggregates": {}, "n_signals": 0}

    horizons = sorted(set(int(h) for h in req.horizons_min if int(h) > 0))[:10]
    if not horizons:
        horizons = [5, 10, 15, 20]

    # Parse + dedupe signals
    cleaned: list[dict[str, Any]] = []
    for s in req.signals:
        side = s.signal.strip().lower()
        if side not in ("call", "put"):
            continue
        try:
            bt = datetime.fromisoformat(s.bar_time.replace("Z", "+00:00"))
        except ValueError:
            continue
        cleaned.append({
            "ticker":   s.ticker.strip().upper(),
            "signal":   side,
            "bar_time": bt,
            "price":    float(s.price),
        })
    if not cleaned:
        raise HTTPException(400, "No valid signals after parsing")

    # Fetch 1-min bars for every ticker in one batched call covering the
    # full range of signals + the max horizon + small buffer.
    tickers = sorted({s["ticker"] for s in cleaned})
    min_t = min(s["bar_time"] for s in cleaned)
    max_t = max(s["bar_time"] for s in cleaned) + timedelta(minutes=max(horizons) + 5)
    try:
        r = requests.get(
            f"{ALPACA_DATA_BASE}/stocks/bars",
            headers={
                "APCA-API-KEY-ID":     ALPACA_API_KEY,
                "APCA-API-SECRET-KEY": ALPACA_API_SECRET,
            },
            params={
                "symbols":   ",".join(tickers),
                "timeframe": "1Min",
                "start":     min_t.isoformat(),
                "end":       max_t.isoformat(),
                "feed":      "iex",
                "limit":     "10000",
            },
            timeout=30,
        )
        r.raise_for_status()
        body = r.json() or {}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Alpaca fetch failed: {exc}") from exc

    bars_by_sym = body.get("bars") or {}
    bars_index: dict[str, list[tuple[datetime, float]]] = {}
    for t in tickers:
        raw = bars_by_sym.get(t, []) or []
        parsed: list[tuple[datetime, float]] = []
        for b in raw:
            try:
                ts = datetime.fromisoformat(b["t"].replace("Z", "+00:00"))
                parsed.append((ts, float(b["c"])))
            except (KeyError, ValueError, TypeError):
                continue
        parsed.sort(key=lambda x: x[0])
        bars_index[t] = parsed

    def price_at_or_after(ticker: str, target: datetime) -> tuple[float | None, datetime | None]:
        """First bar close at or after target. Returns (price, actual_ts)."""
        for ts, c in bars_index.get(ticker, []):
            if ts >= target:
                return c, ts
        return None, None

    results: list[dict[str, Any]] = []
    for s in cleaned:
        horizons_out: dict[str, Any] = {}
        for h in horizons:
            target = s["bar_time"] + timedelta(minutes=h)
            price, actual_ts = price_at_or_after(s["ticker"], target)
            if price is None:
                horizons_out[f"+{h}m"] = {"price": None, "move_pct": None, "outcome": None}
                continue
            move_abs = price - s["price"]
            move_pct = (move_abs / s["price"] * 100.0) if s["price"] else 0.0
            # For CALL: profit = price up. For PUT: profit = price down.
            favorable_pct = move_pct if s["signal"] == "call" else -move_pct
            if favorable_pct > 0.05:
                outcome = "win"
            elif favorable_pct < -0.05:
                outcome = "loss"
            else:
                outcome = "flat"
            horizons_out[f"+{h}m"] = {
                "price":         price,
                "move_pct":      move_pct,
                "favorable_pct": favorable_pct,
                "outcome":       outcome,
                "actual_ts":     actual_ts.isoformat() if actual_ts else None,
            }
        results.append({
            "ticker":      s["ticker"],
            "signal":      s["signal"],
            "bar_time":    s["bar_time"].isoformat(),
            "entry_price": s["price"],
            "horizons":    horizons_out,
        })

    # Aggregates per horizon
    aggregates: dict[str, Any] = {}
    for h in horizons:
        key = f"+{h}m"
        vals = [
            r["horizons"][key]
            for r in results
            if r["horizons"].get(key) and r["horizons"][key]["move_pct"] is not None
        ]
        if not vals:
            aggregates[key] = {"n": 0}
            continue
        favorable = [v["favorable_pct"] for v in vals]
        wins = sum(1 for v in vals if v["outcome"] == "win")
        losses = sum(1 for v in vals if v["outcome"] == "loss")
        flats = sum(1 for v in vals if v["outcome"] == "flat")
        aggregates[key] = {
            "n":              len(vals),
            "wins":           wins,
            "losses":         losses,
            "flats":          flats,
            "win_rate_pct":   wins / len(vals) * 100.0,
            "avg_favorable":  sum(favorable) / len(favorable),
            "max_favorable":  max(favorable),
            "min_favorable":  min(favorable),
            "median_favorable": sorted(favorable)[len(favorable) // 2],
        }

    return {
        "n_signals":  len(cleaned),
        "horizons":   horizons,
        "tickers":    tickers,
        "results":    results,
        "aggregates": aggregates,
    }


@app.post("/purgatory/test")
def purgatory_test():
    """Send a synthetic 'TEST' alert to the configured Slack webhook so
    the user can verify the channel routing and message format without
    waiting for a real market signal. The message is clearly marked as
    a test and the values are placeholder."""
    if not _slack_enabled():
        raise HTTPException(503, "SLACK_WEBHOOK_URL not set — nothing to test.")

    test_signal = {
        "ticker":   "TEST",
        "signal":   "call",
        "bar_time": _now_iso(),
        "price":    100.00,
        "ema5":     100.05,
        "ema9":     99.95,
        "ema30":    99.50,
        "vwap":     99.80,
    }

    # Use a slightly different message body for the test so it's unmistakable
    if not _slack_enabled():
        return {"ok": False, "error": "slack disabled"}
    payload = {
        "text": "🧪 Ticker Tracker test — if you can see this, Slack is wired up correctly.",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "🧪 Test alert (not a real signal)"}},
            {"type": "section", "text": {"type": "mrkdwn",
                "text": "This is a one-off connectivity test from the Ticker Tracker app. The example below is a *mock* signal — do **not** act on it."}},
            {"type": "section", "fields": [
                {"type": "mrkdwn", "text": f"*Ticker:* TEST (placeholder)"},
                {"type": "mrkdwn", "text": f"*Direction:* CALL"},
                {"type": "mrkdwn", "text": f"*EMA 5/9/30:* 100.05 / 99.95 / 99.50"},
                {"type": "mrkdwn", "text": f"*VWAP:* 99.80"},
            ]},
            {"type": "context", "elements": [
                {"type": "mrkdwn", "text": "If the formatting and channel look right, real Purgatory signals will use the same template during market hours."}
            ]},
        ],
    }
    try:
        r = requests.post(SLACK_WEBHOOK_URL, json=payload, timeout=5)
        ok = 200 <= r.status_code < 300
        return {"ok": ok, "http_status": r.status_code, "body_preview": r.text[:200], "echo_signal": test_signal}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Slack POST failed: {exc}") from exc


# --- Static frontend ---
ROOT = Path(__file__).parent
INDEX = ROOT / "index.html"
STATIC_DIR = ROOT / "static"

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """Serve favicon.ico at root path because browsers auto-fetch /favicon.ico."""
    f = STATIC_DIR / "favicon.ico"
    if f.exists():
        return FileResponse(f, media_type="image/x-icon")
    raise HTTPException(status_code=404)


@app.get("/healthz")
def healthz(mem: int = 0, sb: int = 0):
    """Cheap liveness probe — no Supabase, Alpaca, or disk I/O. Use this as
    the keep-warm / uptime-monitor target so the instance stays awake (and
    cold boots report healthy fast) without hammering the heavy scan.
    rss_mb tracks memory against the 512MB free-tier OOM limit. Also trims
    the heap at most every ~4 min (the uptime cron calls this every 5 min,
    so trimming now runs around the clock, not only during market-hours
    scans). ?mem=1 adds the RSS ring buffer and container/object counts.
    ?sb=1 adds the Supabase egress meter (requests and bytes received since
    this process started, by table and calling function)."""
    rss = _mem_probe()
    out = {"ok": True, "ts": _now_iso(), "rss_mb": rss}
    if mem:
        out["mem"] = _mem_report()
    if sb:
        out["supabase"] = _sb_meter_report()
    return out


@app.get("/")
def index():
    if not INDEX.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(INDEX)


# ===================== SWING BOOK (weekly cloud regime + 12-week momentum) =====================
# Pre-registered 2026-10-27 (SWING_BOOK.md). A paper STOCK book, separate from
# the intraday options book: once a week, hold the top-N watchlist names that
# closed the prior week above their weekly Ichimoku cloud (with the lagging
# span confirming), ranked by 12-week return, equal weight. Benchmarks: the
# equal-weight watchlist and SPY from the same start. Nothing here touches
# purgatory_orders or the live account.
SWING_ENABLED = os.environ.get("SWING_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
SWING_NOTIONAL_USD = float(os.environ.get("SWING_NOTIONAL_USD", "10000"))
SWING_TOP_N = max(1, int(os.environ.get("SWING_TOP_N", "5")))
SWING_BUFFER = max(0, int(os.environ.get("SWING_BUFFER", "3")))
SWING_MOM_WEEKS = 12
SWING_REBALANCE_AFTER_ET = "09:35"
_SWING_TABLE = "swing_trades"
_SWING_REGISTERED_AT = "2026-10-27"
_swing_lock = threading.Lock()


def _swing_universe() -> list[str]:
    raw = os.environ.get("SWING_UNIVERSE", "").strip()
    if raw:
        return sorted({x.strip().upper() for x in raw.split(",") if x.strip()})
    return sorted(_purgatory_watchlist)


def _swing_weekly_features(weekly: pd.DataFrame, mom_weeks: int = SWING_MOM_WEEKS) -> pd.DataFrame:
    """Pure. `weekly` has High/Low/Close indexed by week-ending date. Returns
    per-week: close, above (close > cloud top), chikou (close > close 26w
    ago), eligible, mom (close / close mom_weeks ago - 1), cloud_top/bot."""
    h, l, c = weekly["High"], weekly["Low"], weekly["Close"]
    tenkan = (h.rolling(9).max() + l.rolling(9).min()) / 2
    kijun = (h.rolling(26).max() + l.rolling(26).min()) / 2
    span_a = ((tenkan + kijun) / 2).shift(26)
    span_b = ((h.rolling(52).max() + l.rolling(52).min()) / 2).shift(26)
    top = np.maximum(span_a, span_b); bot = np.minimum(span_a, span_b)
    out = pd.DataFrame({
        "close": c, "cloud_top": top, "cloud_bot": bot,
        "above": (c > top), "below": (c < bot), "chikou": (c > c.shift(26)),
        "mom": c / c.shift(mom_weeks) - 1,
    })
    out["eligible"] = out["above"] & out["chikou"] & out["mom"].notna() & top.notna()
    return out


def _swing_select(ranked_eligible: list[str], holding: list[str], top_n: int = SWING_TOP_N,
                  buffer: int = SWING_BUFFER) -> list[str]:
    """Pure. `ranked_eligible` is best-first. Current holdings stay while they
    are still eligible and ranked within top_n + buffer; the rest of the
    book is filled best-first. Deterministic order: kept names first in
    rank order, then new names in rank order."""
    keep = [t for t in ranked_eligible[: top_n + buffer] if t in holding]
    out = list(keep)
    for t in ranked_eligible:
        if len(out) >= top_n:
            break
        if t not in out:
            out.append(t)
    return out[:top_n]


def _swing_qty(slot_usd: float, price: float | None) -> int:
    if not price or price <= 0 or slot_usd <= 0:
        return 0
    return int(slot_usd // price)


def _swing_weekly_bars(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Daily closes from yfinance (same source as the rest of the dashboard),
    resampled to weeks ending Friday. Only COMPLETED weeks are kept, so a
    read on Monday sees last Friday's close and nothing from this week."""
    if not tickers:
        return {}
    raw = yf.download(tickers, period="3y", interval="1d", auto_adjust=True,
                      progress=False, group_by="ticker", threads=False)
    out: dict[str, pd.DataFrame] = {}
    today = pd.Timestamp.now(tz=_ET).normalize().tz_localize(None)
    last_friday = today - pd.Timedelta(days=(today.weekday() - 4) % 7)
    for t in tickers:
        try:
            d = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            d = d.dropna(subset=["Close"])
        except Exception:  # noqa: BLE001
            continue
        if d.empty:
            continue
        w = d.resample("W-FRI").agg({"High": "max", "Low": "min", "Close": "last"}).dropna()
        w = w[w.index <= last_friday]
        if len(w) >= 80:
            out[t] = w
    return out


def _swing_targets_payload() -> dict[str, Any]:
    """Ranked table for the current week + the target book. Cached per ET
    date (weekly data only changes on Friday close)."""
    tickers = _swing_universe()
    bars = _swing_weekly_bars(tickers)
    rows = []
    for t in tickers:
        w = bars.get(t)
        if w is None:
            rows.append({"ticker": t, "data": False}); continue
        f = _swing_weekly_features(w)
        last = f.iloc[-1]
        rows.append({
            "ticker": t, "data": True, "week_ending": f.index[-1].date().isoformat(),
            "close": round(float(last["close"]), 2),
            "regime": "above" if bool(last["above"]) else ("below" if bool(last["below"]) else "inside"),
            "chikou": bool(last["chikou"]), "mom_12w_pct": round(100 * float(last["mom"]), 1) if pd.notna(last["mom"]) else None,
            "eligible": bool(last["eligible"]),
        })
    elig = sorted([r for r in rows if r.get("eligible")], key=lambda r: -(r["mom_12w_pct"] or -1e9))
    for i, r in enumerate(elig):
        r["rank"] = i + 1
    return {"as_of": _now_iso(), "week_ending": max((r.get("week_ending") or "" for r in rows), default=None),
            "universe": tickers, "rows": sorted(rows, key=lambda r: (r.get("rank") or 999, r["ticker"])),
            "ranked_eligible": [r["ticker"] for r in elig]}


def _swing_targets() -> dict[str, Any]:
    key = ("swing", "targets", str(_now_et_date()))
    hit = _cache_get(key)
    if hit is not None:
        return hit
    val = _swing_targets_payload()
    ok, _ = _swing_data_ok(val)
    if ok:
        _cache_set(key, val, 6 * 3600)   # a failed/partial fetch is retried next call, never cached
    return val


def _alpaca_list_positions(paper: bool = True) -> list[dict] | None:
    """None when the request fails (callers must treat that as unknown, not
    as 'no positions'); [] only when the account really holds nothing."""
    base, headers = _trading_api(paper)
    try:
        r = requests.get(f"{base}/v2/positions", headers=headers, timeout=15)
        r.raise_for_status()
        return r.json() or []
    except Exception as exc:  # noqa: BLE001
        log.warning("List positions failed: %s", exc)
        return None


def _swing_holdings() -> dict[str, dict] | None:
    """Equity positions on the paper account restricted to the swing
    universe, or None when Alpaca could not be read. The options book lives
    on the same account but every option symbol is > 6 chars and
    asset_class 'us_option', so it never matches."""
    uni = set(_swing_universe())
    positions = _alpaca_list_positions(paper=True)
    if positions is None:
        return None
    out = {}
    for p in positions:
        if p.get("asset_class", "us_equity") != "us_equity":
            continue
        sym = p.get("symbol")
        if sym in uni:
            out[sym] = {"qty": int(float(p.get("qty") or 0)), "avg_entry": _safe_float(p.get("avg_entry_price")),
                        "price": _safe_float(p.get("current_price")), "market_value": _safe_float(p.get("market_value")),
                        "unrealized_pl": _safe_float(p.get("unrealized_pl"))}
    return out


def _swing_week_key(d=None) -> str:
    """ISO Monday of the trading week, e.g. '2026-10-27'."""
    d = d or _now_et_date()
    return (d - timedelta(days=d.weekday())).isoformat()


def _swing_log(row: dict) -> None:
    if _supabase_client is None:
        return
    try:
        _sb_write(_SWING_TABLE, "insert", row).execute()
    except Exception as exc:  # noqa: BLE001
        log.warning("swing_trades insert failed: %s", exc)


def _swing_rows(limit: int = 2000) -> list[dict] | None:
    """All swing_trades rows, or None when the table could not be read.
    Callers that place orders must abort on None (fail closed)."""
    if _supabase_client is None:
        return None
    try:
        return _page_all(lambda: (_supabase_client.table(_SWING_TABLE).select("*").order("ts", desc=False)))
    except Exception as exc:  # noqa: BLE001
        log.warning("swing_trades read failed: %s", exc)
        return None


_swing_week_done_mem: str | None = None   # in-process mirror of the weekly marker


def _swing_rebalanced_this_week(rows: list[dict] | None = None) -> bool | None:
    """True/False from the marker rows; None when the table could not be
    read (unknown — never treat as 'not yet')."""
    global _swing_week_done_mem
    wk = _swing_week_key()
    if _swing_week_done_mem == wk:
        return True
    if rows is None:
        # Scan-loop path (every pass from 09:35 ET until the week is done):
        # ask for this week's marker row only. Until 2026-12-27 this read
        # the whole ledger each pass whenever the process had not done the
        # rebalance itself (every restart after Monday). A marker, once
        # seen, is remembered like one this process wrote.
        if _supabase_client is None:
            return None
        try:
            res = (_supabase_client.table(_SWING_TABLE).select("week_key")
                   .eq("week_key", wk).eq("side", "rebalance").limit(1).execute())
        except Exception as exc:  # noqa: BLE001
            log.warning("swing_trades read failed: %s", exc)
            return None
        if res.data:
            _swing_week_done_mem = wk
            return True
        return False
    return any(r.get("week_key") == wk and r.get("side") == "rebalance" for r in rows)


_SWING_MIN_DATA_COVERAGE = 0.8


def _swing_data_ok(tgt: dict) -> tuple[bool, str]:
    """Pure. Refuse to act on a targets payload whose price data is mostly
    missing: an empty target would sell the whole book."""
    rows = tgt.get("rows") or []
    if not rows:
        return False, "no universe rows"
    with_data = sum(1 for r in rows if r.get("data"))
    cov = with_data / len(rows)
    if cov < _SWING_MIN_DATA_COVERAGE:
        return False, f"weekly data for only {with_data}/{len(rows)} tickers"
    return True, "ok"


def _swing_rebalance(dry_run: bool = True, force: bool = False) -> dict[str, Any]:
    """Bring the paper stock book to this week's target. Sells first, then
    buys, market orders, whole shares, one slot = SWING_NOTIONAL_USD / top_n.
    Logs every order and one 'rebalance' marker row per week."""
    if not _alpaca_enabled():
        raise HTTPException(503, "Alpaca keys missing.")
    global _swing_week_done_mem
    with _swing_lock:
        rows = _swing_rows()
        if rows is None and not dry_run:
            raise HTTPException(503, "swing_trades could not be read; not rebalancing (fail closed).")
        done = _swing_rebalanced_this_week(rows)
        if not force and not dry_run and done:
            return {"skipped": "already rebalanced this week", "week_key": _swing_week_key()}
        tgt = _swing_targets()
        ok, why = _swing_data_ok(tgt)
        if not ok:
            raise HTTPException(503, f"Swing data incomplete ({why}); not rebalancing (fail closed).")
        holding = _swing_holdings()
        if holding is None:
            raise HTTPException(503, "Alpaca positions could not be read; not rebalancing (fail closed).")
        target = _swing_select(tgt["ranked_eligible"], list(holding), SWING_TOP_N, SWING_BUFFER)
        slot = SWING_NOTIONAL_USD / SWING_TOP_N
        price_by = {r["ticker"]: r.get("close") for r in tgt["rows"]}
        actions = []
        for sym, pos in holding.items():
            if sym not in target and pos["qty"] > 0:
                actions.append({"side": "sell", "symbol": sym, "qty": pos["qty"], "reason": "dropped from target"})
        for sym in target:
            if sym in holding and holding[sym]["qty"] > 0:
                continue
            q = _swing_qty(slot, price_by.get(sym))
            if q > 0:
                actions.append({"side": "buy", "symbol": sym, "qty": q, "reason": "entered target", "est_price": price_by.get(sym)})
            else:
                actions.append({"side": "skip", "symbol": sym, "qty": 0, "reason": "slot too small for one share"})
        placed = []
        if not dry_run:
            wk = _swing_week_key(); ts = _now_iso()
            for a in actions:
                if a["side"] not in ("buy", "sell"):
                    continue
                order = _alpaca_submit_market_order(a["symbol"], a["qty"], a["side"], paper=True)
                row = {"ts": ts, "week_key": wk, "symbol": a["symbol"], "side": a["side"], "qty": a["qty"],
                       "est_price": a.get("est_price"), "reason": a["reason"],
                       "alpaca_order_id": (order or {}).get("id"), "alpaca_status": (order or {}).get("status"),
                       "raw": {"order": order, "target": target}}
                _swing_log(row); placed.append({**a, "order_id": (order or {}).get("id"), "status": (order or {}).get("status")})
            _swing_log({"ts": ts, "week_key": wk, "symbol": "*", "side": "rebalance", "qty": 0, "reason": f"target={','.join(target)}",
                        "raw": {"target": target, "ranked": tgt["ranked_eligible"], "holding_before": list(holding)}})
            _swing_week_done_mem = wk
            _WIDGET_CACHE.pop(("swing", "status"), None)
        return {"dry_run": dry_run, "week_key": _swing_week_key(), "target": target, "holding_before": list(holding),
                "actions": actions, "placed": placed, "slot_usd": round(slot, 2)}


def _maybe_run_swing_rebalance() -> dict | None:
    """Scan-loop hook: Monday (or the first session of the week) at or after
    SWING_REBALANCE_AFTER_ET, once per week. Inert unless SWING_ENABLED."""
    if not SWING_ENABLED or not _alpaca_enabled() or _supabase_client is None:
        return None
    now = pd.Timestamp.now(tz=_ET)
    if now.weekday() > 4 or now.strftime("%H:%M") < SWING_REBALANCE_AFTER_ET:
        return None
    done = _swing_rebalanced_this_week()
    if done is None:
        log.warning("Swing: marker table unreadable this pass; skipping (fail closed).")
        return None
    if done:
        return None
    try:
        res = _swing_rebalance(dry_run=False)
    except Exception as exc:  # noqa: BLE001
        log.warning("Swing rebalance failed: %s", exc)
        _swing_notify_error_once(str(getattr(exc, "detail", exc)))
        return {"error": str(exc)}
    if res.get("placed"):
        try:
            _post_slack_text(f"📘 *SWING BOOK* week {res.get('week_key')}: target {', '.join(res.get('target') or [])}; "
                             f"{len(res['placed'])} orders placed: " + ", ".join(f"{a['side']} {a['qty']} {a['symbol']}" for a in res["placed"]))
        except Exception:  # noqa: BLE001
            pass
    return res


_swing_error_notified_week: str | None = None


def _swing_notify_error_once(msg: str) -> None:
    """At most one Slack line per week about a rebalance that could not run."""
    global _swing_error_notified_week
    wk = _swing_week_key()
    if _swing_error_notified_week == wk:
        return
    _swing_error_notified_week = wk
    try:
        _post_slack_text(f"⚠️ *SWING BOOK* week {wk}: rebalance not run — {msg}. Will retry next scan; this is the only alert this week.")
    except Exception:  # noqa: BLE001
        pass


def _swing_benchmarks(start_date: str | None) -> dict[str, Any]:
    """Equal-weight universe and SPY, total return since start_date (the
    first rebalance), from yfinance daily closes."""
    if not start_date:
        return {}
    uni = _swing_universe()
    try:
        raw = yf.download(sorted(set(uni + ["SPY"])), start=start_date, interval="1d", auto_adjust=True,
                          progress=False, group_by="ticker", threads=False)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    rets = {}
    for t in set(uni + ["SPY"]):
        try:
            c = (raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw)["Close"].dropna()
            if len(c) >= 2:
                rets[t] = float(c.iloc[-1] / c.iloc[0] - 1)
        except Exception:  # noqa: BLE001
            continue
    uni_r = [rets[t] for t in uni if t in rets]
    return {"since": start_date, "spy_pct": round(100 * rets["SPY"], 2) if "SPY" in rets else None,
            "universe_equal_weight_pct": round(100 * sum(uni_r) / len(uni_r), 2) if uni_r else None}


def _swing_reconcile_fills(rows: list[dict], max_lookups: int = 20) -> int:
    """Fill in fill_price on logged orders from Alpaca's filled_avg_price so
    the book is valued at what was actually paid, not Friday's close.
    Bounded per call; rows without an order id or still unfilled are left."""
    if _supabase_client is None or not _alpaca_enabled():
        return 0
    n = 0
    for r in rows:
        if n >= max_lookups:
            break
        if r.get("fill_price") is not None or not r.get("alpaca_order_id") or r.get("side") not in ("buy", "sell"):
            continue
        o = _alpaca_get_order(r["alpaca_order_id"], paper=True) or {}
        fp = _safe_float(o.get("filled_avg_price"))
        if fp is None:
            continue
        try:
            _supabase_client.table(_SWING_TABLE).update({"fill_price": fp, "alpaca_status": o.get("status")}).eq("id", r["id"]).execute()
            r["fill_price"] = fp; r["alpaca_status"] = o.get("status"); n += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("swing fill reconcile failed for %s: %s", r.get("id"), exc)
    return n


def _swing_book_value(rows: list[dict], holding: dict[str, dict], notional: float) -> dict[str, Any]:
    """Pure. Cash-flow book: notional - buys + sells at FILL prices (rows
    without a fill price are excluded and counted), plus current market
    value of holdings."""
    buys = sells = 0.0; unpriced = 0
    for r in rows:
        if r.get("side") not in ("buy", "sell"):
            continue
        fp = r.get("fill_price")
        if fp is None:
            unpriced += 1; continue
        amt = (r.get("qty") or 0) * float(fp)
        if r["side"] == "buy":
            buys += amt
        else:
            sells += amt
    mv = sum((p.get("market_value") or 0.0) for p in holding.values())
    upl = sum((p.get("unrealized_pl") or 0.0) for p in holding.values())
    equity = notional - buys + sells + mv
    return {"market_value": round(mv, 2), "unrealized_pl": round(upl, 2), "cash": round(notional - buys + sells, 2),
            "equity_est": round(equity, 2), "return_pct": round(100 * (equity / notional - 1), 2) if notional else None,
            "unpriced_orders": unpriced}


def _swing_status_payload() -> dict[str, Any]:
    tgt = _swing_targets()
    holding = (_swing_holdings() if _alpaca_enabled() else {}) or {}
    rows = _swing_rows() or []
    _swing_reconcile_fills(rows)
    markers = [r for r in rows if r.get("side") == "rebalance"]
    first = min((r.get("ts") or "" for r in markers), default=None)
    book = _swing_book_value(rows, holding, SWING_NOTIONAL_USD)
    return {
        "enabled": SWING_ENABLED, "registered_at": _SWING_REGISTERED_AT, "notional_usd": SWING_NOTIONAL_USD,
        "top_n": SWING_TOP_N, "buffer": SWING_BUFFER, "mom_weeks": SWING_MOM_WEEKS,
        "rebalance_after_et": SWING_REBALANCE_AFTER_ET, "week_key": _swing_week_key(),
        "rebalanced_this_week": bool(_swing_rebalanced_this_week(rows)),
        "data_ok": _swing_data_ok(tgt),
        "targets": tgt, "holdings": holding,
        "book": {**book, "weeks_run": len(markers), "first_rebalance": first},
        "benchmarks": _swing_benchmarks(first[:10] if first else None),
        "log_tail": rows[-30:],
        "ts": _now_iso(),
    }


@app.get("/purgatory/swing")
def purgatory_swing():
    return _cached_json(("swing", "status"), _swing_status_payload, ttl=300)


@app.post("/purgatory/swing/rebalance")
def purgatory_swing_rebalance(request: Request, dry_run: int = 1, force: int = 0):
    """Token-gated (X-Signal-Token). dry_run=1 (default) lists the orders the
    rule would place; dry_run=0 places them on the PAPER account."""
    if not EXTERNAL_SIGNAL_TOKEN:
        raise HTTPException(503, "Admin endpoints disabled: set EXTERNAL_SIGNAL_TOKEN.")
    supplied = request.headers.get("X-Signal-Token", "")
    if not hmac.compare_digest(supplied, EXTERNAL_SIGNAL_TOKEN):
        raise HTTPException(401, "Bad or missing X-Signal-Token header.")
    if not dry_run and _supabase_client is None:
        raise HTTPException(503, "Requires Supabase (swing_trades table).")
    return _swing_rebalance(dry_run=bool(dry_run), force=bool(force))


# ---------------------------------------------------------------------------
# PEAD book — post-earnings drift, paper STOCK, pre-registered 2026-11-08
# (PEAD_BOOK.md; backtest in analysis/research/earnings/EARNINGS_DRIFT.md).
#
# Rule: a universe stock whose earnings-day reaction (close/prior close − 1)
# is ≥ PEAD_Z_MIN trailing-60-session daily sigmas is bought at the next
# session's open (first scan ≥ 09:35 ET) with one PEAD_SLOT_USD slot and
# sold at the close of the PEAD_HOLD_SESSIONS-th session after entry (first
# scan ≥ 15:50 ET). Universe = S&P 100 minus the swing universe: both books
# share the paper account and the swing rebalance treats any position in
# its universe as its own, so the two must never hold the same symbol.
# Fail closed: unreadable ledger / prices → no orders; Slack only on orders
# placed plus one warning a day. Never live, never options.
# ---------------------------------------------------------------------------
PEAD_ENABLED = os.environ.get("PEAD_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
PEAD_NOTIONAL_USD = float(os.environ.get("PEAD_NOTIONAL_USD", "10000"))
PEAD_SLOT_USD = float(os.environ.get("PEAD_SLOT_USD", "2000"))
PEAD_HOLD_SESSIONS = max(1, int(os.environ.get("PEAD_HOLD_SESSIONS", "10")))
PEAD_Z_MIN = float(os.environ.get("PEAD_Z_MIN", "2.0"))
PEAD_ENTRY_AFTER_ET = "09:35"
PEAD_EXIT_AFTER_ET = "15:50"
# Positions whose exit_session is already in the past sell on the next
# weekday pass at/after the open. Waiting again for 15:50 is how a missed
# close (the 2026-11-09 → 12-11 crash, or a holiday) held TGT past 12/3.
PEAD_OVERDUE_AFTER_ET = "09:30"
_PEAD_TABLE = "pead_trades"
_PEAD_REGISTERED_AT = "2026-11-08"
_PEAD_SIGMA_WINDOW = 60
_PEAD_SIGMA_MIN_OBS = 40
_PEAD_SP100 = ("AAPL ABBV ABT ACN ADBE AIG AMD AMGN AMT AMZN AVGO AXP BA BAC BK BKNG BLK BMY BRK-B C CAT CHTR CL CMCSA COF "
               "COP COST CRM CSCO CVS CVX DE DHR DIS DUK EMR FDX GD GE GILD GM GOOG GS HD HON IBM INTC INTU ISRG JNJ JPM KO "
               "LIN LLY LMT LOW MA MCD MDLZ MDT MET META MMM MO MRK MS MSFT NEE NFLX NKE NOW NVDA ORCL PEP PFE PG PLTR PM "
               "PYPL QCOM RTX SBUX SCHW SO SPG T TGT TMO TMUS TSLA TXN UBER UNH UNP UPS USB V VZ WFC WMT XOM").split()
_pead_lock = threading.Lock()
_pead_thread_lock = threading.Lock()
_pead_entry_done_mem: str | None = None
_pead_exit_done_mem: str | None = None
_pead_overdue_done_mem: str | None = None
_pead_error_notified_day: str | None = None
_pead_candidates_cache: dict[str, Any] = {}


def _pead_universe() -> list[str]:
    """S&P 100 minus whatever the swing book may hold (its universe)."""
    return sorted(set(_PEAD_SP100) - set(_swing_universe()))


def _pead_max_positions() -> int:
    return max(1, int(PEAD_NOTIONAL_USD // PEAD_SLOT_USD))


def _pead_session_key(d=None) -> str:
    return (d or _now_et_date()).isoformat()


def _pead_next_session(d, n: int = 1):
    """n weekdays after d (holidays ignored: a closed exit day just means
    the exit fires on the next open session — overdue positions sell at
    the next pass after 09:30 ET, not at the next 15:50)."""
    cur = d
    for _ in range(n):
        cur = cur + timedelta(days=1)
        while cur.weekday() > 4:
            cur = cur + timedelta(days=1)
    return cur


def _pead_reaction_session(report_ts, sessions: list):
    """Session whose close carries the reaction: the report date itself when
    the report lands before 09:30 ET, else the next session in `sessions`
    (sorted dates). None when the sessions list does not reach it."""
    try:
        ts = pd.Timestamp(report_ts)
        ts = ts.tz_localize(_ET) if ts.tzinfo is None else ts.tz_convert(_ET)
    except Exception:  # noqa: BLE001
        return None
    d = ts.date()
    before_open = ts.strftime("%H:%M") < "09:30"
    cands = [x for x in sessions if (x >= d if before_open else x > d)]
    return cands[0] if cands else None


def _pead_z(closes: pd.Series, reaction, window: int = _PEAD_SIGMA_WINDOW,
            min_obs: int = _PEAD_SIGMA_MIN_OBS) -> dict | None:
    """Pure. closes indexed by date (sorted). Reaction return vs the prior
    close, standardized by the std of daily returns over the `window`
    sessions ending at the prior close. None when history is too short."""
    idx = list(closes.index)
    if reaction not in idx:
        return None
    i = idx.index(reaction)
    if i < 2:
        return None
    r = float(closes.iloc[i] / closes.iloc[i - 1] - 1.0)
    hist = closes.iloc[max(0, i - window): i].pct_change().dropna()
    if len(hist) < min_obs:
        return None
    sigma = float(hist.std())
    if not sigma or sigma <= 0:
        return None
    return {"r": r, "sigma": sigma, "z": r / sigma, "price": float(closes.iloc[i])}


def _pead_select(cands: list[dict], held: set, slots: int, z_min: float = PEAD_Z_MIN) -> list[dict]:
    """Pure. Highest z first, never a held symbol, at most `slots`."""
    ok = [c for c in cands if c.get("z") is not None and c["z"] >= z_min and c["symbol"] not in held]
    ok.sort(key=lambda c: -c["z"])
    return ok[:max(0, slots)]


def _pead_open_positions(rows: list[dict]) -> list[dict]:
    """Buy rows without a sell row pointing at them (parent_id)."""
    closed = {r.get("parent_id") for r in rows if r.get("side") == "sell" and r.get("parent_id")}
    return [r for r in rows if r.get("side") == "buy" and r.get("id") not in closed
            and (r.get("alpaca_status") or "").lower() not in _ENTRY_TERMINAL_STATUSES]


def _pead_log(row: dict) -> None:
    if _supabase_client is None:
        return
    try:
        _sb_write(_PEAD_TABLE, "insert", row).execute()
    except Exception as exc:  # noqa: BLE001
        log.warning("pead_trades insert failed: %s", exc)


def _pead_rows() -> list[dict] | None:
    """All pead_trades rows, or None when unreadable (fail closed)."""
    if _supabase_client is None:
        return None
    try:
        return _page_all(lambda: (_supabase_client.table(_PEAD_TABLE).select("*").order("ts", desc=False)))
    except Exception as exc:  # noqa: BLE001
        log.warning("pead_trades read failed: %s", exc)
        return None


def _pead_entered_today(rows: list[dict] | None, key: str | None = None) -> bool | None:
    key = key or _pead_session_key()
    if _pead_entry_done_mem == key:
        return True
    if rows is None:
        return None
    return any(r.get("side") == "scan" and r.get("session_key") == key for r in rows)


def _pead_scan_marker_exists(key: str) -> bool | None:
    """Has this session's entry pass already run? True/False from the scan
    marker row alone (one tiny read, not the whole ledger); None when the
    table could not be read (unknown — never treat as 'not yet'). A marker,
    once seen, is remembered for the session like one this process wrote."""
    global _pead_entry_done_mem
    if _pead_entry_done_mem == key:
        return True
    if _supabase_client is None:
        return None
    try:
        res = (_supabase_client.table(_PEAD_TABLE).select("session_key")
               .eq("session_key", key).eq("side", "scan").limit(1).execute())
    except Exception as exc:  # noqa: BLE001
        log.warning("pead_trades read failed: %s", exc)
        return None
    if res.data:
        _pead_entry_done_mem = key
        return True
    return False


def _pead_recent_events(session, universe: list[str]) -> tuple[list[dict], str]:
    """Earnings reports dated within the 4 calendar days before `session`
    for universe symbols: FMP calendar (one call) else yfinance per symbol.
    Returns (events [{symbol, report}], source). Raises on total failure."""
    since = (session - timedelta(days=4)).isoformat()
    uni = set(universe)
    try:
        rows = _fmp_get("/earnings-calendar", {"from": since, "to": session.isoformat()}, timeout=15) or []
        ev = [{"symbol": r.get("symbol"), "report": r.get("date")} for r in rows
              if r.get("symbol") in uni and r.get("date")]
        return ev, "fmp"
    except FMPError as exc:
        log.info("PEAD: FMP calendar unavailable (%s); yfinance fallback", exc)
    ev = []
    for sym in universe:
        try:
            df = yf.Ticker(sym).get_earnings_dates(limit=3)
        except Exception:  # noqa: BLE001
            continue
        if df is None or len(df) == 0:
            continue
        for ts in df.index:
            d = pd.Timestamp(ts).tz_convert(_ET).date() if pd.Timestamp(ts).tzinfo else pd.Timestamp(ts).date()
            if (session - timedelta(days=4)) <= d <= session:
                ev.append({"symbol": sym, "report": d.isoformat(), "report_ts": pd.Timestamp(ts).isoformat()})
    return ev, "yfinance"


def _pead_report_timestamp(sym: str, report_date) -> pd.Timestamp | None:
    """The yfinance earnings timestamp (carries the time of day) within 2
    days of the calendar's report date."""
    try:
        df = yf.Ticker(sym).get_earnings_dates(limit=8)
    except Exception:  # noqa: BLE001
        return None
    if df is None or len(df) == 0:
        return None
    best = None
    for ts in df.index:
        t = pd.Timestamp(ts)
        d = t.tz_convert(_ET).date() if t.tzinfo else t.date()
        if abs((d - report_date).days) <= 2 and (best is None or abs((d - report_date).days) < abs((best.date() - report_date).days)):
            best = t
    return best


def _pead_candidates(session=None, force: bool = False) -> dict[str, Any]:
    """Evaluate the rule for `session` (entries placed at that session's
    open): events in the last 4 days whose reaction session is the most
    recent completed session and whose z >= PEAD_Z_MIN. Cached per session."""
    session = session or _now_et_date()
    key = session.isoformat()
    if not force and _pead_candidates_cache.get("key") == key:
        return _pead_candidates_cache["val"]
    uni = _pead_universe()
    out: dict[str, Any] = {"session": key, "universe_n": len(uni), "events": [], "candidates": [], "errors": [], "source": None}
    try:
        events, src = _pead_recent_events(session, uni)
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"events: {exc}")
        out["ok"] = False
        return out
    out["source"] = src
    for ev in events:
        sym = ev["symbol"]
        try:
            rdate = pd.Timestamp(ev["report"]).date()
            ts = pd.Timestamp(ev["report_ts"]) if ev.get("report_ts") else _pead_report_timestamp(sym, rdate)
            if ts is None:
                ts = pd.Timestamp(f"{rdate.isoformat()} 16:30", tz=_ET)   # unknown time → assume after close
                ev["time_assumed"] = True
            px = yf.download(sym, period="6mo", auto_adjust=True, progress=False, threads=False)
            if px is None or len(px) == 0:
                ev["error"] = "no prices"; out["events"].append(ev); continue
            closes = px["Close"]
            if isinstance(closes, pd.DataFrame):
                closes = closes.iloc[:, 0]
            closes.index = [pd.Timestamp(x).date() for x in closes.index]
            closes = closes[[d for d in closes.index if d < session]]      # completed sessions only
            sessions = list(closes.index)
            reaction = _pead_reaction_session(ts, sessions)
            ev.update({"report_ts": pd.Timestamp(ts).isoformat(), "reaction": reaction.isoformat() if reaction else None})
            if reaction is None or not sessions or reaction != sessions[-1]:
                ev["skip"] = "reaction session is not the last completed session"
                out["events"].append(ev); continue
            zz = _pead_z(closes, reaction)
            if zz is None:
                ev["skip"] = "insufficient history for sigma"; out["events"].append(ev); continue
            ev.update({k: round(v, 4) for k, v in zz.items()})
            out["events"].append(ev)
            if zz["z"] >= PEAD_Z_MIN:
                out["candidates"].append({"symbol": sym, "report": ev["report"], "reaction": ev["reaction"],
                                          "z": round(zz["z"], 2), "r_pct": round(zz["r"] * 100, 2), "price": round(zz["price"], 2)})
        except Exception as exc:  # noqa: BLE001
            ev["error"] = str(exc)[:200]; out["events"].append(ev); out["errors"].append(f"{sym}: {exc}")
    out["ok"] = True
    _pead_candidates_cache.update({"key": key, "val": out})
    return out


def _pead_run_entries(dry_run: bool = True, force: bool = False) -> dict[str, Any]:
    """Place today's entries (paper). One pass per session (scan marker)."""
    if not _alpaca_enabled():
        raise HTTPException(503, "Alpaca keys missing.")
    global _pead_entry_done_mem
    with _pead_lock:
        today = _now_et_date(); key = _pead_session_key(today)
        rows = _pead_rows()
        if rows is None and not dry_run:
            raise HTTPException(503, "pead_trades could not be read; no entries (fail closed).")
        done = _pead_entered_today(rows, key)
        if not force and not dry_run and done:
            return {"skipped": "entries already evaluated this session", "session": key}
        cands = _pead_candidates(today, force=force)
        if not cands.get("ok"):
            raise HTTPException(503, f"PEAD events unavailable ({'; '.join(cands.get('errors') or [])}); no entries (fail closed).")
        open_rows = _pead_open_positions(rows or [])
        held = {r["symbol"] for r in open_rows} | set(_swing_universe())
        slots = _pead_max_positions() - len(open_rows)
        chosen = _pead_select(cands["candidates"], held, slots)
        actions = []
        for c in chosen:
            q = int(PEAD_SLOT_USD // c["price"]) if c.get("price") else 0
            actions.append({"side": "buy" if q > 0 else "skip", "symbol": c["symbol"], "qty": q, "z": c["z"],
                            "est_price": c["price"], "reaction": c["reaction"], "report": c["report"],
                            "reason": "z>=%.1f reaction" % PEAD_Z_MIN if q > 0 else "slot too small for one share"})
        placed = []
        if not dry_run:
            ts = _now_iso(); exit_s = _pead_next_session(today, PEAD_HOLD_SESSIONS).isoformat()
            for a in actions:
                if a["side"] != "buy":
                    continue
                order = _alpaca_submit_market_order(a["symbol"], a["qty"], "buy", paper=True)
                _pead_log({"ts": ts, "session_key": key, "symbol": a["symbol"], "side": "buy", "qty": a["qty"],
                           "est_price": a["est_price"], "reason": a["reason"], "z": a["z"],
                           "event_date": a["report"], "reaction_session": a["reaction"], "exit_session": exit_s,
                           "alpaca_order_id": (order or {}).get("id"), "alpaca_status": (order or {}).get("status"),
                           "raw": {"order": order}})
                placed.append({**a, "exit_session": exit_s, "order_id": (order or {}).get("id"), "status": (order or {}).get("status")})
            _pead_log({"ts": ts, "session_key": key, "symbol": "*", "side": "scan", "qty": 0,
                       "reason": f"{len(cands['candidates'])} candidates, {len(placed)} placed, {len(open_rows)} open",
                       "raw": {"candidates": cands["candidates"], "source": cands.get("source"), "slots": slots,
                               # every event the rule looked at, so a missed entry can be audited later
                               "events": [{k: e.get(k) for k in ("symbol", "report", "report_ts", "reaction", "z", "r",
                                                                  "skip", "error", "time_assumed") if e.get(k) is not None}
                                          for e in (cands.get("events") or [])][:60]}})
            _pead_entry_done_mem = key
            _WIDGET_CACHE.pop(("pead", "status"), None)
        return {"dry_run": dry_run, "session": key, "source": cands.get("source"), "candidates": cands["candidates"],
                "open_before": sorted(r["symbol"] for r in open_rows), "slots": slots, "actions": actions, "placed": placed}


def _pead_due_positions(rows: list[dict], today_key: str, *, include_today: bool) -> list[dict]:
    """Open buys whose exit_session has arrived. include_today=False is the
    overdue set (exit_session strictly before today) — those sell at the
    next open, not at the next 15:50. A missing exit_session is not due."""
    out = []
    for r in _pead_open_positions(rows):
        exit_s = r.get("exit_session") or "9999"
        if include_today:
            if exit_s <= today_key:
                out.append(r)
        elif exit_s < today_key:
            out.append(r)
    return out


def _pead_run_exits(dry_run: bool = True, *, include_today: bool = True,
                    mark_session_done: bool = True) -> dict[str, Any]:
    """Sell open positions that are due (paper). include_today=False sells
    only positions whose exit date has already passed. mark_session_done
    is False for that morning pass so a later 15:50 pass can still sell
    positions whose exit_session is today."""
    if not _alpaca_enabled():
        raise HTTPException(503, "Alpaca keys missing.")
    global _pead_exit_done_mem
    with _pead_lock:
        today = _now_et_date(); key = _pead_session_key(today)
        rows = _pead_rows()
        if rows is None:
            raise HTTPException(503, "pead_trades could not be read; no exits (fail closed).")
        due = _pead_due_positions(rows, key, include_today=include_today)
        placed = []
        if not dry_run:
            ts = _now_iso()
            for r in due:
                res = _alpaca_close_position(r["symbol"], paper=True, qty=int(r.get("qty") or 0))
                if not res:
                    continue       # Alpaca unreachable: leave it open, retry next pass
                _pead_log({"ts": ts, "session_key": key, "symbol": r["symbol"], "side": "sell", "qty": r.get("qty"),
                           "parent_id": r["id"], "reason": "hold complete" if res.get("status") != "no_position" else "no position at Alpaca",
                           "alpaca_order_id": res.get("id"), "alpaca_status": res.get("status"), "raw": {"order": res}})
                placed.append({"symbol": r["symbol"], "qty": r.get("qty"), "status": res.get("status"), "parent_id": r["id"]})
            if mark_session_done and len(placed) == len(due):
                _pead_exit_done_mem = key
            _WIDGET_CACHE.pop(("pead", "status"), None)
        return {"dry_run": dry_run, "session": key,
                "include_today": include_today,
                "due": [{"symbol": r["symbol"], "qty": r.get("qty"), "exit_session": r.get("exit_session")} for r in due],
                "placed": placed}


def _pead_notify_error_once(msg: str) -> None:
    global _pead_error_notified_day
    key = _pead_session_key()
    if _pead_error_notified_day == key:
        return
    _pead_error_notified_day = key
    try:
        _post_slack_text(f"⚠️ *PEAD BOOK* {key}: not run — {msg}. Only alert today.")
    except Exception:  # noqa: BLE001
        pass


def _pead_entries_async() -> bool:
    """Entries need yfinance/FMP calls; run them off the scan thread."""
    if not _pead_thread_lock.acquire(blocking=False):
        return False

    def _go():
        try:
            res = _pead_run_entries(dry_run=False)
            if res.get("placed"):
                _post_slack_text(f"📗 *PEAD BOOK* {res['session']}: " + ", ".join(
                    f"buy {a['qty']} {a['symbol']} (z {a['z']}, exit {a['exit_session']})" for a in res["placed"]))
        except Exception as exc:  # noqa: BLE001
            log.warning("PEAD entries failed: %s", exc)
            _pead_notify_error_once(str(getattr(exc, "detail", exc)))
        finally:
            _pead_thread_lock.release()
    threading.Thread(target=_go, daemon=True, name="pead-entries").start()
    return True


def _maybe_run_pead(now=None) -> dict | None:
    """Scan-loop hook. Inert unless PEAD_ENABLED. Entries once per session
    at/after 09:35 ET (background thread). Exits: positions whose
    exit_session is already past sell on the next weekday pass at/after
    09:30 ET; positions due today still wait for 15:50 ET. `now` (ET
    timestamp) is injectable so tests can exercise the gates."""
    # Without this `global`, the assignment below makes the name local and the
    # exit check raises UnboundLocalError on every pass at/after 15:50 ET —
    # which silently skipped every exit from 2026-11-09 to 2026-12-11.
    global _pead_exit_done_mem, _pead_overdue_done_mem
    if not PEAD_ENABLED or not _alpaca_enabled() or _supabase_client is None:
        return None
    now = now if now is not None else pd.Timestamp.now(tz=_ET)
    if now.weekday() > 4:
        return None
    hhmm = now.strftime("%H:%M"); key = _pead_session_key(now.date())
    out: dict[str, Any] = {}
    if hhmm >= PEAD_ENTRY_AFTER_ET and _pead_entry_done_mem != key:
        done = _pead_scan_marker_exists(key)
        if done is None:
            log.warning("PEAD: ledger unreadable this pass; skipping entries (fail closed).")
        elif not done:
            out["entries_started"] = _pead_entries_async()
    # One exit call per pass. At/after 15:50 it includes today's due
    # positions. Earlier (from 09:30) it sells only overdue ones, and does
    # not mark the 15:50 slot done.
    if hhmm >= PEAD_OVERDUE_AFTER_ET:
        include_today = hhmm >= PEAD_EXIT_AFTER_ET
        already = (_pead_exit_done_mem == key) if include_today else (_pead_overdue_done_mem == key)
        if not already:
            try:
                res = _pead_run_exits(dry_run=False, include_today=include_today,
                                      mark_session_done=include_today)
                placed = res.get("placed") or []
                due = res.get("due") or []
                out["exits"] = placed
                if placed:
                    _post_slack_text(f"📗 *PEAD BOOK* {key}: sold " + ", ".join(
                        f"{a['qty']} {a['symbol']}" for a in placed))
                if len(placed) == len(due):
                    if include_today:
                        _pead_exit_done_mem = key
                    else:
                        _pead_overdue_done_mem = key
            except Exception as exc:  # noqa: BLE001
                log.warning("PEAD exits failed: %s", exc)
                _pead_notify_error_once(str(getattr(exc, "detail", exc)))
    return out or None


def _pead_reconcile_fills(rows: list[dict], max_lookups: int = 20) -> int:
    if _supabase_client is None or not _alpaca_enabled():
        return 0
    n = 0
    for r in rows:
        if n >= max_lookups:
            break
        if r.get("fill_price") is not None or not r.get("alpaca_order_id") or r.get("side") not in ("buy", "sell"):
            continue
        o = _alpaca_get_order(r["alpaca_order_id"], paper=True) or {}
        fp = _safe_float(o.get("filled_avg_price"))
        if fp is None:
            continue
        try:
            _supabase_client.table(_PEAD_TABLE).update({"fill_price": fp, "alpaca_status": o.get("status")}).eq("id", r["id"]).execute()
            r["fill_price"] = fp; r["alpaca_status"] = o.get("status"); n += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("pead fill reconcile failed for %s: %s", r.get("id"), exc)
    return n


def _pead_book(rows: list[dict], positions: list[dict] | None) -> dict[str, Any]:
    """Pure-ish. Closed trades (buy+sell fills) and open positions marked to
    Alpaca's current price. Returns per-trade rows and summary stats."""
    sells = {r.get("parent_id"): r for r in rows if r.get("side") == "sell" and r.get("parent_id")}
    cur = {p.get("symbol"): _safe_float(p.get("current_price")) for p in (positions or [])}
    closed, open_ = [], []
    for b in rows:
        if b.get("side") != "buy":
            continue
        bf = _safe_float(b.get("fill_price")); q = int(b.get("qty") or 0)
        s = sells.get(b.get("id"))
        if s is not None:
            sf = _safe_float(s.get("fill_price"))
            ret = (sf / bf - 1.0) if (bf and sf) else None
            closed.append({"symbol": b["symbol"], "qty": q, "entry": bf, "exit": sf, "z": b.get("z"),
                           "entry_session": b.get("session_key"), "exit_session": s.get("session_key"),
                           "ret_pct": round(ret * 100, 2) if ret is not None else None,
                           "pnl": round((sf - bf) * q, 2) if (bf and sf) else None})
        elif (b.get("alpaca_status") or "").lower() not in _ENTRY_TERMINAL_STATUSES:
            px = cur.get(b["symbol"])
            open_.append({"symbol": b["symbol"], "qty": q, "entry": bf, "price": px, "z": b.get("z"),
                          "entry_session": b.get("session_key"), "exit_session": b.get("exit_session"),
                          "unrealized": round((px - bf) * q, 2) if (bf and px) else None})
    rets = [c["ret_pct"] for c in closed if c["ret_pct"] is not None]
    wins = sum(1 for x in rets if x > 0)
    return {"closed": closed, "open": open_,
            "stats": {"n_closed": len(rets), "mean_ret_pct": round(sum(rets) / len(rets), 2) if rets else None,
                      "hit_rate_pct": round(100 * wins / len(rets), 1) if rets else None,
                      "pnl_usd": round(sum(c["pnl"] or 0 for c in closed), 2),
                      "unrealized_usd": round(sum(o["unrealized"] or 0 for o in open_), 2),
                      "n_open": len(open_)}}


def _pead_status_payload() -> dict[str, Any]:
    rows = _pead_rows() or []
    _pead_reconcile_fills(rows)
    positions = _alpaca_list_positions(paper=True) if _alpaca_enabled() else []
    book = _pead_book(rows, positions)
    scans = [r for r in rows if r.get("side") == "scan"]
    return {
        "enabled": PEAD_ENABLED, "registered_at": _PEAD_REGISTERED_AT,
        "notional_usd": PEAD_NOTIONAL_USD, "slot_usd": PEAD_SLOT_USD, "max_positions": _pead_max_positions(),
        "hold_sessions": PEAD_HOLD_SESSIONS, "z_min": PEAD_Z_MIN,
        "entry_after_et": PEAD_ENTRY_AFTER_ET, "exit_after_et": PEAD_EXIT_AFTER_ET,
        "universe_n": len(_pead_universe()), "excluded_swing_universe": sorted(_swing_universe()),
        "fmp_enabled": _fmp_enabled(), "session": _pead_session_key(),
        "entered_today": bool(_pead_entered_today(rows)), "sessions_run": len(scans),
        "first_session": min((r.get("session_key") or "" for r in scans), default=None),
        **book, "log_tail": rows[-30:], "ts": _now_iso(),
    }


@app.get("/purgatory/pead")
def purgatory_pead():
    return _cached_json(("pead", "status"), _pead_status_payload, ttl=300)


@app.get("/purgatory/pead/candidates")
def purgatory_pead_candidates(force: int = 0):
    """Today's rule evaluation (events in the last 4 days, reaction = last
    completed session, z). Cached per session; ?force=1 recomputes."""
    return _pead_candidates(force=bool(force))


@app.post("/purgatory/pead/run")
def purgatory_pead_run(request: Request, dry_run: int = 1, what: str = "entries", force: int = 0):
    """Token-gated (X-Signal-Token). what=entries|exits. dry_run=1 lists the
    orders the rule would place; dry_run=0 places them on the PAPER account."""
    if not EXTERNAL_SIGNAL_TOKEN:
        raise HTTPException(503, "Admin endpoints disabled: set EXTERNAL_SIGNAL_TOKEN.")
    supplied = request.headers.get("X-Signal-Token", "")
    if not hmac.compare_digest(supplied, EXTERNAL_SIGNAL_TOKEN):
        raise HTTPException(401, "Bad or missing X-Signal-Token header.")
    if not dry_run and _supabase_client is None:
        raise HTTPException(503, "Requires Supabase (pead_trades table).")
    if what == "exits":
        return _pead_run_exits(dry_run=bool(dry_run))
    return _pead_run_entries(dry_run=bool(dry_run), force=bool(force))


# ===================== BETTING BOOK =====================
# Paul's sports bets, written by Degen (the betting assistant) and read by
# the Betting tab. Isolated from Alpaca trading, loss limits, and halt logic.
BETTING_API_TOKEN = os.environ.get("BETTING_API_TOKEN", "").strip()


def _betting_tokens_match(supplied: str, expected: str) -> bool:
    """Constant-time compare that still returns False on a length mismatch."""
    if not supplied or not expected:
        return False
    if len(supplied) != len(expected):
        hmac.compare_digest(expected, expected)
        return False
    return hmac.compare_digest(supplied, expected)


def _require_betting_token(request: Request) -> None:
    """Fail closed: 503 if the env var is unset, 401 if the token is missing/wrong."""
    if not BETTING_API_TOKEN:
        raise HTTPException(503, "Betting writes disabled: set BETTING_API_TOKEN.")
    supplied = ""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        supplied = auth[7:].strip()
    if not supplied:
        supplied = request.headers.get("x-betting-token", "").strip()
    if not _betting_tokens_match(supplied, BETTING_API_TOKEN):
        raise HTTPException(401, "Bad or missing betting API token.")


@app.get("/bets")
def get_bets(book: str = "all", status: str = "all"):
    """Betting tab read: rows plus summary metrics.

    book=all|placed|paper (real ProphetX vs paper picks).
    status=all|pending|graded. Summary follows `book` only so the record
    still shows pending count when the table is filtered to graded rows.
    Each bet includes nullable confidence_pct (0–100) and ev_pct.
    Summary adds avg_confidence_pct and avg_ev_pct over rows in the
    selected book that have a value; both are null when none do.
    """
    try:
        return betting.book_payload(book=book, status=status)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/bets")
async def post_bets(request: Request):
    """Upsert one bet or a batch. Auth: Authorization: Bearer $BETTING_API_TOKEN
    (or X-Betting-Token). Existing ids accept partial updates so Degen can
    grade a row with just result / profit / graded_on / notes, or backfill
    confidence_pct (alias confidence) and ev_pct (alias ev).

    Omitted confidence/EV on a new row stores null. Omitted on an existing
    id leaves the stored value unchanged. Numeric strings such as "68%",
    "68.5", "+4.5%", and "-1.2" are normalized to floats. confidence_pct
    outside 0..100 is rejected. When every row is rejected, the response
    is HTTP 422 with the rejected list; a mixed batch still returns 200
    with the accepted rows and the rejected list.
    """
    _require_betting_token(request)
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, "JSON body required") from exc
    try:
        items = betting.parse_upsert_body(body)
        prepared, rejected = betting.prepare_upserts(items, betting.existing_id_set())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    saved: list[dict] = []
    if prepared:
        try:
            saved = betting.upsert_bets(prepared)
        except Exception as exc:  # noqa: BLE001
            log.warning("Betting upsert failed: %s", exc)
            raise HTTPException(503, "Betting store unavailable.") from exc
    payload = {
        "accepted": len(saved),
        "rejected": rejected,
        "bets": [betting.public_row(r) for r in saved],
    }
    if not saved and rejected:
        if len(rejected) == 1:
            payload["detail"] = rejected[0]["reason"]
        return JSONResponse(status_code=422, content=payload)
    return payload


@app.patch("/bets/{bet_id}")
async def patch_bet(bet_id: int, request: Request):
    """Partial update of one existing bet. Same auth as POST /bets.

    Accepts confidence_pct / confidence and ev_pct / ev, including a
    backfill onto an existing id. A validation failure returns HTTP 422
    with the rejected list and leaves the stored row unchanged.
    """
    _require_betting_token(request)
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, "JSON body required") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    existing = betting.existing_id_set()
    if bet_id not in existing:
        raise HTTPException(404, f"Bet {bet_id} not found")
    body = dict(body)
    body["id"] = bet_id
    try:
        prepared, rejected = betting.prepare_upserts([body], existing)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if rejected:
        return JSONResponse(
            status_code=422,
            content={
                "accepted": 0,
                "rejected": rejected,
                "detail": rejected[0]["reason"],
            },
        )
    try:
        saved = betting.upsert_bets(prepared)
    except Exception as exc:  # noqa: BLE001
        log.warning("Betting patch failed: %s", exc)
        raise HTTPException(503, "Betting store unavailable.") from exc
    return {"accepted": 1, "bet": betting.public_row(saved[0])}
