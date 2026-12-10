"""Replay a Night file against the service and compare with the expected answers.

usage: python -m tests.replay <night.json> [base_url] [--seed]
  base_url omitted -> in-process app.  --seed -> pre-load Night 0 compiled rules (no API key needed).
"""
import asyncio
import json
import sys
import time
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")

NIGHT0_COMPILED = {
    "R-ATO-02": {"when": {"all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                 {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True},
    "R-ATO-03": {"when": {"all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}, "stop": False},
}


def seed(night):
    from app.compiler import seed_cache
    for d in night["deliveries"]:
        ev = d["event"]
        rs = ev.get("rules") or (ev.get("config") or {}).get("rules")
        if rs:
            for r in rs["rules"]:
                seed_cache(r["text"], NIGHT0_COMPILED[r["id"]])


def compare(exp_status, exp, status, got):
    errs = []
    if status != exp_status:
        errs.append(f"status {status} != {exp_status}")
        return errs
    if "error" in exp:
        if got.get("error") != exp["error"]:
            errs.append(f"error {got.get('error')} != {exp['error']}")
        return errs
    for k in GRADED:
        if k in exp and exp[k] is not None and got.get(k) != exp[k]:
            errs.append(f"{k}: got {got.get(k)!r} expected {exp[k]!r}")
    for k, v in (exp.get("facts") or {}).items():
        if (got.get("facts") or {}).get(k, None) != v:
            errs.append(f"facts.{k}: got {(got.get('facts') or {}).get(k)!r} expected {v!r}")
    return errs


def _summarize_event(ev):
    typ = ev.get("type")
    parts = []
    if ev.get("ts"):
        parts.append(f"ts={ev['ts']}")
    cust = ev.get("customer")
    if isinstance(cust, dict) and cust.get("id"):
        parts.append(f"customer={cust['id']}({cust.get('segment', '?')})")
    if ev.get("account_id"):
        parts.append(f"acct={ev['account_id']}")
    if "amount" in ev:
        parts.append(f"amount={ev['amount']}")
    if ev.get("rail"):
        parts.append(f"rail={ev['rail']}")
    if ev.get("entry_mode"):
        parts.append(f"mode={ev['entry_mode']}")
    if ev.get("card_id"):
        parts.append(f"card={ev['card_id']}")
    if ev.get("biller_category"):
        parts.append(f"biller={ev['biller_category']}")
    if isinstance(ev.get("counterparty"), dict):
        cp = ev["counterparty"]
        parts.append(f"cp={cp.get('account_id')}({cp.get('bank', '?')})")
    if ev.get("memo") is not None:
        parts.append(f"memo={ev['memo']!r}")
    if typ == "LOGIN":
        parts.append(f"success={ev.get('success')} device={ev.get('device_id')} geo={ev.get('geo')}")
    elif typ == "PASSWORD_RESET":
        parts.append(f"method={ev.get('method')} device={ev.get('device_id')}")
    elif typ == "DEVICE_CHANGE":
        parts.append(f"{ev.get('old_device_id')}->{ev.get('new_device_id')}")
    elif typ == "BENEFICIARY_ADD" and isinstance(ev.get("beneficiary"), dict):
        parts.append(f"beneficiary={ev['beneficiary'].get('account_id')}")
    elif typ == "ANALYST_VERDICT":
        parts.append(f"ref_seq={ev.get('ref_seq')} verdict={ev.get('verdict')}")
    elif typ in ("SESSION_START", "RULES_UPDATE"):
        rs = ev.get("rules") or (ev.get("config") or {}).get("rules") or {}
        rules = rs.get("rules") or []
        dflt = rs.get("default") or {}
        parts.append(f"ruleset={rs.get('version')} rules={len(rules)} default={dflt.get('decision')}/{dflt.get('reason')}")
        if typ == "SESSION_START":
            cfg = ev.get("config") or {}
            accts = cfg.get("accounts") or []
            parts.append(f"accounts={len(accts)} hold_cap={cfg.get('hold_capacity_per_hour')} gap_ms={cfg.get('gap_timeout_ms')}")
    return " | ".join(parts)


def _print_delivery(d, st, body, elapsed_ms, errs):
    ev = d["event"]
    seq = ev.get("seq")
    typ = ev.get("type")
    wave = d.get("wave")
    wave_tag = f" [wave={wave}]" if wave else ""
    tag = "FAIL" if errs else "OK  "
    print(f"{tag} seq {seq} ({typ}){wave_tag} -> HTTP {st} ({elapsed_ms:.0f} ms)")
    print(f"     in : {_summarize_event(ev)}")

    rs = ev.get("rules") or (ev.get("config") or {}).get("rules")
    if rs and rs.get("rules"):
        for r in rs["rules"]:
            en = "on" if r.get("enabled", True) else "off"
            print(f"     rule {r.get('id')} (p={r.get('priority')}, {en}): {r.get('text')}")

    if isinstance(body, dict) and "error" in body:
        print(f"     out: error={body.get('error')}")
    elif isinstance(body, dict):
        out_parts = [
            f"decision={body.get('decision')}",
            f"reasons={body.get('reason_codes')}",
            f"matched={body.get('matched_rules')}",
        ]
        if body.get("actions"):
            out_parts.append(f"actions={body.get('actions')}")
        if body.get("balance_after") is not None:
            out_parts.append(f"balance_after={body.get('balance_after')}")
        print(f"     out: {' | '.join(out_parts)}")
        if body.get("explanation"):
            print(f"     exp: {body.get('explanation')}")
        if body.get("facts"):
            print(f"     facts: {json.dumps(body['facts'], ensure_ascii=False, sort_keys=True)}")
    else:
        print(f"     out: {body!r}")

    if errs:
        for e in errs:
            print(f"     MISMATCH: {e}")


async def run(path, base_url=None, do_seed=False, fresh_session=True):
    night = json.load(open(path, encoding="utf-8"))
    if do_seed:
        seed(night)
    if base_url:
        client = httpx.AsyncClient(base_url=base_url, timeout=10)
        target = base_url
    else:
        from app.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)
        target = "in-process app"
    sid = f"T-{uuid.uuid4().hex[:8]}" if fresh_session else None
    deliveries = night["deliveries"]
    print(f"=== Night Watch Replay ===")
    print(f"File   : {path}")
    print(f"Target : {target}")
    print(f"Session: {sid or '(from file)'} | Deliveries: {len(deliveries)}")
    print("-" * 72)

    # group consecutive ooo deliveries with the same block
    groups, i = [], 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "ooo":
            blk = [d]
            j = i + 1
            while j < len(deliveries) and deliveries[j].get("wave") == "ooo" and deliveries[j].get("block") == d.get("block"):
                blk.append(deliveries[j])
                j += 1
            groups.append(blk)
            i = j
        else:
            groups.append([d])
            i += 1
    fails = 0
    latencies = []
    t_all = time.perf_counter()

    async def send(d, delay):
        await asyncio.sleep(delay)
        ev = dict(d["event"])
        if sid:
            ev["session_id"] = sid
        t0 = time.perf_counter()
        r = await client.post("/decide", content=json.dumps(ev))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        try:
            body = r.json()
        except Exception:
            body = {"_raw": r.text}
        return d, r.status_code, body, elapsed_ms

    async with client:
        for g in groups:
            results = await asyncio.gather(*(send(d, k * 0.05) for k, d in enumerate(g)))
            for d, st, body, elapsed_ms in results:
                latencies.append(elapsed_ms)
                errs = compare(d["status"], d["body"], st, body)
                if errs:
                    fails += 1
                _print_delivery(d, st, body, elapsed_ms, errs)

    total_ms = (time.perf_counter() - t_all) * 1000.0
    avg_ms = sum(latencies) / len(latencies) if latencies else 0.0
    max_ms = max(latencies) if latencies else 0.0
    print("-" * 72)
    print(
        f"{len(deliveries) - fails}/{len(deliveries)} deliveries match | "
        f"total={total_ms:.0f} ms | avg={avg_ms:.0f} ms | max={max_ms:.0f} ms"
    )
    return fails


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sys.exit(1 if asyncio.run(run(args[0], args[1] if len(args) > 1 else None, "--seed" in sys.argv)) else 0)
