"""Focused unit cases for the Night Watch validation and decision core."""

from app.engine import MISSING, eval_leaf, evaluate
from app.facts import FactContext
from app.session import Session, epoch
from app.validator import ValidationError, validate_accounts, validate_shape


TS = "2026-12-10T22:30:00+06:00"


def customer(customer_id="C-1"):
    return {
        "id": customer_id,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 365,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }


def ruleset():
    return {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}


def config(*, balance=1000, hold_capacity=5):
    return {
        "night_start": TS,
        "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": hold_capacity,
        "gap_timeout_ms": 1500,
        "accounts": [
            {"account_id": "A-1", "customer_id": "C-1", "balance": balance},
            {"account_id": "A-2", "customer_id": "C-2", "balance": 500},
        ],
        "rules": ruleset(),
    }


def session_start(session_id="S-1", cfg=None):
    return {
        "session_id": session_id,
        "seq": 1,
        "type": "SESSION_START",
        "ts": TS,
        "received_at": TS,
        "config": cfg or config(),
    }


def transfer(seq, *, amount=100, ts=TS, rail="NPSB"):
    return {
        "session_id": "S-1",
        "seq": seq,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": customer(),
        "account_id": "A-1",
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "A-2",
            "bank": "Example Bank",
            "name": "Example Payee",
            "first_seen": None,
        },
    }


def rule(decision, *, freeze=False, threshold=1):
    return {
        "id": "R-1",
        "when": {
            "all": [
                {"fact": "event.type", "op": "eq", "value": "TRANSFER"},
                {"fact": "event.amount", "op": "gte", "value": threshold},
            ]
        },
        "decision": decision,
        "reason": "ACCOUNT_TAKEOVER",
        "stop": True,
        "freeze": freeze,
    }


def start_session(*, balance=1000, hold_capacity=5, compiled=()):
    session = Session("S-1", config(balance=balance, hold_capacity=hold_capacity))
    status, body = session.process(session_start(), list(compiled))
    assert status == 200
    assert body["decision"] == "ACK"
    return session


def test_validate_accepts_session_start_with_complete_config():
    validate_shape(session_start())


def test_validate_reports_missing_envelope_field():
    event = session_start()
    del event["received_at"]

    try:
        validate_shape(event)
    except ValidationError as exc:
        assert exc.code == "MISSING_FIELD"
    else:
        raise AssertionError("missing received_at should be rejected")


def test_validate_rejects_boolean_sequence_as_invalid_integer():
    event = session_start()
    event["seq"] = True

    try:
        validate_shape(event)
    except ValidationError as exc:
        assert exc.code == "INVALID_FIELD"
    else:
        raise AssertionError("boolean seq should be rejected")


def test_validate_rejects_timestamp_without_dhaka_offset():
    event = session_start()
    event["ts"] = "2026-12-10T22:30:00Z"

    try:
        validate_shape(event)
    except ValidationError as exc:
        assert exc.code == "INVALID_FIELD"
    else:
        raise AssertionError("non-Dhaka timestamp should be rejected")


def test_validate_rejects_unknown_event_type():
    event = session_start()
    event["type"] = "TRANSFER_NOW"

    try:
        validate_shape(event)
    except ValidationError as exc:
        assert exc.code == "UNKNOWN_TYPE"
    else:
        raise AssertionError("unknown event type should be rejected")


def test_validate_accounts_rejects_unknown_transfer_account():
    event = transfer(2)

    try:
        validate_accounts(event, {"A-2": {}})
    except ValidationError as exc:
        assert exc.code == "UNKNOWN_ACCOUNT"
    else:
        raise AssertionError("unknown source account should be rejected")


def test_rule_equality_does_not_treat_boolean_as_number():
    assert eval_leaf(True, "eq", 1) is False
    assert eval_leaf(1, "eq", True) is False


def test_contains_any_is_case_insensitive_and_unicode_normalized():
    assert eval_leaf("CAFÉ", "contains_any", ["cafe\u0301"])


def test_is_missing_matches_null_and_missing_but_not_falsey_values():
    assert eval_leaf(MISSING, "is_missing", None)
    assert eval_leaf(None, "is_missing", None)
    assert eval_leaf(0, "is_missing", None) is False
    assert eval_leaf(False, "is_missing", None) is False


def test_nested_all_any_not_condition_evaluates_expected_branch():
    facts = {"amount": 100, "channel": "NPSB"}
    condition = {
        "all": [
            {"fact": "amount", "op": "gte", "value": 100},
            {
                "any": [
                    {"fact": "channel", "op": "eq", "value": "RTGS"},
                    {"not": {"fact": "amount", "op": "lt", "value": 100}},
                ]
            },
        ]
    }

    assert evaluate(condition, lambda name: facts.get(name, MISSING))


def test_approved_transfer_debits_source_and_credits_internal_destination():
    session = start_session()
    status, body = session.process(transfer(2, rail="INTERNAL"))

    assert status == 200
    assert body["decision"] == "APPROVE"
    assert body["balance_after"] == 900
    assert session.available == {"A-1": 900, "A-2": 600}


def test_insufficient_funds_decline_does_not_change_balance():
    session = start_session(balance=50)
    _, body = session.process(transfer(2, amount=100))

    assert body["decision"] == "DECLINE"
    assert body["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert body["balance_after"] == 50


def test_hold_then_fraud_verdict_returns_funds_to_source_account():
    session = start_session(compiled=[rule("HOLD")])
    _, held = session.process(transfer(2, amount=200))
    assert held["decision"] == "HOLD"
    assert held["balance_after"] == 800

    verdict = {
        "session_id": "S-1",
        "seq": 3,
        "type": "ANALYST_VERDICT",
        "ts": TS,
        "received_at": TS,
        "ref_seq": 2,
        "verdict": "FRAUD",
    }
    _, ack = session.process(verdict)

    assert ack["decision"] == "ACK"
    assert session.available["A-1"] == 1000
    assert session.holds[2]["open"] is False


def test_decline_freezes_account_and_later_money_out_is_declined():
    session = start_session(compiled=[rule("DECLINE", freeze=True)])
    _, first = session.process(transfer(2, amount=200))
    _, second = session.process(transfer(3, amount=100))

    assert first["decision"] == "DECLINE"
    assert first["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert second["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert second["balance_after"] == 1000


def test_hold_capacity_falls_back_to_approve_after_limit():
    session = start_session(hold_capacity=1, compiled=[rule("HOLD")])
    _, first = session.process(transfer(2, amount=100))
    _, second = session.process(transfer(3, amount=100))

    assert first["decision"] == "HOLD"
    assert second["decision"] == "APPROVE"
    assert second["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert second["balance_after"] == 800


def test_outgoing_count_feature_includes_ten_minute_boundary():
    session = start_session()
    boundary = transfer(2, ts="2026-12-10T22:20:00+06:00")
    too_old = transfer(3, ts="2026-12-10T22:19:59+06:00")
    session.history.extend([(boundary, epoch(boundary["ts"])), (too_old, epoch(too_old["ts"]))])
    current = transfer(4, ts=TS)
    context = FactContext(session, current, epoch(TS))

    assert context.lookup("f.out_count_10m") == 1


def test_reason_codes_come_only_from_rules_with_the_winning_decision():
    rules = []
    for rid, decision, reason in (("R-A", "HOLD", "DORMANT_REACTIVATION"),
                                  ("R-B", "DECLINE", "MULE_ACTIVITY"),
                                  ("R-C", "HOLD", "SOCIAL_ENGINEERING_SCAM"),
                                  ("R-D", "DECLINE", "ACCOUNT_TAKEOVER")):
        r = rule(decision)
        r.update(id=rid, reason=reason, stop=False)
        rules.append(r)
    session = start_session(compiled=rules)
    _, body = session.process(transfer(2, amount=100))

    assert body["decision"] == "DECLINE"
    assert body["reason_codes"] == ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]
    assert body["matched_rules"] == ["R-A", "R-B", "R-C", "R-D"]


def test_reason_codes_drop_none_when_other_reasons_present():
    rules = []
    for rid, decision, reason in (("R-1", "HOLD", "NONE"),
                                  ("R-2", "HOLD", "MULE_ACTIVITY")):
        r = rule(decision)
        r.update(id=rid, reason=reason, stop=False)
        rules.append(r)
    session = start_session(compiled=rules)
    _, body = session.process(transfer(2, amount=100))

    assert body["decision"] == "HOLD"
    assert body["reason_codes"] == ["MULE_ACTIVITY"]
    assert body["matched_rules"] == ["R-1", "R-2"]
