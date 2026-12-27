"""Synthetic tables sized like production on 2026-12-27 (purgatory_orders
~4,300 rows, purgatory_signals ~8,900 rows). Row *shapes* follow what
main.py writes; the row *sizes* are an estimate — production `raw` could not
be read from here. Seeded, so every run measures the same data."""
from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone

TICKERS = ["AAPL", "AMZN", "ASST", "AVGO", "INTC", "IWM", "META", "MSFT", "MSTR", "NOK", "ORCL", "QCOM", "QQQ",
           "SMCI", "SPCX", "TSLA", "TSLL"]
STRATS = ["purgatory"] * 6 + ["market_wave", "ema_pullback", "vwap_reclaim", "orb_ntz"]


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _alpaca_order(rng, sym, side, qty, status, ts, fill=None, otype="limit", limit=None):
    oid = str(uuid.UUID(int=rng.getrandbits(128)))
    return {
        "id": oid, "client_order_id": str(uuid.UUID(int=rng.getrandbits(128))), "created_at": _iso(ts),
        "updated_at": _iso(ts + timedelta(seconds=4)), "submitted_at": _iso(ts),
        "filled_at": _iso(ts + timedelta(seconds=4)) if fill else None, "expired_at": None, "expires_at": _iso(ts.replace(hour=21, minute=0)),
        "canceled_at": None, "failed_at": None, "replaced_at": None, "replaced_by": None, "replaces": None,
        "asset_id": str(uuid.UUID(int=rng.getrandbits(128))), "symbol": sym, "asset_class": "us_option", "notional": None,
        "qty": str(qty), "filled_qty": str(qty if fill else 0), "filled_avg_price": f"{fill:.2f}" if fill else None,
        "order_class": "simple", "order_type": otype, "type": otype, "side": side, "position_intent": "buy_to_open" if side == "buy" else "sell_to_close",
        "time_in_force": "day", "limit_price": f"{limit:.2f}" if limit else None, "stop_price": None, "status": status,
        "extended_hours": False, "legs": None, "trail_percent": None, "trail_price": None, "hwm": None, "subtag": None, "source": None,
    }


def _quote(rng, mid, ts):
    sp = round(mid * rng.uniform(0.02, 0.06), 2)
    return {"bid": round(mid - sp / 2, 2), "ask": round(mid + sp / 2, 2), "mid": round(mid, 4),
            "spread_pct": round(sp / mid * 100, 2), "at": _iso(ts)}


def _samples(rng, start, n, mid):
    out = []
    for i in range(n):
        mid = max(0.05, mid * (1 + rng.uniform(-0.03, 0.03)))
        out.append({"t": _iso(start + timedelta(minutes=i + 1, seconds=rng.randint(0, 9))), "mid": round(mid, 4)})
    return out


def trading_days(end: datetime, n: int) -> list[datetime]:
    days, d = [], end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return days[::-1]


def build(now: datetime, seed: int = 7, n_days: int = 140, entry_mode: str = "limit_mid") -> dict[str, list[dict]]:
    _idr = random.Random(seed * 7919 + 1)      # own stream: ids are reproducible without shifting the data rng

    def _sid() -> str:
        return str(uuid.UUID(int=_idr.getrandbits(128)))

    rng = random.Random(seed)
    orders: list[dict] = []
    signals: list[dict] = []
    days = trading_days(now, n_days)

    def add_trade(ts, tkr, direction, strategy, state, paper=True):
        """state: closed_hold | closed_stop | cancelled | open | open_unfilled | tracking"""
        bar = _iso(ts.replace(second=0, microsecond=0) - timedelta(minutes=3))
        opt = f"{tkr}{ts:%y%m%d}{'C' if direction == 'call' else 'P'}{rng.randint(50, 700) * 1000:08d}"
        fill = round(rng.uniform(1.2, 7.5), 2)
        qty = max(1, int(500 // (fill * 100)))
        filled = state not in ("cancelled", "open_unfilled")
        eo = _alpaca_order(rng, opt, "buy", qty, "filled" if filled else ("canceled" if state == "cancelled" else "accepted"),
                           ts, fill if filled else None, "limit" if entry_mode == "limit_mid" else "market", fill)
        raw = {**eo, "quote_at_submit": _quote(rng, fill, ts)}
        if entry_mode == "limit_mid":
            raw.update({"entry_order_type": "limit_mid", "limit_price": fill, "entry_ttl_s": 45})
        held = {"closed_hold": 15, "closed_stop": rng.randint(2, 12), "tracking": 6}.get(state)
        age_min = int((now - ts).total_seconds() // 60)
        if state == "open":
            held = min(age_min, 14)
        if filled and held:
            raw["quote_path"] = _samples(rng, ts, held, fill)
            raw["hold_deadline"] = _iso(ts + timedelta(minutes=15))
            raw["broker_stop"] = {"order_id": str(uuid.UUID(int=rng.getrandbits(128))), "stop_price": round(fill * 0.85, 2),
                                  "status": "accepted" if state == "open" else "canceled", "at": _iso(ts + timedelta(minutes=1))}
        if state == "cancelled":
            raw["entry_cancelled"] = {"at": _iso(ts + timedelta(seconds=60)), "decision": "cancel", "requested_qty": qty,
                                      "filled_qty": 0, "limit_price": fill, "quote_at_cancel": _quote(rng, fill * 1.03, ts)}
        if state in ("closed_hold", "closed_stop", "cancelled", "tracking"):
            start = ts + timedelta(minutes=held or 1)
            until = ts + timedelta(minutes=30)
            n = max(0, min(30 - (held or 1), int((now - start).total_seconds() // 60)))
            done = now >= until
            raw["hold_study"] = {"until": _iso(until), "started_at": _iso(start), "entry_fill": fill if filled else None,
                                 "samples": _samples(rng, start, n, fill), "done": done}
            if done:
                raw["hold_study"].update({"finalized_at": _iso(until + timedelta(seconds=20)), "late_by_s": 20})
        if state in ("closed_stop", "tracking"):
            start = ts + timedelta(minutes=held)
            until = ts + timedelta(minutes=15)
            n = max(0, min(15 - held, int((now - start).total_seconds() // 60)))
            done = now >= until
            raw["shadow"] = {"until": _iso(until), "started_at": _iso(start), "entry_fill": fill, "stop_mid": round(fill * 0.8, 4),
                             "samples": _samples(rng, start, n, fill * 0.8), "done": done}
            if done:
                raw["shadow"].update({"hold_mid": round(fill * 0.82, 4), "hold_pnl_est": round(-fill * 18 * qty, 2),
                                      "finalized_at": _iso(until + timedelta(seconds=20)), "late_by_s": 20})
        entry = {
            "id": str(uuid.UUID(int=rng.getrandbits(128))), "strategy": strategy, "signal_ticker": tkr, "signal_direction": direction,
            "signal_bar_time": bar, "option_symbol": opt, "option_strike": float(opt[-8:]) / 1000, "option_expiration": f"{ts:%Y-%m-%d}",
            "option_type": direction, "underlying_price": round(rng.uniform(20, 700), 2), "side": "buy", "role": "entry", "qty": qty,
            "alpaca_order_id": eo["id"], "alpaca_status": eo["status"], "fill_price": fill if filled else None,
            "notional": round(fill * qty * 100, 2) if filled else None, "submitted_at": _iso(ts),
            "filled_at": _iso(ts + timedelta(seconds=4)) if filled else None, "paper": paper, "raw": raw, "created_at": _iso(ts),
        }
        orders.append(entry)
        if state in ("closed_hold", "closed_stop", "tracking"):
            xts = ts + timedelta(minutes=held)
            xfill = round(fill * (0.8 if state != "closed_hold" else rng.uniform(0.85, 1.3)), 2)
            xo = _alpaca_order(rng, opt, "sell", qty, "filled", xts, xfill, "market")
            xraw = {"exit_reason": "hold" if state == "closed_hold" else "stop_loss", **xo, "quote_at_submit": _quote(rng, xfill, xts)}
            if state != "closed_hold":
                xraw.update({"stop_basis": "option_quote", "entry_fill": fill, "loss_pct": 20.4, "mid_at_stop": xfill})
            orders.append({**{k: entry[k] for k in ("strategy", "signal_ticker", "signal_direction", "signal_bar_time", "option_symbol",
                                                       "option_strike", "option_expiration", "option_type", "underlying_price", "qty", "paper")},
                           "id": str(uuid.UUID(int=rng.getrandbits(128))), "side": "sell", "role": "exit", "alpaca_order_id": xo["id"],
                           "alpaca_status": "filled", "fill_price": xfill, "notional": round(xfill * qty * 100, 2),
                           "submitted_at": _iso(xts), "filled_at": _iso(xts + timedelta(seconds=3)), "raw": xraw, "created_at": _iso(xts)})

    def add_signal(ts, tkr, direction, strategy, scored=True):
        px = round(rng.uniform(20, 700), 2)
        fav = [round(rng.uniform(-0.6, 0.7), 4) for _ in range(6)]
        meta = {"inside_ntz": rng.random() < 0.3, "window": "open_drive", "outcome_rule": "hold15_spread_fee", "fee_cost_pct": 0.001}
        if strategy != "purgatory":
            meta["plan"] = {"stop": round(px * 0.995, 2), "target": round(px * 1.01, 2), "exit": "target", "exit_at": _iso(ts + timedelta(minutes=22)),
                            "net_pct": round(rng.uniform(-0.5, 0.9), 4), "r_multiple": round(rng.uniform(-1, 2), 2), "scored_at": _iso(ts + timedelta(hours=7))}
        row = {"id": str(uuid.UUID(int=rng.getrandbits(128))), "strategy": strategy, "ticker": tkr, "signal": direction,
               "bar_time": _iso(ts.replace(second=0, microsecond=0)), "entry_price": px, "ema5": px * 1.001, "ema9": px * 0.999, "ema30": px * 0.995,
               "vwap": px * 0.998, "meta": meta, "alerted_at": _iso(ts + timedelta(seconds=40)), "slack_sent": False,
               "created_at": _iso(ts + timedelta(seconds=41))}
        for i, h in enumerate((5, 10, 15, 20, 25, 30)):
            row[f"favorable_{h}m"] = fav[i] if scored else None
        row.update({"outcome": (rng.choice(["win", "loss", "loss", "flat"]) if scored else None),
                    "scored_from": "alerted_at" if scored else None, "entry_exec_price": px if scored else None,
                    "entry_slippage_pct": 0.01 if scored else None, "spread_cost_pct": 0.05 if scored else None})
        signals.append(row)

    for d in days:
        is_today = d.date() == now.date()
        recent = (now.date() - d.date()).days <= 75
        n_fill, n_cancel, n_sig = (12, 7, 64) if recent else (20, 0, 64)
        opens = d.replace(hour=14, minute=35, second=0, microsecond=0)          # 09:35 ET in UTC (EST)
        span = int((now - opens).total_seconds() // 60) - 40 if is_today else 380
        if span <= 0:
            continue
        frac = span / 380 if is_today else 1.0
        for _ in range(max(1, round(n_sig * frac))):
            ts = opens + timedelta(minutes=rng.uniform(0, span), seconds=rng.randint(0, 50))
            add_signal(ts, rng.choice(TICKERS), rng.choice(["call", "put"]), rng.choice(STRATS))
        for _ in range(round(n_fill * frac)):
            ts = opens + timedelta(minutes=rng.uniform(0, span), seconds=rng.randint(0, 50))
            add_trade(ts, rng.choice(TICKERS), rng.choice(["call", "put"]), "purgatory",
                      "closed_stop" if rng.random() < 0.45 else "closed_hold")
        for _ in range(round(n_cancel * frac) if entry_mode == "limit_mid" else 0):
            ts = opens + timedelta(minutes=rng.uniform(0, span), seconds=rng.randint(0, 50))
            add_trade(ts, rng.choice(TICKERS), rng.choice(["call", "put"]), "purgatory", "cancelled")

    # the live moment: two open positions, one just stopped (shadow + hold study running),
    # one cancelled 5 min ago (hold study running), two signals not yet 35 min old, one waiting for bars
    add_trade(now - timedelta(minutes=4, seconds=20), "AAPL", "call", "purgatory", "open")
    add_trade(now - timedelta(minutes=9, seconds=10), "QQQ", "put", "purgatory", "open")
    add_trade(now - timedelta(minutes=11), "MSTR", "put", "purgatory", "tracking")
    add_trade(now - timedelta(minutes=5), "TSLA", "call", "purgatory", "cancelled")
    add_signal(now - timedelta(minutes=5), "AAPL", "call", "purgatory", scored=False)
    add_signal(now - timedelta(minutes=10), "QQQ", "put", "purgatory", scored=False)
    add_signal(now - timedelta(minutes=37), "NOK", "call", "purgatory", scored=False)
    orders.sort(key=lambda r: r["submitted_at"])
    signals.sort(key=lambda r: r["bar_time"])

    summaries = []
    for d in days[-110:]:
        if d.date() == now.date():
            continue
        summaries.append({"date": f"{d:%Y-%m-%d}", "posted_at": _iso(d.replace(hour=21, minute=5)), "total_signals": 64, "wins": 20, "losses": 30,
                          "flats": 14, "pending": 0, "win_rate_pct": 31.2, "slack_posted": True, "strategy": "all",
                          "per_strategy": {s: {"n": 8, "wins": 3, "losses": 4, "flats": 1, "wr": 37.5} for s in set(STRATS)},
                          "by_ticker": {t: {"n": 4, "wins": 1} for t in TICKERS}, "ai_analysis": "x" * 2400, "ai_posted_at": _iso(d.replace(hour=21, minute=6))})
    swing = []
    for w in range(9):
        ts = (now - timedelta(days=now.weekday())).replace(hour=14, minute=35, second=17) - timedelta(weeks=8 - w)   # Mondays 09:35 ET
        swing.append({"id": _sid(), "ts": _iso(ts), "week_key": f"{ts:%Y-%m-%d}", "symbol": "*", "side": "rebalance", "qty": 0,
                      "reason": "target=AAPL,MSFT,AMZN", "raw": {"ranked": [{"symbol": t, "mom": 0.1, "ok": True} for t in TICKERS]}})
        for s in ("AAPL", "MSFT", "AMZN"):
            o = _alpaca_order(rng, s, "buy", 5, "filled", ts, 300.0, "market")
            swing.append({"id": _sid(), "ts": _iso(ts), "week_key": f"{ts:%Y-%m-%d}", "symbol": s, "side": "buy", "qty": 5,
                          "est_price": 300.0, "fill_price": 300.1, "reason": "entered target", "alpaca_order_id": o["id"], "alpaca_status": "filled", "raw": {"order": o}})
    pead = []
    for d in days[-33:]:
        ts = d.replace(hour=14, minute=35, second=7)
        if ts > now:
            continue
        pead.append({"id": _sid(), "ts": _iso(ts), "session_key": f"{d:%Y-%m-%d}", "symbol": "*", "side": "scan", "qty": 0,
                     "reason": "0 candidates, 0 placed, 1 open", "parent_id": None,
                     "raw": {"candidates": [], "source": "fmp", "slots": 4,
                             "events": [{"symbol": t, "report": f"{d:%Y-%m-%d}", "report_ts": _iso(ts), "reaction": f"{d:%Y-%m-%d}", "z": 0.4, "r": 0.01,
                                         "skip": "reaction session is not the last completed session"} for t in TICKERS[:6]]}})
    o = _alpaca_order(rng, "TGT", "buy", 12, "filled", now - timedelta(days=20), 167.0, "market")
    pead.append({"id": _sid(), "ts": _iso(now - timedelta(days=5)), "session_key": f"{now - timedelta(days=5):%Y-%m-%d}", "symbol": "NKE",
                 "side": "buy", "qty": 20, "est_price": 98.0, "fill_price": 98.4, "reason": "z>=2.0 reaction", "z": 2.3,
                 "exit_session": f"{now + timedelta(days=9):%Y-%m-%d}", "parent_id": None, "alpaca_order_id": o["id"], "alpaca_status": "filled", "raw": {"order": o}})
    pead.sort(key=lambda r: r["ts"])
    preds = []
    for d in days[-60:]:
        for t in ("SPY", "QQQ", "IWM", "DIA", "AAPL", "MSFT", "NVDA", "TSLA"):
            done = (now.date() - d.date()).days > 9
            preds.append({"id": _sid(), "source": "bullseye", "ticker": t, "as_of_date": f"{d:%Y-%m-%d}",
                          "target_date": f"{d + timedelta(days=7):%Y-%m-%d}", "horizon_bdays": 5, "forecast": {"class": "buy", "pct": 1.2, "probs": [0.2, 0.3, 0.5]},
                          "meta": {"model": "v3", "features": 41}, "created_at": _iso(d), "realized_pct": 0.8 if done else None,
                          "realized_class": "buy" if done else None, "correct": True if done else None, "scored_at": _iso(d + timedelta(days=8)) if done else None})
    return {
        "purgatory_orders": orders, "purgatory_signals": signals, "purgatory_daily_summaries": summaries,
        "swing_trades": swing, "pead_trades": pead, "daily_predictions": preds,
        "purgatory_watchlist": [{"ticker": t} for t in TICKERS],
        "search_history": [{"ticker": t, "count": 3, "last_period": "6mo", "last_searched": _iso(now), "first_searched": _iso(now)} for t in TICKERS],
        "app_state": [], "bets": [],
    }
