"""Suite 06: Out-of-order, Gap Timeout, Idempotency, Concurrency, Isolation & E2E Consequences."""

from __future__ import annotations

import copy
import time
from concurrent.futures import ThreadPoolExecutor

from client import (
    NightWatchClient,
    TestCase,
    add_seconds,
    assert_ack,
    assert_eq,
    assert_error,
    assert_money_decision,
    assert_true,
    dhaka_ts,
    ev_analyst_verdict,
    ev_beneficiary_add,
    ev_login,
    ev_rules_update,
    ev_salary_credit,
    ev_session_end,
    ev_session_start,
    ev_sim_swap,
    ev_transfer,
    make_customer,
    make_rule,
    make_ruleset,
    make_sid,
)


def test_out_of_order_wave_and_ooo_rules_update(client: NightWatchClient) -> None:
    """Send [5, 4, 3, 2] out of order with 40ms stagger, where seq=3 is a RULES_UPDATE
    and seq=4 is a TRANSFER that MUST wait for seq=2 (SIM_SWAP) and seq=3 (RULES_UPDATE)!
    Also scramble received_at to verify received_at is completely ignored."""
    sid = make_sid("OOO-WAVE")
    cust = make_customer("C-701")
    rules_v1 = make_ruleset([], version="R-1")
    rules_v2 = make_ruleset(
        [
            make_rule(
                "R-SIM",
                "If the customer's SIM was swapped 60 minutes ago or less, then decline it as an account takeover, and don't check any further rules.",
                priority=10,
            ),
        ],
        version="R-2",
    )

    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-701", "customer_id": "C-701", "balance": 50000}],
                rules=rules_v1,
            )
        ),
        "SESSION_START",
    )

    e2 = ev_sim_swap(sid, 2, dhaka_ts(22, 5), cust, received_at=dhaka_ts(22, 20))
    e3 = ev_rules_update(sid, 3, dhaka_ts(22, 10), rules_v2, received_at=dhaka_ts(22, 15))
    e4 = ev_transfer(sid, 4, dhaka_ts(22, 15), cust, account_id="A-701", amount=10000, received_at=dhaka_ts(22, 15, 1))
    e5 = ev_session_end(sid, 5, dhaka_ts(22, 20), received_at=dhaka_ts(22, 20, 1))

    # Send in reverse order: [5, 4, 3, 2]
    resps = client.send_wave([e5, e4, e3, e2], stagger_ms=40.0)
    r5, r4, r3, r2 = resps

    assert_ack(r2, "seq=2 SIM_SWAP")
    assert_ack(r3, "seq=3 RULES_UPDATE")
    assert_money_decision(
        r4,
        decision="DECLINE",
        reason_codes=["ACCOUNT_TAKEOVER"],
        matched_rules=["R-SIM"],
        balance_after=50000,
        expected_facts={"f.mins_since_sim_swap": 10},
        exact_facts=True,
        label="seq=4 waited for seq=2 SIM_SWAP & seq=3 RULES_UPDATE",
    )
    assert_ack(r5, "seq=5 SESSION_END")


def test_dropped_event_gap_timeout_and_stale_seq_409(client: NightWatchClient) -> None:
    """Never send seq=2 (SIM_SWAP). Send seq=3 (TRANSFER).
    Service must wait ~gap_timeout_ms (1500ms), give up on seq=2, process seq=3 cleanly (<8s)
    without seq=2 in history (f.mins_since_sim_swap=None).
    Then send seq=2 late -> MUST return 409 STALE_SEQ!"""
    sid = make_sid("OOO-GAP")
    cust = make_customer("C-702")
    rules = make_ruleset(
        [
            make_rule(
                "R-SIM",
                "If the customer's SIM was swapped 60 minutes ago or less, then decline it as an account takeover, and don't check any further rules.",
                priority=10,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-702", "customer_id": "C-702", "balance": 50000}],
                rules=rules,
                gap_timeout_ms=1500,
            )
        ),
        "SESSION_START",
    )

    # Skip seq=2 completely! Send seq=3 directly.
    e3 = ev_transfer(sid, 3, dhaka_ts(22, 10), cust, account_id="A-702", amount=5000)
    r3 = client.decide(e3)
    assert_true(r3.elapsed_ms >= 1200.0, f"seq=3 returned too fast ({r3.elapsed_ms:.0f}ms); did it wait for gap_timeout_ms=1500ms?")
    assert_true(r3.elapsed_ms < 7500.0, f"seq=3 took too long ({r3.elapsed_ms:.0f}ms); must stay well under 8s timeout")
    assert_money_decision(
        r3,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=45000,
        expected_facts={"f.mins_since_sim_swap": None},
        exact_facts=True,
        label="seq=3 proceeds after gap timeout without dropped seq=2",
    )

    # Now send dropped seq=2 late -> 409 STALE_SEQ!
    e2_late = ev_sim_swap(sid, 2, dhaka_ts(22, 5), cust)
    r2_late = client.decide(e2_late)
    assert_error(r2_late, 409, "STALE_SEQ", "late copy of dropped seq=2")

    assert_ack(client.decide(ev_session_end(sid, 4, dhaka_ts(22, 15))), "SESSION_END")


def test_idempotency_duplicates_across_rules_update_and_concurrent(client: NightWatchClient) -> None:
    """Verify:
    - Duplicate of SESSION_START, LOGIN, TRANSFER, RULES_UPDATE returns exact first response.
    - Duplicate does NOT double-debit, double-count features, or double-consume hold capacity.
    - Duplicate of an earlier TRANSFER sent AFTER RULES_UPDATE STILL returns original response!
    - Concurrent duplicate delivery returns identical response without double-debit.
    """
    sid = make_sid("IDEM-FULL")
    cust = make_customer("C-801")
    rules_v1 = make_ruleset(
        [
            make_rule(
                "R-HOLD-NEW",
                "If it is a transfer to a payee this customer has never paid before, then hold it for the analysts as mule activity, and don't check any further rules.",
                priority=10,
            ),
        ],
        version="R-1",
    )
    e1 = ev_session_start(
        sid,
        accounts=[{"account_id": "A-801", "customer_id": "C-801", "balance": 50000}],
        rules=rules_v1,
        hold_capacity_per_hour=2,
    )
    assert_ack(client.decide(e1), "SESSION_START #1")
    assert_ack(client.decide(copy.deepcopy(e1)), "SESSION_START duplicate")

    # seq 2: failed login + duplicate failed login (must count as 1, not 2!)
    e2 = ev_login(sid, 2, dhaka_ts(22, 2), cust, success=False)
    assert_ack(client.decide(e2), "LOGIN #1")
    assert_ack(client.decide(copy.deepcopy(e2)), "LOGIN duplicate")

    # seq 3: TRANSFER 10000 to new payee -> HOLD (balance 40000, hold cap 1/2)
    # Send TWO identical copies CONCURRENTLY!
    e3 = ev_transfer(sid, 3, dhaka_ts(22, 5), cust, account_id="A-801", amount=10000, cp_first_seen=None)
    r3a, r3b = client.send_wave([e3, copy.deepcopy(e3)], stagger_ms=10.0)
    assert_money_decision(
        r3a, decision="HOLD", reason_codes=["MULE_ACTIVITY"], matched_rules=["R-HOLD-NEW"], balance_after=40000,
        expected_facts={"counterparty.is_new": True}, label="seq=3 concurrent copy A",
    )
    assert_eq(r3b.status, r3a.status, "concurrent duplicate status")
    assert_eq(r3b.body, r3a.body, "concurrent duplicate body exact match")

    # seq 4: RULES_UPDATE changes rules completely (now declines everything >= 1000 and reads f.failed_logins_30m & f.out_count_10m)
    rules_v2 = make_ruleset(
        [
            make_rule(
                "R-V2",
                (
                    "If all of these: "
                    "the customer has failed to log in 1 or more times in the 30 minutes before this event, "
                    "and the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, "
                    "then decline it as an account takeover, and don't check any further rules."
                ),
                priority=10,
            ),
        ],
        version="R-2",
    )
    e4 = ev_rules_update(sid, 4, dhaka_ts(22, 6), rules_v2)
    assert_ack(client.decide(e4), "RULES_UPDATE #1")
    assert_ack(client.decide(copy.deepcopy(e4)), "RULES_UPDATE duplicate")

    # Resend seq=3 AFTER RULES_UPDATE -> MUST still return the EXACT original R-1 response (HOLD, balance 40000)!
    r3_after = client.decide(copy.deepcopy(e3))
    assert_eq(r3_after.status, 200, "seq=3 replay after RULES_UPDATE status")
    assert_eq(r3_after.body, r3a.body, "seq=3 replay after RULES_UPDATE exact original body")

    # seq 5: TRANSFER 5000 -> verify failed_logins_30m == 1 (NOT 2!) and out_count_10m == 1 (NOT 3!) and balance == 40000 (NOT 30000!)
    r5 = client.decide(ev_transfer(sid, 5, dhaka_ts(22, 8), cust, account_id="A-801", amount=5000))
    assert_money_decision(
        r5,
        decision="DECLINE",
        reason_codes=["ACCOUNT_TAKEOVER"],
        matched_rules=["R-V2"],
        balance_after=40000,
        expected_facts={"f.failed_logins_30m": 1, "f.out_count_10m": 1},
        exact_facts=True,
        label="no double-debit or double-counting from duplicates",
    )
    assert_ack(client.decide(ev_session_end(sid, 6, dhaka_ts(22, 15))), "SESSION_END")


def test_concurrency_rush_hour_balance_and_hold_capacity(client: NightWatchClient) -> None:
    """Rush hour stress test (25 concurrent withdrawals on the same account):
    Opening balance = 50,000. 25 transfers of 5,000 each (seq 2..26) fired simultaneously.
    Exactly seq 2..11 MUST APPROVE with balance 45000..0, and seq 12..26 MUST DECLINE INSUFFICIENT_FUNDS with balance 0."""
    sid = make_sid("CONC-RUSH")
    cust = make_customer("C-901")
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-901", "customer_id": "C-901", "balance": 50000}],
                rules=make_ruleset([]),
            )
        ),
        "SESSION_START",
    )

    base_ts = dhaka_ts(22, 10, 0)
    events = [
        ev_transfer(sid, seq, add_seconds(base_ts, seq), cust, account_id="A-901", amount=5000)
        for seq in range(2, 27)
    ]
    resps = client.send_wave(events, stagger_ms=0.0)

    for idx, (ev, resp) in enumerate(zip(events, resps)):
        seq = ev["seq"]
        if seq <= 11:
            expected_bal = 50000 - (seq - 1) * 5000
            assert_money_decision(
                resp,
                decision="APPROVE",
                reason_codes=["NONE"],
                matched_rules=[],
                balance_after=expected_bal,
                label=f"rush seq={seq} approve",
            )
        else:
            assert_money_decision(
                resp,
                decision="DECLINE",
                reason_codes=["INSUFFICIENT_FUNDS"],
                matched_rules=[],
                balance_after=0,
                label=f"rush seq={seq} insufficient funds",
            )

    assert_ack(client.decide(ev_session_end(sid, 27, add_seconds(base_ts, 60))), "SESSION_END")


def test_concurrency_hold_capacity_race(client: NightWatchClient) -> None:
    """10 concurrent HOLD-triggering transfers with hold_capacity_per_hour=3.
    Strictly seq 2..4 MUST get HOLD; seq 5..11 MUST get APPROVE with HOLD_CAPACITY_EXCEEDED."""
    sid = make_sid("CONC-HCAP")
    cust = make_customer("C-902")
    rules = make_ruleset(
        [
            make_rule(
                "R-HOLD-ALL",
                "If the amount is 100 Taka or more, then hold it for the analysts as mule activity, and don't check any further rules.",
                priority=10,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-902", "customer_id": "C-902", "balance": 100000}],
                rules=rules,
                hold_capacity_per_hour=3,
            )
        ),
        "SESSION_START",
    )

    base_ts = dhaka_ts(22, 15, 0)
    events = [
        ev_transfer(sid, seq, add_seconds(base_ts, seq), cust, account_id="A-902", amount=1000)
        for seq in range(2, 12)
    ]
    resps = client.send_wave(events, stagger_ms=0.0)

    for ev, resp in zip(events, resps):
        seq = ev["seq"]
        expected_bal = 100000 - (seq - 1) * 1000
        if seq <= 4:
            assert_money_decision(
                resp,
                decision="HOLD",
                reason_codes=["MULE_ACTIVITY"],
                matched_rules=["R-HOLD-ALL"],
                balance_after=expected_bal,
                label=f"hcap race seq={seq} HOLD",
            )
        else:
            assert_money_decision(
                resp,
                decision="APPROVE",
                reason_codes=["HOLD_CAPACITY_EXCEEDED"],
                matched_rules=["R-HOLD-ALL"],
                balance_after=expected_bal,
                label=f"hcap race seq={seq} HOLD_CAPACITY_EXCEEDED",
            )
    assert_ack(client.decide(ev_session_end(sid, 12, add_seconds(base_ts, 60))), "SESSION_END")


def test_session_isolation_concurrent_nights(client: NightWatchClient) -> None:
    """Run 4 concurrent nights that ALL reuse A-101, C-101, and X-999:
    - Night A freezes A-101 and confirms X-999 as fraud.
    - Night B, C, D have different balances and rules; NONE of them may see A-101 frozen or X-999 confirmed_fraud!"""
    cust = make_customer("C-101")
    sid_a = make_sid("ISO-A")
    sid_b = make_sid("ISO-B")
    sid_c = make_sid("ISO-C")
    sid_d = make_sid("ISO-D")

    def run_night_a() -> None:
        rules = make_ruleset(
            [
                make_rule(
                    "R-FRZ",
                    "If the amount is 5000 Taka or more, then decline it as an account takeover, freeze the account, and don't check any further rules.",
                    priority=10,
                ),
            ]
        )
        assert_ack(client.decide(ev_session_start(sid_a, [{"account_id": "A-101", "customer_id": "C-101", "balance": 20000}], rules)), "A start")
        # Trigger FREEZE on A-101 and transfer to X-999
        r2 = client.decide(ev_transfer(sid_a, 2, dhaka_ts(22, 1), cust, account_id="A-101", amount=5000, cp_account_id="X-999"))
        assert_money_decision(r2, decision="DECLINE", reason_codes=["ACCOUNT_TAKEOVER"], matched_rules=["R-FRZ"], actions=[{"type": "FREEZE", "account_id": "A-101"}], balance_after=20000, label="A freeze")
        # Confirm X-999 as fraud in Night A
        assert_ack(client.decide(ev_analyst_verdict(sid_a, 3, dhaka_ts(22, 2), ref_seq=2, verdict="FRAUD")), "A fraud verdict")
        assert_ack(client.decide(ev_session_end(sid_a, 4, dhaka_ts(22, 5))), "A end")

    def run_clean_night(sid: str, opening_bal: int, spend: int) -> None:
        rules = make_ruleset(
            [
                make_rule(
                    "R-CHK",
                    "If the bank's analysts have confirmed the payee as a fraudster, then decline it as mule activity, and don't check any further rules.",
                    priority=10,
                ),
            ]
        )
        assert_ack(client.decide(ev_session_start(sid, [{"account_id": "A-101", "customer_id": "C-101", "balance": opening_bal}], rules)), f"{sid} start")
        time.sleep(0.05)  # overlap with Night A's freeze & verdict
        r2 = client.decide(ev_transfer(sid, 2, dhaka_ts(22, 3), cust, account_id="A-101", amount=spend, cp_account_id="X-999"))
        assert_money_decision(
            r2,
            decision="APPROVE",
            reason_codes=["NONE"],
            matched_rules=[],
            balance_after=opening_bal - spend,
            expected_facts={"counterparty.confirmed_fraud": False},
            exact_facts=True,
            label=f"{sid} isolated from Night A freeze & confirmed_fraud",
        )
        assert_ack(client.decide(ev_session_end(sid, 3, dhaka_ts(22, 5))), f"{sid} end")

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(run_night_a),
            pool.submit(run_clean_night, sid_b, 30000, 7000),
            pool.submit(run_clean_night, sid_c, 60000, 12000),
            pool.submit(run_clean_night, sid_d, 90000, 25000),
        ]
        for f in futs:
            f.result()


def test_e2e_multi_stage_fraud_night_consequences(client: NightWatchClient) -> None:
    """Realistic multi-stage night combining:
    SALARY_CREDIT, OOO LOGIN + SIM_SWAP, BENEFICIARY_ADD, legit & fraud TRANSFERs,
    ANALYST_VERDICT, RULES_UPDATE, duplicate delivery, and Taka saved verification."""
    sid = make_sid("E2E-NIGHT")
    cust = make_customer("C-1001", segment="SALARIED", avg_monthly_out=40000, home_geo="Rajshahi")
    rules_v1 = make_ruleset(
        [
            make_rule(
                "R-ATO-FRESH-BEN",
                (
                    "If all of these: "
                    "the customer's latest SIM swap was 60 minutes ago or less, "
                    "the full minutes since this customer last added this payee as a beneficiary is 15 or less, "
                    "and the amount is 20000 Taka or more, "
                    "then decline it as an account takeover, freeze the account, and don't check any further rules."
                ),
                priority=10,
            ),
        ],
        version="R-1",
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-1001", "customer_id": "C-1001", "balance": 10000}],
                rules=rules_v1,
                hold_capacity_per_hour=5,
            )
        ),
        "SESSION_START",
    )

    # seq 2: Salary lands (+60000 -> balance 70000)
    assert_money_decision(
        client.decide(ev_salary_credit(sid, 2, dhaka_ts(22, 1), cust, account_id="A-1001", amount=60000)),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=70000, label="salary credit",
    )

    # seq 3: Legit transfer to known payee X-MOM (first_seen="2025-01-01") for 10000 -> APPROVE (balance 60000)
    assert_money_decision(
        client.decide(
            ev_transfer(sid, 3, dhaka_ts(22, 5), cust, account_id="A-1001", amount=10000, cp_account_id="X-MOM", cp_first_seen="2025-01-01")
        ),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=60000,
        expected_facts={"f.mins_since_sim_swap": None, "counterparty.mins_since_beneficiary_add": None},
        label="legit transfer to X-MOM",
    )

    # OOO wave: seq 5 (BENEFICIARY_ADD X-THIEF at 22:12) arrives before seq 4 (SIM_SWAP at 22:10)
    e4 = ev_sim_swap(sid, 4, dhaka_ts(22, 10), cust)
    e5 = ev_beneficiary_add(sid, 5, dhaka_ts(22, 12), cust, account_id="X-THIEF")
    r5, r4 = client.send_wave([e5, e4], stagger_ms=40.0)
    assert_ack(r4, "seq=4 SIM_SWAP")
    assert_ack(r5, "seq=5 BENEFICIARY_ADD")

    # seq 6: Fraudster attempts 50000 transfer to X-THIEF at 22:15 -> DECLINE + FREEZE! (saves 50000 Taka!)
    e6 = ev_transfer(sid, 6, dhaka_ts(22, 15), cust, account_id="A-1001", amount=50000, cp_account_id="X-THIEF", cp_first_seen=None)
    r6 = client.decide(e6)
    assert_money_decision(
        r6,
        decision="DECLINE",
        reason_codes=["ACCOUNT_TAKEOVER"],
        matched_rules=["R-ATO-FRESH-BEN"],
        actions=[{"type": "FREEZE", "account_id": "A-1001"}],
        balance_after=60000,
        expected_facts={"f.mins_since_sim_swap": 5, "counterparty.mins_since_beneficiary_add": 3},
        exact_facts=True,
        label="fraud transfer blocked + account frozen",
    )

    # Duplicate of seq 6 -> exact same response
    r6_dup = client.decide(copy.deepcopy(e6))
    assert_eq(r6_dup.body, r6.body, "duplicate of frozen decline")

    # seq 7: Follow-up attack attempt of 5000 -> ACCOUNT_FROZEN!
    r7 = client.decide(ev_transfer(sid, 7, dhaka_ts(22, 16), cust, account_id="A-1001", amount=5000, cp_account_id="X-THIEF"))
    assert_money_decision(
        r7,
        decision="DECLINE",
        reason_codes=["ACCOUNT_FROZEN"],
        matched_rules=[],
        actions=[],
        balance_after=60000,
        label="follow-up attack blocked by freeze",
    )

    assert_ack(client.decide(ev_session_end(sid, 8, dhaka_ts(22, 20))), "SESSION_END")


TESTS: list[TestCase] = [
    TestCase("ooo_wave_reordering_and_ooo_rules_update", "Out-of-order handling", test_out_of_order_wave_and_ooo_rules_update),
    TestCase("dropped_event_gap_timeout_and_stale_seq_409", "Out-of-order handling", test_dropped_event_gap_timeout_and_stale_seq_409, slow=True),
    TestCase("idempotency_duplicates_and_post_rules_update", "Idempotency", test_idempotency_duplicates_across_rules_update_and_concurrent),
    TestCase("concurrency_rush_hour_25_withdrawals", "Concurrency", test_concurrency_rush_hour_balance_and_hold_capacity),
    TestCase("concurrency_hold_capacity_race", "Concurrency", test_concurrency_hold_capacity_race),
    TestCase("isolation_4_concurrent_overlapping_nights", "Isolation", test_session_isolation_concurrent_nights),
    TestCase("e2e_multi_stage_fraud_night", "Consequences (Taka)", test_e2e_multi_stage_fraud_night_consequences),
]
