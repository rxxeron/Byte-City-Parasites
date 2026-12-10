"""Per-night state, ordering, idempotency and the decision pipeline."""
import asyncio
import json
import logging
import time
from datetime import datetime

from .compiler import compiled_so_far
from .engine import MISSING, collect_facts, evaluate
from .facts import FactContext
from .keywords import MONEY_IN_TYPES, MONEY_OUT_TYPES, is_reportable_fact

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
log = logging.getLogger("nightwatch.session")


def epoch(ts: str) -> int:
    return int(datetime.fromisoformat(ts).timestamp())


def canonical(ev) -> str:
    """Payload identity for duplicate detection (received_at is network metadata)."""
    body = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Ruleset:
    def __init__(self, default, rules):
        self.default = default  # {"decision","reason"}
        # rules: list of compiled dicts sorted by (priority, id), enabled only
        self.rules = rules
        names = []
        for r in rules:
            collect_facts(r["when"], names)
        self.fact_names = [n for n in names if is_reportable_fact(n)]


class Session:
    def __init__(self, session_id, config):
        self.id = session_id
        self.config = config
        self.gap_s = max(0, config.get("gap_timeout_ms", 1500)) / 1000.0
        self.capacity = config.get("hold_capacity_per_hour", 0)
        self.accounts = {a["account_id"]: a for a in config["accounts"]}
        self.available = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.frozen = set()
        self.holds = {}  # seq -> {"account","amount","open","internal_to"}
        self.holds_per_hour = {}
        self.confirmed_fraud = set()
        self.ruleset = None  # Ruleset or None (no rules -> default)
        # A ruleset still compiling after its request answered: (task, rules_json, default, start)
        self.job = None
        self.default = {"decision": "APPROVE", "reason": "NONE"}
        self.history = []  # (event, epoch) in seq order
        self.stored = {}  # seq -> (canonical, status, body)
        self.events = {}  # seq -> event (processed)
        self.next_seq = 1
        self.pending = {}  # seq -> canonical of the copy waiting for its turn
        self.cond = asyncio.Condition()
        self.gap_deadline = None
        self.last_touch = time.monotonic()

    # ---------------------------------------------------------------- pipeline
    def process(self, ev, compiled=None, job=None, rules=None):
        """Process one in-order event. Returns (status, body).
        job: the compile task of this SESSION_START / RULES_UPDATE when it is still running.
        rules: the Ruleset a money-out event uses (see settle_rules); default self.ruleset."""
        t = ev["type"]
        status, body = 200, None
        if t == "SESSION_START":
            status, body = self._apply_ruleset(ev["config"]["rules"], compiled, start=True, job=job)
        elif t == "RULES_UPDATE":
            status, body = self._apply_ruleset(ev["rules"], compiled, start=False, job=job)
        elif t == "ANALYST_VERDICT":
            self._verdict(ev)
            body = dict(ACK)
        elif t in MONEY_IN_TYPES:
            body = self._money_in(ev)
        elif t in MONEY_OUT_TYPES:
            body = self._money_out(ev, self.ruleset if rules is None else rules)
        else:
            body = dict(ACK)
        self.history.append((ev, epoch(ev["ts"])))
        self.events[ev["seq"]] = ev
        return status, body

    def _apply_ruleset(self, rules_json, compiled, start, job=None):
        if isinstance(rules_json, dict) and isinstance(rules_json.get("default"), dict):
            d = rules_json["default"]
            default = {"decision": d.get("decision", "APPROVE"), "reason": d.get("reason", "NONE")}
        else:
            default = {"decision": "APPROVE", "reason": "NONE"}
        if job is not None:
            # Still compiling: ACK now; events that need rules wait for it (settle_rules).
            if start:
                self.default = default
                self.ruleset = None
            self.job = (job, rules_json, default, start)
            return 200, dict(ACK)
        self.job = None
        if compiled is None:
            if start:
                self.default = default
                self.ruleset = None
            return 422, {"error": "COMPILATION_FAILED"}
        self.default = default
        self.ruleset = Ruleset(default, compiled)
        return 200, dict(ACK)

    def _verdict(self, ev):
        ref = ev["ref_seq"]
        if ref >= ev["seq"]:
            return
        h = self.holds.get(ref)
        if h is not None and h["open"]:
            h["open"] = False
            if ev["verdict"] == "FRAUD":
                self.available[h["account"]] += h["amount"]
            else:
                if h["internal_to"] is not None:
                    self.available[h["internal_to"]] += h["amount"]
        if ev["verdict"] == "FRAUD":
            target = self.events.get(ref)
            if target is not None and target["type"] == "TRANSFER":
                self.confirmed_fraud.add(target["counterparty"]["account_id"])

    def _money_in(self, ev):
        acc = ev["account_id"]
        self.available[acc] += ev["amount"]
        return {
            "decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
            "actions": [], "balance_after": self.available[acc], "facts": {},
            "explanation": f"APPROVE: incoming {ev['type']} of {ev['amount']} credited to {acc}.",
        }

    async def settle_rules(self, deadline):
        """Before an event reaches the rule engine: wait (until deadline, loop time) for a
        ruleset that is still compiling. Returns the Ruleset this event uses, or None to
        use self.ruleset. If it is still not done, the event uses the rules compiled so far."""
        if self.job is None:
            return None
        task, rules_json, default, start = self.job
        loop = asyncio.get_running_loop()
        if not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), max(deadline - loop.time(), 0.01))
            except (asyncio.TimeoutError, TimeoutError):
                pass
            except Exception:  # noqa: BLE001
                pass
        if task.done():
            self.job = None
            compiled = None
            if not task.cancelled() and task.exception() is None:
                compiled = task.result()
            if compiled is not None:
                self.default = default
                self.ruleset = Ruleset(default, compiled)
                log.info("session %s: ruleset %s ready (%d rules)", self.id,
                         rules_json.get("version"), len(compiled))
            elif start:
                self.ruleset = None
                log.error("session %s: ruleset %s never compiled; default only", self.id,
                          rules_json.get("version"))
            else:
                log.error("session %s: ruleset %s never compiled; previous stays", self.id,
                          rules_json.get("version"))
            return None
        part = compiled_so_far(rules_json)
        log.warning("session %s: ruleset %s still compiling; using %d compiled rules for this event",
                    self.id, rules_json.get("version"), len(part))
        return Ruleset(default, part)

    def reaches_rules(self, ev):
        """Whether a money-out event will get past the frozen and funds checks."""
        acc = ev.get("account_id")
        return acc not in self.frozen and self.available.get(acc, 0) >= ev.get("amount", 0)

    def _money_out(self, ev, rs):
        acc = ev["account_id"]
        amt = ev["amount"]
        if acc in self.frozen:
            return {
                "decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                "actions": [], "balance_after": self.available[acc], "facts": {},
                "explanation": f"DECLINE: account {acc} is frozen.",
            }
        if self.available[acc] < amt:
            return {
                "decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                "actions": [], "balance_after": self.available[acc], "facts": {},
                "explanation": f"DECLINE: available balance {self.available[acc]} is lower than amount {amt}.",
            }

        # step 4: rule engine
        ctx = FactContext(self, ev, epoch(ev["ts"]))
        matched = []
        rules = rs.rules if rs else []
        for r in rules:
            if evaluate(r["when"], ctx.lookup):
                matched.append(r)
                if r["stop"]:
                    break
        if matched:
            decision = max((r["decision"] for r in matched), key=lambda d: SEVERITY[d])
            # Only rules whose decision won give reasons (organizers' clarification, 10 Dec);
            # matched_rules still lists every matched rule.
            reasons = []
            for r in matched:
                if r["decision"] == decision and r["reason"] not in reasons:
                    reasons.append(r["reason"])
            if len(reasons) > 1 and "NONE" in reasons:
                reasons.remove("NONE")
        else:
            default = rs.default if rs else self.default
            decision = default["decision"]
            reasons = [default["reason"]]
        matched_ids = [r["id"] for r in matched]
        facts = {}
        if rs:
            for n in rs.fact_names:
                v = ctx.lookup(n)
                facts[n] = None if v is MISSING else v

        # step 5: hold capacity (by Dhaka hour of the event)
        if decision == "HOLD":
            hour = ev["ts"][:13]
            used = self.holds_per_hour.get(hour, 0)
            if used >= self.capacity:
                decision = "APPROVE"
                reasons = ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.holds_per_hour[hour] = used + 1

        # step 6: freeze
        actions = []
        if decision == "DECLINE" and any(
                r["decision"] == "DECLINE" and r.get("freeze") for r in matched):
            actions = [{"type": "FREEZE", "account_id": acc}]
            self.frozen.add(acc)

        # step 7: apply
        internal_to = None
        if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.available[acc] -= amt
            if internal_to is not None:
                self.available[internal_to] += amt
        elif decision == "HOLD":
            self.available[acc] -= amt
            self.holds[ev["seq"]] = {"account": acc, "amount": amt, "open": True,
                                     "internal_to": internal_to}

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        if matched_ids:
            expl = f"{decision} by {', '.join(matched_ids)} ({', '.join(reasons)})"
        else:
            expl = f"{decision} by default ({', '.join(reasons)})"
        if fact_txt:
            expl += f"; facts: {fact_txt}"
        expl += "."
        return {
            "decision": decision, "reason_codes": reasons, "matched_rules": matched_ids,
            "actions": actions, "balance_after": self.available[acc], "facts": facts,
            "explanation": expl,
        }
