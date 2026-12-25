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

# ---- fake Supabase backend ----
fake = _FakeSB()
main._supabase_client = fake
betting.bind(lambda: main._supabase_client, json_path=_json)
prepared, rejected = betting.prepare_upserts(
    [sample_bet(id=1), sample_bet(id=2, bet="Rams ML")],
    set(),
)
check("supabase prepare insert", rejected == [])
betting.upsert_bets(prepared)
betting.upsert_bets(prepared)
check("supabase upsert writes once per id", len(fake.store["rows"]) == 2, str(fake.store["rows"]))
betting.upsert_bets([{"id": 1, "result": "win", "profit": 119, "graded_on": "2026-12-27"}])
row1 = next(r for r in fake.store["rows"] if int(r["id"]) == 1)
check("supabase partial grade keeps sport", row1["result"] == "win" and row1["sport"] == "NFL", str(row1))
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
