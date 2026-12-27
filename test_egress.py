"""Supabase read-efficiency changes (2026-12-27): every narrowed read must
return what the old read returned, and every failure must fall the same way.

Runs against analysis/egress/fake_supabase.py, an in-memory PostgREST
stand-in that applies the filters and records the bytes each request would
have sent back. The `_ref_*` helpers are the reads as they were before the
change, kept here as the reference to compare against.

    .venv/bin/python test_egress.py
"""
from __future__ import annotations

import copy
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("OPENROUTER_API_KEY", "x")
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "analysis" / "egress"))

import main  # noqa: E402
from fake_supabase import FakeSupabase  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

main._DASH_CACHE_TTL_S = 0
UTC = timezone.utc
NOW = datetime.now(UTC).replace(microsecond=0)
passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def iso(dt):
    return dt.isoformat()


def body_bytes(fake, pred=lambda c: True):
    return sum(c["bytes"] for c in fake.rec.calls if pred(c))


HEAVY_RAW = {"id": "alpaca-order", "status": "filled", "legs": None, "quote_at_submit": {"bid": 1.0, "ask": 1.1, "mid": 1.05},
             "entry_order_type": "limit_mid", "limit_price": 1.05,
             "quote_path": [{"t": iso(NOW - timedelta(minutes=m)), "mid": 1.0 + m / 100} for m in range(40)]}
_seq = [0]


def order_row(role="entry", minutes_ago=40.0, status="filled", ticker="AAPL", direction="call", strategy="purgatory",
              paper=True, raw=None, bar=None, fill=1.5, opt="AAPL261224C00250000", **extra):
    _seq[0] += 1
    ts = NOW - timedelta(minutes=minutes_ago)
    return {"id": f"row-{_seq[0]:05d}", "strategy": strategy, "signal_ticker": ticker, "signal_direction": direction,
            "signal_bar_time": bar or f"bar-{_seq[0]:05d}", "option_symbol": opt, "option_strike": 250, "option_expiration": "2026-12-24",
            "option_type": direction, "underlying_price": 250.0, "side": "buy" if role == "entry" else "sell", "role": role,
            "qty": 1, "alpaca_order_id": f"ord-{_seq[0]:05d}", "alpaca_status": status, "fill_price": fill, "notional": 150.0,
            "submitted_at": iso(ts), "filled_at": iso(ts), "paper": paper,
            "raw": copy.deepcopy(HEAVY_RAW if raw is None else raw), "created_at": iso(ts), **extra}


def use(tables):
    fake = FakeSupabase(copy.deepcopy(tables))
    main._supabase_client = fake
    return fake


_saved = {k: getattr(main, k) for k in ("_supabase_client", "_alpaca_enabled", "_quote_snapshot", "_alpaca_get_order", "datetime",
                                        "_ORDERS_MIRROR_MAX_AGE_S", "EXTERNAL_SIGNAL_TOKEN", "requests", "PEAD_ENABLED",
                                        "_pead_entries_async", "_pead_run_exits", "_post_slack_text")}
main._alpaca_enabled = lambda: True

# ============================================================ writes: return=minimal
print("WRITES:")
fake = use({"purgatory_orders": [order_row()]})
row = fake.tables["purgatory_orders"][0]
main._save_entry_raw(dict(row), {"a": 1})
main._append_quote_sample(dict(row, raw={}), {"mid": 1.2, "at": iso(NOW)})
main._persist_order_row(order_row(role="exit"))
writes = [c for c in fake.rec.calls if c["op"] != "select"]
check("raw updates and order inserts ask for return=minimal (no row echoed back)",
      len(writes) == 3 and all(c["cols"] == "minimal" and c["rows"] == 0 and c["bytes"] == 2 for c in writes), str(writes))
check("the writes still landed", fake.tables["purgatory_orders"][0]["raw"].get("quote_path") == [{"t": iso(NOW), "mid": 1.2}]
      and len(fake.tables["purgatory_orders"]) == 2)


class _OldQ:
    """A client from before `returning=` existed."""
    def __init__(self, log): self.log = log
    def update(self, payload): self.log.append(("update", payload)); return self
    def insert(self, payload): self.log.append(("insert", payload)); return self
    def eq(self, *a): return self
    def execute(self):
        class R: data = []
        return R()


class _OldSB:
    def __init__(self): self.log = []
    def table(self, name): return _OldQ(self.log)


main._supabase_client = _OldSB()
main._sb_write("purgatory_orders", "update", {"raw": {"k": 1}}).eq("id", 1).execute()
check("_sb_write falls back to the plain call on a client without `returning`",
      main._supabase_client.log == [("update", {"raw": {"k": 1}})], str(main._supabase_client.log))

# ============================================================ open entries for the sweeps
print("OPEN ENTRIES:")


def _ref_open_entries(min_age_minutes):
    """_fetch_open_entries_for_sweep as it was before 2026-12-27 (select * of every recent entry)."""
    sb = main._supabase_client
    now = datetime.now(UTC)
    cutoff = (now - timedelta(minutes=min_age_minutes)).isoformat()
    since = (now - timedelta(days=main._SWEEP_LOOKBACK_DAYS)).isoformat()
    entries = main._page_all(lambda: (sb.table(main._PURGATORY_ORDERS_TABLE).select("*").eq("role", "entry")
                                      .gte("submitted_at", since).lt("submitted_at", cutoff).order("submitted_at", desc=False)))
    if not entries:
        return []
    exit_rows = main._page_all(lambda: (sb.table(main._PURGATORY_ORDERS_TABLE)
                                        .select("strategy,signal_ticker,signal_direction,signal_bar_time,paper")
                                        .eq("role", "exit").gte("submitted_at", since).order("submitted_at", desc=False)))
    closed = {(r.get("strategy") or "purgatory", r["signal_ticker"], r["signal_direction"], r["signal_bar_time"],
               bool(r.get("paper", True))) for r in exit_rows}
    return [e for e in entries if not main._is_terminal_entry(e)
            and (e.get("strategy") or "purgatory", e["signal_ticker"], e["signal_direction"], e["signal_bar_time"],
                 bool(e.get("paper", True))) not in closed]


rows = [
    order_row(minutes_ago=41, bar="b-open"),                                      # open
    order_row(minutes_ago=50, bar="b-closed"), order_row(role="exit", minutes_ago=35, bar="b-closed"),
    order_row(minutes_ago=45, status="canceled", bar="b-term"),                   # cancelled limit entry: never open
    order_row(minutes_ago=44, status="expired", bar="b-term2"),
    order_row(minutes_ago=43, bar="b-two-legs", paper=True), order_row(minutes_ago=43, bar="b-two-legs", paper=False),
    order_row(role="exit", minutes_ago=20, bar="b-two-legs", paper=True),         # paper leg closed, live leg still open
    order_row(minutes_ago=60 * 24 * 4, bar="b-dead"),                             # older than the lookback: dead, not open
    order_row(minutes_ago=39, status=None, bar="b-nullstatus"),                   # status never reconciled: still open
    order_row(minutes_ago=38, strategy=None, bar="b-nullstrat"), order_row(role="exit", minutes_ago=30, strategy="purgatory", bar="b-nullstrat"),
    order_row(minutes_ago=5, bar="b-young"),                                      # younger than min_age=30
    order_row(minutes_ago=60 * 30, bar="b-yesterday"),                            # open since yesterday
]
rows += [order_row(minutes_ago=100 + i, bar=f"b-many-{i}", ticker=f"T{i}") for i in range(120)]    # > 2 id chunks
rows += [order_row(role="exit", minutes_ago=90 + i, bar=f"b-many-{i}", ticker=f"T{i}") for i in range(0, 120, 3)]
for min_age in (0, 30):
    fake = use({"purgatory_orders": rows}); want = _ref_open_entries(min_age); old_bytes = body_bytes(fake)
    fake = use({"purgatory_orders": rows}); got = main._fetch_open_entries_for_sweep(min_age)
    check(f"min_age={min_age}: same open entries, same full rows, same order as the select(*) read ({len(want)} open)",
          got == want and len(want) > 80, f"{len(got)} vs {len(want)}")
    slim = [c for c in fake.rec.calls if c["cols"].startswith("id,strategy")]
    byid = [c for c in fake.rec.calls if c["cols"] == "*"]
    check(f"min_age={min_age}: the list read carries no raw; full rows come by id in chunks of <= {main._SB_ID_CHUNK}",
          len(slim) == 1 and "raw" not in main._OPEN_ENTRY_KEY_COLS and all(c["rows"] <= main._SB_ID_CHUNK for c in byid)
          and sum(c["rows"] for c in byid) == len(want), str([(c["cols"], c["rows"]) for c in fake.rec.calls]))
open_few = rows[:14]
typical = list(open_few)
for i in range(20):                                                               # a normal day's closed trades
    typical += [order_row(minutes_ago=200 + 7 * i, bar=f"b-done-{i}"), order_row(role="exit", minutes_ago=185 + 7 * i, bar=f"b-done-{i}")]
fake = use({"purgatory_orders": typical}); want = _ref_open_entries(0); old_bytes = body_bytes(fake)
fake = use({"purgatory_orders": typical}); got = main._fetch_open_entries_for_sweep(0); new_bytes = body_bytes(fake)
check("typical case (5 open of 30 recent entries): same rows for under a third of the bytes", got == want and len(want) == 5 and new_bytes < old_bytes / 3,
      f"{new_bytes} vs {old_bytes}, {len(want)} open")
fake = use({"purgatory_orders": [order_row(minutes_ago=50, bar="x"), order_row(role="exit", minutes_ago=35, bar="x")]})
check("nothing open -> [] and no by-id read at all", main._fetch_open_entries_for_sweep(0) == [] and len(fake.rec.calls) == 2)
check("no entries -> [] after one read", (use({"purgatory_orders": []}), main._fetch_open_entries_for_sweep(0))[1] == [] and len(main._supabase_client.rec.calls) == 1)

fake = use({"purgatory_orders": open_few})
victim = next(r for r in fake.tables["purgatory_orders"] if r["signal_bar_time"] == "b-open")


def _cancel_between_reads(q):
    if q.op == "select" and q.cols == "*":
        victim["alpaca_status"] = "canceled"


fake.hooks.append(_cancel_between_reads)
got = main._fetch_open_entries_for_sweep(0)
check("an entry cancelled between the list read and the row read is not returned as open",
      victim["id"] not in [e["id"] for e in got] and len(got) == 4, str([e["signal_bar_time"] for e in got]))

fake = use({"purgatory_orders": open_few})


def _fail_by_id(q):
    if q.op == "select" and q.cols == "*":
        raise RuntimeError("Read timed out")


fake.hooks.append(_fail_by_id)
check("if the row read AND the full read both fail -> [] (the sweeps do nothing this pass), like a failed read always did",
      main._fetch_open_entries_for_sweep(0) == [])
fake = use({"purgatory_orders": open_few}); want = _ref_open_entries(0); fake.rec.reset(); star = []


def _fail_first_star(q):
    if q.op == "select" and q.cols == "*":
        star.append(1)
        if len(star) == 1:
            raise RuntimeError("414 Request-URI Too Large")


fake.hooks.append(_fail_first_star)
got = main._fetch_open_entries_for_sweep(0)
check("if only the by-id read fails, the old full read answers instead: same open entries, same order",
      got == want and len(want) == 5 and len(star) == 2, f"{len(got)} vs {len(want)}, star reads {len(star)}")
main._supabase_client = None
check("no Supabase -> []", main._fetch_open_entries_for_sweep(0) == [])

# ============================================================ shadow / hold-study sampler
print("SAMPLER:")
FROZEN = NOW


class _FrozenDT(datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN if tz is not None else FROZEN.replace(tzinfo=None)


fut, past = iso(NOW + timedelta(minutes=10)), iso(NOW - timedelta(seconds=40))
blk = lambda until, done=False, **k: {"until": until, "started_at": iso(NOW - timedelta(minutes=5)), "entry_fill": 1.5, "samples": [], "done": done, **k}
tracked = [
    order_row(minutes_ago=30, bar="s-none", raw={"quote_path": [{"mid": 1}]}),
    order_row(minutes_ago=31, bar="s-shadow-live", raw={"shadow": blk(fut), "quote_path": [{"mid": 1}] * 30}),
    order_row(minutes_ago=32, bar="s-shadow-due", raw={"shadow": blk(past)}, opt="MSFT261224C00500000"),
    order_row(minutes_ago=33, bar="s-hs-live", raw={"shadow": blk(past, done=True, hold_mid=1.1), "hold_study": blk(fut)}),
    order_row(minutes_ago=34, bar="s-both-done", raw={"shadow": blk(past, done=True), "hold_study": blk(past, done=True)}),
    order_row(minutes_ago=35, bar="s-no-done-key", raw={"hold_study": {"until": fut, "samples": [{"mid": 1.0}]}}),
    order_row(minutes_ago=36, bar="s-not-a-dict", raw={"shadow": "weird", "hold_study": 7}),
    order_row(minutes_ago=37, bar="s-no-symbol", raw={"hold_study": blk(fut)}, opt=None),
    order_row(minutes_ago=60 * 24 * 3, bar="s-too-old", raw={"hold_study": blk(fut)}),
    order_row(role="exit", minutes_ago=20, bar="s-exit-row", raw={"shadow": blk(fut)}),
    order_row(minutes_ago=38, bar="s-no-quote", raw={"hold_study": blk(fut)}, opt="NOQUOTE"),
    order_row(minutes_ago=39, bar="s-both-live", raw={"shadow": blk(fut), "hold_study": blk(past)}, fill=None),
    order_row(minutes_ago=40, bar="s-done-null", raw={"shadow": {"until": fut, "samples": [], "done": None}}),
]
tracked += [order_row(minutes_ago=50 + i, bar=f"s-idle-{i}") for i in range(25)]      # ordinary closed entries, heavy raw
quoted = []


def _snap(opt):
    quoted.append(opt)
    return None if opt == "NOQUOTE" else {"mid": 1.25, "bid": 1.2, "ask": 1.3, "at": iso(NOW)}


main._quote_snapshot = _snap
main.datetime = _FrozenDT
results = {}
for label, slim in (("legacy", False), ("slim", True)):
    fake = use({"purgatory_orders": tracked}); quoted.clear()
    main._tracked_flags_ok = slim
    n = main._sample_shadow_paths()
    results[label] = {"n": n, "table": copy.deepcopy(fake.tables["purgatory_orders"]), "quoted": list(quoted),
                      "bytes": body_bytes(fake), "calls": list(fake.rec.calls)}
main._tracked_flags_ok = True
check("flag read + by-id read leaves every row exactly as the full read did",
      results["slim"]["table"] == results["legacy"]["table"] and results["slim"]["n"] == results["legacy"]["n"] == 6,
      f"n {results['slim']['n']} vs {results['legacy']['n']}")
check("same contracts quoted, in the same order", results["slim"]["quoted"] == results["legacy"]["quoted"] and len(quoted) >= 3, str(results["slim"]["quoted"]))
by_bar = {r["signal_bar_time"]: r for r in results["slim"]["table"]}
check("active blocks sampled; due ones finalized; done / foreign / out-of-window rows untouched",
      len(by_bar["s-shadow-live"]["raw"]["shadow"]["samples"]) == 1 and by_bar["s-shadow-live"]["raw"]["shadow"]["done"] is False
      and by_bar["s-shadow-due"]["raw"]["shadow"]["done"] is True and by_bar["s-shadow-due"]["raw"]["shadow"]["hold_mid"] == 1.25
      and by_bar["s-hs-live"]["raw"]["hold_study"]["samples"][0]["mid"] == 1.25 and by_bar["s-no-done-key"]["raw"]["hold_study"]["samples"][-1]["mid"] == 1.25
      and by_bar["s-done-null"]["raw"]["shadow"]["samples"][0]["mid"] == 1.25
      and by_bar["s-both-live"]["raw"]["hold_study"]["done"] is True and by_bar["s-both-live"]["raw"]["shadow"]["done"] is False
      and by_bar["s-both-done"] == next(r for r in tracked if r["signal_bar_time"] == "s-both-done")
      and by_bar["s-too-old"]["raw"]["hold_study"]["samples"] == [] and by_bar["s-exit-row"]["raw"]["shadow"]["samples"] == []
      and by_bar["s-no-symbol"]["raw"]["hold_study"]["samples"] == [] and by_bar["s-no-quote"]["raw"]["hold_study"]["samples"] == [])
sel = [c for c in results["slim"]["calls"] if c["op"] == "select"]
check("the every-pass read asks for flags only; raw is fetched for the tracked rows alone",
      len(sel) == 2 and "raw->shadow->done" in main._TRACKED_FLAG_COLS and ", raw" not in main._TRACKED_FLAG_COLS
      and sel[1]["rows"] == 7 and results["slim"]["bytes"] < results["legacy"]["bytes"] * 0.5,
      f"{[(c['cols'][:24], c['rows'], c['bytes']) for c in sel]} vs legacy {results['legacy']['bytes']}")
check("sampler writes are return=minimal", all(c["cols"] == "minimal" for c in results["slim"]["calls"] if c["op"] == "update"))

# a block with neither `done` nor `until`: the old loop rewrote the row unchanged; now it is simply not fetched
odd = [order_row(minutes_ago=30, bar="s-odd", raw={"shadow": {"samples": []}})]
out = {}
for label, slim in (("legacy", False), ("slim", True)):
    fake = use({"purgatory_orders": odd}); main._tracked_flags_ok = slim
    out[label] = (main._sample_shadow_paths(), copy.deepcopy(fake.tables["purgatory_orders"]))
main._tracked_flags_ok = True
check("a block with neither done nor until: stored row identical either way (only the no-op rewrite is gone)",
      out["slim"][1] == out["legacy"][1] == odd and out["legacy"][0] == 1 and out["slim"][0] == 0, str((out["slim"][0], out["legacy"][0])))
check("_may_be_tracked: generous on anything unfinished, false only when both blocks are absent or done",
      main._may_be_tracked({"sh_done": False, "sh_until": fut}) and main._may_be_tracked({"hs_done": None, "hs_until": fut})
      and main._may_be_tracked({"sh_done": True, "hs_done": False}) and main._may_be_tracked({"sh_done": 0, "sh_until": None})
      and not main._may_be_tracked({"sh_done": True, "sh_until": fut, "hs_done": True, "hs_until": fut})
      and not main._may_be_tracked({}) and not main._may_be_tracked({"sh_done": None, "sh_until": None, "hs_done": None, "hs_until": None}))

fake = use({"purgatory_orders": tracked}); quoted.clear()


def _reject_flags(q):
    if q.op == "select" and "raw->shadow" in q.cols:
        raise RuntimeError("{'code': 'PGRST100', 'message': '400 Bad Request: failed to parse select parameter'}")


fake.hooks.append(_reject_flags)
n = main._sample_shadow_paths()
check("flag select rejected by PostgREST -> full read for this process, same result",
      main._tracked_flags_ok is False and n == 6 and fake.tables["purgatory_orders"] == results["legacy"]["table"])
n_calls = len(fake.rec.calls); main._sample_shadow_paths()
check("latched: the next pass goes straight to the full read", all("raw->shadow" not in c["cols"] for c in fake.rec.calls[n_calls:]))
main._tracked_flags_ok = True

fake = use({"purgatory_orders": tracked}); quoted.clear(); raw_reads = []


def _fail_tracked_by_id(q):
    if q.op == "select" and q.cols == main._TRACKED_ENTRY_COLS:
        raw_reads.append(1)
        if len(raw_reads) == 1:
            raise RuntimeError("Read timed out")


fake.hooks.append(_fail_tracked_by_id)
n = main._sample_shadow_paths()
check("if only the by-id read fails, the sampler uses the old full read: same rows written, slim path kept",
      n == 6 and fake.tables["purgatory_orders"] == results["legacy"]["table"] and main._tracked_flags_ok is True and len(raw_reads) == 2)

fake = use({"purgatory_orders": tracked})


def _timeout_flags(q):
    if q.op == "select":
        raise RuntimeError("HTTPSConnectionPool: Read timed out (read timeout=30)")


fake.hooks.append(_timeout_flags)
check("a timeout skips the pass (0 rows, nothing written) and does NOT latch the slim path off",
      main._sample_shadow_paths() == 0 and main._tracked_flags_ok is True and fake.tables["purgatory_orders"] == tracked)
main.datetime = _saved["datetime"]

# ============================================================ fill reconcile
print("RECONCILE:")


def _ref_reconcile(hours_back=6):
    """_reconcile_open_order_fills as it was before 2026-12-27 (raw in the list read)."""
    sb = main._supabase_client
    cutoff = (datetime.now(UTC) - timedelta(hours=hours_back)).isoformat()
    rows_ = sb.table(main._PURGATORY_ORDERS_TABLE).select("id,alpaca_order_id,alpaca_status,qty,raw,paper").gte("submitted_at", cutoff).execute().data or []
    updates = 0
    for row_ in rows_:
        if (row_.get("alpaca_status") or "").lower() == "filled" or main._is_terminal_entry(row_):
            continue
        order_id = row_.get("alpaca_order_id")
        if not order_id:
            continue
        remote = main._alpaca_get_order(order_id, paper=bool(row_.get("paper", True)))
        if not remote:
            continue
        fill_price = main._safe_float(remote.get("filled_avg_price"))
        qty = row_.get("qty") or 1
        notional = (fill_price * qty * 100) if fill_price is not None else None
        prior_raw = row_.get("raw") if isinstance(row_.get("raw"), dict) else {}
        sb.table(main._PURGATORY_ORDERS_TABLE).update({"alpaca_status": remote.get("status"), "fill_price": fill_price, "notional": notional,
                                                       "filled_at": remote.get("filled_at"), "raw": {**prior_raw, **remote}}).eq("id", row_["id"]).execute()
        updates += 1
    return updates


recon = [
    order_row(minutes_ago=10, bar="r-filled"),
    order_row(minutes_ago=11, status="canceled", bar="r-cancelled"),
    order_row(minutes_ago=3, status="accepted", fill=None, bar="r-entry", raw={"id": "x", "status": "accepted", "quote_at_submit": {"mid": 1.05},
                                                                               "entry_order_type": "limit_mid", "quote_path": [{"mid": 1}] * 20}),
    order_row(role="exit", minutes_ago=2, status="accepted", fill=None, bar="r-exit", raw={"exit_reason": "stop_loss", "stop_basis": "option_bid",
                                                                                         "quote_at_submit": {"mid": 0.9}, "status": "accepted"}),
    order_row(minutes_ago=4, status="pending_new", fill=None, bar="r-still-working"),
    order_row(minutes_ago=5, status=None, fill=None, bar="r-null-status", raw=None),
    order_row(minutes_ago=6, status="accepted", fill=None, bar="r-no-order-id", alpaca_order_id=None),
    order_row(minutes_ago=7, status="accepted", fill=None, bar="r-broker-silent"),
    order_row(minutes_ago=60 * 7, status="accepted", fill=None, bar="r-too-old"),
    order_row(minutes_ago=8, status="accepted", fill=None, bar="r-raw-null", raw={}),
]
recon[-1]["raw"] = None
asked = []


def _get_order(oid, paper=True):
    asked.append((oid, paper))
    bar = next(r["signal_bar_time"] for r in recon if r["alpaca_order_id"] == oid)
    if bar == "r-broker-silent":
        return None
    if bar == "r-still-working":
        return {"id": oid, "status": "pending_new", "filled_avg_price": None, "filled_at": None}
    return {"id": oid, "status": "filled", "filled_avg_price": "1.37", "filled_at": iso(NOW), "legs": None}


main._alpaca_get_order = _get_order
fake = use({"purgatory_orders": recon}); asked.clear(); want_n = _ref_reconcile(); want_tbl = copy.deepcopy(fake.tables["purgatory_orders"]); want_asked = list(asked)
old_bytes = body_bytes(fake)
fake = use({"purgatory_orders": recon}); asked.clear(); rev0 = main._TABLE_REV["orders"]; got_n = main._reconcile_open_order_fills()
check("same rows updated to the same values, same broker lookups in the same order",
      got_n == want_n == 5 and fake.tables["purgatory_orders"] == want_tbl and asked == want_asked, f"{got_n} vs {want_n}")
ex = next(r for r in fake.tables["purgatory_orders"] if r["signal_bar_time"] == "r-exit")
en = next(r for r in fake.tables["purgatory_orders"] if r["signal_bar_time"] == "r-entry")
check("our raw annotations survive the merge (exit_reason, stop_basis, quote_at_submit, quote_path)",
      ex["raw"]["exit_reason"] == "stop_loss" and ex["raw"]["stop_basis"] == "option_bid" and ex["raw"]["status"] == "filled"
      and en["raw"]["quote_at_submit"] == {"mid": 1.05} and len(en["raw"]["quote_path"]) == 20 and en["fill_price"] == 1.37 and en["notional"] == 137.0)
lst = fake.rec.calls[0]
check("the list read has no raw; raw is read one row at a time, only for rows being written; writes are minimal",
      lst["cols"] == "id,alpaca_order_id,alpaca_status,qty,paper" and [c["rows"] for c in fake.rec.calls if c["cols"] == "raw"] == [1] * 5
      and all(c["cols"] == "minimal" for c in fake.rec.calls if c["op"] == "update") and body_bytes(fake) < old_bytes, f"{body_bytes(fake)} vs {old_bytes}")
check("each recorded fill bumps the orders revision (drops the cached P&L views)", main._TABLE_REV["orders"] == rev0 + 5)

fake = use({"purgatory_orders": recon})
target = next(r for r in fake.tables["purgatory_orders"] if r["signal_bar_time"] == "r-exit")


def _fail_one_raw(q):
    if q.op == "select" and q.cols == "raw" and any(True for _ in [0]) and getattr(q, "_egress_id", None) == target["id"]:
        raise RuntimeError("Read timed out")


_orig_eq = type(fake.table("x")).eq


def _eq_spy(self, col, val):
    if col == "id":
        self._egress_id = val
    return _orig_eq(self, col, val)


type(fake.table("x")).eq = _eq_spy
fake.hooks.append(_fail_one_raw)
n = main._reconcile_open_order_fills()
check("raw read fails for one row -> its raw comes from one old-style list read instead; fill recorded, annotations intact",
      n == 5 and fake.tables["purgatory_orders"] == want_tbl and target["raw"]["exit_reason"] == "stop_loss"
      and sum(1 for c in fake.rec.calls if c["cols"] == "id,raw") == 1, str(n))

fake = use({"purgatory_orders": recon})
target = next(r for r in fake.tables["purgatory_orders"] if r["signal_bar_time"] == "r-exit")
fake.hooks.append(_fail_one_raw)
fake.hooks.append(lambda q: (_ for _ in ()).throw(RuntimeError("Read timed out")) if q.op == "select" and q.cols == "id,raw" else None)
n = main._reconcile_open_order_fills()
check("both reads fail -> that row is left for the next pass, never written without its prior raw; the others are recorded",
      n == 4 and target["alpaca_status"] == "accepted" and target["raw"]["exit_reason"] == "stop_loss" and target["fill_price"] is None)
fake.hooks.clear()
n = main._reconcile_open_order_fills()
check("the next pass picks the skipped row up", target["alpaca_status"] == "filled" and target["raw"]["exit_reason"] == "stop_loss" and n >= 1)

fake = use({"purgatory_orders": recon})
gone = next(r for r in fake.tables["purgatory_orders"] if r["signal_bar_time"] == "r-entry")


def _delete_before_raw(q):
    if q.op == "select" and q.cols == "raw" and getattr(q, "_egress_id", None) == gone["id"]:
        fake.tables["purgatory_orders"] = [r for r in fake.tables["purgatory_orders"] if r["id"] != gone["id"]]


fake.hooks.append(_delete_before_raw)
check("a row deleted between the list read and the write is skipped, not re-created",
      main._reconcile_open_order_fills() == 4 and all(r["id"] != gone["id"] for r in fake.tables["purgatory_orders"]))
type(fake.table("x")).eq = _orig_eq

# ============================================================ all-orders mirror
print("ORDERS MIRROR:")
rng = random.Random(3)
hist = []
for d in range(70, 0, -1):
    for k in range(rng.randint(14, 30)):
        mins = d * 1440 - 600 - k * 13 - rng.random()
        acct = rng.random() > 0.08
        bar = f"m-{d}-{k}"
        st = rng.choice(["filled"] * 8 + ["canceled", None])
        hist.append(order_row(minutes_ago=mins, bar=bar, ticker=rng.choice(["AAPL", "MSFT", "TSLA"]), paper=acct, status=st, fill=round(rng.uniform(1, 5), 2)))
        if st == "filled" and rng.random() > 0.1:
            reason = rng.choice(["hold", "stop_loss"])
            hist.append(order_row(role="exit", minutes_ago=mins - 15, bar=bar, ticker=hist[-1]["signal_ticker"], paper=acct,
                                  fill=round(rng.uniform(1, 5), 2), raw={"exit_reason": reason, "stop_basis": "mid" if reason == "stop_loss" else None,
                                                                        "quote_at_submit": {"bid": 1, "ask": 1.1, "mid": 1.05}, "status": "filled"}))
for r in hist[:400:7]:
    r["submitted_at"] = hist[0]["submitted_at"]            # ties on the sort key
today = [order_row(minutes_ago=m, bar=f"m-today-{m}") for m in (300, 200, 100)]
today += [order_row(role="exit", minutes_ago=m - 16, bar=f"m-today-{m}", raw={"exit_reason": "hold", "status": "filled"}) for m in (300, 200)]


def plain():
    return main._slim_order_rows(None, None)


def strip_ts(x):
    return {k: v for k, v in x.items() if k != "ts"}


main._ORDERS_MIRROR_MAX_AGE_S = 43200
main._slim_orders_ok = True
main._orders_mirror_reset()
fake = use({"purgatory_orders": hist + today})
n_all = len(fake.tables["purgatory_orders"])
want = plain(); fake.rec.reset()
got = main._fetch_all_order_rows(); first_rows = sum(c["rows"] for c in fake.rec.calls)
check(f"first call: the same {n_all} rows in the same order as one unbounded read (ties included)", got == want and len(want) == n_all > 2000, f"{len(got)} vs {len(want)}")
check("first call reads every row exactly once (old part paged, then the fresh part)", first_rows == n_all and len(fake.rec.calls) >= 4)
fake.rec.reset(); got2 = main._fetch_all_order_rows(); again_rows = sum(c["rows"] for c in fake.rec.calls); again_bytes = body_bytes(fake)
fresh_n = sum(1 for r in fake.tables["purgatory_orders"] if r["submitted_at"] >= main._orders_mirror["split"])
check("second call: identical result from one small read of the recent rows only",
      got2 == want and again_rows == fresh_n < n_all * 0.1 and len(fake.rec.calls) == 1, f"{again_rows} rows re-read of {n_all}")
for r in got2[:50] + got2[-3:]:
    r["qty"] = 999; r["raw"]["tampered"] = True; r.pop("fill_price", None)
check("callers get their own dicts: editing a returned row does not poison later calls", main._fetch_all_order_rows() == want)

fake.table("purgatory_orders").insert(order_row(minutes_ago=0, status="accepted", fill=None, bar="m-new")).execute()
newest = today[2]["id"]
fake.table("purgatory_orders").update({"alpaca_status": "filled", "fill_price": 9.99}).eq("id", newest).execute()
fake.table("purgatory_orders").insert(order_row(role="exit", minutes_ago=0, bar="m-today-100", fill=2.5, raw={"exit_reason": "stop_loss", "stop_basis": "mid"})).execute()
check("new rows and changes to recent rows show up on the next call", main._fetch_all_order_rows() == plain() and len(plain()) == n_all + 2)
at_split = order_row(bar="m-at-split"); at_split["submitted_at"] = main._orders_mirror["split"]
fake.tables["purgatory_orders"].append(at_split)
check("a row stamped exactly at the split belongs to the fresh part (no gap, no duplicate)", main._fetch_all_order_rows() == plain())

main._live_halt_cache = (0.0, {})
on_halt = strip_ts(main._live_halt_status(force=True)); on_pnl = strip_ts(main._pnl_payload(None)); on_live = strip_ts(main._pnl_payload("live"))
main._ORDERS_MIRROR_MAX_AGE_S = 0
fake.rec.reset(); off_rows = main._fetch_all_order_rows(); off_n = sum(c["rows"] for c in fake.rec.calls)
off_halt = strip_ts(main._live_halt_status(force=True)); off_pnl = strip_ts(main._pnl_payload(None)); off_live = strip_ts(main._pnl_payload("live"))
check("ORDERS_MIRROR_MAX_AGE_S=0 switches the mirror off (whole table read each call)", off_rows == plain() and off_n == len(off_rows))
check("live circuit breaker and P&L payloads are identical with the mirror on and off",
      on_halt == off_halt and on_pnl == off_pnl and on_live == off_live and on_pnl["total_trades"] > 500 and on_halt["n_trades"] > 10,
      f"{on_halt.get('n_trades')} live trades, {on_pnl.get('total_trades')} total")
main._ORDERS_MIRROR_MAX_AGE_S = 43200

old_victim = next(r for r in fake.tables["purgatory_orders"] if r["submitted_at"] < main._orders_mirror["split"] and r["role"] == "exit")
fake.tables["purgatory_orders"].remove(old_victim)
stale = main._fetch_all_order_rows()
main._orders_mirror["loaded_at"] -= main._ORDERS_MIRROR_MAX_AGE_S + 5
fake.rec.reset(); refreshed = main._fetch_all_order_rows(); reread = sum(c["rows"] for c in fake.rec.calls)
check("the kept part is re-read once it is older than the max age (a manual edit to an old row is picked up then)",
      len(stale) == len(plain()) + 1 and refreshed == plain() and reread == len(refreshed), f"{reread} rows re-read for {len(refreshed)}")

# the admin prune deletes old rows: it must drop the mirror
dup_key = dict(bar="m-dup", ticker="AAPL")
fake.tables["purgatory_orders"] += [order_row(minutes_ago=6 * 1440, **dup_key),
                                    order_row(role="exit", minutes_ago=6 * 1440 - 15, raw={"exit_reason": "hold"}, **dup_key),
                                    order_row(role="exit", minutes_ago=6 * 1440 - 19, status="no_position", fill=None, raw={"exit_reason": "hold"}, **dup_key),
                                    order_row(role="exit", minutes_ago=6 * 1440 - 23, status="no_position", fill=None, raw={"exit_reason": "hold"}, **dup_key)]
main._orders_mirror_reset(); before = main._fetch_all_order_rows()
main.EXTERNAL_SIGNAL_TOKEN = "t0k"
resp = TestClient(main.app).post("/purgatory/admin/prune-synthetic-exits?days=30&dry_run=0", headers={"X-Signal-Token": "t0k"})
after = main._fetch_all_order_rows()
check("admin prune of old duplicate exits: the next read no longer has them",
      resp.status_code == 200 and resp.json().get("deleted") == 2 and after == plain() and len(after) == len(before) - 2, str(resp.json()))
main.EXTERNAL_SIGNAL_TOKEN = _saved["EXTERNAL_SIGNAL_TOKEN"]

main._orders_mirror_reset(); fake.rec.reset()


def _timeout_first(q):
    if q.op == "select" and not fake.rec.calls:
        raise RuntimeError("HTTPSConnectionPool: Read timed out (read timeout=30)")


fake.hooks.append(_timeout_first)
try:
    main._fetch_all_order_rows(); raised = False
except RuntimeError:
    raised = True
check("a timeout while loading propagates, keeps the slim path, and leaves the mirror empty for a clean retry",
      raised and main._slim_orders_ok is True and main._orders_mirror["split"] is None and main._orders_mirror["old"] == [])
fake.hooks.clear()
check("...and the retry is complete", main._fetch_all_order_rows() == plain())


def _timeout_fresh(q):
    if q.op == "select":
        raise RuntimeError("Read timed out")


fake.hooks.append(_timeout_fresh); kept = len(main._orders_mirror["old"])
try:
    main._fetch_all_order_rows(); raised = False
except RuntimeError:
    raised = True
fake.hooks.clear()
check("a failed fresh read raises (callers keep their stale-on-error handling) and the kept part survives",
      raised and len(main._orders_mirror["old"]) == kept > 0 and main._fetch_all_order_rows() == plain())


def _reject_slim(q):
    if q.op == "select" and "raw->quote_at_submit" in q.cols:
        raise RuntimeError("400 Bad Request: column raw->x does not exist (42703)")


fake.hooks.append(_reject_slim)
legacy_rows = main._fetch_all_order_rows()
check("slim select rejected -> select(*) fallback latches and the mirror is dropped",
      main._slim_orders_ok is False and main._orders_mirror["split"] is None and len(legacy_rows) == len(fake.tables["purgatory_orders"])
      and "quote_path" in (legacy_rows[0].get("raw") or {}))
fake.hooks.clear(); main._slim_orders_ok = True; main._orders_mirror_reset()
bounded = main._fetch_all_order_rows(iso(NOW - timedelta(days=1)), None)
day_ago = iso(NOW - timedelta(days=1))
check("bounded reads never touch the mirror",
      main._orders_mirror["split"] is None and 0 < len(bounded) == sum(1 for r in fake.tables["purgatory_orders"] if r["submitted_at"] >= day_ago) < 200,
      str(len(bounded)))
main._ORDERS_MIRROR_MAX_AGE_S = _saved["_ORDERS_MIRROR_MAX_AGE_S"]

# ============================================================ kill gate
print("KILL GATE:")
sig_rows = []


def sig(strategy, outcome, f15, days_ago, meta=None, scored_from="alerted_at", ticker="AAPL"):
    _seq[0] += 1
    t = NOW - timedelta(days=days_ago, minutes=_seq[0] % 300)
    return {"id": f"sig-{_seq[0]}", "strategy": strategy, "ticker": ticker, "signal": "call", "bar_time": iso(t), "alerted_at": iso(t),
            "entry_price": 100.0, "outcome": outcome, "favorable_15m": f15, "favorable_30m": f15, "scored_from": scored_from,
            "meta": meta, "ema5": 1.0, "ema9": 1.0, "ema30": 1.0, "vwap": 1.0, "slack_sent": True}


_saved_sets = (main.STRATEGIES_TRADING, main.STRATEGIES_NEVER_MUTE)
main.STRATEGIES_TRADING, main.STRATEGIES_NEVER_MUTE = {"purgatory"}, set()      # so the plan-scored strategy is subject to the gate
signals_only = sorted(set(main._ALL_STRATEGIES) - set(main.STRATEGIES_TRADING) - set(main.STRATEGIES_NEVER_MUTE) - set(main._PLAN_SCORED_STRATEGIES))
plan_strat = sorted(main._PLAN_SCORED_STRATEGIES)[0]
bad, fine = signals_only[0], signals_only[1]
N = main.STRATEGY_MUTE_MIN_N
for i in range(N + 10):
    sig_rows.append(sig(bad, "win" if i % 5 == 0 else "loss", -0.3, i % 25, meta={"note": "x" * 120, "window": "open"}))
    sig_rows.append(sig(fine, "win" if i % 5 else "loss", 0.6, i % 25, meta=None))
    sig_rows.append(sig(plan_strat, "loss", -0.4, i % 25, meta={"stop": 99.0, "targets": [102.0], "inside_ntz": False,
                                                              "plan": {"outcome": "win" if i % 3 else "loss", "net_pct": 0.35 if i % 3 else -0.5,
                                                                       "exit_reason": "target", "pct": 0.4, "scored_at": iso(NOW)}}))
sig_rows += [sig(plan_strat, "loss", -0.4, 3, meta={"stop": 99.0}), sig(plan_strat, "win", 0.4, 3, meta={"plan": "pending"}),
             sig(plan_strat, "win", 0.4, 3, meta=None), sig(bad, "loss", -0.2, 45), sig(bad, None, None, 1),
             sig(bad, "loss", -0.9, 2, scored_from="bar_time")]
gate = {}
for label, ok in (("legacy", False), ("slim", True)):
    fake = use({"purgatory_signals": sig_rows}); main._kill_gate_plan_select_ok = ok; main._muted_strategies_cache = (0.0, {})
    gate[label] = (main._get_muted_strategies(), body_bytes(fake), fake.rec.calls[0]["cols"], fake.rec.calls[0]["rows"])
main._kill_gate_plan_select_ok = True
check(f"same verdicts from meta->plan as from the whole meta ({bad} muted on +15m, {plan_strat} judged on its own plans, {fine} not muted)",
      gate["slim"][0] == gate["legacy"][0] and bad in gate["slim"][0] and fine not in gate["slim"][0]
      and plan_strat not in gate["slim"][0] and gate["slim"][3] == gate["legacy"][3], str(gate["slim"][0]))
check("the projection drops the rest of meta (fewer bytes for the same rows)",
      "plan:meta->plan" in gate["slim"][2] and gate["slim"][1] < gate["legacy"][1], f"{gate['slim'][1]} vs {gate['legacy'][1]}")
plan_bad = [dict(r, meta=dict(r["meta"], plan=dict(r["meta"]["plan"], outcome="loss", net_pct=-0.6)))
            if r["strategy"] == plan_strat and isinstance(r.get("meta"), dict) and isinstance(r["meta"].get("plan"), dict) else r for r in sig_rows]
gate2 = {}
for label, ok in (("legacy", False), ("slim", True)):
    fake = use({"purgatory_signals": plan_bad}); main._kill_gate_plan_select_ok = ok; main._muted_strategies_cache = (0.0, {})
    gate2[label] = main._get_muted_strategies()
main._kill_gate_plan_select_ok = True
check("a plan-scored strategy with losing plans is muted identically (scoring == 'plan', same n / win rate / net)",
      gate2["slim"] == gate2["legacy"] and gate2["slim"].get(plan_strat, {}).get("scoring") == "plan", str(gate2["slim"].get(plan_strat)))
fake = use({"purgatory_signals": sig_rows}); main._muted_strategies_cache = (0.0, {})


def _reject_plan(q):
    if q.op == "select" and "meta->plan" in q.cols:
        raise RuntimeError("400 Bad Request: could not parse select")


fake.hooks.append(_reject_plan)
check("projection rejected -> full meta select, same verdicts, latched",
      main._get_muted_strategies() == gate["legacy"][0] and main._kill_gate_plan_select_ok is False)
main._kill_gate_plan_select_ok = True
fake = use({"purgatory_signals": sig_rows}); main._muted_strategies_cache = (0.0, {})
fake.hooks.append(lambda q: (_ for _ in ()).throw(RuntimeError("Read timed out")))
check("a failed read still means 'nothing muted' for this cache window, as before, without latching",
      main._get_muted_strategies() == {} and main._kill_gate_plan_select_ok is True)
main._muted_strategies_cache = (0.0, {})
main.STRATEGIES_TRADING, main.STRATEGIES_NEVER_MUTE = _saved_sets

# ============================================================ swing / PEAD markers
print("MARKERS:")
wk = main._swing_week_key()
ledger = [{"id": f"sw{i}", "ts": iso(NOW - timedelta(days=7 * i)), "week_key": f"old-{i}", "symbol": "*", "side": "rebalance", "qty": 0,
           "raw": {"ranked": ["A"] * 40}} for i in range(1, 9)]
ledger += [{"id": "swb", "ts": iso(NOW), "week_key": wk, "symbol": "NVDA", "side": "buy", "qty": 3, "raw": {"order": {"x": "y" * 500}}}]
fake = use({"swing_trades": ledger}); main._swing_week_done_mem = None
check("swing: buys logged this week but no marker -> not done (one tiny marker read, not the ledger)",
      main._swing_rebalanced_this_week() is False and main._swing_week_done_mem is None
      and len(fake.rec.calls) == 1 and fake.rec.calls[0]["cols"] == "week_key" and fake.rec.calls[0]["bytes"] < 10)
fake.tables["swing_trades"].append({"id": "swm", "ts": iso(NOW), "week_key": wk, "symbol": "*", "side": "rebalance", "qty": 0, "raw": {}})
fake.rec.reset()
check("swing: marker present -> done, and remembered", main._swing_rebalanced_this_week() is True and main._swing_week_done_mem == wk and len(fake.rec.calls) == 1)
fake.rec.reset()
check("swing: no further reads this week once seen", main._swing_rebalanced_this_week() is True and fake.rec.calls == [])
main._swing_week_done_mem = None
check("swing: same answer as scanning the full ledger", main._swing_rebalanced_this_week(main._swing_rows()) is True
      and main._swing_rebalanced_this_week([r for r in main._swing_rows() if r["id"] != "swm"]) is False)
fake.hooks.append(lambda q: (_ for _ in ()).throw(RuntimeError("Read timed out")))
main._swing_week_done_mem = None
check("swing: unreadable marker -> None (unknown; the hook skips, never rebalances blind)", main._swing_rebalanced_this_week() is None)
main._supabase_client = None
check("swing: no Supabase -> None", main._swing_rebalanced_this_week() is None)

key = "2026-12-22"
pead = [{"id": f"p{i}", "ts": iso(NOW), "session_key": f"2026-12-{10 + i}", "symbol": "*", "side": "scan", "qty": 0, "raw": {"events": ["e"] * 60}} for i in range(8)]
pead += [{"id": "pb", "ts": iso(NOW), "session_key": key, "symbol": "TGT", "side": "buy", "qty": 2, "exit_session": "2027-01-05", "raw": {}}]
fake = use({"pead_trades": pead}); main._pead_entry_done_mem = None
check("pead: a buy row alone is not the session's scan marker", main._pead_scan_marker_exists(key) is False and main._pead_entry_done_mem is None
      and fake.rec.calls[0]["cols"] == "session_key" and fake.rec.calls[0]["bytes"] < 10)
check("pead: agrees with the full-ledger rule", main._pead_entered_today(main._pead_rows(), key) is False)
fake.tables["pead_trades"].append({"id": "pm", "ts": iso(NOW), "session_key": key, "symbol": "*", "side": "scan", "qty": 0, "raw": {}})
fake.rec.reset()
check("pead: marker present -> True, remembered, no second read",
      main._pead_scan_marker_exists(key) is True and main._pead_entry_done_mem == key and main._pead_scan_marker_exists(key) is True and len(fake.rec.calls) == 1)
main._pead_entry_done_mem = None
check("pead: agrees with the full-ledger rule when present", main._pead_entered_today(main._pead_rows(), key) is True)

import pandas as pd  # noqa: E402
started = []
main.PEAD_ENABLED = True
main._pead_entries_async = lambda: started.append(1) or True
main._pead_run_exits = lambda **k: {"placed": [], "due": []}
main._post_slack_text = lambda *a, **k: True
ten = pd.Timestamp("2026-12-22 10:00", tz="America/New_York")
for name in ("_pead_entry_done_mem", "_pead_exit_done_mem", "_pead_overdue_done_mem"):
    setattr(main, name, None)
fake.rec.reset(); main._maybe_run_pead(now=ten)
check("pead hook: marker exists -> no entry pass started, and the ledger is not read for the entry check",
      started == [] and [c["cols"] for c in fake.rec.calls if c["table"] == "pead_trades"] == ["session_key"], str(fake.rec.calls))
fake.tables["pead_trades"] = [r for r in fake.tables["pead_trades"] if r["id"] != "pm"]
for name in ("_pead_entry_done_mem", "_pead_exit_done_mem", "_pead_overdue_done_mem"):
    setattr(main, name, None)
main._maybe_run_pead(now=ten)
check("pead hook: no marker -> the entry pass starts", started == [1])
for name in ("_pead_entry_done_mem", "_pead_exit_done_mem", "_pead_overdue_done_mem"):
    setattr(main, name, None)
fake.hooks.append(lambda q: (_ for _ in ()).throw(RuntimeError("Read timed out"))); started.clear()
main._maybe_run_pead(now=ten)
check("pead hook: unreadable marker -> no entries (fail closed)", started == [] and main._pead_entry_done_mem is None)
for name in ("_pead_entry_done_mem", "_pead_exit_done_mem", "_pead_overdue_done_mem"):
    setattr(main, name, None)
main.PEAD_ENABLED, main._pead_entries_async, main._pead_run_exits, main._post_slack_text = (
    _saved["PEAD_ENABLED"], _saved["_pead_entries_async"], _saved["_pead_run_exits"], _saved["_post_slack_text"])

# ============================================================ outcome backfill
print("BACKFILL:")
t0 = (NOW - timedelta(minutes=50)).replace(second=0)
pend = []
for i, (tk, side, meta) in enumerate((("AAPL", "call", {"inside_ntz": False, "window": "open_drive", "stop": 99.5}),
                                      ("MSFT", "put", None), ("TSLA", "call", {"note": "keep me"}))):
    s = sig("purgatory", None, None, 0, meta=meta, ticker=tk)
    s.update(signal=side, bar_time=iso(t0 + timedelta(minutes=i)), alerted_at=iso(t0 + timedelta(minutes=i, seconds=20)), scored_from=None, favorable_30m=None)
    pend.append(s)
fresh_sig = sig("purgatory", None, None, 0); fresh_sig.update(bar_time=iso(NOW - timedelta(minutes=5)), alerted_at=iso(NOW - timedelta(minutes=5)))


class _Resp:
    def __init__(self, body): self._b = body; self.status_code = 200
    def raise_for_status(self): pass
    def json(self): return self._b


class _Req:
    @staticmethod
    def get(url, headers=None, params=None, timeout=None):
        start = datetime.fromisoformat(params["start"]).replace(second=0, microsecond=0)
        bars = {s_: [{"t": iso(start + timedelta(minutes=m)).replace("+00:00", "Z"), "c": 100.0 + m * (0.05 if s_ != "MSFT" else -0.05)}
                     for m in range(0, 45)] for s_ in params["symbols"].split(",")}
        return _Resp({"bars": bars})


main.requests = _Req
fake = use({"purgatory_signals": pend + [fresh_sig]}); rev0 = main._TABLE_REV["signals"]
n = main._backfill_outcomes_for_matured_signals()
tbl = {r["id"]: r for r in fake.tables["purgatory_signals"]}
check("three matured signals scored; the 5-minute-old one left alone", n == 3 and all(tbl[p["id"]]["outcome"] == "win" for p in pend)
      and tbl[fresh_sig["id"]]["outcome"] is None and all(tbl[p["id"]]["favorable_15m"] is not None for p in pend), str([tbl[p["id"]]["outcome"] for p in pend]))
check("meta is merged from the row's current meta, not overwritten",
      tbl[pend[0]["id"]]["meta"] == {"inside_ntz": False, "window": "open_drive", "stop": 99.5, "outcome_rule": main._OUTCOME_RULE, "fee_cost_pct": main.SIGNAL_FEE_COST_PCT}
      and tbl[pend[1]["id"]]["meta"] == {"outcome_rule": main._OUTCOME_RULE, "fee_cost_pct": main.SIGNAL_FEE_COST_PCT}
      and tbl[pend[2]["id"]]["meta"]["note"] == "keep me", str(tbl[pend[0]["id"]]["meta"]))
first = fake.rec.calls[0]
check("the every-pass list read carries neither * nor meta; scoring writes are minimal and bump the signals revision",
      first["cols"].startswith("id, ticker, signal, bar_time, alerted_at, entry_price") and "meta" not in first["cols"]
      and all(c["cols"] == "minimal" for c in fake.rec.calls if c["op"] == "update") and main._TABLE_REV["signals"] >= rev0 + 3)
fake = use({"purgatory_signals": pend})


def _fail_meta(q):
    if q.op == "select" and q.cols == "meta" and getattr(q, "_egress_id", None) == pend[0]["id"]:
        raise RuntimeError("Read timed out")


type(fake.table("x")).eq = _eq_spy
fake.hooks.append(_fail_meta)
n = main._backfill_outcomes_for_matured_signals()
tbl = {r["id"]: r for r in fake.tables["purgatory_signals"]}
check("meta read fails for one signal -> its meta comes from one old-style list read; scored with the meta merged",
      n == 3 and tbl[pend[0]["id"]]["outcome"] == "win" and tbl[pend[0]["id"]]["meta"]["stop"] == 99.5
      and tbl[pend[0]["id"]]["meta"]["outcome_rule"] == main._OUTCOME_RULE and sum(1 for c in fake.rec.calls if c["cols"] == "id, meta") == 1)
fake = use({"purgatory_signals": pend})
fake.hooks.append(_fail_meta)
fake.hooks.append(lambda q: (_ for _ in ()).throw(RuntimeError("Read timed out")) if q.op == "select" and q.cols == "id, meta" else None)
n = main._backfill_outcomes_for_matured_signals()
tbl = {r["id"]: r for r in fake.tables["purgatory_signals"]}
check("both reads fail -> the signal stays unscored with its meta intact (retried next pass); the others are scored",
      n == 2 and tbl[pend[0]["id"]]["outcome"] is None and tbl[pend[0]["id"]]["meta"] == pend[0]["meta"] and tbl[pend[1]["id"]]["outcome"] == "win")
type(fake.table("x")).eq = _orig_eq
main.requests = _saved["requests"]

# ============================================================ revision-stamped dashboard cache
print("DASHBOARD CACHE:")
main._DASH_CACHE_TTL_S = 60
main._WIDGET_CACHE.clear()
calls = []
f = lambda: calls.append(1) or {"n": len(calls)}
a = main._cached_by_rev(("t", "rev"), ("orders",), f); b = main._cached_by_rev(("t", "rev"), ("orders",), f)
check("kept while the table is untouched", a == b == {"n": 1})
main._rows_changed("signals"); c = main._cached_by_rev(("t", "rev"), ("orders",), f)
main._rows_changed("orders"); d = main._cached_by_rev(("t", "rev"), ("orders",), f)
check("a write to another table does not drop it; a write to its own table does", c == {"n": 1} and d == {"n": 2})


def _writes_midway():
    main._rows_changed("orders")
    return {"built": "before the write landed"}


main._cached_by_rev(("t", "mid"), ("orders",), _writes_midway)
check("a write landing while the payload is being built invalidates it", main._cached_by_rev(("t", "mid"), ("orders",), lambda: "rebuilt") == "rebuilt")
e1 = main._cached_by_rev(("t", "empty"), ("orders",), lambda: calls.append(1) or [], keep=bool); n1 = len(calls)
main._cached_by_rev(("t", "empty"), ("orders",), lambda: calls.append(1) or [], keep=bool)
check("an empty / failed read is returned but never kept", e1 == [] and len(calls) == n1 + 1)
try:
    main._cached_by_rev(("t", "boom"), ("orders",), lambda: (_ for _ in ()).throw(RuntimeError("boom")))
except RuntimeError:
    pass
check("an exception is never cached", main._cache_get(("t", "boom")) is None)
check("_dash_ttl: never below the base TTL; 0 when dashboard caching is off",
      main._dash_ttl(900) == 900 and main._dash_ttl(5) == 60 and (setattr(main, "_DASH_CACHE_TTL_S", 0), main._dash_ttl(900))[1] == 0)
n0 = len(calls); main._cached_by_rev(("t", "off"), ("orders",), f); main._cached_by_rev(("t", "off"), ("orders",), f)
check("DASH_CACHE_TTL_S=0 bypasses the revision cache too", len(calls) == n0 + 2)

# endpoints: polled without a write -> no Supabase request; after a write -> fresh
main._DASH_CACHE_TTL_S = 60
main._WIDGET_CACHE.clear(); main._orders_mirror_reset(); main._ORDERS_MIRROR_MAX_AGE_S = 43200; main._slim_orders_ok = True
day = NOW.strftime("%Y-%m-%d")
d_orders = [order_row(minutes_ago=m, bar=f"d-{m}", fill=1.0) for m in (30, 20)]
d_orders += [order_row(role="exit", minutes_ago=m - 16, bar=f"d-{m}", fill=1.4, raw={"exit_reason": "hold", "status": "filled"}) for m in (30, 20)]
d_signals = [sig("purgatory", "win", 0.4, 0) for _ in range(5)]
summ = [{"date": (NOW - timedelta(days=i)).date().isoformat(), "total_signals": 10, "per_strategy": {"purgatory": {"n": 6}, "orb_ntz": {"n": 4}},
         "slack_posted": True} for i in range(1, 6)]
fake = use({"purgatory_orders": d_orders, "purgatory_signals": d_signals, "purgatory_daily_summaries": summ})
client = TestClient(main.app)
r1 = client.get("/purgatory/pnl").json(); n_req = len(fake.rec.calls)
r2 = client.get("/purgatory/pnl").json()
check("/purgatory/pnl: a second poll with nothing written makes no Supabase request", r1 == r2 and len(fake.rec.calls) == n_req and r1["total_trades"] == 2)
main._persist_order_row(order_row(minutes_ago=10, bar="d-new", fill=2.0))
main._persist_order_row(order_row(role="exit", minutes_ago=1, bar="d-new", fill=3.0, raw={"exit_reason": "hold"}))
r3 = client.get("/purgatory/pnl").json()
check("/purgatory/pnl: a newly closed trade shows on the very next poll", r3["total_trades"] == 3 and round(r3["totals"]["all_time"] - r1["totals"]["all_time"], 2) == 100.0)
s1 = client.get("/purgatory/signals?limit=50").json(); n_req = len(fake.rec.calls)
s2 = client.get("/purgatory/signals?limit=50").json()
check("/purgatory/signals: unchanged log is served without a request", s1 == s2 and len(fake.rec.calls) == n_req and len(s1["signals"]) == 5)
main._persist_signal({"strategy": "purgatory", "ticker": "NVDA", "signal": "call", "bar_time": iso(NOW), "price": 1.0, "alerted_at": iso(NOW)})
s3 = client.get("/purgatory/signals?limit=50").json()
check("/purgatory/signals: a new signal shows on the very next poll", len(s3["signals"]) == 6 and s3["signals"][0]["ticker"] == "NVDA")
deep = client.get("/purgatory/signals?limit=1000&offset=2").json(); n_req = len(fake.rec.calls); client.get("/purgatory/signals?limit=1000&offset=2")
check("/purgatory/signals: deep history pages are never cached", len(fake.rec.calls) == n_req + 1 and len(deep["signals"]) == 4)
o1 = client.get(f"/purgatory/orders?date={day}").json(); n_req = len(fake.rec.calls)
o2 = client.get(f"/purgatory/orders?date={day}").json()
check("/purgatory/orders: an unchanged day costs only the reconcile list read per poll",
      {k: v for k, v in o1.items()} == {k: v for k, v in o2.items()} and [c["cols"] for c in fake.rec.calls[n_req:]] == ["id,alpaca_order_id,alpaca_status,qty,paper"])
narrowed = client.get("/purgatory/summaries?days=14&strategy=orb_ntz").json()
full = client.get("/purgatory/summaries?days=14").json()
check("/purgatory/summaries: ?strategy narrowing works on a copy (the kept rows stay whole)",
      all(set(r["per_strategy"]) == {"orb_ntz"} for r in narrowed["summaries"]) and all(set(r["per_strategy"]) == {"purgatory", "orb_ntz"} for r in full["summaries"])
      and len(full["summaries"]) == 5)
n_req = len(fake.rec.calls); client.get("/purgatory/summaries?days=14")
main._save_daily_summary({"date": day, "total_signals": 3, "wins": 1, "losses": 2, "flats": 0, "pending": 0}, slack_posted=True)
after = client.get("/purgatory/summaries?days=14").json()
check("/purgatory/summaries: kept until a summary is written, then re-read", len(fake.rec.calls) >= n_req + 2 and len(after["summaries"]) == 6,
      f"{len(after['summaries'])} rows")
st1 = client.get("/purgatory/status").json(); n_req = len(fake.rec.calls); st2 = client.get("/purgatory/status").json()
check("/purgatory/status: the 30-day strategy counts are not re-counted on every poll",
      not any(c["cols"] == "strategy, outcome" for c in fake.rec.calls[n_req:])
      and st1["strategies"] == st2["strategies"] and next(x for x in st1["strategies"] if x["strategy"] == "purgatory")["signals_30d"] == 5)
main._DASH_CACHE_TTL_S = 0; main._WIDGET_CACHE.clear(); main._orders_mirror_reset()
main._ORDERS_MIRROR_MAX_AGE_S = _saved["_ORDERS_MIRROR_MAX_AGE_S"]

# ============================================================ egress meter
print("METER:")
main._sb_response_hook(object()); main._sb_response_hook(None)
check("the response hook swallows anything it does not understand", True)
rep = main._sb_meter_report()
check("report shape", set(rep) >= {"installed", "requests", "wire_bytes", "body_bytes", "content_encoding", "top", "wire_mb_per_hour"} and isinstance(rep["top"], list))


class _NoSession:
    @property
    def postgrest(self):
        raise RuntimeError("client internals changed")


check("installing on an unfamiliar client just leaves the meter off", main._install_sb_meter(_NoSession()) is False)
hz = TestClient(main.app)
check("/healthz?sb=1 carries the meter; plain /healthz does not", "supabase" in hz.get("/healthz?sb=1").json() and "supabase" not in hz.get("/healthz").json())

for k, v in _saved.items():
    setattr(main, k, v)
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
