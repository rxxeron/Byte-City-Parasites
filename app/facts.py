"""Built-in facts and history features (Rule Language §1.5, §1.6, §2)."""
from datetime import date

from .engine import MISSING
from .keywords import BUILTIN_FACTS, EVENT_FIELDS, FEATURES, KEYS, MONEY_OUT_TYPES


def get_path(obj, path):
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    if cur is None:
        return MISSING
    return cur


def _key_val(ev, key):
    v = get_path(ev, KEYS[key])
    return v


def _hkey(v):
    # values of different types differ
    return (type(v).__name__ if not isinstance(v, bool) else "bool", v)


class FactContext:
    """Lazily computes every fact a rule reads, for one money-out event."""

    def __init__(self, session, ev, t_epoch):
        self.s = session
        self.ev = ev
        self.t = t_epoch
        self.cache = {}

    def lookup(self, name):
        if name in self.cache:
            return self.cache[name]
        v = self._compute(name)
        self.cache[name] = v
        return v

    def _compute(self, name):
        if not isinstance(name, str):
            return MISSING
        if name.startswith("event."):
            if name not in EVENT_FIELDS:
                return MISSING
            return get_path(self.ev, name[len("event."):])
        if name in BUILTIN_FACTS:
            return self._builtin(name)
        if name in FEATURES:
            return self._feature(FEATURES[name])
        return MISSING

    # ---- built-in facts -------------------------------------------------
    def _builtin(self, name):
        ev = self.ev
        t = ev["type"]
        out = t in MONEY_OUT_TYPES
        if name == "account.balance":
            return self.s.available[ev["account_id"]] if out else MISSING
        if name == "txn.hour":
            return int(ev["ts"][11:13]) if out else MISSING
        if name == "txn.geo_is_home":
            if not out or "geo" not in ev or ev.get("geo") is None:
                return MISSING
            return ev["geo"] == ev["customer"]["home_geo"]
        if name == "txn.amount_pct_of_monthly_avg":
            if not out:
                return MISSING
            avg = ev["customer"]["avg_monthly_out"]
            return (ev["amount"] * 100) // max(1, avg)
        if t != "TRANSFER":
            return MISSING
        cp = ev["counterparty"]
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return MISSING
            return (date.fromisoformat(ev["ts"][:10]) - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp["account_id"] in self.s.confirmed_fraud
        if name == "counterparty.mins_since_beneficiary_add":
            cust = ev["customer"]["id"]
            payee = cp["account_id"]
            for h, ht in reversed(self.s.history):
                if h["type"] != "BENEFICIARY_ADD":
                    continue
                if get_path(h, "customer.id") != cust:
                    continue
                if get_path(h, "beneficiary.account_id") != payee:
                    continue
                return int((self.t - ht) // 60)
            return MISSING
        return MISSING

    # ---- features ------------------------------------------------------
    def _matches(self, h, spec, key_v):
        if h["type"] not in spec["types"]:
            return False
        hv = _key_val(h, spec["key"])
        if hv is MISSING or not _same_key(hv, key_v):
            return False
        if spec["filter"] is not None and not spec["filter"](h):
            return False
        return True

    def _feature(self, spec):
        ev = self.ev
        key_v = _key_val(ev, spec["key"])
        if key_v is MISSING:
            return MISSING
        kind = spec["kind"]
        w = spec["window"]
        lo = self.t - w * 60 if w is not None else None

        if kind in ("last", "since"):
            for h, ht in reversed(self.s.history):
                if self._matches(h, spec, key_v):
                    if kind == "since":
                        return int((self.t - ht) // 60)
                    return get_path(h, spec["field"])
            return MISSING

        items = []
        for h, ht in self.s.history:
            if lo is not None and not (lo <= ht <= self.t):
                continue
            if self._matches(h, spec, key_v):
                items.append(h)
        if spec["inc"] and self._matches(ev, spec, key_v):
            items.append(ev)

        if kind == "count":
            return len(items)
        if kind == "sum":
            total = 0
            for h in items:
                a = h.get("amount")
                if isinstance(a, int) and not isinstance(a, bool):
                    total += a
            return total
        if kind == "max":
            vals = [h.get("amount") for h in items
                    if isinstance(h.get("amount"), int) and not isinstance(h.get("amount"), bool)]
            return max(vals) if vals else MISSING
        if kind == "distinct":
            seen = set()
            for h in items:
                v = get_path(h, spec["field"])
                if v is MISSING:
                    continue
                seen.add(_hkey(v))
            return len(seen)
        return MISSING


def _same_key(a, b):
    return _hkey(a) == _hkey(b)
