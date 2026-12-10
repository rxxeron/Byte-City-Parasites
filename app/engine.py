"""Condition evaluation (Rule Language §1.3, §1.4)."""
import unicodedata

MISSING = object()

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}


def _jtype(v):
    if v is None or v is MISSING:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "obj"
    return "other"


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def _same(a, b):
    ta, tb = _jtype(a), _jtype(b)
    return ta == tb and ta != "null" and a == b


def eval_leaf(fact_value, op, value):
    if op == "is_missing":
        return fact_value is MISSING or fact_value is None
    if fact_value is MISSING or fact_value is None:
        return False
    ft = _jtype(fact_value)
    if op in ("eq", "neq"):
        if _jtype(value) != ft:
            return False
        return (fact_value == value) if op == "eq" else (fact_value != value)
    if op in ("gt", "gte", "lt", "lte"):
        if ft != "num" or _jtype(value) != "num":
            return False
        if op == "gt":
            return fact_value > value
        if op == "gte":
            return fact_value >= value
        if op == "lt":
            return fact_value < value
        return fact_value <= value
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        if ft in ("list", "obj"):
            return False
        found = any(_same(fact_value, el) for el in value)
        return found if op == "in" else not found
    if op == "contains_any":
        if ft != "str" or not isinstance(value, list):
            return False
        hay = _norm(fact_value)
        for el in value:
            if isinstance(el, str) and _norm(el) in hay:
                return True
        return False
    return False


def evaluate(cond, lookup):
    """lookup(fact_name) -> value or MISSING."""
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(evaluate(c, lookup) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, lookup) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], lookup)
    if "fact" in cond:
        return eval_leaf(lookup(cond["fact"]), cond.get("op"), cond.get("value"))
    return False


def collect_facts(cond, out):
    """Ordered list of fact names a condition reads."""
    if not isinstance(cond, dict):
        return out
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                collect_facts(c, out)
            return out
    if "not" in cond:
        return collect_facts(cond["not"], out)
    f = cond.get("fact")
    if isinstance(f, str) and f not in out:
        out.append(f)
    return out
