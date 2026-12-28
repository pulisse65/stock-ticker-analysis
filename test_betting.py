"""Betting book: storage, upsert idempotency, auth, summary/ROI/filters."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("OPENROUTER_API_KEY", "x")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import betting
import main
from fastapi.testclient import TestClient

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def sample_bet(**overrides):
    row = {
        "recommended": "2026-12-23 23:30",
        "slate": "first",
        "tier": "straight",
        "sport": "NFL",
        "matchup": "Patriots at Jets",
        "start_et": "2026-12-27 13:00",
        "bet": "Patriots ML",
        "bet_type": "moneyline",
        "odds": "+119",
        "stake": 100,
        "result": "pending",
    }
    row.update(overrides)
    return row


class _FakeQuery:
    def __init__(self, store):
        self.store = store
        self._filters = []
        self._order = None
        self._desc = False
        self._limit = None
        self._range = None
        self._payload = None
        self._op = "select"

    def select(self, *a, **k):
        self._op = "select"
        return self

    def upsert(self, rows, on_conflict=None):
        self._op = "upsert"
        self._payload = rows if isinstance(rows, list) else [rows]
        self.store["upserts"].append((self._payload, on_conflict))
        return self

    def eq(self, key, value):
        self._filters.append(("eq", key, value))
        return self

    def in_(self, key, values):
        self._filters.append(("in", key, set(values)))
        return self

    def order(self, key, desc=False):
        self._order = key
        self._desc = desc
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def _match(self, row):
        for kind, key, value in self._filters:
            if kind == "eq" and row.get(key) != value:
                return False
            if kind == "in" and row.get(key) not in value:
                return False
        return True

    def execute(self):
        class R:
            pass

        r = R()
        if self._op == "upsert":
            by_id = {int(row["id"]): row for row in self.store["rows"]}
            for row in self._payload:
                by_id[int(row["id"])] = dict(row)
            self.store["rows"] = list(by_id.values())
            r.data = list(self._payload)
            return r
        rows = [dict(row) for row in self.store["rows"] if self._match(row)]
        if self._order:
            rows.sort(key=lambda x: x.get(self._order) or 0, reverse=self._desc)
        if self._range:
            start, end = self._range
            rows = rows[start : end + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        r.data = rows
        return r


class _FakeSB:
    def __init__(self):
        self.store = {"rows": [], "upserts": []}

    def table(self, name):
        assert name == "bets"
        return _FakeQuery(self.store)


print("BETTING:")

# Isolated JSON store so tests never touch a developer's bets.json.
_tmp = tempfile.TemporaryDirectory()
_json = Path(_tmp.name) / "bets.json"
_saved_sb = main._supabase_client
_saved_tok = main.BETTING_API_TOKEN
main._supabase_client = None
betting.bind(lambda: main._supabase_client, json_path=_json)

# ---- table / JSON store ----
betting.upsert_bets([
    {**sample_bet(), "id": 1, "result": "pending"},
])
rows = betting.list_bets()
check("json table stores a row with integer id", len(rows) == 1 and int(rows[0]["id"]) == 1, str(rows))
check("json table keeps csv fields", rows[0]["bet"] == "Patriots ML" and rows[0]["odds"] == "+119")

# auto-assign id when omitted
saved = betting.upsert_bets([{**sample_bet(bet="Rams ML", matchup="Rams at Seahawks")}])
check("omitted id auto-assigns next integer", saved[0]["id"] == 2, str(saved[0]))

# ---- upsert idempotency: single ----
first = betting.upsert_bets([{**sample_bet(), "id": 1, "notes": "first write"}])
second = betting.upsert_bets([{**sample_bet(), "id": 1, "notes": "first write"}])
rows = betting.list_bets()
check("single upsert is idempotent (no duplicate id)", len([r for r in rows if int(r["id"]) == 1]) == 1, str(rows))
check("single upsert keeps latest notes", next(r for r in rows if int(r["id"]) == 1)["notes"] == "first write")
check("created_at stays put on second upsert", first[0]["created_at"] == second[0]["created_at"])

# partial grade update
betting.upsert_bets([{"id": 1, "result": "win", "profit": 119.0, "graded_on": "2026-12-27", "notes": "graded"}])
graded = next(r for r in betting.list_bets() if int(r["id"]) == 1)
check("partial update grades without wiping matchup",
      graded["result"] == "win" and float(graded["profit"]) == 119.0 and graded["matchup"] == "Patriots at Jets",
      str(graded))

# ---- bulk upsert idempotency ----
bulk = []
for i in range(1, 43):
    bulk.append({
        **sample_bet(
            bet=f"Bet {i}",
            matchup=f"Matchup {i}",
            tier="placed" if i > 39 else ("parlay" if i % 5 == 0 else "straight"),
            bet_type="parlay" if i % 5 == 0 else "moneyline",
            odds=-240 if i > 39 else 119,
            stake=1 if i > 39 else 100,
        ),
        "id": i,
    })
betting.upsert_bets(betting.prepare_upserts(bulk, betting.existing_id_set())[0])
betting.upsert_bets(betting.prepare_upserts(bulk, betting.existing_id_set())[0])
rows = betting.list_bets()
check("bulk upsert of 42 rows stays at 42 ids", len(rows) == 42, str(len(rows)))
check("bulk odds ints become signed strings",
      next(r for r in rows if int(r["id"]) == 40)["odds"] == "-240"
      and next(r for r in rows if int(r["id"]) == 2)["odds"] == "+119")

# ---- summary / ROI / filters ----
# Grade a handful so ROI is defined: 2 wins, 1 loss, 1 push, 1 void on paper;
# 1 placed win.
grades = [
    {"id": 1, "result": "win", "profit": 119.0, "graded_on": "2026-12-27"},
    {"id": 2, "result": "loss", "profit": -100.0, "graded_on": "2026-12-25"},
    {"id": 3, "result": "push", "profit": 0.0, "graded_on": "2026-12-28"},
    {"id": 4, "result": "void", "profit": 0.0, "graded_on": "2026-12-28"},
    {"id": 5, "result": "win", "profit": 131.0, "graded_on": "2026-12-27"},
    {"id": 40, "result": "win", "profit": 0.42, "graded_on": "2026-12-27"},
]
prepared, rejected = betting.prepare_upserts(grades, betting.existing_id_set())
check("grade batch accepted", rejected == [] and len(prepared) == 6, str(rejected))
betting.upsert_bets(prepared)

all_payload = betting.book_payload("all", "all")
s = all_payload["summary"]
check("overall record counts W-L-P and pending",
      s["wins"] == 3 and s["losses"] == 1 and s["pushes"] == 1 and s["voids"] == 1
      and s["pending"] == 36 and s["record"] == "3-1-1",
      str(s))
# graded stake: paper 100*5 + placed 1 = 501; profit 119-100+0+0+131+0.42 = 150.42
check("total staked/profit use graded rows only",
      abs(s["total_staked"] - 501.0) < 1e-6 and abs(s["total_profit"] - 150.42) < 1e-6,
      str(s))
check("ROI is profit / graded stake",
      s["roi_pct"] is not None and abs(s["roi_pct"] - round(150.42 / 501.0 * 100, 2)) < 1e-9,
      str(s["roi_pct"]))

placed = betting.book_payload("placed", "all")["summary"]
check("placed filter keeps only real bets",
      placed["count"] == 3 and placed["wins"] == 1 and placed["pending"] == 2, str(placed))
paper = betting.book_payload("paper", "all")["summary"]
check("paper filter excludes placed", paper["count"] == 39 and paper["wins"] == 2, str(paper))

pending_list = betting.book_payload("all", "pending")
check("status pending lists only open bets",
      all(b["result"] == "pending" for b in pending_list["bets"]) and len(pending_list["bets"]) == 36)
check("summary ignores status filter so pending count remains",
      pending_list["summary"]["pending"] == 36 and pending_list["summary"]["wins"] == 3)

graded_list = betting.book_payload("all", "graded")
check("status graded lists settled bets",
      all(b["result"] != "pending" for b in graded_list["bets"]) and len(graded_list["bets"]) == 6)

# 0 graded -> ROI null, no crash
empty_dir = tempfile.TemporaryDirectory()
betting.set_json_path(Path(empty_dir.name) / "empty.json")
zero = betting.book_payload("all", "all")["summary"]
check("0 graded bets: ROI is null, stake/profit 0",
      zero["roi_pct"] is None and zero["total_staked"] == 0 and zero["graded"] == 0
      and zero["record"] == "0-0-0",
      str(zero))
check("empty book averages are null",
      zero["avg_confidence_pct"] is None and zero["avg_ev_pct"] is None,
      str(zero))
betting.upsert_bets([{**sample_bet(), "id": 1}])
pending_only = betting.summarize(betting.list_bets())
check("pending-only book: ROI stays null (no division by zero)",
      pending_only["roi_pct"] is None and pending_only["pending"] == 1, str(pending_only))

# restore populated json for API tests
betting.set_json_path(_json)

# by bet type always has the five keys
check("by_bet_type includes every type",
      set(all_payload["summary"]["by_bet_type"]) == set(betting.BET_TYPES))

# ---- auth + HTTP ----
client = TestClient(main.app)
main.BETTING_API_TOKEN = ""
resp = client.post("/bets", json=sample_bet(id=99))
check("write with token unset -> 503", resp.status_code == 503, str(resp.status_code))

main.BETTING_API_TOKEN = "bet-secret"
resp = client.post("/bets", json=sample_bet(id=99))
check("write without token -> 401", resp.status_code == 401, str(resp.status_code))
resp = client.post("/bets", json=sample_bet(id=99), headers={"Authorization": "Bearer wrong"})
check("write with wrong token -> 401", resp.status_code == 401, str(resp.status_code))
resp = client.post("/bets", json=sample_bet(id=99, bet="Auth insert"),
                   headers={"Authorization": "Bearer bet-secret"})
check("write with valid bearer token -> 200",
      resp.status_code == 200 and resp.json()["accepted"] == 1, str(resp.json())[:200])
resp = client.post("/bets", json={"bets": [sample_bet(id=99, notes="via header")]},
                   headers={"X-Betting-Token": "bet-secret"})
check("X-Betting-Token also accepted", resp.status_code == 200 and resp.json()["accepted"] == 1)

resp = client.patch("/bets/99", json={"result": "loss", "profit": -100, "graded_on": "2026-12-29"},
                    headers={"Authorization": "Bearer bet-secret"})
check("PATCH partial grade", resp.status_code == 200 and resp.json()["bet"]["result"] == "loss", str(resp.json())[:200])
resp = client.patch("/bets/40404", json={"result": "win"},
                    headers={"Authorization": "Bearer bet-secret"})
check("PATCH missing id -> 404", resp.status_code == 404, str(resp.status_code))

resp = client.get("/bets?book=placed&status=all")
check("GET /bets is public and filters placed",
      resp.status_code == 200 and resp.json()["book"] == "placed"
      and all(b["tier"] == "placed" for b in resp.json()["bets"]),
      str(resp.status_code))
resp = client.get("/bets?book=paper")
check("GET paper filter", resp.status_code == 200 and all(b["tier"] != "placed" for b in resp.json()["bets"]))
resp = client.get("/bets?book=nope")
check("bad book -> 400", resp.status_code == 400)

# bulk HTTP upsert
resp = client.post(
    "/bets",
    json={"bets": [sample_bet(id=i, bet=f"HTTP {i}") for i in range(1, 43)]},
    headers={"Authorization": "Bearer bet-secret"},
)
check("HTTP bulk upsert 42", resp.status_code == 200 and resp.json()["accepted"] == 42, str(resp.json())[:180])
resp = client.post(
    "/bets",
    json={"bets": [sample_bet(id=i, bet=f"HTTP {i}") for i in range(1, 43)]},
    headers={"Authorization": "Bearer bet-secret"},
)
listed = client.get("/bets").json()["bets"]
check("HTTP bulk upsert is idempotent", resp.json()["accepted"] == 42 and len(listed) == 43, str(len(listed)))

# ---- confidence_pct / ev_pct ----
conf_dir = tempfile.TemporaryDirectory()
conf_json = Path(conf_dir.name) / "confidence.json"
betting.set_json_path(conf_json)

check("68% normalizes to 68", betting.parse_pct("68%", "confidence_pct", lo=0, hi=100) == 68.0)
check("68.5 stays 68.5", betting.parse_pct("68.5", "confidence_pct", lo=0, hi=100) == 68.5)
check("+4.5% normalizes to 4.5", betting.parse_pct("+4.5%", "ev_pct") == 4.5)
check("-1.2 normalizes to -1.2", betting.parse_pct("-1.2", "ev_pct") == -1.2)
check("spaced percent string normalizes", betting.parse_pct("  -1.2 % ", "ev_pct") == -1.2)
check("numeric confidence is accepted", betting.parse_pct(68.5, "confidence_pct", lo=0, hi=100) == 68.5)
check("blank confidence becomes null", betting.parse_pct("  ", "confidence_pct", lo=0, hi=100) is None)
check("null confidence stays null", betting.parse_pct(None, "confidence_pct", lo=0, hi=100) is None)

fields = betting.normalize_fields(
    {**sample_bet(), "confidence": "68%", "ev": "+4.5%"},
    partial=False,
)
check("aliases map onto canonical fields",
      fields["confidence_pct"] == 68.0 and fields["ev_pct"] == 4.5, str(fields))
fields = betting.normalize_fields(
    {**sample_bet(), "confidence_pct": "68.5", "ev_pct": "-1.2"},
    partial=False,
)
check("canonical string fields normalize",
      fields["confidence_pct"] == 68.5 and fields["ev_pct"] == -1.2, str(fields))

def _rejected_reason(payload):
    prepared, rejected = betting.prepare_upserts([payload], set())
    return prepared, rejected

prepared, rejected = _rejected_reason(sample_bet(id=1, confidence_pct=0, ev_pct=0))
check("confidence 0 and EV 0 are valid",
      rejected == [] and prepared[0]["confidence_pct"] == 0.0 and prepared[0]["ev_pct"] == 0.0,
      str(rejected))
prepared, rejected = _rejected_reason(sample_bet(id=1, confidence_pct="100%"))
check("confidence 100 is valid",
      rejected == [] and prepared[0]["confidence_pct"] == 100.0, str(rejected))
prepared, rejected = _rejected_reason(sample_bet(id=1, confidence_pct=101))
check("confidence above 100 is rejected",
      prepared == [] and rejected and "between 0 and 100" in rejected[0]["reason"], str(rejected))
prepared, rejected = _rejected_reason(sample_bet(id=1, confidence="-1%"))
check("confidence below 0 is rejected",
      prepared == [] and rejected and "between 0 and 100" in rejected[0]["reason"], str(rejected))
prepared, rejected = _rejected_reason(sample_bet(id=1, ev_pct="not-a-number"))
check("non-numeric EV is rejected",
      prepared == [] and rejected and "ev_pct must be a number" in rejected[0]["reason"], str(rejected))

# Legacy JSON rows without the new keys still read as null.
legacy = {
    **sample_bet(),
    "id": 1,
    "result": "pending",
    "created_at": "2026-12-23T00:00:00+00:00",
    "updated_at": "2026-12-23T00:00:00+00:00",
}
conf_json.write_text(__import__("json").dumps({"bets": [legacy]}))
legacy_pub = betting.public_row(betting.list_bets()[0])
check("legacy JSON row returns null confidence and EV",
      legacy_pub["confidence_pct"] is None and legacy_pub["ev_pct"] is None, str(legacy_pub))
legacy_summary = betting.summarize(betting.list_bets())
check("legacy book averages stay null",
      legacy_summary["avg_confidence_pct"] is None and legacy_summary["avg_ev_pct"] is None,
      str(legacy_summary))

# Fresh book for averages and backfill.
conf_json.write_text("{}")
book = [
    {**sample_bet(bet="Paper A"), "id": 1, "tier": "straight", "confidence_pct": 80, "ev_pct": 5.0},
    {**sample_bet(bet="Paper B", matchup="Bills at Dolphins"), "id": 2, "tier": "straight",
     "confidence_pct": "60", "ev_pct": "-1.0", "result": "win", "profit": 50},
    {**sample_bet(bet="Paper C", matchup="Chiefs at Raiders"), "id": 3, "tier": "parlay"},
    {**sample_bet(bet="Real D", matchup="Rams at Seahawks", tier="placed", stake=1), "id": 4,
     "confidence": 50, "ev": 2},
]
prepared, rejected = betting.prepare_upserts(book, set())
check("confidence book accepted", rejected == [] and len(prepared) == 4, str(rejected))
saved = betting.upsert_bets(prepared)
by_id = {int(r["id"]): r for r in saved}
check("new row without confidence stores null",
      by_id[3]["confidence_pct"] is None and by_id[3]["ev_pct"] is None, str(by_id[3]))
check("string and alias writes store floats",
      float(by_id[2]["confidence_pct"]) == 60.0 and float(by_id[2]["ev_pct"]) == -1.0
      and float(by_id[4]["confidence_pct"]) == 50.0 and float(by_id[4]["ev_pct"]) == 2.0,
      str(by_id))

# Partial backfill must not wipe the other edge fields or the matchup.
prepared, rejected = betting.prepare_upserts(
    [{"id": 3, "confidence": "68%", "ev": "+4.5%"}],
    betting.existing_id_set(),
)
check("backfill payload accepted", rejected == [] and len(prepared) == 1, str(rejected))
betting.upsert_bets(prepared)
backfilled = next(r for r in betting.list_bets() if int(r["id"]) == 3)
check("partial backfill sets confidence and EV",
      float(backfilled["confidence_pct"]) == 68.0 and float(backfilled["ev_pct"]) == 4.5
      and backfilled["matchup"] == "Chiefs at Raiders",
      str(backfilled))
prepared, rejected = betting.prepare_upserts([{"id": 3, "notes": "kept"}], betting.existing_id_set())
betting.upsert_bets(prepared)
kept = next(r for r in betting.list_bets() if int(r["id"]) == 3)
check("omitted confidence on update preserves stored values",
      float(kept["confidence_pct"]) == 68.0 and float(kept["ev_pct"]) == 4.5 and kept["notes"] == "kept",
      str(kept))
prepared, rejected = betting.prepare_upserts(
    [{"id": 3, "confidence_pct": None}],
    betting.existing_id_set(),
)
betting.upsert_bets(prepared)
cleared = next(r for r in betting.list_bets() if int(r["id"]) == 3)
check("explicit null clears confidence and keeps EV",
      cleared["confidence_pct"] is None and float(cleared["ev_pct"]) == 4.5, str(cleared))

# Restore a known confidence on row 3 for the average checks.
betting.upsert_bets([{"id": 3, "confidence_pct": 68.5, "ev_pct": 4.5}])

all_summary = betting.book_payload("all", "all")["summary"]
# (80 + 60 + 68.5 + 50) / 4 = 64.625 -> 64.62; (5 - 1 + 4.5 + 2) / 4 = 2.625 -> 2.62
check("all-book averages skip nothing once every row has values",
      all_summary["avg_confidence_pct"] == 64.62 and all_summary["avg_ev_pct"] == 2.62,
      str(all_summary))
paper_summary = betting.book_payload("paper", "all")["summary"]
# (80 + 60 + 68.5) / 3 = 69.5; (5 - 1 + 4.5) / 3 = 2.833... -> 2.83
check("paper averages use only paper rows",
      paper_summary["avg_confidence_pct"] == 69.5 and paper_summary["avg_ev_pct"] == 2.83,
      str(paper_summary))
placed_summary = betting.book_payload("placed", "pending")["summary"]
check("placed summary ignores status filter and keeps existing fields",
      placed_summary["avg_confidence_pct"] == 50.0 and placed_summary["avg_ev_pct"] == 2.0
      and placed_summary["count"] == 1 and "roi_pct" in placed_summary
      and "by_bet_type" in placed_summary,
      str(placed_summary))

# One null row must not pull the average toward zero.
betting.upsert_bets([{"id": 3, "confidence_pct": None, "ev_pct": None}])
skipped = betting.book_payload("paper", "all")["summary"]
check("averages ignore null rows",
      skipped["avg_confidence_pct"] == 70.0 and skipped["avg_ev_pct"] == 2.0,
      str(skipped))

resp = client.get("/bets?book=paper")
body = resp.json()
check("GET /bets returns confidence and EV on every row",
      resp.status_code == 200
      and all("confidence_pct" in b and "ev_pct" in b for b in body["bets"])
      and body["summary"]["avg_confidence_pct"] == 70.0
      and body["summary"]["avg_ev_pct"] == 2.0,
      str(body["summary"]))

resp = client.post(
    "/bets",
    json=sample_bet(id=10, bet="No edge yet"),
    headers={"Authorization": "Bearer bet-secret"},
)
created = resp.json()["bets"][0]
check("POST without confidence defaults both fields to null",
      resp.status_code == 200 and created["confidence_pct"] is None and created["ev_pct"] is None,
      str(created))

resp = client.post(
    "/bets",
    json=sample_bet(id=11, bet="Alias write", confidence="68.5%", ev="+4.5%"),
    headers={"Authorization": "Bearer bet-secret"},
)
created = resp.json()["bets"][0]
check("POST accepts aliases and percent strings",
      resp.status_code == 200 and created["confidence_pct"] == 68.5 and created["ev_pct"] == 4.5,
      str(created))

resp = client.post(
    "/bets",
    json=sample_bet(id=12, bet="Too sure", confidence_pct="101%"),
    headers={"Authorization": "Bearer bet-secret"},
)
check("POST out-of-range confidence returns 422 in rejected",
      resp.status_code == 422 and resp.json()["accepted"] == 0
      and resp.json()["rejected"] and "between 0 and 100" in resp.json()["rejected"][0]["reason"],
      str(resp.json())[:240])
listed_ids = {int(b["id"]) for b in client.get("/bets").json()["bets"]}
check("rejected confidence does not create a row", 12 not in listed_ids, str(sorted(listed_ids)))

resp = client.post(
    "/bets",
    json={"bets": [
        sample_bet(id=13, bet="Good row", confidence_pct=64, ev_pct=-1.2),
        sample_bet(id=14, bet="Bad row", confidence_pct=-4),
    ]},
    headers={"Authorization": "Bearer bet-secret"},
)
check("mixed batch keeps the good row and rejects the bad one",
      resp.status_code == 200 and resp.json()["accepted"] == 1
      and resp.json()["rejected"] and resp.json()["bets"][0]["confidence_pct"] == 64.0
      and resp.json()["bets"][0]["ev_pct"] == -1.2,
      str(resp.json())[:240])

resp = client.patch(
    "/bets/10",
    json={"confidence": "72%", "ev": "-1.2"},
    headers={"Authorization": "Bearer bet-secret"},
)
check("PATCH backfills confidence and EV",
      resp.status_code == 200 and resp.json()["bet"]["confidence_pct"] == 72.0
      and resp.json()["bet"]["ev_pct"] == -1.2
      and resp.json()["bet"]["matchup"] == "Patriots at Jets",
      str(resp.json())[:240])
resp = client.patch(
    "/bets/10",
    json={"notes": "still 72"},
    headers={"Authorization": "Bearer bet-secret"},
)
check("PATCH without confidence preserves the backfill",
      resp.status_code == 200 and resp.json()["bet"]["confidence_pct"] == 72.0
      and resp.json()["bet"]["ev_pct"] == -1.2 and resp.json()["bet"]["notes"] == "still 72",
      str(resp.json())[:240])
resp = client.patch(
    "/bets/10",
    json={"confidence_pct": 140},
    headers={"Authorization": "Bearer bet-secret"},
)
check("PATCH out-of-range confidence returns 422",
      resp.status_code == 422 and "between 0 and 100" in resp.json()["detail"],
      str(resp.json())[:240])
still = next(b for b in client.get("/bets").json()["bets"] if int(b["id"]) == 10)
check("rejected PATCH leaves stored confidence unchanged",
      still["confidence_pct"] == 72.0 and still["ev_pct"] == -1.2, str(still))

betting.set_json_path(_json)
conf_dir.cleanup()

# ---- fake Supabase backend ----
fake = _FakeSB()
main._supabase_client = fake
betting.bind(lambda: main._supabase_client, json_path=_json)
prepared, rejected = betting.prepare_upserts(
    [sample_bet(id=1, confidence_pct="68.5%", ev_pct="+4.5%"), sample_bet(id=2, bet="Rams ML")],
    set(),
)
check("supabase prepare insert", rejected == [])
betting.upsert_bets(prepared)
betting.upsert_bets(prepared)
check("supabase upsert writes once per id", len(fake.store["rows"]) == 2, str(fake.store["rows"]))
row1 = next(r for r in fake.store["rows"] if int(r["id"]) == 1)
row2 = next(r for r in fake.store["rows"] if int(r["id"]) == 2)
check("supabase stores confidence and EV, null when omitted",
      float(row1["confidence_pct"]) == 68.5 and float(row1["ev_pct"]) == 4.5
      and row2["confidence_pct"] is None and row2["ev_pct"] is None,
      str(fake.store["rows"]))
betting.upsert_bets([{"id": 1, "result": "win", "profit": 119, "graded_on": "2026-12-27"}])
row1 = next(r for r in fake.store["rows"] if int(r["id"]) == 1)
check("supabase partial grade keeps sport", row1["result"] == "win" and row1["sport"] == "NFL", str(row1))
check("supabase partial grade keeps confidence and EV",
      float(row1["confidence_pct"]) == 68.5 and float(row1["ev_pct"]) == 4.5, str(row1))
prepared, rejected = betting.prepare_upserts([{"id": 2, "ev": "-1.2%"}], betting.existing_id_set())
check("supabase alias backfill accepted", rejected == [] and prepared[0]["ev_pct"] == -1.2, str(rejected))
betting.upsert_bets(prepared)
row2 = next(r for r in fake.store["rows"] if int(r["id"]) == 2)
check("supabase partial backfill sets EV",
      row2["confidence_pct"] is None and float(row2["ev_pct"]) == -1.2 and row2["sport"] == "NFL",
      str(row2))
listed = betting.list_bets()
check("supabase list returns stored rows", len(listed) == 2)

# restore
main._supabase_client = _saved_sb
main.BETTING_API_TOKEN = _saved_tok
betting.bind(lambda: main._supabase_client)
_tmp.cleanup()
empty_dir.cleanup()

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
