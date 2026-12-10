"""Suite 02: Validation & Error Responses (7 marks — Problem Statement §8.4)."""

from __future__ import annotations

import copy

from client import (
    NightWatchClient,
    TestCase,
    assert_ack,
    assert_error,
    assert_money_decision,
    dhaka_ts,
    ev_analyst_verdict,
    ev_card_txn,
    ev_login,
    ev_mfs_cashout,
    ev_session_end,
    ev_session_start,
    ev_transfer,
    make_customer,
    make_ruleset,
    make_sid,
)


def _start_basic_session(client: NightWatchClient, prefix: str) -> tuple[str, dict]:
    sid = make_sid(prefix)
    cust = make_customer("C-101")
    r = client.decide(
        ev_session_start(
            sid,
            accounts=[{"account_id": "A-101", "customer_id": "C-101", "balance": 50000}],
            rules=make_ruleset([]),
        )
    )
    assert_ack(r, f"{prefix} SESSION_START")
    return sid, cust


def test_malformed_json(client: NightWatchClient) -> None:
    # Broken JSON syntax
    r1 = client.decide(None, raw_body=b"{not valid json")
    assert_error(r1, 400, "MALFORMED_JSON", "broken json")

    # Valid JSON but array, not object
    r2 = client.decide(None, raw_body=b"[1, 2, 3]")
    assert_error(r2, 400, "MALFORMED_JSON", "json array")

    # Valid JSON but string primitive
    r3 = client.decide(None, raw_body=b'"hello"')
    assert_error(r3, 400, "MALFORMED_JSON", "json string")


def test_unknown_session(client: NightWatchClient) -> None:
    cust = make_customer("C-101")
    ev = ev_login(make_sid("NO-START"), 2, dhaka_ts(22, 1), cust)
    r = client.decide(ev)
    assert_error(r, 400, "UNKNOWN_SESSION", "event before SESSION_START")


def test_unknown_type(client: NightWatchClient) -> None:
    sid, cust = _start_basic_session(client, "VAL-TYPE")
    ev = ev_login(sid, 2, dhaka_ts(22, 1), cust)
    ev["type"] = "WIRE_TRANSFER"
    r = client.decide(ev)
    assert_error(r, 400, "UNKNOWN_TYPE", "unknown event type")


def test_missing_fields_and_null_required(client: NightWatchClient) -> None:
    sid, cust = _start_basic_session(client, "VAL-MISS")

    # Missing required envelope field (seq)
    ev1 = ev_login(sid, 2, dhaka_ts(22, 1), cust)
    del ev1["seq"]
    assert_error(client.decide(ev1), 400, "MISSING_FIELD", "missing seq")

    # Required field present with value null
    ev2 = ev_transfer(sid, 2, dhaka_ts(22, 1), cust)
    ev2["amount"] = None
    assert_error(client.decide(ev2), 400, "MISSING_FIELD", "amount=null")

    # counterparty.first_seen key omitted (key itself is required per §7.6!)
    ev3 = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, cp_first_seen=None)
    del ev3["counterparty"]["first_seen"]
    assert_error(client.decide(ev3), 400, "MISSING_FIELD", "missing counterparty.first_seen key")

    # Missing verdict on ANALYST_VERDICT
    ev4 = ev_analyst_verdict(sid, 2, dhaka_ts(22, 1), ref_seq=1, verdict="FRAUD")
    del ev4["verdict"]
    assert_error(client.decide(ev4), 400, "MISSING_FIELD", "missing verdict")

    # Verify NONE of those 400s consumed seq=2! Now send a valid seq=2:
    ev_valid = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, amount=1000, cp_first_seen=None, memo=None, include_memo=True)
    r_ok = client.decide(ev_valid)
    assert_money_decision(
        r_ok,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=49000,
        label="valid seq=2 after 400 errors (memo=null, first_seen=null)",
    )

    # Also verify memo completely absent is valid, and extra unknown fields are ignored
    ev_absent_memo = ev_transfer(sid, 3, dhaka_ts(22, 2), cust, amount=1000, include_memo=False)
    ev_absent_memo["extra_unlisted_field"] = {"foo": "bar"}
    r_ok2 = client.decide(ev_absent_memo)
    assert_money_decision(
        r_ok2,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=48000,
        label="valid seq=3 with absent memo and extra unlisted field",
    )


def test_invalid_fields(client: NightWatchClient) -> None:
    sid, cust = _start_basic_session(client, "VAL-INV")

    # Non-positive amount (0)
    ev0 = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, amount=0)
    assert_error(client.decide(ev0), 400, "INVALID_FIELD", "amount=0")

    # Negative amount
    ev_neg = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, amount=-500)
    assert_error(client.decide(ev_neg), 400, "INVALID_FIELD", "amount=-500")

    # Non-integer amount (float)
    ev_flt = ev_transfer(sid, 2, dhaka_ts(22, 1), cust)
    ev_flt["amount"] = 100.5
    assert_error(client.decide(ev_flt), 400, "INVALID_FIELD", "amount=100.5")

    # Boolean amount (in Python isinstance(True, int) is True — classic bug!)
    ev_bool = ev_transfer(sid, 2, dhaka_ts(22, 1), cust)
    ev_bool["amount"] = True
    assert_error(client.decide(ev_bool), 400, "INVALID_FIELD", "amount=true (boolean)")

    # Unknown rail
    ev_rail = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, rail="SWIFT")
    assert_error(client.decide(ev_rail), 400, "INVALID_FIELD", "unknown rail")

    # Unknown entry_mode
    ev_em = ev_card_txn(sid, 2, dhaka_ts(22, 1), cust, entry_mode="CHIP")
    assert_error(client.decide(ev_em), 400, "INVALID_FIELD", "unknown entry_mode")

    # Malformed timestamp
    ev_ts = ev_login(sid, 2, "not-a-timestamp", cust)
    assert_error(client.decide(ev_ts), 400, "INVALID_FIELD", "malformed timestamp")

    # Unknown verdict
    ev_v = ev_analyst_verdict(sid, 2, dhaka_ts(22, 1), ref_seq=1, verdict="MAYBE")
    assert_error(client.decide(ev_v), 400, "INVALID_FIELD", "unknown verdict")

    # Non-boolean success
    ev_s = ev_login(sid, 2, dhaka_ts(22, 1), cust)
    ev_s["success"] = "yes"
    assert_error(client.decide(ev_s), 400, "INVALID_FIELD", "non-boolean success")

    # Ensure seq=2 is STILL unconsumed and works cleanly
    r_ok = client.decide(ev_login(sid, 2, dhaka_ts(22, 1), cust))
    assert_ack(r_ok, "valid seq=2 after INVALID_FIELD errors")


def test_unknown_account(client: NightWatchClient) -> None:
    sid, cust = _start_basic_session(client, "VAL-ACCT")

    # Unknown source account_id on money event
    ev1 = ev_mfs_cashout(sid, 2, dhaka_ts(22, 1), cust, account_id="A-999")
    assert_error(client.decide(ev1), 400, "UNKNOWN_ACCOUNT", "unknown source account_id")

    # Unknown counterparty.account_id on INTERNAL transfer
    ev2 = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, account_id="A-101", rail="INTERNAL", cp_account_id="A-999")
    assert_error(client.decide(ev2), 400, "UNKNOWN_ACCOUNT", "unknown INTERNAL counterparty")

    # External bank account on NPSB is VALID
    ev3 = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, account_id="A-101", rail="NPSB", cp_account_id="X-999")
    r_ok = client.decide(ev3)
    assert_money_decision(r_ok, decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=40000, label="NPSB to X-999")


def test_payload_mismatch_409(client: NightWatchClient) -> None:
    sid, cust = _start_basic_session(client, "VAL-MISMATCH")

    ev_orig = ev_transfer(sid, 2, dhaka_ts(22, 1), cust, amount=5000)
    r1 = client.decide(ev_orig)
    assert_money_decision(r1, decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=45000, label="original seq=2")

    # Same seq=2 with modified amount -> 409 PAYLOAD_MISMATCH
    ev_diff = copy.deepcopy(ev_orig)
    ev_diff["amount"] = 6000
    r2 = client.decide(ev_diff)
    assert_error(r2, 409, "PAYLOAD_MISMATCH", "same seq different amount")

    # Confirm state was not corrupted by mismatch
    r3 = client.decide(ev_session_end(sid, 3, dhaka_ts(22, 2)))
    assert_ack(r3, "SESSION_END after PAYLOAD_MISMATCH")


TESTS: list[TestCase] = [
    TestCase("malformed_json_400", "Validation", test_malformed_json),
    TestCase("unknown_session_400", "Validation", test_unknown_session),
    TestCase("unknown_type_400", "Validation", test_unknown_type),
    TestCase("missing_fields_and_seq_not_consumed", "Validation", test_missing_fields_and_null_required),
    TestCase("invalid_fields_including_bool_amount", "Validation", test_invalid_fields),
    TestCase("unknown_account_source_and_internal_cp", "Validation", test_unknown_account),
    TestCase("payload_mismatch_409", "Validation", test_payload_mismatch_409),
]
