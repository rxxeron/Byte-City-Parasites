"""HTTP client, event builders, and grader-accurate assertions for Night Watch."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

DHAKA_TZ = timezone(timedelta(hours=6))


def make_sid(prefix: str) -> str:
    """Return a unique session_id so the suite can be re-run against a live server."""
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


@dataclass
class HttpResponse:
    status: int
    body: Any
    raw_text: str
    elapsed_ms: float


class AssertionFailure(Exception):
    """Raised when a test check fails."""


class NightWatchClient:
    """Thin stdlib HTTP client for GET /health and POST /decide."""

    def __init__(self, base_url: str, timeout: float = 8.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._trace_lock = threading.Lock()
        self.trace: list[dict[str, Any]] = []

    def clear_trace(self) -> None:
        with self._trace_lock:
            self.trace.clear()

    def drain_trace(self) -> list[dict[str, Any]]:
        with self._trace_lock:
            items = list(self.trace)
            self.trace.clear()
            return items

    def _record(self, entry: dict[str, Any]) -> None:
        with self._trace_lock:
            self.trace.append(entry)

    def health(self, timeout: float = 10.0) -> HttpResponse:
        url = f"{self.base_url}/health"
        req = urllib.request.Request(url, method="GET")
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            status = e.code
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        self._record({
            "method": "GET",
            "path": "/health",
            "seq": None,
            "type": "HEALTH",
            "status": status,
            "elapsed_ms": elapsed_ms,
            "body": parsed,
            "raw_text": raw,
        })
        return HttpResponse(status=status, body=parsed, raw_text=raw, elapsed_ms=elapsed_ms)

    def decide(self, payload: Any, *, raw_body: bytes | None = None, timeout: float | None = None) -> HttpResponse:
        url = f"{self.base_url}/decide"
        data = raw_body if raw_body is not None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            status = e.code
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        ev_seq = payload.get("seq") if isinstance(payload, dict) else None
        ev_type = payload.get("type") if isinstance(payload, dict) else ("RAW" if raw_body is not None else type(payload).__name__)
        self._record({
            "method": "POST",
            "path": "/decide",
            "seq": ev_seq,
            "type": ev_type,
            "status": status,
            "elapsed_ms": elapsed_ms,
            "body": parsed,
            "raw_text": raw,
        })
        return HttpResponse(status=status, body=parsed, raw_text=raw, elapsed_ms=elapsed_ms)

    def send_wave(
        self,
        events: list[dict[str, Any]],
        stagger_ms: float = 0.0,
        timeout: float | None = None,
    ) -> list[HttpResponse]:
        """Send multiple events concurrently (with optional stagger in ms)."""
        results: list[HttpResponse | None] = [None] * len(events)

        def _worker(idx: int, ev: dict[str, Any]) -> None:
            if stagger_ms > 0 and idx > 0:
                time.sleep((stagger_ms * idx) / 1000.0)
            results[idx] = self.decide(ev, timeout=timeout)

        with ThreadPoolExecutor(max_workers=max(1, len(events))) as pool:
            futs = [pool.submit(_worker, i, ev) for i, ev in enumerate(events)]
            for f in futs:
                f.result()
        return [r for r in results if r is not None]


# ---------------------------------------------------------------------------
# Event & Timestamp Builders
# ---------------------------------------------------------------------------

def dhaka_ts(
    hour: int = 22,
    minute: int = 30,
    second: int = 0,
    day: int = 10,
    month: int = 12,
    year: int = 2026,
) -> str:
    dt = datetime(year, month, day, hour, minute, second, tzinfo=DHAKA_TZ)
    return dt.isoformat()


def add_seconds(ts_str: str, seconds: int) -> str:
    dt = datetime.fromisoformat(ts_str) + timedelta(seconds=seconds)
    return dt.isoformat()


def make_customer(
    cid: str = "C-101",
    *,
    segment: str = "SALARIED",
    age_band: str = "26-35",
    account_age_days: int = 365,
    last_active_days: int = 2,
    avg_monthly_out: int = 30000,
    home_geo: str = "Dhaka",
) -> dict[str, Any]:
    return {
        "id": cid,
        "segment": segment,
        "age_band": age_band,
        "account_age_days": account_age_days,
        "last_active_days": last_active_days,
        "avg_monthly_out": avg_monthly_out,
        "home_geo": home_geo,
    }


def make_ruleset(
    rules: list[dict[str, Any]],
    *,
    version: str = "R-1",
    default_decision: str = "APPROVE",
    default_reason: str = "NONE",
) -> dict[str, Any]:
    return {
        "version": version,
        "default": {"decision": default_decision, "reason": default_reason},
        "rules": rules,
    }


def make_rule(
    rule_id: str,
    text: str,
    *,
    priority: int = 10,
    enabled: bool = True,
) -> dict[str, Any]:
    return {
        "id": rule_id,
        "priority": priority,
        "enabled": enabled,
        "text": text,
    }


def ev_session_start(
    session_id: str,
    accounts: list[dict[str, Any]],
    rules: dict[str, Any],
    *,
    seq: int = 1,
    ts: str = "2026-12-10T22:00:00+06:00",
    received_at: str | None = None,
    night_start: str = "2026-12-10T22:00:00+06:00",
    night_end: str = "2026-12-11T04:00:00+06:00",
    hold_capacity_per_hour: int = 5,
    gap_timeout_ms: int = 1500,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SESSION_START",
        "ts": ts,
        "received_at": received_at or ts,
        "config": {
            "night_start": night_start,
            "night_end": night_end,
            "hold_capacity_per_hour": hold_capacity_per_hour,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": accounts,
            "rules": rules,
        },
    }


def ev_session_end(
    session_id: str,
    seq: int,
    ts: str,
    *,
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SESSION_END",
        "ts": ts,
        "received_at": received_at or ts,
    }


def ev_rules_update(
    session_id: str,
    seq: int,
    ts: str,
    rules: dict[str, Any],
    *,
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "RULES_UPDATE",
        "ts": ts,
        "received_at": received_at or ts,
        "rules": rules,
    }


def ev_login(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    device_id: str = "D-01",
    geo: str = "Dhaka",
    success: bool = True,
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "LOGIN",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "device_id": device_id,
        "geo": geo,
        "success": success,
    }


def ev_sim_swap(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SIM_SWAP",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
    }


def ev_device_change(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    old_device_id: str = "D-OLD",
    new_device_id: str = "D-NEW",
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "DEVICE_CHANGE",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "old_device_id": old_device_id,
        "new_device_id": new_device_id,
    }


def ev_password_reset(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    device_id: str = "D-01",
    method: str = "SMS_OTP",
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "PASSWORD_RESET",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "device_id": device_id,
        "method": method,
    }


def ev_beneficiary_add(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    account_id: str = "X-501",
    bank: str = "Eastern Bank",
    name: str = "Test Payee",
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "BENEFICIARY_ADD",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "beneficiary": {
            "account_id": account_id,
            "bank": bank,
            "name": name,
        },
    }


def ev_analyst_verdict(
    session_id: str,
    seq: int,
    ts: str,
    *,
    ref_seq: int,
    verdict: str,
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "ANALYST_VERDICT",
        "ts": ts,
        "received_at": received_at or ts,
        "ref_seq": ref_seq,
        "verdict": verdict,
    }


def ev_salary_credit(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    account_id: str = "A-101",
    amount: int = 50000,
    source: str = "ACME_CORP",
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "SALARY_CREDIT",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "account_id": account_id,
        "amount": amount,
        "source": source,
    }


def ev_remittance_in(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    account_id: str = "A-101",
    amount: int = 40000,
    source_country: str = "AE",
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "REMITTANCE_IN",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "account_id": account_id,
        "amount": amount,
        "source_country": source_country,
    }


def ev_transfer(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    account_id: str = "A-101",
    amount: int = 10000,
    rail: str = "NPSB",
    device_id: str = "D-01",
    geo: str = "Dhaka",
    cp_account_id: str = "X-501",
    cp_bank: str = "Eastern Bank",
    cp_name: str = "Rakib Traders",
    cp_first_seen: str | None = None,
    memo: str | None = "payment",
    include_memo: bool = True,
    received_at: str | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "account_id": account_id,
        "amount": amount,
        "rail": rail,
        "device_id": device_id,
        "geo": geo,
        "counterparty": {
            "account_id": cp_account_id,
            "bank": cp_bank,
            "name": cp_name,
            "first_seen": cp_first_seen,
        },
    }
    if include_memo:
        ev["memo"] = memo
    return ev


def ev_mfs_cashout(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    account_id: str = "A-101",
    amount: int = 5000,
    agent_id: str = "AG-01",
    geo: str = "Dhaka",
    memo: str | None = None,
    include_memo: bool = False,
    received_at: str | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "session_id": session_id,
        "seq": seq,
        "type": "MFS_CASHOUT",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "account_id": account_id,
        "amount": amount,
        "agent_id": agent_id,
        "geo": geo,
    }
    if include_memo:
        ev["memo"] = memo
    return ev


def ev_card_txn(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    account_id: str = "A-101",
    amount: int = 1000,
    card_id: str = "CARD-01",
    merchant_id: str = "M-01",
    merchant_category: str = "GROCERY",
    merchant_country: str = "BD",
    entry_mode: str = "ONLINE",
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "CARD_TXN",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "account_id": account_id,
        "amount": amount,
        "card_id": card_id,
        "merchant": {
            "id": merchant_id,
            "category": merchant_category,
            "country": merchant_country,
        },
        "entry_mode": entry_mode,
    }


def ev_bill_pay(
    session_id: str,
    seq: int,
    ts: str,
    customer: dict[str, Any],
    *,
    account_id: str = "A-101",
    amount: int = 2000,
    biller_category: str = "ELECTRICITY",
    received_at: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "type": "BILL_PAY",
        "ts": ts,
        "received_at": received_at or ts,
        "customer": customer,
        "account_id": account_id,
        "amount": amount,
        "biller_category": biller_category,
    }


# ---------------------------------------------------------------------------
# Assertions matching the exact grader spec
# ---------------------------------------------------------------------------

def _strict_eq(a: Any, b: Any) -> bool:
    """Strict JSON-type equality (True != 1, False != 0)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_strict_eq(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(_strict_eq(x, y) for x, y in zip(a, b))
    return a == b


def assert_eq(actual: Any, expected: Any, label: str = "") -> None:
    if not _strict_eq(actual, expected):
        prefix = f"[{label}] " if label else ""
        raise AssertionFailure(f"{prefix}expected {expected!r} ({type(expected).__name__}), got {actual!r} ({type(actual).__name__})")


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionFailure(msg)


def assert_ack(resp: HttpResponse, label: str = "") -> None:
    assert_eq(resp.status, 200, f"{label} status")
    assert_true(isinstance(resp.body, dict), f"{label} body is not JSON object: {resp.raw_text}")
    assert_eq(resp.body.get("decision"), "ACK", f"{label} decision")
    assert_eq(resp.body.get("reason_codes"), ["NONE"], f"{label} reason_codes")
    assert_eq(resp.body.get("matched_rules"), [], f"{label} matched_rules")
    assert_eq(resp.body.get("actions"), [], f"{label} actions")
    bal = resp.body.get("balance_after")
    assert_true(bal is None, f"{label} non-money event must omit balance_after or set null, got {bal!r}")


def assert_error(resp: HttpResponse, status: int, code: str, label: str = "") -> None:
    assert_eq(resp.status, status, f"{label} HTTP status")
    assert_true(isinstance(resp.body, dict), f"{label} error body not JSON object: {resp.raw_text}")
    assert_eq(resp.body.get("error"), code, f"{label} error code")


def assert_money_decision(
    resp: HttpResponse,
    *,
    decision: str,
    reason_codes: list[str],
    matched_rules: list[str],
    actions: list[dict[str, Any]] | None = None,
    balance_after: int | None = None,
    expected_facts: dict[str, Any] | None = None,
    exact_facts: bool = False,
    forbid_facts: list[str] | None = None,
    label: str = "",
) -> None:
    assert_eq(resp.status, 200, f"{label} status")
    assert_true(isinstance(resp.body, dict), f"{label} body is not JSON object: {resp.raw_text}")
    assert_eq(resp.body.get("decision"), decision, f"{label} decision")
    assert_eq(resp.body.get("reason_codes"), reason_codes, f"{label} reason_codes")
    assert_eq(resp.body.get("matched_rules"), matched_rules, f"{label} matched_rules")
    assert_eq(resp.body.get("actions"), actions if actions is not None else [], f"{label} actions")
    if balance_after is not None:
        assert_eq(resp.body.get("balance_after"), balance_after, f"{label} balance_after")
    expl = resp.body.get("explanation")
    assert_true(isinstance(expl, str) and len(expl) > 0, f"{label} money event requires non-empty string explanation, got {expl!r}")

    actual_facts = resp.body.get("facts")
    if expected_facts is not None:
        assert_true(isinstance(actual_facts, dict), f"{label} facts must be dict, got {actual_facts!r}")
        for k, v in expected_facts.items():
            assert_true(k in actual_facts, f"{label} missing fact {k!r} in {actual_facts!r}")
            assert_eq(actual_facts[k], v, f"{label} fact[{k}]")
        if exact_facts:
            extra = set(actual_facts.keys()) - set(expected_facts.keys())
            assert_true(not extra, f"{label} unexpected extra facts: {sorted(extra)} in {actual_facts!r}")
    if forbid_facts and isinstance(actual_facts, dict):
        for k in forbid_facts:
            assert_true(k not in actual_facts, f"{label} forbidden fact {k!r} should not be in facts: {actual_facts!r}")


@dataclass
class TestCase:
    name: str
    dimension: str
    fn: Any
    slow: bool = False
