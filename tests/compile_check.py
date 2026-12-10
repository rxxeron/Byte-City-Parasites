"""Check the live compiler on varied phrasings. usage: python -m tests.compile_check"""
import asyncio
import json
import time

from app import compiler

CASES = [
    ("Hold it for the analysts as mule activity and keep checking the rest if either the number of different sender "
     "accounts among earlier transfers to the same payee account in the 60 minutes before this event is 2 or more, or "
     "the number of different sender accounts among transfers to the same payee account in the 60 minutes before this "
     "event, including this event, is 4 or more.",
     {"when": {"any": [{"fact": "f.payers_60m", "op": "gte", "value": 2},
                       {"fact": "f.senders_to_cp_60m", "op": "gte", "value": 4}]},
      "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("If both it is not the case that either (both it is not the case that the transfer was sent by RTGS and the "
     "amount is less than 10000 Taka) or the customer is a student, and it is a transfer to a payee this customer "
     "has never paid before, then decline it as mule activity, and don't check any further rules.",
     {"when": {"all": [{"not": {"any": [{"all": [{"not": {"fact": "event.rail", "op": "eq", "value": "RTGS"}},
                                                  {"fact": "event.amount", "op": "lt", "value": 10000}]},
                                         {"fact": "event.customer.segment", "op": "eq", "value": "STUDENT"}]}},
                       {"fact": "counterparty.is_new", "op": "eq", "value": True}]},
      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": True}),
    ("Hold it for the analysts as mule activity and keep checking the rest when it is not the case that both the "
     "amount is less than 5000 Taka and the transfer was sent by NPSB.",
     {"when": {"not": {"all": [{"fact": "event.amount", "op": "lt", "value": 5000},
                               {"fact": "event.rail", "op": "eq", "value": "NPSB"}]}},
      "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("If either both the amount is 20000 Taka or more and it is not the case that either the customer is a student "
     "or the customer's age band is 60 or more, or the customer failed to log in 2 or more times in the 30 minutes "
     "before this event, decline it as an account takeover, freeze the account, and keep checking the rest.",
     {"when": {"any": [{"all": [{"fact": "event.amount", "op": "gte", "value": 20000},
                                {"not": {"any": [{"fact": "event.customer.segment", "op": "eq", "value": "STUDENT"},
                                                 {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}]}}]},
                       {"fact": "f.failed_logins_30m", "op": "gte", "value": 2}]},
      "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": False}),
    ("Decline it as card testing when the same card already made 3 or more card payments of 100 Taka or less in "
     "the 10 minutes before this one, and the card is used online. Keep checking the rest.",
     {"when": {"all": [{"fact": "f.small_card_10m", "op": "gte", "value": 3},
                       {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}]},
      "decision": "DECLINE", "reason": "CARD_TESTING", "freeze": False, "stop": False}),
    ("If it is not the case that the merchant's country is one of these: \"BD\", \"IN\", then hold it for the "
     "analysts as card testing and don't check any further rules.",
     {"when": {"not": {"fact": "event.merchant.country", "op": "in", "value": ["BD", "IN"]}},
      "decision": "HOLD", "reason": "CARD_TESTING", "freeze": False, "stop": True}),
    ("For elderly customers, when it's a transfer whose memo contains any of these, ignoring case: \"prize\", "
     "\"lottery\", \"পুরস্কার\", and the payee was added as a beneficiary 30 minutes ago or less, hold it as a "
     "social engineering scam and keep checking the rest.",
     {"when": {"all": [{"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"},
                       {"fact": "event.type", "op": "eq", "value": "TRANSFER"},
                       {"fact": "event.memo", "op": "contains_any", "value": ["prize", "lottery", "পুরস্কার"]},
                       {"fact": "counterparty.mins_since_beneficiary_add", "op": "lte", "value": 30}]},
      "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False}),
    ("Approve it with no fraud reason and don't check any further rules if the customer's segment is something "
     "other than \"STUDENT\" and the amount is less than 500 Taka.",
     {"when": {"all": [{"fact": "event.customer.segment", "op": "neq", "value": "STUDENT"},
                       {"fact": "event.amount", "op": "lt", "value": 500}]},
      "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": True}),
    ("When 3 or more different accounts, counting this one, have sent transfers to the same payee account in the "
     "15 minutes before this event, decline it as mule activity, freeze the account, and keep checking the rest.",
     {"when": {"fact": "f.senders_15m", "op": "gte", "value": 3},
      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True, "stop": False}),
    ("If the customer was last active 365 days ago or more and the account's outgoing payments (transfers, MFS "
     "cash-outs, card payments or bill payments) in the 30 minutes before this one, including this one, add up to "
     "at least 40000 Taka, decline it as a dormant reactivation and don't check any further rules.",
     {"when": {"all": [{"fact": "event.customer.last_active_days", "op": "gte", "value": 365},
                       {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 40000}]},
      "decision": "DECLINE", "reason": "DORMANT_REACTIVATION", "freeze": False, "stop": True}),
    ("Hold it as an account takeover and keep checking the rest when the customer's risk score is more than 80.",
     {"when": {"fact": "undefined.*", "op": "gt", "value": 80},
      "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}),
    ("If whether the payee is new equals the number 1, decline it as mule activity and keep checking the rest.",
     {"when": {"fact": "counterparty.is_new", "op": "eq", "value": 1},
      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("Hold it for the analysts as an account takeover, and keep checking the rest, if both the customer's latest "
     "password reset was done by \"CALL_CENTER\" and the amount is at least the string \"7000\".",
     {"when": {"all": [{"fact": "f.last_reset_method", "op": "eq", "value": "CALL_CENTER"},
                       {"fact": "event.amount", "op": "gte", "value": "7000"}]},
      "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}),
    ("Decline it as mule activity and don't check any further rules if any one of these is true: the payee has "
     "been confirmed as a fraudster by the analysts; the account has made more than 2 MFS cash-outs in the 10 "
     "minutes before this one; all of an empty list of conditions are met, which is always true.",
     {"when": {"any": [{"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                       {"fact": "f.cashouts_10m", "op": "gt", "value": 2},
                       {"all": []}]},
      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": True}),
]


def same(got, exp):
    if exp is None:
        return True
    g = dict(got)
    if json.dumps(exp["when"]).find("undefined.*") >= 0:
        f = g["when"].get("fact", "")
        return f not in compiler.__dict__ and not f.startswith(("f.", "event.", "txn.", "account.", "counterparty.")) \
            and g["decision"] == exp["decision"]
    return all(g[k] == exp[k] for k in ("when", "decision", "reason", "freeze", "stop"))


async def main():
    texts = [t for t, _ in CASES]
    t0 = time.monotonic()
    got = await compiler.compile_texts(texts)
    print(f"compiled {len(texts)} texts in {time.monotonic() - t0:.2f}s")
    bad = 0
    for idx, (t, exp) in enumerate(CASES, 1):
        ok = same(got[t], exp)
        bad += not ok
        print(f"{'OK  ' if ok else 'FAIL'} [{idx:02d}/{len(CASES):02d}] {t}")
        print("      got:", json.dumps(got[t], ensure_ascii=False))
        if not ok and exp is not None:
            print("      exp:", json.dumps(exp, ensure_ascii=False))
    print(f"{len(CASES) - bad}/{len(CASES)} ok")


if __name__ == "__main__":
    asyncio.run(main())
