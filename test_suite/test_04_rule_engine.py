"""Suite 04: Rule Engine & English Rule Compilation (14 marks — Rule Language §1)."""

from __future__ import annotations

import unicodedata

from client import (
    NightWatchClient,
    TestCase,
    assert_ack,
    assert_money_decision,
    dhaka_ts,
    ev_card_txn,
    ev_login,
    ev_rules_update,
    ev_session_end,
    ev_session_start,
    ev_transfer,
    make_customer,
    make_rule,
    make_ruleset,
    make_sid,
)


def test_priority_tiebreak_disabled_and_stop_flag(client: NightWatchClient) -> None:
    """Verify:
    - Lower priority runs first; equal priority breaks ties by id ascending code-point order.
    - enabled=false is skipped completely AND its facts are NOT emitted.
    - stop=true halts only when matched; stop=false continues.
    """
    sid = make_sid("RE-PRIO")
    cust = make_customer("C-401", segment="ELDERLY", age_band="60+")
    rules = make_ruleset(
        [
            make_rule(
                "R-DISABLED",
                "If the customer's SIM was swapped 60 minutes ago or less, then decline it as an account takeover, and don't check any further rules.",
                priority=1,
                enabled=False,
            ),
            make_rule(
                "R-B",
                "If the amount is 5000 Taka or more, then hold it for the analysts as a social engineering scam, and keep checking the rest.",
                priority=10,
            ),
            make_rule(
                "R-A",
                "If the customer is an elderly customer, then hold it for the analysts as a dormant reactivation, and keep checking the rest.",
                priority=10,
            ),
            make_rule(
                "R-STOP-MISS",
                "If the amount is more than 100000 Taka, then decline it as an account takeover, and don't check any further rules.",
                priority=15,
            ),
            make_rule(
                "R-C",
                "If the transfer was sent by RTGS, then decline it as mule activity, and don't check any further rules.",
                priority=20,
            ),
            make_rule(
                "R-AFTER-STOP",
                "If the amount is 1 Taka or more, then hold it for the analysts as card testing, and keep checking the rest.",
                priority=30,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-401", "customer_id": "C-401", "balance": 50000}],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # RTGS transfer of 10000:
    # R-DISABLED skipped (and f.mins_since_sim_swap MUST NOT be in facts!).
    # R-A (prio 10) runs before R-B (prio 10) by code-point order -> matches (HOLD, DORMANT_REACTIVATION), stop=false.
    # R-B (prio 10) -> matches (HOLD, SOCIAL_ENGINEERING_SCAM), stop=false.
    # R-STOP-MISS (prio 15) -> does not match, so stop=true has NO effect.
    # R-C (prio 20) -> matches (DECLINE, MULE_ACTIVITY), stop=true -> stops before R-AFTER-STOP!
    # Final decision: DECLINE (strictest: DECLINE > HOLD > APPROVE).
    r2 = client.decide(ev_transfer(sid, 2, dhaka_ts(22, 1), cust, account_id="A-401", amount=10000, rail="RTGS"))
    assert_money_decision(
        r2,
        decision="DECLINE",
        reason_codes=["DORMANT_REACTIVATION", "SOCIAL_ENGINEERING_SCAM", "MULE_ACTIVITY"],
        matched_rules=["R-A", "R-B", "R-C"],
        actions=[],
        balance_after=50000,
        forbid_facts=["f.mins_since_sim_swap", "event.amount", "event.rail", "event.customer.segment"],
        label="priority tiebreak + stop=true + disabled fact omitted",
    )
    assert_ack(client.decide(ev_session_end(sid, 3, dhaka_ts(22, 5))), "SESSION_END")


def test_strict_types_missing_facts_not_and_unknown_fact(client: NightWatchClient) -> None:
    """Verify Rule Language §1.4 & §1.6:
    - Strict types: counterparty.is_new eq 1 (number) is FALSE even when is_new is true.
    - Missing fact: neq and not_in return FALSE on missing/null; surrounding `not` flips FALSE -> TRUE!
    - Unknown/undefined fact (not in keyword table): treated as missing, never computed.
    """
    sid = make_sid("RE-TYPE")
    cust = make_customer("C-402")
    rules = make_ruleset(
        [
            make_rule(
                "R-BOOL-EQ-INT",
                "If whether the payee is new equals the number 1, then decline it as an account takeover, and keep checking the rest.",
                priority=10,
            ),
            make_rule(
                "R-NEQ-MISSING",
                "If the merchant's category is not equal to \"GROCERY\", then decline it as card testing, and keep checking the rest.",
                priority=20,
            ),
            make_rule(
                "R-NOT-NEQ-MISSING",
                "If it is not the case that the merchant's category is not equal to \"GROCERY\", then hold it for the analysts as card testing, and keep checking the rest.",
                priority=30,
            ),
            make_rule(
                "R-UNKNOWN-FACT",
                "If the customer's credit risk score is 50 or more, then decline it as mule activity, and keep checking the rest.",
                priority=40,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-402", "customer_id": "C-402", "balance": 50000}],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # TRANSFER has counterparty.is_new=True, NO merchant.category (missing), NO credit risk score (undefined).
    # R-BOOL-EQ-INT: False (True != 1)
    # R-NEQ-MISSING: False (neq on missing fact is False!)
    # R-NOT-NEQ-MISSING: True (not(False) == True!) -> HOLD CARD_TESTING
    # R-UNKNOWN-FACT: False (undefined fact is missing)
    r2 = client.decide(ev_transfer(sid, 2, dhaka_ts(22, 1), cust, account_id="A-402", amount=5000, cp_first_seen=None))
    assert_money_decision(
        r2,
        decision="HOLD",
        reason_codes=["CARD_TESTING"],
        matched_rules=["R-NOT-NEQ-MISSING"],
        balance_after=45000,
        expected_facts={"counterparty.is_new": True},
        label="strict type + missing neq + not(missing neq) + unknown fact",
    )
    assert_ack(client.decide(ev_session_end(sid, 3, dhaka_ts(22, 5))), "SESSION_END")


def test_contains_any_unicode_nfc_bangla_and_missing_memo(client: NightWatchClient) -> None:
    """Verify contains_any with Unicode NFC normalization, case-insensitivity, Bangla text, and is_missing on memo."""
    sid = make_sid("RE-MEMO")
    cust = make_customer("C-403")
    rules = make_ruleset(
        [
            make_rule(
                "R-MEMO-BANGLA",
                (
                    "If the memo contains any of these, ignoring case: \"জরুরি\", \"bKash Cash\", \"lottery\", "
                    "then hold it for the analysts as a social engineering scam, and don't check any further rules."
                ),
                priority=10,
            ),
            make_rule(
                "R-MEMO-MISSING",
                (
                    "If the memo is missing or null, then hold it for the analysts as mule activity, "
                    "and don't check any further rules."
                ),
                priority=20,
            ),
        ]
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-403", "customer_id": "C-403", "balance": 50000}],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # seq 2: Case-insensitive English/Banglish match
    r2 = client.decide(ev_transfer(sid, 2, dhaka_ts(22, 1), cust, account_id="A-403", amount=1000, memo="Send BKASH CASH now"))
    assert_money_decision(r2, decision="HOLD", reason_codes=["SOCIAL_ENGINEERING_SCAM"], matched_rules=["R-MEMO-BANGLA"], balance_after=49000, label="case-insensitive contains_any")

    # seq 3: Bangla match with NFD decomposed Unicode (must NFC-normalize before matching!)
    nfd_bangla = unicodedata.normalize("NFD", "খুব জরুরি টাকা")
    r3 = client.decide(ev_transfer(sid, 3, dhaka_ts(22, 2), cust, account_id="A-403", amount=1000, memo=nfd_bangla))
    assert_money_decision(r3, decision="HOLD", reason_codes=["SOCIAL_ENGINEERING_SCAM"], matched_rules=["R-MEMO-BANGLA"], balance_after=48000, label="Bangla NFC contains_any")

    # seq 4: Empty string "" is PRESENT (not missing!) -> neither rule matches -> APPROVE
    r4 = client.decide(ev_transfer(sid, 4, dhaka_ts(22, 3), cust, account_id="A-403", amount=1000, memo="", include_memo=True))
    assert_money_decision(r4, decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=47000, label="empty string memo is present")

    # seq 5: memo=null -> R-MEMO-MISSING matches!
    r5 = client.decide(ev_transfer(sid, 5, dhaka_ts(22, 4), cust, account_id="A-403", amount=1000, memo=None, include_memo=True))
    assert_money_decision(r5, decision="HOLD", reason_codes=["MULE_ACTIVITY"], matched_rules=["R-MEMO-MISSING"], balance_after=46000, label="null memo matches is_missing")

    # seq 6: memo absent -> R-MEMO-MISSING matches!
    r6 = client.decide(ev_transfer(sid, 6, dhaka_ts(22, 5), cust, account_id="A-403", amount=1000, include_memo=False))
    assert_money_decision(r6, decision="HOLD", reason_codes=["MULE_ACTIVITY"], matched_rules=["R-MEMO-MISSING"], balance_after=45000, label="absent memo matches is_missing")

    assert_ack(client.decide(ev_session_end(sid, 7, dhaka_ts(22, 10))), "SESSION_END")


def test_in_not_in_empty_lists_and_large_integers(client: NightWatchClient) -> None:
    """Verify in / not_in (including single-element and empty lists), large >32-bit integers, and default decision."""
    sid = make_sid("RE-OPS")
    cust = make_customer("C-404")
    rules = make_ruleset(
        [
            make_rule(
                "R-EMPTY-IN",
                "If the merchant's country is one of an empty list of values, which is never true, then decline it as card testing, and don't check any further rules.",
                priority=5,
            ),
            make_rule(
                "R-NOT-BD",
                "If the merchant's country is none of these: \"BD\", and the card was used online, then hold it for the analysts as card testing, and don't check any further rules.",
                priority=10,
            ),
            make_rule(
                "R-BIG-INT",
                "If the amount is 5000000000 Taka or more, then decline it as mule activity, and don't check any further rules.",
                priority=15,
            ),
        ],
        default_decision="APPROVE",
        default_reason="NONE",
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-404", "customer_id": "C-404", "balance": 10000000000}],
                rules=rules,
            )
        ),
        "SESSION_START",
    )

    # seq 2: CARD_TXN in US, ONLINE -> R-NOT-BD matches
    r2 = client.decide(ev_card_txn(sid, 2, dhaka_ts(22, 1), cust, account_id="A-404", amount=500, merchant_country="US", entry_mode="ONLINE"))
    assert_money_decision(r2, decision="HOLD", reason_codes=["CARD_TESTING"], matched_rules=["R-NOT-BD"], balance_after=9999999500, label="not_in single element + ONLINE")

    # seq 3: CARD_TXN in BD, ONLINE -> neither matches -> default APPROVE
    r3 = client.decide(ev_card_txn(sid, 3, dhaka_ts(22, 2), cust, account_id="A-404", amount=500, merchant_country="BD", entry_mode="ONLINE"))
    assert_money_decision(r3, decision="APPROVE", reason_codes=["NONE"], matched_rules=[], balance_after=9999999000, label="BD not matched by not_in [BD]")

    # seq 4: TRANSFER of 5,000,000,000 (> 32-bit signed int max 2,147,483,647) -> R-BIG-INT matches!
    r4 = client.decide(ev_transfer(sid, 4, dhaka_ts(22, 3), cust, account_id="A-404", amount=5000000000))
    assert_money_decision(r4, decision="DECLINE", reason_codes=["MULE_ACTIVITY"], matched_rules=["R-BIG-INT"], balance_after=9999999000, label="64-bit integer comparison")

    assert_ack(client.decide(ev_session_end(sid, 5, dhaka_ts(22, 10))), "SESSION_END")


def test_rules_update_replaces_ruleset_and_sees_prior_history(client: NightWatchClient) -> None:
    """Verify RULES_UPDATE:
    - Completely replaces previous ruleset (old rules stop firing, old facts stop appearing).
    - New rules reading features never read before still see all earlier events of the night.
    - Outcome-first phrasing compiles identically to condition-first phrasing.
    """
    sid = make_sid("RE-UPD")
    cust = make_customer("C-405")
    rules_v1 = make_ruleset(
        [
            make_rule(
                "R-OLD",
                "If the transaction is a transfer to a payee they have never paid before, then hold it for the analysts as mule activity, and don't check any further rules.",
                priority=10,
            ),
        ],
        version="R-1",
    )
    assert_ack(
        client.decide(
            ev_session_start(
                sid,
                accounts=[{"account_id": "A-405", "customer_id": "C-405", "balance": 50000}],
                rules=rules_v1,
            )
        ),
        "SESSION_START",
    )

    # seq 2 & 3: Two failed logins BEFORE RULES_UPDATE
    assert_ack(client.decide(ev_login(sid, 2, dhaka_ts(22, 5), cust, success=False)), "failed login 1")
    assert_ack(client.decide(ev_login(sid, 3, dhaka_ts(22, 6), cust, success=False)), "failed login 2")

    # seq 4: RULES_UPDATE removes R-OLD, adds R-NEW (outcome-first wording!) reading f.failed_logins_30m
    rules_v2 = make_ruleset(
        [
            make_rule(
                "R-NEW",
                "Decline it as an account takeover when the customer has failed to log in at least 2 times in the 30 minutes before this event. Once that matches, don't check any further rules.",
                priority=10,
            ),
        ],
        version="R-2",
    )
    assert_ack(client.decide(ev_rules_update(sid, 4, dhaka_ts(22, 10), rules_v2)), "RULES_UPDATE")

    # seq 5: TRANSFER to new payee -> R-OLD is GONE (counterparty.is_new must NOT be in facts!),
    # R-NEW sees the 2 failed logins from seq 2 & 3 -> DECLINE!
    r5 = client.decide(ev_transfer(sid, 5, dhaka_ts(22, 15), cust, account_id="A-405", amount=5000, cp_first_seen=None))
    assert_money_decision(
        r5,
        decision="DECLINE",
        reason_codes=["ACCOUNT_TAKEOVER"],
        matched_rules=["R-NEW"],
        balance_after=50000,
        expected_facts={"f.failed_logins_30m": 2},
        exact_facts=True,
        forbid_facts=["counterparty.is_new"],
        label="post-RULES_UPDATE sees prior failed logins and drops old facts",
    )
    assert_ack(client.decide(ev_session_end(sid, 6, dhaka_ts(22, 20))), "SESSION_END")


TESTS: list[TestCase] = [
    TestCase("priority_tiebreak_disabled_and_stop", "Rule engine", test_priority_tiebreak_disabled_and_stop_flag),
    TestCase("strict_types_missing_not_and_unknown_fact", "Rule engine", test_strict_types_missing_facts_not_and_unknown_fact),
    TestCase("contains_any_unicode_nfc_bangla_and_missing_memo", "Rule engine", test_contains_any_unicode_nfc_bangla_and_missing_memo),
    TestCase("in_not_in_empty_lists_and_64bit_ints", "Rule engine", test_in_not_in_empty_lists_and_large_integers),
    TestCase("rules_update_replacement_and_history_backfill", "Rule engine", test_rules_update_replaces_ruleset_and_sees_prior_history),
]
