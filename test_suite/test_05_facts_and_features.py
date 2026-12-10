"""Suite 05: Built-in Facts & Windowed Features (18 marks — Rule Language §1.5, §1.6, §2)."""

from __future__ import annotations

from client import (
    NightWatchClient,
    TestCase,
    assert_ack,
    assert_money_decision,
    dhaka_ts,
    ev_beneficiary_add,
    ev_bill_pay,
    ev_card_txn,
    ev_device_change,
    ev_login,
    ev_mfs_cashout,
    ev_password_reset,
    ev_session_end,
    ev_session_start,
    ev_sim_swap,
    ev_transfer,
    make_customer,
    make_rule,
    make_ruleset,
    make_sid,
)


def test_all_builtin_facts_and_midnight_rollover(client: NightWatchClient) -> None:
    """Verify all built-in facts:
    - account.balance (before this event)
    - txn.hour (Dhaka 0-23, including midnight rollover 00:xx -> 0)
    - txn.geo_is_home (true/false on TRANSFER, null on BILL_PAY)
    - txn.amount_pct_of_monthly_avg (floor division + avg_monthly_out=0 edge case)
    - counterparty.is_new, counterparty.first_seen_days (Dhaka calendar days)
    - counterparty.mins_since_beneficiary_add (floor whole minutes)
    """
    sid = make_sid("FAC-BI")
    c_zero = make_customer("C-501", avg_monthly_out=0, home_geo="Rajshahi")
    c_norm = make_customer("C-502", avg_monthly_out=30000, home_geo="Dhaka")

    rules = make_ruleset(
        [
            make_rule(
                "R-READ-ALL",
                (
                    "If all of these: "
                    "the available balance of the account just before this event is 1 Taka or more, "
                    "the hour in Dhaka is 23 or less, "
                    "the event was made in the customer's home city, "
                    "the amount as a percentage of the customer's average monthly outgoing amount is 1 or more, "
                    "it is a transfer to a payee this customer has never paid before, "
                    "the number of calendar days in Dhaka since the customer first paid this payee is 0 or more, "
                    "and the full minutes since this customer last added this payee as a beneficiary is 0 or more, "
                    "then hold it for the analysts as a dormant reactivation, and keep checking the rest."
                ),
                priority=10,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[
                    {"account_id": "A-501", "customer_id": "C-501", "balance": 50000},
                    {"account_id": "A-502", "customer_id": "C-502", "balance": 40000},
                ],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # seq 2: C-502 adds beneficiary X-700 at 23:55:30 on Dec 10
    assert_ack(
        client.decide(ev_beneficiary_add(sid, 2, dhaka_ts(23, 55, 30, day=10), c_norm, account_id="X-700")),
        "BENEFICIARY_ADD",
    )

    # seq 3: C-502 transfers 10000 to X-700 at 00:05:29 on Dec 11 (9m 59s later -> floor = 9 mins!)
    # first_seen = "2026-12-01" -> Dhaka date is 2026-12-11 -> 10 calendar days!
    # amount_pct_of_monthly_avg = floor(10000 * 100 / 30000) = 33
    # txn.hour = 0, txn.geo_is_home = True, account.balance = 40000
    r3 = client.decide(
        ev_transfer(
            sid,
            3,
            dhaka_ts(0, 5, 29, day=11),
            c_norm,
            account_id="A-502",
            amount=10000,
            geo="Dhaka",
            cp_account_id="X-700",
            cp_first_seen="2026-12-01",
        )
    )
    assert_money_decision(
        r3,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=30000,
        expected_facts={
            "account.balance": 40000,
            "txn.hour": 0,
            "txn.geo_is_home": True,
            "txn.amount_pct_of_monthly_avg": 33,
            "counterparty.is_new": False,
            "counterparty.first_seen_days": 10,
            "counterparty.mins_since_beneficiary_add": 9,
        },
        exact_facts=True,
        label="all built-in facts on TRANSFER across midnight",
    )

    # seq 4: C-501 (avg_monthly_out=0) pays a BILL_PAY of 2500 at 00:10:00 on Dec 11
    # amount_pct_of_monthly_avg = floor(2500 * 100 / max(1, 0)) = 250000
    # BILL_PAY has no geo -> txn.geo_is_home = None; no counterparty -> all counterparty.* = None
    r4 = client.decide(ev_bill_pay(sid, 4, dhaka_ts(0, 10, 0, day=11), c_zero, account_id="A-501", amount=2500))
    assert_money_decision(
        r4,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=47500,
        expected_facts={
            "account.balance": 50000,
            "txn.hour": 0,
            "txn.geo_is_home": None,
            "txn.amount_pct_of_monthly_avg": 250000,
            "counterparty.is_new": None,
            "counterparty.first_seen_days": None,
            "counterparty.mins_since_beneficiary_add": None,
        },
        exact_facts=True,
        label="built-in facts on BILL_PAY with avg_monthly_out=0",
    )
    assert_ack(client.decide(ev_session_end(sid, 5, dhaka_ts(0, 20, 0, day=11))), "SESSION_END")


def test_window_boundaries_inclusive_exclusive_and_declined_in_history(client: NightWatchClient) -> None:
    """Verify:
    - Window [t - W, t] is inclusive on BOTH ends: t - 10m IS counted, t - 10m - 1s is NOT counted.
    - Declined earlier money-out events ARE in history and count toward features!
    - Exclusive vs inclusive current-event features: f.out_sum_30m vs f.out_sum_30m_inc.
    """
    sid = make_sid("FAC-WIN")
    cust = make_customer("C-503")
    rules = make_ruleset(
        [
            make_rule(
                "R-DECLINE-BIG",
                "If the amount is 9000 Taka or more, then decline it as mule activity, and don't check any further rules.",
                priority=5,
            ),
            make_rule(
                "R-PROBE",
                (
                    "If all of these: "
                    "the account has already sent 99 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, "
                    "the sum of amounts of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 30 minutes before this one is 999999 Taka or more, "
                    "and the sum of amounts of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) of the same account in the 30 minutes before this one, including this event, is 999999 Taka or more, "
                    "then hold it for the analysts as mule activity, and keep checking the rest."
                ),
                priority=10,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-503", "customer_id": "C-503", "balance": 100000}],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # seq 2: 22:00:00 -> TRANSFER 1000 (APPROVED) — will be 10m 01s before seq 5 -> OUTSIDE 10m window, INSIDE 30m!
    assert_money_decision(
        client.decide(ev_transfer(sid, 2, dhaka_ts(22, 0, 0), cust, account_id="A-503", amount=1000)),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=99000, label="seq 2",
    )

    # seq 3: 22:00:01 -> BILL_PAY 2000 (APPROVED) — will be EXACTLY 10m 00s before seq 5 -> INSIDE 10m window!
    assert_money_decision(
        client.decide(ev_bill_pay(sid, 3, dhaka_ts(22, 0, 1), cust, account_id="A-503", amount=2000)),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=97000, label="seq 3",
    )

    # seq 4: 22:05:00 -> MFS_CASHOUT 9000 (DECLINED by R-DECLINE-BIG!) — STILL in history!
    assert_money_decision(
        client.decide(ev_mfs_cashout(sid, 4, dhaka_ts(22, 5, 0), cust, account_id="A-503", amount=9000)),
        decision="DECLINE", reason_codes=["MULE_ACTIVITY"], matched_rules=["R-DECLINE-BIG"], balance_after=97000, label="seq 4 declined",
    )

    # seq 5: 22:10:01 -> CARD_TXN 500
    # f.out_count_10m: window [22:00:01, 22:10:01] -> seq 3 + seq 4 = 2 (seq 2 at 22:00:00 excluded!)
    # f.out_sum_30m: seq 2 (1000) + seq 3 (2000) + seq 4 (9000) = 12000 (excludes current 500)
    # f.out_sum_30m_inc: 12000 + 500 = 12500 (INCLUDES current 500!)
    r5 = client.decide(ev_card_txn(sid, 5, dhaka_ts(22, 10, 1), cust, account_id="A-503", amount=500))
    assert_money_decision(
        r5,
        decision="APPROVE",
        reason_codes=["NONE"],
        matched_rules=[],
        balance_after=96500,
        expected_facts={
            "f.out_count_10m": 2,
            "f.out_sum_30m": 12000,
            "f.out_sum_30m_inc": 12500,
        },
        exact_facts=True,
        label="window boundary + declined in history + inc vs exc sum",
    )
    assert_ack(client.decide(ev_session_end(sid, 6, dhaka_ts(22, 15))), "SESSION_END")


def test_card_testing_distinct_senders_and_latest_value_features(client: NightWatchClient) -> None:
    """Verify:
    - f.small_card_10m, f.card_max_30m (exc), f.card_max_120m (inc)
    - f.payers_60m (exc) vs f.senders_to_cp_60m (inc)
    - f.last_memo (null on latest transfer overrides earlier non-null memo!)
    - f.mins_since_device_change, f.new_device, f.mins_since_reset, f.last_reset_method
    """
    sid = make_sid("FAC-ADV")
    c1 = make_customer("C-601")
    c2 = make_customer("C-602")
    rules = make_ruleset(
        [
            make_rule(
                "R-CARD-PROBE",
                (
                    "If all of these: "
                    "the number of earlier card payments of the same card with amount 100 Taka or less in the 10 minutes before this event is 2 or more, "
                    "the largest amount among earlier card payments of the same card in the 30 minutes before this event is 100 Taka or less, "
                    "and the largest amount among card payments of the same card in the 120 minutes before this event, including this event, is 5000 Taka or more, "
                    "then decline it as card testing, and don't check any further rules."
                ),
                priority=10,
            ),
            make_rule(
                "R-MULE-PROBE",
                (
                    "If all of these: "
                    "the number of different sender accounts among earlier transfers to the same payee account in the 60 minutes before this event is 1 or more, "
                    "and the number of different sender accounts among transfers to the same payee account in the 60 minutes before this event, including this event, is 2 or more, "
                    "then hold it for the analysts as mule activity, and keep checking the rest."
                ),
                priority=20,
            ),
            make_rule(
                "R-MEMO-RESET-DEV",
                (
                    "If all of these: "
                    "the memo of the latest earlier transfer of the same account is missing or null, "
                    "the method of the latest earlier password reset of the same customer is equal to \"CALL_CENTER\", "
                    "the minutes since the latest earlier password reset of the same customer is 30 or less, "
                    "the new device of the latest earlier device change of the same customer is equal to \"D-NEW\", "
                    "and the minutes since the latest earlier device change of the same customer is 30 or less, "
                    "then hold it for the analysts as an account takeover, and keep checking the rest."
                ),
                priority=30,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[
                    {"account_id": "A-601", "customer_id": "C-601", "balance": 50000},
                    {"account_id": "A-602", "customer_id": "C-602", "balance": 50000},
                ],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # Card testing sequence on CARD-99
    assert_money_decision(
        client.decide(ev_card_txn(sid, 2, dhaka_ts(22, 1), c1, account_id="A-601", amount=50, card_id="CARD-99")),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=49950,
        expected_facts={"f.small_card_10m": 0, "f.card_max_30m": None, "f.card_max_120m": 50},
        label="first small card txn",
    )
    assert_money_decision(
        client.decide(ev_card_txn(sid, 3, dhaka_ts(22, 3), c1, account_id="A-601", amount=100, card_id="CARD-99")),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=49850,
        expected_facts={"f.small_card_10m": 1, "f.card_max_30m": 50, "f.card_max_120m": 100},
        label="second small card txn (exact 100)",
    )
    # 3rd card txn: 6000 -> R-CARD-PROBE matches! (small_card_10m=2, card_max_30m=100, card_max_120m=6000)
    assert_money_decision(
        client.decide(ev_card_txn(sid, 4, dhaka_ts(22, 5), c1, account_id="A-601", amount=6000, card_id="CARD-99")),
        decision="DECLINE", reason_codes=["CARD_TESTING"], matched_rules=["R-CARD-PROBE"], balance_after=49850,
        expected_facts={"f.small_card_10m": 2, "f.card_max_30m": 100, "f.card_max_120m": 6000},
        label="card testing burst detected",
    )

    # Device change + password reset for C-602
    assert_ack(client.decide(ev_device_change(sid, 5, dhaka_ts(22, 6), c2, old_device_id="D-OLD", new_device_id="D-NEW")), "DEVICE_CHANGE")
    assert_ack(client.decide(ev_password_reset(sid, 6, dhaka_ts(22, 7), c2, method="CALL_CENTER")), "PASSWORD_RESET")

    # C-601 transfers to X-MULE with memo="hello"
    assert_money_decision(
        client.decide(ev_transfer(sid, 7, dhaka_ts(22, 8), c1, account_id="A-601", amount=1000, cp_account_id="X-MULE", memo="hello")),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=48850,
        expected_facts={"f.payers_60m": 0, "f.senders_to_cp_60m": 1},
        label="first sender to X-MULE",
    )

    # C-602 transfers to X-OTHER with memo="first", then to X-OTHER with memo=None
    assert_money_decision(
        client.decide(ev_transfer(sid, 8, dhaka_ts(22, 9), c2, account_id="A-602", amount=1000, cp_account_id="X-OTHER", memo="first")),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=49000, label="C-602 transfer with memo",
    )
    assert_money_decision(
        client.decide(ev_transfer(sid, 9, dhaka_ts(22, 10), c2, account_id="A-602", amount=1000, cp_account_id="X-OTHER", memo=None, include_memo=True)),
        decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=48000,
        expected_facts={"f.last_memo": "first"},
        label="C-602 transfer with null memo (sees previous 'first')",
    )

    # seq 10: C-602 transfers to X-MULE at 22:12 ->
    # f.payers_60m=1 (A-601), f.senders_to_cp_60m=2 (A-601 + A-602) -> R-MULE-PROBE matches!
    # f.last_memo=None (latest earlier transfer seq 9 had memo=None!) -> R-MEMO-RESET-DEV ALSO matches!
    r10 = client.decide(ev_transfer(sid, 10, dhaka_ts(22, 12), c2, account_id="A-602", amount=1000, cp_account_id="X-MULE", memo="final"))
    assert_money_decision(
        r10,
        decision="HOLD",
        reason_codes=["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"],
        matched_rules=["R-MULE-PROBE", "R-MEMO-RESET-DEV"],
        balance_after=47000,
        expected_facts={
            "f.payers_60m": 1,
            "f.senders_to_cp_60m": 2,
            "f.last_memo": None,
            "f.last_reset_method": "CALL_CENTER",
            "f.mins_since_reset": 5,
            "f.new_device": "D-NEW",
            "f.mins_since_device_change": 6,
        },
        label="distinct senders + last_memo null override + reset/device features",
    )
    assert_ack(client.decide(ev_session_end(sid, 11, dhaka_ts(22, 20))), "SESSION_END")


TESTS: list[TestCase] = [
    TestCase("all_builtin_facts_and_midnight_rollover", "Facts & features", test_all_builtin_facts_and_midnight_rollover),
    TestCase("window_boundaries_and_declined_in_history", "Facts & features", test_window_boundaries_inclusive_exclusive_and_declined_in_history),
    TestCase("card_testing_distinct_senders_and_latest_values", "Facts & features", test_card_testing_distinct_senders_and_latest_value_features),
]
