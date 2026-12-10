"""English rule text -> compiled rule (Rule Language §1), using Gemini.

Each distinct rule text is compiled once and cached; concurrent nights that need the
same text share one in-flight request. All uncached texts of a ruleset go in one call.
"""
import asyncio
import json
import re
import time
import logging
import os

import httpx

from .engine import OPS
from .keywords import BUILTIN_FACTS, DECISIONS, EVENT_FIELDS, FEATURES, REASONS
from .prompt import SYSTEM_PROMPT

log = logging.getLogger("nightwatch.compiler")


def _load_dotenv():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

API_KEYS = [k.strip() for k in (os.environ.get("GEMINI_API_KEYS", "") + ","
                                 + os.environ.get("GEMINI_API_KEY", "")).split(",") if k.strip()]
API_KEY = API_KEYS[0] if API_KEYS else ""  # kept for tests that blank it
MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.5-flash").split(",") if m.strip()]
THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "512"))
THINKING_LEVEL = os.environ.get("GEMINI_THINKING_LEVEL", "low")
_key_turn = [0]


def _next_key():
    if not API_KEY or not API_KEYS:
        return ""
    k = API_KEYS[_key_turn[0] % len(API_KEYS)]
    _key_turn[0] += 1
    return k
CALL_TIMEOUT_S = float(os.environ.get("COMPILE_CALL_TIMEOUT_S", "6.2"))
TOTAL_BUDGET_S = float(os.environ.get("COMPILE_TOTAL_BUDGET_S", "6.3"))
HEDGE_S = float(os.environ.get("COMPILE_HEDGE_S", "2.5"))
MAX_ATTEMPTS = int(os.environ.get("COMPILE_MAX_ATTEMPTS", "4"))
CHUNK = max(1, int(os.environ.get("COMPILE_CHUNK", "2")))

_cache: dict = {}  # text -> compiled body {"when","decision","reason","freeze","stop"}
_inflight: dict = {}  # text -> Future
_client: httpx.AsyncClient | None = None


def _get_client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(CALL_TIMEOUT_S, connect=3.0))
    return _client


class CompileError(Exception):
    pass


def _valid_cond(c, depth=0):
    if depth > 12 or not isinstance(c, dict):
        return False
    keys = set(c.keys())
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        return isinstance(c[k], list) and all(_valid_cond(x, depth + 1) for x in c[k])
    if "not" in c:
        return _valid_cond(c["not"], depth + 1)
    if "fact" in c and "op" in c:
        if not isinstance(c["fact"], str) or c["op"] not in OPS:
            return False
        if c["op"] != "is_missing" and "value" not in c:
            return False
        return True
    return False


_QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')
_REASON_PHRASES = {
    "ACCOUNT_TAKEOVER": "account takeover", "MULE_ACTIVITY": "mule activity",
    "SOCIAL_ENGINEERING_SCAM": "social engineering scam", "CARD_TESTING": "card testing",
    "DORMANT_REACTIVATION": "dormant reactivation", "NONE": "no fraud reason",
}
_DECISION_RE = {
    "APPROVE": re.compile(r"\bapprove(s|d)?\b"), "HOLD": re.compile(r"\bhold\b"),
    "DECLINE": re.compile(r"\bdecline\b"),
}


def outcome_from_text(text):
    """The desk always says the outcome with fixed words (Rule Language 1.7).
    Returns the parts that are unambiguous in the text (quoted values removed)."""
    t = _QUOTED.sub(" ", text or "").lower().replace("\u2019", "'")
    found = {}
    decs = [d for d, rx in _DECISION_RE.items() if rx.search(t)]
    if len(decs) == 1:
        found["decision"] = decs[0]
    reasons = [r for r, ph in _REASON_PHRASES.items() if ph in t]
    if len(reasons) == 1:
        found["reason"] = reasons[0]
    found["freeze"] = "freeze" in t
    stop = "further rules" in t
    cont = "keep checking" in t
    if stop != cont:
        found["stop"] = stop
    return found


def _fix_facts(c):
    if not isinstance(c, dict):
        return c
    for k in ("all", "any"):
        if k in c and isinstance(c[k], list):
            c[k] = [_fix_facts(x) for x in c[k]]
            return c
    if "not" in c:
        c["not"] = _fix_facts(c["not"])
        return c
    f = c.get("fact")
    if isinstance(f, str) and f not in EVENT_FIELDS and f not in BUILTIN_FACTS and f not in FEATURES:
        if "event." + f in EVENT_FIELDS:
            c["fact"] = "event." + f
    if c.get("op") == "is_missing":
        c.setdefault("value", None)
    return c


def _normalize(r, text=None):
    """Validate one compiled rule from the model; return body dict or raise."""
    if not isinstance(r, dict):
        raise CompileError("rule not object")
    when = r.get("when")
    then = r.get("then") or {}
    if not _valid_cond(when):
        raise CompileError(f"bad condition: {json.dumps(when)[:200]}")
    when = _fix_facts(when)
    dec = then.get("decision")
    reason = then.get("reason")
    freeze = then.get("freeze", False)
    stop = r.get("stop")
    if text is not None:
        o = outcome_from_text(text)
        dec = o.get("decision", dec)
        reason = o.get("reason", reason)
        freeze = o.get("freeze", freeze)
        stop = o.get("stop", stop)
    if dec not in DECISIONS or reason not in REASONS:
        raise CompileError(f"bad outcome {dec} {reason}")
    freeze = bool(freeze) and dec == "DECLINE"
    if not isinstance(stop, bool):
        raise CompileError("bad stop")
    return {"when": when, "decision": dec, "reason": reason, "freeze": freeze, "stop": stop}


async def _call_model(model, items):
    key = _next_key()
    if not key:
        raise CompileError("GEMINI_API_KEY not set")
    user = json.dumps({"rules": items}, ensure_ascii=False)
    gen = {"temperature": 0, "responseMimeType": "application/json"}
    if "2.5" in model:
        if THINKING_BUDGET >= 0:
            gen["thinkingConfig"] = {"thinkingBudget": THINKING_BUDGET}
    elif THINKING_LEVEL:
        gen["thinkingConfig"] = {"thinkingLevel": THINKING_LEVEL}
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen,
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    key_no = API_KEYS.index(key) + 1 if key in API_KEYS else 0
    call_id = f"{model}#k{key_no}"
    log.info("AI-IN %s %s", call_id, user)
    t0 = time.monotonic()
    resp = await _get_client().post(url, json=payload, headers={"x-goog-api-key": key})
    ms = (time.monotonic() - t0) * 1000
    if resp.status_code != 200:
        log.warning("AI-ERR %s ms=%.0f HTTP %d %s", call_id, ms, resp.status_code,
                    resp.text[:300].replace("\n", " "))
        raise CompileError(f"{model} HTTP {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    parts = data["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    text = text.strip()
    usage = data.get("usageMetadata") or {}
    log.info("AI-OUT %s ms=%.0f tokens_in=%s tokens_out=%s raw=%s", call_id, ms,
             usage.get("promptTokenCount"), usage.get("candidatesTokenCount"),
             text.replace("\n", " "))
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    out = json.loads(text)
    rules = out["rules"] if isinstance(out, dict) else out
    by_key = {}
    for r in rules:
        by_key[r.get("key")] = r
    result = {}
    for it in items:
        r = by_key.get(it["key"])
        if r is None:
            raise CompileError(f"missing rule {it['key']}")
        result[it["text"]] = _normalize(r, it["text"])
    return result


async def _compile_texts(texts):
    """Hedged requests: a new attempt starts when one fails or every HEDGE_S seconds;
    the first valid answer wins. Models alternate; keys rotate on every call."""
    items = [{"key": f"r{i}", "text": t} for i, t in enumerate(texts)]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TOTAL_BUDGET_S
    running: set = set()
    last = None
    n = 0

    def launch():
        nonlocal n
        model = MODELS[n % len(MODELS)]
        n += 1
        left = deadline - loop.time()
        t = asyncio.ensure_future(asyncio.wait_for(_call_model(model, items), min(CALL_TIMEOUT_S, left)))
        t.model = model
        running.add(t)

    try:
        launch()
        while running:
            left = deadline - loop.time()
            if left <= 0:
                break
            done, _ = await asyncio.wait(running, timeout=min(HEDGE_S, left),
                                         return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                running.discard(t)
                try:
                    return t.result()
                except Exception as e:  # noqa: BLE001
                    last = e
                    log.warning("compile with %s failed: %r", t.model, e)
            can_launch = n < MAX_ATTEMPTS and deadline - loop.time() > 1.0
            if can_launch:
                launch()  # hedge (slow) or replace (failed)
            if not running and not can_launch:
                break
    finally:
        for t in running:
            t.cancel()
    raise CompileError(f"all attempts failed: {last!r}")


async def compile_texts(texts):
    """Return {text: body} for every text, using cache and shared in-flight calls."""
    result, todo, waits = {}, [], []
    for t in dict.fromkeys(texts):
        if t in _cache:
            result[t] = _cache[t]
        elif t in _inflight:
            waits.append((t, _inflight[t]))
        else:
            todo.append(t)
    if todo:
        loop = asyncio.get_running_loop()
        futs = {t: loop.create_future() for t in todo}
        _inflight.update(futs)
        try:
            chunks = [todo[i:i + CHUNK] for i in range(0, len(todo), CHUNK)]
            got = {}
            for part in await asyncio.gather(*(_compile_texts(c) for c in chunks)):
                got.update(part)
            for t in todo:
                _cache[t] = got[t]
                result[t] = got[t]
                futs[t].set_result(got[t])
        except Exception as e:
            for f in futs.values():
                if not f.done():
                    f.set_exception(e)
                    f.exception()  # mark retrieved
            raise
        finally:
            for t in todo:
                _inflight.pop(t, None)
    for t, f in waits:
        result[t] = await f
    return result


async def compile_ruleset(rules_json):
    """Return the enabled compiled rules sorted by (priority, id), or None on failure."""
    rules = rules_json.get("rules") or []
    enabled = [r for r in rules if isinstance(r, dict) and r.get("enabled") is True]
    texts = [r.get("text", "") for r in enabled]
    try:
        bodies = await compile_texts(texts) if texts else {}
    except Exception as e:  # noqa: BLE001
        log.error("ruleset %s failed to compile: %r", rules_json.get("version"), e)
        return None
    out = []
    for r in enabled:
        b = bodies[r.get("text", "")]
        out.append({"id": r["id"], "priority": r.get("priority", 0), **b})
    out.sort(key=lambda r: (r["priority"], r["id"]))
    texts_by_id = {r["id"]: r.get("text", "") for r in enabled}
    for r in out:
        log.info("RULE %s/%s text=%s => %s", rules_json.get("version"), r["id"],
                 json.dumps(texts_by_id.get(r["id"], ""), ensure_ascii=False),
                 json.dumps({k: r[k] for k in ("when", "decision", "reason", "freeze", "stop")},
                            ensure_ascii=False))
    return out


def seed_cache(text, body):
    _cache[text] = _normalize(body)
