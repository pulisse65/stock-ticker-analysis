"""Measure how many Supabase requests and response bytes Ticker Tracker makes.

    .venv/bin/python analysis/egress/measure_egress.py [--root PATH] [--json OUT]

Runs main.py (from --root, default this checkout) against fake_supabase with
synth.py data, the broker mocked and the clock driven by time-machine:

  day        one simulated market day, 09:30-17:00 ET, one scan pass a minute
             (450 passes), 64 signals, 19 paper entries (12 fill, 7 cancel at
             the limit TTL), 5 stops, 7 hold exits, the daily retro at 16:05.
  dashboard  one cold load of the Alerts tab and of the Trading tab, then the
             60-second poll of each for 10 minutes.

--dump OUT (day scenario) also records the end state: every table row, every
broker call in order, and the dashboard's JSON every 30 minutes. Run it on
two checkouts (--root) and diff the files: a read-efficiency change must
produce the same file. (The dashboard probes add reads, so take the byte
figures from a run without --dump.)

Nothing here talks to Supabase, Alpaca, Slack or any network. Sizes are the
compact-JSON response bodies PostgREST would send, plus a per-request header
allowance; `gz` is the same body zlib-compressed, as a floor if the gateway
compresses. Requires: pip install time-machine (dev only)."""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import sys
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--root", default=str(HERE.parents[1]))
ap.add_argument("--json", default="")
ap.add_argument("--scenario", default="day,dashboard")
ap.add_argument("--entry", default="limit_mid", choices=["limit_mid", "market"])
ap.add_argument("--top", type=int, default=22)
ap.add_argument("--dump", default="", help="with --scenario day: write the final tables, every broker call and "
                                           "half-hourly dashboard responses as JSON, to diff two checkouts")
args = ap.parse_args()

for k in ("SUPABASE_URL", "SUPABASE_KEY", "SLACK_WEBHOOK_URL", "FMP_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
    os.environ.pop(k, None)
# Mirrors production on 2026-12-27: paper trading on with limit entries and
# broker stops, swing + PEAD books on, a live pair configured (live keys
# present, breaker halted) — which makes _live_trading_enabled() true, and
# that is what triggers the circuit-breaker re-read after every fill/close.
# The keys are the literal string "sim"; every broker call is mocked.
os.environ.update(ALPACA_API_KEY="sim", ALPACA_API_SECRET="sim", ALPACA_TRADING_ENABLED="1", ENTRY_ORDER_TYPE=args.entry,
                  ALPACA_LIVE_API_KEY="sim", ALPACA_LIVE_API_SECRET="sim", LIVE_TRADING_PAIRS="purgatory:AAPL:call@09:45-11:30",
                  PEAD_ENABLED="1", SWING_ENABLED="1", SCAN_ASYNC="0")
sys.path.insert(0, str(HERE))
sys.path.insert(0, args.root)
os.chdir(args.root)

import time_machine  # noqa: E402
import fake_supabase  # noqa: E402
import synth  # noqa: E402

UTC = timezone.utc
DAY = datetime(2026, 12, 22, tzinfo=UTC)                 # a Tuesday; ET = UTC-5
T_OPEN = DAY.replace(hour=14, minute=30)                 # 09:30 ET
N_PASSES = 450                                           # 09:30 -> 17:00 ET, one a minute
HDR = fake_supabase.HEADER_OVERHEAD_B


def summarize(calls, label):
    by = collections.defaultdict(lambda: [0, 0, 0, 0])
    for c in calls:
        k = (c["site"], c["table"], c["op"], c["cols"])
        by[k][0] += 1; by[k][1] += c["bytes"]; by[k][2] += c["gz"]; by[k][3] += c["rows"]
    tot_n = sum(v[0] for v in by.values()); tot_b = sum(v[1] for v in by.values()); tot_gz = sum(v[2] for v in by.values())
    print(f"\n=== {label}: {tot_n:,} requests · body {tot_b/1e6:,.1f} MB · gz {tot_gz/1e6:,.1f} MB · with headers {(tot_b + tot_n*HDR)/1e6:,.1f} MB")
    print(f"{'call site':40s} {'table':20s} {'op':6s} {'req':>6s} {'rows/req':>8s} {'KB/req':>8s} {'MB':>8s} {'%':>5s}  select")
    for k, v in sorted(by.items(), key=lambda kv: -kv[1][1])[: args.top]:
        print(f"{k[0][:40]:40s} {k[1][:20]:20s} {k[2]:6s} {v[0]:6d} {v[3]/v[0]:8.1f} {v[1]/v[0]/1e3:8.1f} {v[1]/1e6:8.2f} {100*v[1]/max(1,tot_b):5.1f}  {k[3][:44]}")
    return {"requests": tot_n, "bytes": tot_b, "gz": tot_gz,
            "sites": [{"site": k[0], "table": k[1], "op": k[2], "cols": k[3], "requests": v[0], "bytes": v[1], "gz": v[2], "rows": v[3]}
                      for k, v in sorted(by.items(), key=lambda kv: -kv[1][1])]}


def install_mocks(main, fake, world):
    """Broker, market data, Slack and network off; behaviour scripted by `world`."""
    main._supabase_client = fake
    main._purgatory_watchlist = set(synth.TICKERS)
    main._check_purgatory_signal = lambda *a, **k: None
    main._STRATEGY_DETECTORS_1MIN = {}
    main._fetch_alpaca_bars = lambda *a, **k: {}
    main._post_slack_text = lambda *a, **k: True
    main._send_slack_alert = lambda *a, **k: False
    main._latest_underlying_closes = lambda *a, **k: {}
    main._alpaca_list_positions = lambda *a, **k: []
    main._ai_analyze_daily_summary = lambda *a, **k: None
    main._slack_enabled = lambda: True
    main._swing_weekly_bars = lambda *a, **k: {}                 # no market data: ranked table is empty, the ledger read still happens
    main._swing_benchmarks = lambda *a, **k: {}
    main._swing_holdings = lambda *a, **k: {}
    main._post_daily_retro_to_slack = lambda *a, **k: True
    main._post_weekly_retro_to_slack = lambda *a, **k: True
    main._paper_direction_allowed = lambda *a, **k: True
    main._notify_live_halt_once = lambda *a, **k: None
    main._live_direction_allowed = lambda *a, **k: False
    main._run_shadow_sampler_async = lambda: bool(main._sample_shadow_paths()) or True

    def blocked(*a, **k):
        raise RuntimeError("network blocked in simulation")

    class _R:
        def __init__(self, body): self._b = body; self.status_code = 200; self.text = ""
        def raise_for_status(self): pass
        def json(self): return self._b

    def fake_get(url, *a, params=None, **k):
        if "/stocks/bars" in url and params:                     # outcome scorer: flat 1-min tape
            start = datetime.fromisoformat(params["start"]); end = min(datetime.fromisoformat(params["end"]), datetime.now(UTC))
            bars = {}
            for s in params["symbols"].split(","):
                t, out = start.replace(second=0, microsecond=0), []
                while t <= end:
                    out.append({"t": t.isoformat().replace("+00:00", "Z"),
                                "c": 100.0 + (zlib.crc32(f"{s}{t.minute}".encode()) % 40) / 100})   # stable across runs
                    t += timedelta(minutes=1)
                bars[s] = out
            return _R({"bars": bars})
        raise RuntimeError("network blocked in simulation")

    main.requests.get = fake_get
    main.requests.post = blocked
    main.requests.delete = blocked
    main.yf.download = blocked
    main.yf.Ticker = blocked

    def now():
        return datetime.now(UTC)

    def order(sym, side, status, fill=None):
        oid = str(uuid.UUID(int=world["rng"].getrandbits(128)))
        o = synth._alpaca_order(world["rng"], sym, side, 1, status, now(), fill, "market")
        o["id"] = oid
        world["orders"][oid] = {"sym": sym, "side": side, "at": now(), "status": status, "kind": "close" if side == "sell" else "entry"}
        return o

    def submit_entry(sym, qty, side, *a, **k):
        o = order(sym, "buy", "accepted")
        world["orders"][o["id"]]["kind"] = "entry"
        return o

    def get_order(oid, paper=True):
        w = world["orders"].get(oid)
        if not w:
            return None
        plan = world["plan"].get(w["sym"], {})
        if w["status"] in ("canceled",):
            return {"id": oid, "status": "canceled", "filled_qty": "0", "filled_avg_price": None}
        if w["kind"] == "entry":
            if plan.get("fate") == "fill" and now() >= w["at"] + timedelta(seconds=5):
                w["status"] = "filled"
                return {"id": oid, "status": "filled", "filled_qty": "1", "filled_avg_price": f"{plan['fill']:.2f}", "filled_at": (w["at"] + timedelta(seconds=5)).isoformat()}
            return {"id": oid, "status": "accepted", "filled_qty": "0", "filled_avg_price": None}
        if w["kind"] == "stop":
            return {"id": oid, "status": "accepted", "filled_qty": "0", "filled_avg_price": None}
        w["status"] = "filled"                                    # close orders fill at once
        return {"id": oid, "status": "filled", "filled_qty": "1", "filled_avg_price": f"{price(w['sym']):.2f}", "filled_at": w["at"].isoformat()}

    def price(sym):
        plan = world["plan"].get(sym)
        if not plan:
            return 3.0
        return plan["fill"] * (0.78 if plan.get("stop_at") and now() >= plan["stop_at"] else 1.0)

    def latest_quote(sym):
        p = price(sym)
        return {"ap": round(p * 1.015, 2), "bp": round(p * 0.985, 2)}

    def snapshot(sym):
        p = price(sym)
        return {"bid": round(p * 0.985, 2), "ask": round(p * 1.015, 2), "mid": round(p, 4), "spread_pct": 3.0, "at": main._now_iso()}

    def cancel(oid, paper=True):
        if oid in world["orders"]:
            world["orders"][oid]["status"] = "canceled"
        return True

    def stop_order(sym, qty, stop_px, paper=True):
        o = order(sym, "sell", "accepted")
        world["orders"][o["id"]]["kind"] = "stop"
        return o

    def logged(name, fn):
        def wrapper(*a, **k):
            world.setdefault("log", []).append([main._now_iso(), name, [str(x) for x in a], {kk: str(v) for kk, v in sorted(k.items())}])
            return fn(*a, **k)
        return wrapper

    main._alpaca_submit_limit_order = logged("submit_limit", submit_entry)
    main._alpaca_submit_market_order = logged("submit_market", submit_entry)
    main._alpaca_get_order = logged("get_order", get_order)
    main._alpaca_cancel_order = logged("cancel_order", cancel)
    main._alpaca_get_option_latest_quote = logged("latest_quote", latest_quote)
    main._quote_snapshot = logged("quote_snapshot", snapshot)
    main._alpaca_close_position = logged("close_position", lambda sym, paper=True, qty=None: order(sym, "sell", "accepted"))
    main._alpaca_submit_stop_order = logged("submit_stop", stop_order)
    main._post_slack_text = logged("slack", lambda *a, **k: True)
    main._select_option_contract = lambda und, spot, direction: world["next_contract"]


PROBE_URLS = ["/purgatory/status", "/purgatory/signals?limit=50", "/purgatory/stats?days=30",
              "/purgatory/leaderboard?days=30&min_n=10", "/purgatory/pnl", "/purgatory/pnl?account=live",
              "/purgatory/orders?date=2026-12-22", "/purgatory/summaries?days=14", "/purgatory/swing", "/purgatory/pead"]


def fresh_process(main):
    """Forget everything a new process would not know (the modules are
    imported once, the scenarios each stand for a cold start)."""
    main._WIDGET_CACHE.clear()
    for name, val in (("_muted_strategies_cache", (0.0, {})), ("_disabled_pairs_cache", (0.0, set())), ("_live_halt_cache", (0.0, {})),
                      ("_swing_week_done_mem", None), ("_pead_entry_done_mem", None),
                      ("_pead_exit_done_mem", None), ("_pead_overdue_done_mem", None)):
        if hasattr(main, name):
            setattr(main, name, val)
    if hasattr(main, "_orders_mirror_reset"):
        main._orders_mirror_reset()


def run_day():
    rng = random.Random(11)
    world = {"rng": rng, "orders": {}, "plan": {}, "next_contract": None, "log": []}
    probes = []
    with time_machine.travel(T_OPEN - timedelta(minutes=1), tick=False) as tm:
        import main
        fake = fake_supabase.FakeSupabase(synth.build(T_OPEN - timedelta(minutes=1), entry_mode=args.entry))
        install_mocks(main, fake, world)
        fresh_process(main)
        client = None
        if args.dump:
            from fastapi.testclient import TestClient
            client = TestClient(main.app, raise_server_exceptions=False)
        # the day's script: 64 signals, 19 of them traded (12 fill -> 5 stop + 7 hold, 7 never fill)
        minutes = sorted(rng.sample(range(6, 385), 64))
        fates = ["stop"] * 5 + ["hold"] * 7 + ["cancel"] * 7 + [None] * 45
        if args.entry == "market":
            fates = ["stop"] * 5 + ["hold"] * 7 + [None] * 52
        rng.shuffle(fates)
        script = dict(zip(minutes, fates))
        n_signals = n_entries = 0
        for i in range(N_PASSES):
            t = T_OPEN + timedelta(minutes=i, seconds=1)
            tm.move_to(t)
            fake.rec.phase = "scan"
            if i in script:
                fate = script[i]
                tkr, direction = rng.choice(synth.TICKERS), rng.choice(["call", "put"])
                strategy = "purgatory" if fate else rng.choice(synth.STRATS)
                sig = {"strategy": strategy, "ticker": tkr, "signal": direction, "price": round(rng.uniform(20, 700), 2),
                       "bar_time": t.replace(second=0, microsecond=0).isoformat(), "ema5": 1.0, "ema9": 1.0, "ema30": 1.0, "vwap": 1.0,
                       "meta": {"inside_ntz": False, "window": "open_drive"}, "alerted_at": main._now_iso(), "slack_sent": False}
                if strategy == "orb_ntz":
                    sig["meta"].update({"stop": sig["price"] * 0.99, "targets": [sig["price"] * 1.02]})
                fake.rec.phase = "signal"
                main._get_disabled_pairs()                                   # _passes_common_strategy_filters
                main._recent_stats_for_ticker_direction(tkr, direction, n=10, strategy=strategy)
                if fate:
                    opt = f"{tkr}261222{'C' if direction == 'call' else 'P'}{rng.randint(50, 700) * 1000:08d}"
                    fill = round(rng.uniform(1.2, 4.8), 2)
                    world["plan"][opt] = {"fate": "fill" if fate in ("stop", "hold") else "cancel", "fill": fill,
                                          "stop_at": t + timedelta(minutes=rng.randint(3, 11)) if fate == "stop" else None}
                    world["next_contract"] = {"symbol": opt, "strike_price": "100", "expiration_date": "2026-12-22"}
                    main._maybe_place_trade_for_signal(sig)
                    n_entries += 1
                main._persist_signal(sig)
                n_signals += 1
                fake.rec.phase = "scan"
            main._run_scan_pass()
            if client is not None and i % 30 == 17:
                fake.rec.phase = "probe"
                for u in PROBE_URLS:
                    r = client.get(u)
                    probes.append([t.isoformat(), u, r.status_code, r.json() if r.status_code == 200 else r.text[:200]])
        calls = list(fake.rec.calls)
        if args.dump:
            state = {"tables": {name: rows for name, rows in sorted(fake.tables.items())},
                     "broker_calls": world["log"], "dashboard": probes}
            text = json.dumps(state, indent=1, sort_keys=True, default=str)
            Path(args.dump).write_text(text)
            import hashlib
            print(f"end state: {sum(len(r) for r in fake.tables.values()):,} rows, {len(world['log']):,} broker calls, "
                  f"{len(probes)} dashboard responses -> {args.dump} sha256 {hashlib.sha256(text.encode()).hexdigest()[:16]}")
        orders = fake.tables["purgatory_orders"]
        today = [o for o in orders if o["submitted_at"] >= T_OPEN.isoformat()]
        ex = collections.Counter((o["raw"] or {}).get("exit_reason") for o in today if o["role"] == "exit")
        st = collections.Counter(o["alpaca_status"] for o in today if o["role"] == "entry")
        print(f"day simulated: {N_PASSES} passes, {n_signals} signals, {n_entries} entries -> entry status {dict(st)}, exits {dict(ex)}")
        return calls


def run_dashboard():
    now = DAY.replace(hour=15, minute=45, second=30)            # 10:45 ET
    world = {"rng": random.Random(5), "orders": {}, "plan": {}, "next_contract": None}
    with time_machine.travel(now, tick=False) as tm:
        import main
        from fastapi.testclient import TestClient
        fake = fake_supabase.FakeSupabase(synth.build(now, entry_mode=args.entry))
        install_mocks(main, fake, world)
        fresh_process(main)
        client = TestClient(main.app, raise_server_exceptions=False)
        today = "2026-12-22"
        tabs = {
            "alerts": ["/purgatory/status", "/purgatory/watchlist", "/purgatory/signals?limit=50", "/purgatory/stats?days=30",
                       "/purgatory/leaderboard?days=30&min_n=10"],
            "trading": ["/purgatory/status", "/purgatory/pnl", f"/purgatory/orders?date={today}", "/purgatory/summaries?days=14",
                        "/purgatory/stop-study?days=30", "/purgatory/swing", "/purgatory/pead"],
        }
        out = {}
        for tab, urls in tabs.items():
            fresh_process(main)                       # each tab measured as the first thing a cold process serves
            for phase, n in (("cold", 1), ("poll10", 10)):
                fake.rec.reset(); fake.rec.phase = f"{tab}-{phase}"
                for i in range(n):
                    if phase != "cold":
                        tm.shift(timedelta(seconds=60))
                    for u in urls:
                        r = client.get(u)
                        if r.status_code != 200:
                            print("  !", u, r.status_code, r.text[:120])
                out[f"{tab}-{phase}"] = list(fake.rec.calls)
        return out


result = {"root": args.root, "entry": args.entry}
if "day" in args.scenario:
    calls = run_day()
    result["day"] = summarize(calls, "ONE MARKET DAY (450 scan passes)")
    scan = [c for c in calls if c["phase"] == "scan"]; sig = [c for c in calls if c["phase"] == "signal"]
    print(f"\nper scan pass: {len(scan)/N_PASSES:.1f} requests, {sum(c['bytes'] for c in scan)/N_PASSES/1e3:.1f} KB body"
          f" · per signal: {len(sig)/64:.1f} requests, {sum(c['bytes'] for c in sig)/64/1e3:.1f} KB")
    d = result["day"]
    result["day"].update(per_scan_requests=round(len(scan) / N_PASSES, 2), per_scan_kb=round(sum(c["bytes"] for c in scan) / N_PASSES / 1e3, 2))
    for label, b in (("body", d["bytes"]), ("body + headers", d["bytes"] + d["requests"] * HDR), ("gz + headers", d["gz"] + d["requests"] * HDR)):
        print(f"  month (22 market days), {label:15s}: {22 * b / 1e9:6.2f} GB")
if "dashboard" in args.scenario:
    for k, calls in run_dashboard().items():
        result[k] = summarize(calls, f"DASHBOARD {k}")
if args.json:
    Path(args.json).write_text(json.dumps(result, indent=1))
