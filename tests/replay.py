"""Replay a Night file against the service and compare with the expected answers.

usage: python -m tests.replay <night.json> [base_url] [--seed]
  base_url omitted -> in-process app.  --seed -> pre-load Night 0 compiled rules (no API key needed).
"""
import asyncio
import json
import sys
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


async def run(path, base_url=None, do_seed=False, fresh_session=True):
    night = json.load(open(path, encoding="utf-8"))
    if do_seed:
        seed(night)
    if base_url:
        client = httpx.AsyncClient(base_url=base_url, timeout=10)
    else:
        from app.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)
    sid = f"T-{uuid.uuid4().hex[:8]}" if fresh_session else None
    deliveries = night["deliveries"]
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

    async def send(d, delay):
        await asyncio.sleep(delay)
        ev = dict(d["event"])
        if sid:
            ev["session_id"] = sid
        r = await client.post("/decide", content=json.dumps(ev))
        try:
            body = r.json()
        except Exception:
            body = {"_raw": r.text}
        return d, r.status_code, body

    async with client:
        for g in groups:
            results = await asyncio.gather(*(send(d, k * 0.05) for k, d in enumerate(g)))
            for d, st, body in results:
                errs = compare(d["status"], d["body"], st, body)
                seq = d["event"]["seq"]
                if errs:
                    fails += 1
                    print(f"FAIL seq {seq} ({d['event']['type']}): " + "; ".join(errs))
                else:
                    print(f"ok   seq {seq} ({d['event']['type']})")
    print(f"{len(deliveries) - fails}/{len(deliveries)} deliveries match")
    return fails


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sys.exit(1 if asyncio.run(run(args[0], args[1] if len(args) > 1 else None, "--seed" in sys.argv)) else 0)
