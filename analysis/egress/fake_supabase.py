"""In-memory stand-in for the supabase-py client that records, per call site,
how many requests were made and how many bytes PostgREST would have sent
back. Used by measure_egress.py and by the tests; never imported by main.py.

It implements the subset of the query builder main.py uses (select with
`alias:col->key` projections, eq/neq/gt/gte/lt/lte/in_/is_/not_.is_/match,
order, limit, range, insert/upsert/update/delete, Prefer: return=minimal).
Response size = compact JSON of the rows returned, which is what PostgREST
puts on the wire before any transport compression."""
from __future__ import annotations

import json
import sys
import random
import uuid
import zlib
from datetime import datetime
from typing import Any

HEADER_OVERHEAD_B = 700     # status line + response headers per request (estimate)


def _ts(v):
    """Compare ISO timestamps as instants, anything else as-is."""
    if isinstance(v, str) and len(v) >= 19 and v[4:5] == "-" and "T" in v[:11]:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return v
    return v


def _get_path(row: dict, path: str):
    parts = [p for p in path.replace("->>", "->").split("->")]
    cur: Any = row.get(parts[0].strip())
    for p in parts[1:]:
        cur = cur.get(p.strip()) if isinstance(cur, dict) else None
    return cur


def _project(row: dict, cols: str) -> dict:
    cols = (cols or "*").strip()
    if cols == "*":
        return dict(row)
    out = {}
    for item in cols.split(","):
        item = item.strip()
        if not item:
            continue
        if item == "*":
            out.update(row)
            continue
        alias, _, path = item.rpartition(":")
        path = path.strip()
        name = alias.strip() or path.replace("->>", "->").split("->")[-1].strip()
        out[name] = _get_path(row, path)
    return out


class Recorder:
    def __init__(self):
        self.calls: list[dict] = []
        self.enabled = True
        self.phase = "default"

    def add(self, **kw):
        if self.enabled:
            self.calls.append({"phase": self.phase, **kw})

    def reset(self):
        self.calls = []


# Same list as main._SB_PLUMBING (kept literal so the baseline can be measured
# on a checkout that predates it): read helpers are not the call site.
_PLUMBING = frozenset({"_page_all", "<lambda>", "<genexpr>", "<listcomp>", "_run", "_recent", "_read", "_bounded",
                       "_order_rows_by_id", "_slim_order_rows", "_sb_write", "_cached_by_rev", "_cached_json"})


def _call_site() -> str:
    """Innermost frame in main.py / betting.py that is not a read helper."""
    f = sys._getframe(2)
    while f is not None:
        fn = f.f_code.co_filename
        name = f.f_code.co_name
        if fn.endswith(("main.py", "betting.py")) and name not in _PLUMBING:
            return name
        f = f.f_back
    return "?"


class _Resp:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Not:
    def __init__(self, q):
        self._q = q

    def is_(self, col, val):
        return self._q._flt(col, lambda v: not self._q._is(v, val))

    def eq(self, col, val):
        return self._q._flt(col, lambda v: v != val)

    def in_(self, col, vals):
        vals = list(vals)
        return self._q._flt(col, lambda v: v not in vals)


class Query:
    def __init__(self, db: "FakeSupabase", table: str):
        self.db, self.table = db, table
        self.op, self.cols, self.payload = "select", "*", None
        self.filters: list = []
        self.orders: list = []
        self._limit = None
        self._range = None
        self.returning = "representation"
        self.on_conflict = None
        self.ignore_duplicates = False

    # ---- verbs
    def select(self, cols="*", **kw):
        if self.op == "select":
            self.cols = cols
        else:                      # .insert(...).select("id") style
            self.ret_cols = cols
        return self

    def insert(self, payload, returning="representation", **kw):
        self.op, self.payload, self.returning = "insert", payload, str(getattr(returning, "value", returning))
        return self

    def upsert(self, payload, on_conflict=None, ignore_duplicates=False, returning="representation", **kw):
        self.op, self.payload = "upsert", payload
        self.on_conflict, self.ignore_duplicates = on_conflict, ignore_duplicates
        self.returning = str(getattr(returning, "value", returning))
        return self

    def update(self, payload, returning="representation", **kw):
        self.op, self.payload, self.returning = "update", payload, str(getattr(returning, "value", returning))
        return self

    def delete(self, returning="representation", **kw):
        self.op, self.returning = "delete", str(getattr(returning, "value", returning))
        return self

    # ---- filters
    @staticmethod
    def _is(v, val):
        if str(val).lower() == "null":
            return v is None
        if str(val).lower() == "true":
            return v is True
        if str(val).lower() == "false":
            return v is False
        return v == val

    def _flt(self, col, pred):
        self.filters.append((col, pred))
        return self

    def _cmp(self, col, val, fn):
        tv = _ts(val)

        def pred(v):
            if v is None:
                return False
            a = _ts(v)
            try:
                return fn(a, tv)
            except TypeError:
                return fn(str(v), str(val))
        return self._flt(col, pred)

    def eq(self, col, val): return self._flt(col, lambda v: v == val)
    def neq(self, col, val): return self._flt(col, lambda v: v is not None and v != val)   # SQL: NULL <> x is not true
    def gt(self, col, val): return self._cmp(col, val, lambda a, b: a > b)
    def gte(self, col, val): return self._cmp(col, val, lambda a, b: a >= b)
    def lt(self, col, val): return self._cmp(col, val, lambda a, b: a < b)
    def lte(self, col, val): return self._cmp(col, val, lambda a, b: a <= b)
    def is_(self, col, val): return self._flt(col, lambda v: self._is(v, val))

    def in_(self, col, vals):
        vals = list(vals)
        return self._flt(col, lambda v: v in vals)

    def match(self, d):
        for k, v in d.items():
            self.eq(k, v)
        return self

    @property
    def not_(self):
        return _Not(self)

    def order(self, col, desc=False, **kw):
        self.orders.append((col, desc))
        return self

    def limit(self, n, **kw):
        self._limit = int(n)
        return self

    def range(self, a, b, **kw):
        self._range = (int(a), int(b))
        return self

    # ---- run
    def _matching(self):
        rows = self.db.tables.setdefault(self.table, [])
        return [r for r in rows if all(pred(_get_path(r, col)) for col, pred in self.filters)]

    def execute(self):
        db = self.db
        for hook in db.hooks:              # tests: raise here to simulate a failed / rejected request
            hook(self)
        rows = db.tables.setdefault(self.table, [])
        data: list[dict] = []
        if self.op == "select":
            out = self._matching()
            for col, desc in reversed(self.orders):
                out.sort(key=lambda r: (_get_path(r, col) is None, _ts(_get_path(r, col)) if _get_path(r, col) is not None else 0), reverse=desc)
            if self._range is not None:
                out = out[self._range[0]: self._range[1] + 1]
            if self._limit is not None:
                out = out[: self._limit]
            out = out[: db.max_rows]
            data = [_project(r, self.cols) for r in out]
        elif self.op in ("insert", "upsert"):
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            keys = [k.strip() for k in (self.on_conflict or "").split(",") if k.strip()]
            for item in items:
                existing = None
                if self.op == "upsert" and keys:
                    existing = next((r for r in rows if all(r.get(k) == item.get(k) for k in keys)), None)
                if existing is not None:
                    if self.ignore_duplicates:
                        continue
                    existing.update(item)
                    data.append(dict(existing))
                else:
                    new = {"id": db.new_id(), **item}
                    rows.append(new)
                    data.append(dict(new))
        elif self.op == "update":
            for r in self._matching():
                r.update(self.payload)
                data.append(dict(r))
        elif self.op == "delete":
            gone = self._matching()
            ids = {id(r) for r in gone}
            db.tables[self.table] = [r for r in rows if id(r) not in ids]
            data = [dict(r) for r in gone]
        if self.op != "select":
            if self.returning == "minimal":
                data = []
            elif getattr(self, "ret_cols", None):
                data = [_project(r, self.ret_cols) for r in data]
        body = json.dumps(data, separators=(",", ":"), default=str).encode()
        db.rec.add(site=_call_site(), table=self.table, op=self.op,
                   cols=(self.cols if self.op == "select" else self.returning)[:60],
                   rows=len(data), bytes=len(body), gz=len(zlib.compress(body, 6)))
        return _Resp(data)


class FakeSupabase:
    def __init__(self, tables: dict[str, list[dict]] | None = None, max_rows: int = 1000, seed: int = 1):
        self.tables = tables or {}
        self.rec = Recorder()
        self.max_rows = max_rows            # PostgREST's per-request row cap
        self._ids = random.Random(seed)     # seeded: two runs of the same script produce the same row ids
        self.hooks: list = []               # callables(query), run before each execute

    def new_id(self) -> str:
        return str(uuid.UUID(int=self._ids.getrandbits(128)))

    def table(self, name: str) -> Query:
        return Query(self, name)
