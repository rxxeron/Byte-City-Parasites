import asyncio
import json
import time
import uuid

import httpx
import pytest

from app.compiler import seed_cache
from app.main import app

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")

RULE_HOLD_BIG = "TEST: hold transfers of 10000 or more"
RULE_DECLINE_FRAUD_PAYEE = "TEST: decline confirmed fraud payee and freeze"
RULE_CARD = "TEST: card testing on small card count"
seed_cache(RULE_HOLD_BIG, {"when": {"all": [{"fact": "event.type", "op": "eq", "value": "TRANSFER"},
                                             {"fact": "event.amount", "op": "gte", "value": 10000}]},
                           "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"}, "stop": False})
seed_cache(RULE_DECLINE_FRAUD_PAYEE, {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                                      "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
                                      "stop": True})
seed_cache(RULE_CARD, {"when": {"fact": "f.small_card_10m", "op": "gte", "value": 2},
                       "then": {"decision": "DECLINE", "reason": "CARD_TESTING"}, "stop": False})


def ts(minute, sec=0):
    h, m = divmod(minute, 60)
    return f"2026-12-10T{22 + h:02d}:{m:02d}:{sec:02d}+06:00"


class Night:
    def __init__(self, client, rules=None, balance=50000, capacity=2, extra_accounts=()):
        self.c = client
        self.sid = "S-" + uuid.uuid4().hex[:8]
        self.rules = rules or []
        self.balance = balance
        self.capacity = capacity
        self.extra = list(extra_accounts)

    async def post(self, ev):
        r = await self.c.post("/decide", content=json.dumps(ev))
        return r.status_code, r.json()

    def ev(self, seq, typ, minute, **kw):
        e = {"session_id": self.sid, "seq": seq, "type": typ, "ts": ts(minute), "received_at": ts(minute)}
        e.update(kw)
        return e

    async def start(self):
        rules = {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                 "rules": [{"id": f"R{i}", "priority": i, "enabled": True, "text": t}
                           for i, t in enumerate(self.rules)]}
        accounts = [{"account_id": "A-1", "customer_id": "C-1", "balance": self.balance}] + self.extra
        cfg = {"night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00", "hold_capacity_per_hour": self.capacity,
               "gap_timeout_ms": 1500, "accounts": accounts, "rules": rules}
        return await self.post(self.ev(1, "SESSION_START", 0, config=cfg))

    def transfer(self, seq, minute, amount, payee="X-9", rail="NPSB", cust=CUST, acc="A-1"):
        return self.ev(seq, "TRANSFER", minute, customer=cust, account_id=acc, amount=amount, rail=rail,
                       device_id="D-1", geo="Dhaka",
                       counterparty={"account_id": payee, "bank": "B", "name": "N", "first_seen": None})


@pytest.fixture
def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=20)


def run(coro):
    return asyncio.run(coro)


def test_health(client):
    async def go():
        async with client:
            r = await client.get("/health")
            assert r.status_code == 200 and r.json() == {"status": "ok"}
    run(go())


def test_validation(client):
    async def go():
        async with client:
            n = Night(client)
            r = await client.post("/decide", content=b"{not json")
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
            r = await client.post("/decide", content=b"[1,2]")
            assert r.json() == {"error": "MALFORMED_JSON"}
            assert await n.post(n.ev(2, "LOGIN", 1, customer=CUST, device_id="D", geo="G", success=True)) == \
                (400, {"error": "UNKNOWN_SESSION"})
            assert (await n.start())[0] == 200
            assert await n.post(n.ev(2, "BOGUS", 1)) == (400, {"error": "UNKNOWN_TYPE"})
            t = n.transfer(2, 1, 100)
            del t["amount"]
            assert await n.post(t) == (400, {"error": "MISSING_FIELD"})
            assert await n.post(n.transfer(2, 1, 0)) == (400, {"error": "INVALID_FIELD"})
            assert await n.post(n.transfer(2, 1, True)) == (400, {"error": "INVALID_FIELD"})
            assert await n.post(n.transfer(2, 1, 10.5)) == (400, {"error": "INVALID_FIELD"})
            assert await n.post(n.transfer(2, 1, 100, rail="SWIFT")) == (400, {"error": "INVALID_FIELD"})
            assert await n.post(n.transfer(2, 1, 100, acc="A-404")) == (400, {"error": "UNKNOWN_ACCOUNT"})
            assert await n.post(n.transfer(2, 1, 100, rail="INTERNAL", payee="A-404")) == \
                (400, {"error": "UNKNOWN_ACCOUNT"})
            bad = n.transfer(2, 1, 100)
            bad["ts"] = "2026-12-10 22:01:00"
            assert await n.post(bad) == (400, {"error": "INVALID_FIELD"})
            nul = n.transfer(2, 1, 100)
            nul["geo"] = None
            assert await n.post(nul) == (400, {"error": "MISSING_FIELD"})
            # invalid events don't take the seq: a valid seq 2 is still accepted
            ok = n.transfer(2, 1, 100)
            ok["memo"] = None
            st, body = await n.post(ok)
            assert st == 200 and body["decision"] == "APPROVE" and body["balance_after"] == 49900
    run(go())


def test_duplicates_and_mismatch(client):
    async def go():
        async with client:
            n = Night(client, rules=[RULE_HOLD_BIG])
            await n.start()
            t = n.transfer(2, 1, 20000)
            st, b1 = await n.post(t)
            assert b1["decision"] == "HOLD" and b1["balance_after"] == 30000
            t2 = dict(t, received_at=ts(1, 30))
            assert await n.post(t2) == (200, b1)  # same payload -> same answer
            assert await n.post(n.transfer(2, 1, 999)) == (409, {"error": "PAYLOAD_MISMATCH"})
            assert await n.post(t) == (200, b1)
    run(go())


def test_gap_timeout_and_stale(client):
    async def go():
        async with client:
            n = Night(client)
            await n.start()
            t0 = time.monotonic()
            st, b = await n.post(n.transfer(3, 2, 100))  # seq 2 never comes
            waited = time.monotonic() - t0
            assert st == 200 and 1.3 < waited < 3.0, waited
            assert await n.post(n.transfer(2, 1, 100)) == (409, {"error": "STALE_SEQ"})
    run(go())


def test_out_of_order_wave(client):
    async def go():
        async with client:
            n = Night(client, balance=1000)
            await n.start()
            evs = [n.transfer(s, s, 300) for s in range(2, 7)]

            async def later(e, d):
                await asyncio.sleep(d)
                return await n.post(e)
            res = await asyncio.gather(*(later(e, k * 0.02) for k, e in enumerate(reversed(evs))))
            by_seq = {e["seq"]: r for e, r in zip(reversed(evs), res)}
            assert [by_seq[s][1]["decision"] for s in range(2, 7)] == \
                ["APPROVE", "APPROVE", "APPROVE", "DECLINE", "DECLINE"]
            assert by_seq[5][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    run(go())


def test_rush_concurrency(client):
    async def go():
        async with client:
            n = Night(client, balance=1000)
            await n.start()
            evs = [n.transfer(s, 1, 100) for s in range(2, 32)]
            res = await asyncio.gather(*(n.post(e) for e in evs))
            approved = sum(1 for st, b in res if b.get("decision") == "APPROVE")
            assert approved == 10
            assert min(b["balance_after"] for st, b in res) == 0
    run(go())


def test_hold_capacity_verdicts_freeze(client):
    async def go():
        async with client:
            n = Night(client, rules=[RULE_DECLINE_FRAUD_PAYEE, RULE_HOLD_BIG], balance=100000, capacity=2,
                      extra_accounts=[{"account_id": "A-2", "customer_id": "C-2", "balance": 0}])
            await n.start()
            _, b = await n.post(n.transfer(2, 1, 10000, payee="X-1"))
            assert b["decision"] == "HOLD" and b["balance_after"] == 90000
            assert b["facts"] == {"counterparty.confirmed_fraud": False}
            _, b = await n.post(n.transfer(3, 2, 10000, rail="INTERNAL", payee="A-2"))
            assert b["decision"] == "HOLD"
            _, b = await n.post(n.transfer(4, 3, 10000))
            assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
            assert b["matched_rules"] == ["R1"] and b["balance_after"] == 70000
            # FRAUD on seq 2 releases 10000 and marks X-1 as fraud
            await n.post(n.ev(5, "ANALYST_VERDICT", 4, ref_seq=2, verdict="FRAUD"))
            # LEGIT on internal seq 3 credits A-2
            await n.post(n.ev(6, "ANALYST_VERDICT", 5, ref_seq=3, verdict="LEGIT"))
            # repeated verdict changes nothing
            await n.post(n.ev(7, "ANALYST_VERDICT", 6, ref_seq=2, verdict="FRAUD"))
            _, b = await n.post(n.ev(8, "SALARY_CREDIT", 7, customer=CUST2, account_id="A-2", amount=5, source="X"))
            assert b["balance_after"] == 10005
            _, b = await n.post(n.transfer(9, 8, 500, payee="X-1"))
            assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
            assert b["balance_after"] == 80000
            _, b = await n.post(n.transfer(10, 9, 5, payee="X-7"))
            assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
            _, b = await n.post(n.ev(11, "REMITTANCE_IN", 10, customer=CUST, account_id="A-1", amount=20,
                                     source_country="AE"))
            assert b["decision"] == "APPROVE" and b["balance_after"] == 80020
    run(go())


def test_card_testing_features(client):
    async def go():
        async with client:
            n = Night(client, rules=[RULE_CARD])
            await n.start()

            def card(seq, minute, amt, card_id="K-1"):
                return n.ev(seq, "CARD_TXN", minute, customer=CUST, account_id="A-1", amount=amt, card_id=card_id,
                            merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE")
            _, b = await n.post(card(2, 0, 50))
            assert b["facts"] == {"f.small_card_10m": 0}
            _, b = await n.post(card(3, 1, 60))
            _, b = await n.post(card(4, 2, 500, card_id="K-2"))
            assert b["facts"] == {"f.small_card_10m": 0} and b["decision"] == "APPROVE"
            _, b = await n.post(card(5, 10, 5000))
            assert b["facts"] == {"f.small_card_10m": 2} and b["decision"] == "DECLINE"
            assert b["actions"] == []
            _, b = await n.post(card(6, 11, 5000))
            assert b["facts"] == {"f.small_card_10m": 1}
            _, b = await n.post(n.transfer(7, 13, 5))
            assert b["facts"] == {"f.small_card_10m": None}
    run(go())


def test_compile_failure_422(client, monkeypatch):
    import app.compiler as comp
    monkeypatch.setattr(comp, "API_KEY", "")
    monkeypatch.setattr(comp, "OR_KEYS", [])

    async def go():
        async with client:
            n = Night(client, rules=["TEST: an uncompilable unseeded text " + uuid.uuid4().hex])
            st, b = await n.start()
            assert (st, b) == (422, {"error": "COMPILATION_FAILED"})
            assert await n.start() == (422, {"error": "COMPILATION_FAILED"})
            _, b = await n.post(n.transfer(2, 1, 100))
            assert b["decision"] == "APPROVE" and b["matched_rules"] == [] and b["facts"] == {}
    run(go())


def _slow_model(monkeypatch, delays):
    """Fake Gemini: each text compiles to 'hold transfers of 20000 or more' after delays[text] seconds."""
    import app.compiler as comp
    monkeypatch.setattr(comp, "API_KEY", "x")
    monkeypatch.setattr(comp, "API_KEYS", ["x"])
    monkeypatch.setattr(comp, "OR_KEYS", [])
    monkeypatch.setattr(comp, "CHUNK", 1)

    async def fake(model, items, key=None):
        await asyncio.sleep(max(delays.get(it["text"], 0) for it in items))
        body = {"when": {"fact": "event.amount", "op": "gte", "value": 20000},
                "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}, "stop": False}
        return {it["text"]: comp._normalize(body) for it in items}
    monkeypatch.setattr(comp, "_call_model", fake)


def test_slow_compile_acks_and_later_events_wait(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "REQUEST_BUDGET_S", 0.5)
    slow = "TEST: slow rule " + uuid.uuid4().hex
    _slow_model(monkeypatch, {slow: 0.8})

    async def go():
        async with client:
            n = Night(client, rules=[slow])
            t0 = time.monotonic()
            assert await n.start() == (200, {"decision": "ACK", "reason_codes": ["NONE"],
                                             "matched_rules": [], "actions": []})
            assert time.monotonic() - t0 < 0.75
            _, b = await n.post(n.transfer(2, 1, 20000))  # waits for the compile inside its budget
            assert (b["decision"], b["matched_rules"]) == ("HOLD", ["R0"])
    run(go())


def test_slow_compile_uses_rules_compiled_so_far(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "REQUEST_BUDGET_S", 0.4)
    slow = "TEST: very slow rule " + uuid.uuid4().hex
    _slow_model(monkeypatch, {slow: 2.0})

    async def go():
        async with client:
            n = Night(client, rules=[RULE_HOLD_BIG, slow])
            st, b = await n.start()
            assert st == 200 and b["decision"] == "ACK"
            _, b = await n.post(n.transfer(2, 1, 20000))  # slow rule not ready: R0 only
            assert (b["decision"], b["matched_rules"]) == ("HOLD", ["R0"])
            await asyncio.sleep(2.0)
            _, b = await n.post(n.transfer(3, 2, 20000))  # now both
            assert (b["decision"], b["matched_rules"]) == ("HOLD", ["R0", "R1"])
    run(go())


def test_out_of_quota_pairs_are_skipped_and_all_out_fails_fast(client, monkeypatch):
    import app.compiler as comp
    monkeypatch.setattr(comp, "API_KEY", "x")
    monkeypatch.setattr(comp, "API_KEYS", ["k1", "k2"])
    monkeypatch.setattr(comp, "MODELS", ["m1", "m2"])
    monkeypatch.setattr(comp, "OR_KEYS", [])
    monkeypatch.setattr(comp, "_dead", {("m1", "k1"): time.monotonic() + 999, ("m1", "k2"): time.monotonic() + 999})
    assert {comp._pick()[0] for _ in range(4)} == {"m2"}
    comp._dead.update({("m2", "k1"): time.monotonic() + 999, ("m2", "k2"): time.monotonic() + 999})
    assert comp._pick() is None

    async def go():
        async with client:
            n = Night(client, rules=["TEST: no quota anywhere " + uuid.uuid4().hex])
            t0 = time.monotonic()
            assert await n.start() == (422, {"error": "COMPILATION_FAILED"})
            assert time.monotonic() - t0 < 1.0
    run(go())


def test_backup_provider_takes_over_when_gemini_is_out(monkeypatch):
    import app.compiler as comp
    monkeypatch.setattr(comp, "API_KEY", "x")
    monkeypatch.setattr(comp, "API_KEYS", ["k1"])
    monkeypatch.setattr(comp, "MODELS", ["m1"])
    monkeypatch.setattr(comp, "OR_KEYS", ["or1", "or2"])
    monkeypatch.setattr(comp, "OR_MODELS", ["a/b:free", "c/d:free"])
    monkeypatch.setattr(comp, "_dead", {})
    assert comp._pick() == ("m1", "k1")                      # Gemini first
    assert comp._pick(prefer_backup=True)[0] == "a/b:free"   # preferred backup model
    comp._dead[("m1", "k1")] = time.monotonic() + 999
    assert {comp._pick()[1] for _ in range(4)} == {"or1", "or2"}  # Gemini out: backup keys rotate
    comp._dead.update({("a/b:free", "or1"): time.monotonic() + 999,
                       ("a/b:free", "or2"): time.monotonic() + 999})
    assert comp._pick()[0] == "c/d:free"                     # next backup model
    comp._dead.update({("c/d:free", "or1"): time.monotonic() + 999,
                       ("c/d:free", "or2"): time.monotonic() + 999})
    assert comp._pick() is None
