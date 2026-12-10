"""Suite 03: Ledger & Bank Mechanics (10 marks — Problem Statement §10)."""

from __future__ import annotations

from client import (
    NightWatchClient,
    TestCase,
    assert_ack,
    assert_money_decision,
    dhaka_ts,
    ev_analyst_verdict,
    ev_bill_pay,
    ev_card_txn,
    ev_mfs_cashout,
    ev_remittance_in,
    ev_salary_credit,
    ev_session_end,
    ev_session_start,
    ev_transfer,
    make_customer,
    make_rule,
    make_ruleset,
    make_sid,
)


def test_pipeline_order_freeze_funds_and_money_in(client: NightWatchClient) -> None:
    """Verify pipeline steps:
    1. Money coming in always credits (skips rules AND works on frozen account).
    2. Frozen account declines before funds check (ACCOUNT_FROZEN beats INSUFFICIENT_FUNDS).
    3. Insufficient funds declines before rules (no facts/matched_rules).
    4. Freeze persists for the entire night.
    """
    sid = make_sid("LED-PIPE")
    cust = make_customer("C-201")
    rules = make_ruleset(
        [
            make_rule(
                "R-FREEZE",
                (
                    "If the amount is 20000 Taka or more, then decline it as an account takeover, "
                    "freeze the account, and don't check any further rules."
                ),
                priority=10,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-201", "customer_id": "C-201", "balance": 25000}],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # seq 2: SALARY_CREDIT 50000 -> Step 1 APPROVE, skips R-FREEZE even though amount >= 20000!
    r2 = client.decide(ev_salary_credit(sid, 2, dhaka_ts(22, 5), cust, account_id="A-201", amount=50000))
    assert_money_decision(
        r2,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        actions=[],
        balance_after=75000,
        label="SALARY_CREDIT skips rules",
    )

    # seq 3: TRANSFER 80000 -> Step 3 INSUFFICIENT_FUNDS (balance is 75000), skips R-FREEZE!
    r3 = client.decide(ev_transfer(sid, 3, dhaka_ts(22, 6), cust, account_id="A-201", amount=80000))
    assert_money_decision(
        r3,
        decision="DECLINE",
        reason_codes=["INSUFFICIENT_FUNDS"],
        matched_rules=[],
        actions=[],
        balance_after=75000,
        label="INSUFFICIENT_FUNDS before rules",
    )

    # seq 4: TRANSFER 20000 -> Step 4 matches R-FREEZE -> DECLINE + FREEZE, balance unchanged (75000)
    r4 = client.decide(ev_transfer(sid, 4, dhaka_ts(22, 7), cust, account_id="A-201", amount=20000))
    assert_money_decision(
        r4,
        decision="DECLINE",
        reason_codes=["ACCOUNT_TAKEOVER"],
        matched_rules=["R-FREEZE"],
        actions=[{"type": "FREEZE", "account_id": "A-201"}],
        balance_after=75000,
        label="DECLINE with FREEZE",
    )

    # seq 5: BILL_PAY 999999 on frozen account -> Step 2 ACCOUNT_FROZEN beats Step 3 INSUFFICIENT_FUNDS!
    r5 = client.decide(ev_bill_pay(sid, 5, dhaka_ts(22, 8), cust, account_id="A-201", amount=999999))
    assert_money_decision(
        r5,
        decision="DECLINE",
        reason_codes=["ACCOUNT_FROZEN"],
        matched_rules=[],
        actions=[],
        balance_after=75000,
        label="ACCOUNT_FROZEN beats INSUFFICIENT_FUNDS",
    )

    # seq 6: REMITTANCE_IN 10000 on frozen account -> Step 1 STILL credits! Balance becomes 85000.
    r6 = client.decide(ev_remittance_in(sid, 6, dhaka_ts(22, 9), cust, account_id="A-201", amount=10000))
    assert_money_decision(
        r6,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        actions=[],
        balance_after=85000,
        label="REMITTANCE_IN credits frozen account",
    )

    # seq 7: CARD_TXN 500 on frozen account -> still frozen, balance still 85000
    r7 = client.decide(ev_card_txn(sid, 7, dhaka_ts(22, 10), cust, account_id="A-201", amount=500))
    assert_money_decision(
        r7,
        decision="DECLINE",
        reason_codes=["ACCOUNT_FROZEN"],
        matched_rules=[],
        actions=[],
        balance_after=85000,
        label="freeze persists after money-in",
    )
    assert_ack(client.decide(ev_session_end(sid, 8, dhaka_ts(22, 15))), "SESSION_END")


def test_internal_transfers_and_analyst_verdicts(client: NightWatchClient) -> None:
    """Verify INTERNAL transfers under APPROVE and HOLD + LEGIT/FRAUD verdicts,
    repeated verdict no-op, and confirmed_fraud propagation on non-held transfers."""
    sid = make_sid("LED-INT")
    c1 = make_customer("C-1")
    c2 = make_customer("C-2")
    rules = make_ruleset(
        [
            make_rule(
                "R-HOLD-10K",
                (
                    "If the amount is 10000 Taka or more, then hold it for the analysts "
                    "as mule activity, and keep checking the rest."
                ),
                priority=10,
            ),
            make_rule(
                "R-CONFIRMED",
                (
                    "If the bank's analysts have confirmed the payee as a fraudster, "
                    "then decline it as mule activity, and don't check any further rules."
                ),
                priority=5,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[
                    {"account_id": "A-1", "customer_id": "C-1", "balance": 50000},
                    {"account_id": "A-2", "customer_id": "C-2", "balance": 10000},
                ],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # seq 2: APPROVED INTERNAL transfer A-1 -> A-2 for 5000: A-1=45000, A-2 immediately becomes 15000
    r2 = client.decide(
        ev_transfer(sid, 2, dhaka_ts(22, 1), c1, account_id="A-1", amount=5000, rail="INTERNAL", cp_account_id="A-2")
    )
    assert_money_decision(
        r2,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=45000,
        expected_facts={"counterparty.confirmed_fraud": False},
        label="approved INTERNAL A-1 -> A-2",
    )

    # seq 3: HELD INTERNAL transfer A-1 -> A-2 for 12000: A-1=33000 (reserved), A-2 STILL 15000
    r3 = client.decide(
        ev_transfer(sid, 3, dhaka_ts(22, 2), c1, account_id="A-1", amount=12000, rail="INTERNAL", cp_account_id="A-2")
    )
    assert_money_decision(
        r3,
        decision="HOLD",
        reason_codes=["MULE_ACTIVITY"],
        matched_rules=["R-HOLD-10K"],
        balance_after=33000,
        label="held INTERNAL A-1 -> A-2",
    )

    # seq 4: A-2 tries to spend 20000 -> INSUFFICIENT_FUNDS (A-2 only has 15000, held 12000 not credited yet!)
    r4 = client.decide(ev_mfs_cashout(sid, 4, dhaka_ts(22, 3), c2, account_id="A-2", amount=20000))
    assert_money_decision(
        r4,
        decision="DECLINE",
        reason_codes=["INSUFFICIENT_FUNDS"],
        matched_rules=[],
        balance_after=15000,
        label="A-2 cannot spend uncaptured held INTERNAL funds",
    )

    # seq 5: ANALYST_VERDICT LEGIT on seq 3 -> captures hold & credits A-2 (15000 + 12000 = 27000)
    assert_ack(client.decide(ev_analyst_verdict(sid, 5, dhaka_ts(22, 4), ref_seq=3, verdict="LEGIT")), "LEGIT verdict")

    # seq 6: Repeated LEGIT verdict on seq 3 -> must have NO second credit!
    assert_ack(client.decide(ev_analyst_verdict(sid, 6, dhaka_ts(22, 5), ref_seq=3, verdict="LEGIT")), "duplicate LEGIT")

    # seq 7: A-2 spends 2000 (bill pay) -> balance_after must be 27000 - 2000 = 25000 (not 37000!)
    r7 = client.decide(ev_bill_pay(sid, 7, dhaka_ts(22, 6), c2, account_id="A-2", amount=2000))
    assert_money_decision(
        r7,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=25000,
        label="A-2 balance after single LEGIT capture",
    )

    # seq 8: HELD transfer A-1 -> X-BAD for 15000: A-1 = 33000 - 15000 = 18000
    r8 = client.decide(
        ev_transfer(sid, 8, dhaka_ts(22, 7), c1, account_id="A-1", amount=15000, rail="NPSB", cp_account_id="X-BAD")
    )
    assert_money_decision(
        r8,
        decision="HOLD",
        reason_codes=["MULE_ACTIVITY"],
        matched_rules=["R-HOLD-10K"],
        balance_after=18000,
        label="held NPSB to X-BAD",
    )

    # seq 9: ANALYST_VERDICT FRAUD on seq 8 -> releases 15000 back to A-1 (18000 + 15000 = 33000) & marks X-BAD confirmed_fraud
    assert_ack(client.decide(ev_analyst_verdict(sid, 9, dhaka_ts(22, 8), ref_seq=8, verdict="FRAUD")), "FRAUD verdict")

    # seq 10: Repeated FRAUD verdict on seq 8 -> must NOT double-release 15000!
    assert_ack(client.decide(ev_analyst_verdict(sid, 10, dhaka_ts(22, 9), ref_seq=8, verdict="FRAUD")), "repeat FRAUD")

    # seq 11: Small transfer A-1 -> X-BAD for 1000 -> DECLINED by R-CONFIRMED (confirmed_fraud=True), balance stays 33000
    r11 = client.decide(
        ev_transfer(sid, 11, dhaka_ts(22, 10), c1, account_id="A-1", amount=1000, rail="NPSB", cp_account_id="X-BAD")
    )
    assert_money_decision(
        r11,
        decision="DECLINE",
        reason_codes=["MULE_ACTIVITY"],
        matched_rules=["R-CONFIRMED"],
        balance_after=33000,
        expected_facts={"counterparty.confirmed_fraud": True},
        label="X-BAD confirmed_fraud + A-1 balance after single release",
    )

    # seq 12: APPROVED transfer A-1 -> X-SNEAKY for 2000 (balance 31000), then FRAUD verdict on APPROVED transfer
    r12 = client.decide(
        ev_transfer(sid, 12, dhaka_ts(22, 11), c1, account_id="A-1", amount=2000, rail="NPSB", cp_account_id="X-SNEAKY")
    )
    assert_money_decision(r12, decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=31000, label="approved X-SNEAKY")

    # seq 13: FRAUD verdict on seq 12 (was APPROVE, not HOLD) -> no money release, BUT marks X-SNEAKY confirmed_fraud!
    assert_ack(client.decide(ev_analyst_verdict(sid, 13, dhaka_ts(22, 12), ref_seq=12, verdict="FRAUD")), "FRAUD on APPROVE")

    # seq 14: Transfer A-1 -> X-SNEAKY for 500 -> DECLINED by R-CONFIRMED, balance still 31000 (not 33000!)
    r14 = client.decide(
        ev_transfer(sid, 14, dhaka_ts(22, 13), c1, account_id="A-1", amount=500, rail="NPSB", cp_account_id="X-SNEAKY")
    )
    assert_money_decision(
        r14,
        decision="DECLINE",
        reason_codes=["MULE_ACTIVITY"],
        matched_rules=["R-CONFIRMED"],
        balance_after=31000,
        expected_facts={"counterparty.confirmed_fraud": True},
        label="FRAUD verdict on APPROVED transfer still sets confirmed_fraud without refunding",
    )
    assert_ack(client.decide(ev_session_end(sid, 15, dhaka_ts(22, 20))), "SESSION_END")


def test_hold_capacity_per_dhaka_hour_and_no_refund(client: NightWatchClient) -> None:
    """Verify hold_capacity_per_hour:
    - Capacity=2 per Dhaka hour.
    - Resolving a HOLD via ANALYST_VERDICT does NOT restore capacity for that hour.
    - 3rd HOLD in the same hour -> APPROVE with reason_codes=["HOLD_CAPACITY_EXCEEDED"], matched_rules preserved.
    - Next Dhaka hour (23:xx) gets fresh capacity=2.
    """
    sid = make_sid("LED-HCAP")
    cust = make_customer("C-301")
    rules = make_ruleset(
        [
            make_rule(
                "R-HOLD",
                "If the amount is 1000 Taka or more, then hold it for the analysts as a social engineering scam, and don't check any further rules.",
                priority=10,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-301", "customer_id": "C-301", "balance": 100000}],
                rules=rules,
                hold_capacity_per_hour=2,
            )
        ),
        "SESSION_START",
    )

    # 22:10 -> HOLD #1 (capacity 1/2)
    r2 = client.decide(ev_transfer(sid, 2, dhaka_ts(22, 10), cust, account_id="A-301", amount=1000))
    assert_money_decision(r2, decision="HOLD", reason_codes=["SOCIAL_ENGINEERING_SCAM"], matched_rules=["R-HOLD"], balance_after=99000, label="hold 1/2 in hour 22")

    # 22:20 -> Resolve hold #1 as FRAUD (refunds 1000 -> balance 100000, does NOT restore capacity!)
    assert_ack(client.decide(ev_analyst_verdict(sid, 3, dhaka_ts(22, 20), ref_seq=2, verdict="FRAUD")), "resolve hold 1")

    # 22:30 -> HOLD #2 (capacity 2/2)
    r4 = client.decide(ev_transfer(sid, 4, dhaka_ts(22, 30), cust, account_id="A-301", amount=2000))
    assert_money_decision(r4, decision="HOLD", reason_codes=["SOCIAL_ENGINEERING_SCAM"], matched_rules=["R-HOLD"], balance_after=98000, label="hold 2/2 in hour 22")

    # 22:59:59 -> 3rd HOLD in hour 22 -> exceeds capacity! Becomes APPROVE + HOLD_CAPACITY_EXCEEDED, matched_rules=["R-HOLD"]
    r5 = client.decide(ev_transfer(sid, 5, dhaka_ts(22, 59, 59), cust, account_id="A-301", amount=3000))
    assert_money_decision(
        r5,
        decision="APPROVE",
        reason_codes=["HOLD_CAPACITY_EXCEEDED"],
        matched_rules=["R-HOLD"],
        balance_after=95000,
        label="3rd hold in hour 22 -> HOLD_CAPACITY_EXCEEDED",
    )

    # 23:00:00 -> New Dhaka hour! Capacity resets to 0/2 -> HOLD succeeds!
    r6 = client.decide(ev_transfer(sid, 6, dhaka_ts(23, 0, 0), cust, account_id="A-301", amount=4000))
    assert_money_decision(
        r6,
        decision="HOLD",
        reason_codes=["SOCIAL_ENGINEERING_SCAM"],
        matched_rules=["R-HOLD"],
        balance_after=91000,
        label="hour 23 fresh hold capacity",
    )
    assert_ack(client.decide(ev_session_end(sid, 7, dhaka_ts(23, 5))), "SESSION_END")


TESTS: list[TestCase] = [
    TestCase("pipeline_order_freeze_funds_money_in", "Ledger", test_pipeline_order_freeze_funds_and_money_in),
    TestCase("internal_transfers_and_analyst_verdicts", "Ledger", test_internal_transfers_and_analyst_verdicts),
    TestCase("hold_capacity_dhaka_hour_and_no_refund", "Ledger", test_hold_capacity_per_dhaka_hour_and_no_refund),
]
