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
    "GEMINI_MODELS",
    "gemini-3-flash-preview,gemini-3.5-flash-lite,gemini-flash-lite-latest,gemini-3.5-flash,gemini-3.6-flash").split(",") if m.strip()]
THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "512"))
THINKING_LEVEL = os.environ.get("GEMINI_THINKING_LEVEL", "low")
_key_turn = [0]
_model_turn = [0]
# Backup provider: OpenRouter (OpenAI-style API). Its model ids contain "/".
# "none" is the deploy script's stand-in for "no key".
OR_KEYS = [k.strip() for k in (os.environ.get("OPENROUTER_API_KEYS", "") + ","
                               + os.environ.get("OPENROUTER_API_KEY", "")).split(",")
           if k.strip() and k.strip() != "none"]
OR_KEYS = list(dict.fromkeys(OR_KEYS))
_or_key_turn = [0]
OR_MODELS = [m.strip() for m in os.environ.get(
    "OPENROUTER_MODELS", "meta/muse-ember-1.1:free,nvidia/nemotron-3.5-super-vl:free").split(",") if m.strip()]
BACKUP_AFTER_FAILS = int(os.environ.get("COMPILE_BACKUP_AFTER_FAILS", "2"))
OR_CALL_TIMEOUT_S = float(os.environ.get("OPENROUTER_CALL_TIMEOUT_S", "75"))  # free models answer in 7-60 s
# (model, key) -> time.monotonic() until which it is out of quota (free tier: requests per day)
_dead: dict = {}


def _pick_backup(now):
    """OpenRouter models in order of preference (the first is the fastest), keys in turn."""
    for model in OR_MODELS:
        keys = [k for k in OR_KEYS if _dead.get((model, k), 0) <= now]
        if keys:
            k = keys[_or_key_turn[0] % len(keys)]
            _or_key_turn[0] += 1
            return model, k
    return None


def _pick(prefer_backup=False):
    """Next (model, key) for an attempt: Gemini models in turn, skipping pairs that are out of
    quota; the OpenRouter backup when every Gemini pair is out, or first when prefer_backup.
    None if nothing is left."""
    now = time.monotonic()
    if prefer_backup:
        b = _pick_backup(now)
        if b:
            return b
    gem_keys = API_KEYS if API_KEY else []
    for i in range(len(MODELS)):
        model = MODELS[(_model_turn[0] + i) % len(MODELS)]
        keys = [k for k in gem_keys if _dead.get((model, k), 0) <= now]
        if keys:
            _model_turn[0] += i + 1
            k = keys[_key_turn[0] % len(keys)]
            _key_turn[0] += 1
            return model, k
    return _pick_backup(now)


def _next_key():
    if not API_KEY or not API_KEYS:
        return ""
    k = API_KEYS[_key_turn[0] % len(API_KEYS)]
    _key_turn[0] += 1
    return k
# A slow call is left to finish: rulesets still compiling when a request answers go on in the
# background, and a killed call has used its quota anyway.
CALL_TIMEOUT_S = float(os.environ.get("COMPILE_CALL_TIMEOUT_S", "15"))
SLOW_CALL_TIMEOUT_S = float(os.environ.get("COMPILE_SLOW_CALL_TIMEOUT_S", "15"))
# Default budget for one compile. A ruleset keeps compiling in the background after its
# request has answered, so this is far longer than one request's 8 seconds.
TOTAL_BUDGET_S = float(os.environ.get("COMPILE_TOTAL_BUDGET_S", "150"))
FAST_PHASE_S = float(os.environ.get("COMPILE_FAST_PHASE_S", "7.5"))  # retry at once inside this
# A backup request only goes out when one has been slow this long; every request counts
# against the free-tier daily quota, even one cancelled after the other answered.
HEDGE_S = float(os.environ.get("COMPILE_HEDGE_S", "3.5"))
MAX_ATTEMPTS = int(os.environ.get("COMPILE_MAX_ATTEMPTS", "30"))
MAX_RUNNING = int(os.environ.get("COMPILE_MAX_RUNNING", "3"))
CHUNK = max(1, int(os.environ.get("COMPILE_CHUNK", "4")))

_cache: dict = {}  # text -> compiled body {"when","decision","reason","freeze","stop"}
_inflight: dict = {}  # text -> Future
_client: httpx.AsyncClient | None = None


def _get_client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(max(SLOW_CALL_TIMEOUT_S, OR_CALL_TIMEOUT_S), connect=3.0))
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


def _parse(text, items):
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
        result[it["text"]] = _normalize(r, it["text"])
    return result


async def _call_openrouter(model, items, key):
    user = json.dumps({"rules": items}, ensure_ascii=False)
    payload = {"model": model, "temperature": 0, "response_format": {"type": "json_object"},
               "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user}]}
    call_id = f"{model}#or{OR_KEYS.index(key) + 1 if key in OR_KEYS else 0}"
    log.info("AI-IN %s %s", call_id, user)
    t0 = time.monotonic()
    resp = await _get_client().post("https://openrouter.ai/api/v1/chat/completions", json=payload,
                                    headers={"Authorization": f"Bearer {key}", "X-Title": "night-watch"})
    ms = (time.monotonic() - t0) * 1000
    body = resp.text
    if resp.status_code in (402, 404, 429):
        out_s = 3600 if (resp.status_code != 429 or "per-day" in body or "per day" in body) else 60
        _dead[(model, key)] = time.monotonic() + out_s
        log.warning("QUOTA %s out for %ds", call_id, out_s)
    if resp.status_code != 200:
        log.warning("AI-ERR %s ms=%.0f HTTP %d %s", call_id, ms, resp.status_code, body[:300].replace("\n", " "))
        raise CompileError(f"{model} HTTP {resp.status_code}: {body[:300]}")
    data = resp.json()
    if data.get("error") or not data.get("choices"):
        log.warning("AI-ERR %s ms=%.0f %s", call_id, ms, json.dumps(data.get("error"))[:300])
        raise CompileError(f"{model} error: {json.dumps(data.get('error'))[:300]}")
    text = data["choices"][0]["message"].get("content") or ""
    usage = data.get("usage") or {}
    log.info("AI-OUT %s ms=%.0f tokens_in=%s tokens_out=%s raw=%s", call_id, ms,
             usage.get("prompt_tokens"), usage.get("completion_tokens"), text.replace("\n", " "))
    return _parse(text, items)


async def _call_model(model, items, key=None):
    if "/" in model:
        return await _call_openrouter(model, items, key or (OR_KEYS[0] if OR_KEYS else ""))
    key = key or _next_key()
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
    if resp.status_code in (404, 429, 503):
        m = re.search(r'"retryDelay":\s*"(\d+)', resp.text)
        if resp.status_code == 404:
            out_s = 86400
        elif resp.status_code == 503:
            out_s = 15
        else:
            out_s = int(m.group(1)) if m else 60
        _dead[(model, key)] = time.monotonic() + max(5, out_s)
        log.warning("QUOTA %s out for %ds (HTTP %d)", call_id, out_s, resp.status_code)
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
    return _parse(text, items)


async def _compile_texts(texts, budget=None):
    """Hedged, retried requests for one chunk; the first valid answer wins.
    A new attempt starts every HEDGE_S seconds while one is slow, and soon after one fails
    (at once in the first FAST_PHASE_S seconds, then with backoff). Models and keys rotate."""
    if not (API_KEY and API_KEYS) and not OR_KEYS:
        raise CompileError("no GEMINI_API_KEYS or OPENROUTER_API_KEY set")
    items = [{"key": f"r{i}", "text": t} for i, t in enumerate(texts)]
    loop = asyncio.get_running_loop()
    start = loop.time()
    deadline = start + (TOTAL_BUDGET_S if budget is None else budget)
    running: set = set()
    last = None
    n = fails = 0
    next_launch = start

    def launch():
        nonlocal n
        # First hedge goes to another fast Gemini model; OpenRouter takes the 3rd concurrent
        # slot (when 2 Gemini calls are already slow) or every other retry after BACKUP_AFTER_FAILS.
        prefer_backup = (len(running) >= 2) or (fails >= BACKUP_AFTER_FAILS and n % 2 == 1)
        pick = _pick(prefer_backup=prefer_backup)
        if pick is None:
            return False
        model, key = pick
        n += 1
        now = loop.time()
        cap = CALL_TIMEOUT_S if now - start < FAST_PHASE_S else SLOW_CALL_TIMEOUT_S
        if "/" in model:
            cap = OR_CALL_TIMEOUT_S
        t = asyncio.ensure_future(asyncio.wait_for(_call_model(model, items, key), min(cap, deadline - now)))
        t.model = model
        running.add(t)
        return True

    try:
        while True:
            now = loop.time()
            if now >= deadline:
                break
            can = len(running) < MAX_RUNNING and n < MAX_ATTEMPTS and deadline - now > 1.0
            if can and now >= next_launch:
                if launch():
                    next_launch = now + HEDGE_S
                elif not running:
                    raise CompileError(f"every model is out of quota; last: {last!r}")
                else:
                    next_launch = now + HEDGE_S
                can = len(running) < MAX_RUNNING and n < MAX_ATTEMPTS
            if not running and not can:
                break
            wake = min(next_launch if can else deadline, deadline)
            timeout = max(0.05, wake - loop.time())
            if not running:
                await asyncio.sleep(timeout)
                continue
            done, _ = await asyncio.wait(running, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                running.discard(t)
                try:
                    return t.result()
                except Exception as e:  # noqa: BLE001
                    last = e
                    fails += 1
                    log.warning("compile with %s failed (%d): %r", t.model, fails, e)
                    elapsed = loop.time() - start
                    delay = 0.15 if elapsed < FAST_PHASE_S else min(8.0, 2.0 ** max(0, fails - 5))
                    next_launch = min(next_launch, loop.time() + delay)
    finally:
        for t in running:
            t.cancel()
    raise CompileError(f"all attempts failed: {last!r}")


async def compile_texts(texts, budget=None):
    """Return {text: body} for every text, using cache and shared in-flight calls.
    Each chunk is cached as soon as it compiles, so a slow chunk never holds back the others."""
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

        async def run(chunk):
            try:
                got = await _compile_texts(chunk, budget)
                for t in chunk:
                    _cache[t] = got[t]
                    if not futs[t].done():
                        futs[t].set_result(got[t])
            except BaseException as e:
                for t in chunk:
                    if not futs[t].done():
                        futs[t].set_exception(e if isinstance(e, Exception) else CompileError(repr(e)))
                        futs[t].exception()  # mark retrieved
                raise
            finally:
                for t in chunk:
                    _inflight.pop(t, None)

        chunks = [todo[i:i + CHUNK] for i in range(0, len(todo), CHUNK)]
        await asyncio.gather(*(run(c) for c in chunks))
        for t in todo:
            result[t] = _cache[t]
    for t, f in waits:
        result[t] = await f
    return result


def _assemble(rules_json, bodies):
    rules = rules_json.get("rules") or []
    enabled = [r for r in rules if isinstance(r, dict) and r.get("enabled") is True]
    out = []
    for r in enabled:
        b = bodies.get(r.get("text", ""))
        if b is not None:
            out.append({"id": r["id"], "priority": r.get("priority", 0), **b})
    out.sort(key=lambda r: (r["priority"], r["id"]))
    return out


def compiled_so_far(rules_json):
    """The enabled rules of a ruleset whose text has compiled already (for a ruleset
    still compiling when an event needs it); the others are left out."""
    return _assemble(rules_json, _cache)


async def compile_ruleset(rules_json, budget=None):
    """Return the enabled compiled rules sorted by (priority, id), or None on failure."""
    rules = rules_json.get("rules") or []
    enabled = [r for r in rules if isinstance(r, dict) and r.get("enabled") is True]
    texts = [r.get("text", "") for r in enabled]
    t0 = time.monotonic()
    try:
        bodies = await compile_texts(texts, budget) if texts else {}
    except Exception as e:  # noqa: BLE001
        log.error("ruleset %s failed to compile: %r", rules_json.get("version"), e)
        return None
    out = _assemble(rules_json, bodies)
    texts_by_id = {r["id"]: r.get("text", "") for r in enabled}
    log.info("RULESET %s compiled %d rules in %.1fs", rules_json.get("version"), len(out),
             time.monotonic() - t0)
    for r in out:
        log.info("RULE %s/%s text=%s => %s", rules_json.get("version"), r["id"],
                 json.dumps(texts_by_id.get(r["id"], ""), ensure_ascii=False),
                 json.dumps({k: r[k] for k in ("when", "decision", "reason", "freeze", "stop")},
                            ensure_ascii=False))
    return out


def seed_cache(text, body):
    _cache[text] = _normalize(body)
