"""English rule text -> compiled rule (Rule Language §1), using Gemini.

Each distinct rule text is compiled once and cached; concurrent nights that need the
same text share one in-flight request. All uncached texts of a ruleset go in one call.
"""
import asyncio
import json
import logging
import os

import httpx

from .engine import OPS
from .keywords import DECISIONS, REASONS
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

API_KEY = os.environ.get("GEMINI_API_KEY", "")
MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite").split(",") if m.strip()]
THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "512"))
CALL_TIMEOUT_S = float(os.environ.get("COMPILE_CALL_TIMEOUT_S", "5.5"))
TOTAL_BUDGET_S = float(os.environ.get("COMPILE_TOTAL_BUDGET_S", "7.0"))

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


def _normalize(r):
    """Validate one compiled rule from the model; return body dict or raise."""
    if not isinstance(r, dict):
        raise CompileError("rule not object")
    when = r.get("when")
    then = r.get("then") or {}
    if not _valid_cond(when):
        raise CompileError(f"bad condition: {json.dumps(when)[:200]}")
    dec = then.get("decision")
    reason = then.get("reason")
    if dec not in DECISIONS or reason not in REASONS:
        raise CompileError(f"bad outcome {dec} {reason}")
    freeze = bool(then.get("freeze", False)) and dec == "DECLINE"
    stop = r.get("stop")
    if not isinstance(stop, bool):
        raise CompileError("bad stop")
    return {"when": when, "decision": dec, "reason": reason, "freeze": freeze, "stop": stop}


async def _call_model(model, items):
    if not API_KEY:
        raise CompileError("GEMINI_API_KEY not set")
    user = json.dumps({"rules": items}, ensure_ascii=False)
    gen = {"temperature": 0, "responseMimeType": "application/json"}
    if "2.5" in model and THINKING_BUDGET >= 0:
        gen["thinkingConfig"] = {"thinkingBudget": THINKING_BUDGET}
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen,
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    resp = await _get_client().post(url, json=payload, headers={"x-goog-api-key": API_KEY})
    if resp.status_code != 200:
        raise CompileError(f"{model} HTTP {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    parts = data["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    text = text.strip()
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
        result[it["text"]] = _normalize(r)
    return result


async def _compile_texts(texts):
    items = [{"key": f"r{i}", "text": t} for i, t in enumerate(texts)]
    last = None
    loop = asyncio.get_running_loop()
    start = loop.time()
    for attempt, model in enumerate(MODELS + MODELS[:1]):
        left = TOTAL_BUDGET_S - (loop.time() - start)
        if left <= 0.3:
            break
        try:
            return await asyncio.wait_for(_call_model(model, items), min(CALL_TIMEOUT_S, left))
        except Exception as e:  # noqa: BLE001
            last = e
            log.warning("compile attempt %d with %s failed: %r", attempt, model, e)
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
            got = await _compile_texts(todo)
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
    return out


def seed_cache(text, body):
    _cache[text] = _normalize(body)
