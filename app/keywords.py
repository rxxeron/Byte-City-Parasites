"""Keyword table (Rule Language §2): event fields, built-in facts and features."""

OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_IN_TYPES = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_OUT_TYPES = OUT_TYPES
MONEY_TYPES = MONEY_IN_TYPES + MONEY_OUT_TYPES

EVENT_TYPES = (
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
)

# event.<path> keywords a rule may read (anything else is missing)
EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band",
    "event.customer.account_age_days", "event.customer.last_active_days",
    "event.customer.avg_monthly_out", "event.customer.home_geo", "event.geo",
    "event.device_id", "event.rail", "event.memo", "event.counterparty.account_id",
    "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id",
    "event.merchant.id", "event.merchant.category", "event.merchant.country",
    "event.entry_mode", "event.biller_category", "event.source",
    "event.source_country", "event.success", "event.old_device_id",
    "event.new_device_id", "event.method", "event.beneficiary.account_id",
    "event.beneficiary.bank", "event.beneficiary.name", "event.ref_seq",
    "event.verdict",
}

BUILTIN_FACTS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days",
    "counterparty.confirmed_fraud", "counterparty.mins_since_beneficiary_add",
}

# key name -> dotted path on the event
KEYS = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


def _f(kind, types, key, window=None, include_current=False, field=None,
       filt=None):
    return {
        "kind": kind, "types": tuple(types), "key": key, "window": window,
        "inc": include_current, "field": field, "filter": filt,
    }


def _failed(e):
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


def _amt_ge_10000(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= 10000


def _amt_le_100(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= 100


def _first_seen_missing(e):
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


FEATURES = {
    "f.agents_90m": _f("distinct", ["MFS_CASHOUT"], "account", 90, True, "agent_id"),
    "f.bills_20m": _f("count", ["BILL_PAY"], "account", 20),
    "f.card_30m": _f("count", ["CARD_TXN"], "card", 30),
    "f.card_cnt_5m": _f("count", ["CARD_TXN"], "card", 5),
    "f.card_count_10m": _f("count", ["CARD_TXN"], "card", 10),
    "f.card_max_120m": _f("max", ["CARD_TXN"], "card", 120, True),
    "f.card_max_30m": _f("max", ["CARD_TXN"], "card", 30),
    "f.card_txn_15m": _f("count", ["CARD_TXN"], "card", 15),
    "f.cash_count_60m": _f("count", ["MFS_CASHOUT"], "customer", 60),
    "f.cash_max_45m": _f("max", ["MFS_CASHOUT"], "account", 45),
    "f.cashouts_10m": _f("count", ["MFS_CASHOUT"], "account", 10),
    "f.cp_senders_30m": _f("distinct", ["TRANSFER"], "payee", 30, True, "account_id"),
    "f.cust_amt_60m": _f("sum", ["TRANSFER", "LOGIN"], "customer", 60),
    "f.dev_big_60m": _f("count", ["TRANSFER", "MFS_CASHOUT"], "device", 60, filt=_amt_ge_10000),
    "f.dev_fail_30m": _f("count", ["LOGIN"], "device", 30, filt=_failed),
    "f.dev_people_60m": _f("distinct", ["LOGIN", "TRANSFER"], "device", 60, field="customer.id"),
    "f.devices_60m": _f("distinct", ["LOGIN"], "customer", 60, field="device_id"),
    "f.failed_25m": _f("count", ["LOGIN"], "customer", 25, filt=_failed),
    "f.last_memo": _f("last", ["TRANSFER"], "account", field="memo"),
    "f.last_out_memo": _f("last", ["TRANSFER", "MFS_CASHOUT"], "account", field="memo"),
    "f.last_reset_method": _f("last", ["PASSWORD_RESET"], "customer", field="method"),
    "f.mins_since_device_change": _f("since", ["DEVICE_CHANGE"], "customer"),
    "f.mins_since_fail": _f("since", ["LOGIN"], "customer", filt=_failed),
    "f.mins_since_login": _f("since", ["LOGIN"], "customer", filt=_succeeded),
    "f.mins_since_out": _f("since", OUT_TYPES, "account"),
    "f.mins_since_reset": _f("since", ["PASSWORD_RESET"], "customer"),
    "f.mins_since_sim_swap": _f("since", ["SIM_SWAP"], "customer"),
    "f.new_device": _f("last", ["DEVICE_CHANGE"], "customer", field="new_device_id"),
    "f.out_cnt_60m": _f("count", OUT_TYPES, "account", 60),
    "f.out_new_sum_90m": _f("sum", ["TRANSFER"], "account", 90, filt=_first_seen_missing),
    "f.out_sum_30m_inc": _f("sum", OUT_TYPES, "account", 30, True),
    "f.payers_60m": _f("distinct", ["TRANSFER"], "payee", 60, field="account_id"),
    "f.senders_15m": _f("distinct", ["TRANSFER"], "payee", 15, True, "account_id"),
    "f.senders_to_cp_60m": _f("distinct", ["TRANSFER"], "payee", 60, True, "account_id"),
    "f.small_card_10m": _f("count", ["CARD_TXN"], "card", 10, filt=_amt_le_100),
    "f.tr_max_60m": _f("max", ["TRANSFER"], "account", 60),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _f("count", ["LOGIN"], "customer", _n, filt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _f("count", OUT_TYPES, "account", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _f("sum", OUT_TYPES, "account", _n)

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = (
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
    "DORMANT_REACTIVATION", "NONE",
)


def is_reportable_fact(name: str) -> bool:
    """Facts echoed in the response: built-in facts and defined features."""
    return name in BUILTIN_FACTS or name in FEATURES
