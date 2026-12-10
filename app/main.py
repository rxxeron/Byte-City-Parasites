"""Night Watch API: GET /health, POST /decide."""
import asyncio
import json
import logging
import time
import traceback

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .compiler import compile_ruleset
from .session import ACK, Session, canonical
from .validator import ValidationError, validate_accounts, validate_shape

log = logging.getLogger("nightwatch")
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="Night Watch")
SESSIONS: dict = {}
_last_sweep = [time.monotonic()]
SESSION_TTL_S = 6 * 3600


def _err(code, status=400):
    return JSONResponse(status_code=status, content={"error": code})


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"status": "ok", "service": "night-watch"}


def _sweep():
    now = time.monotonic()
    if now - _last_sweep[0] < 600:
        return
    _last_sweep[0] = now
    for sid in [k for k, s in SESSIONS.items() if now - s.last_touch > SESSION_TTL_S]:
        SESSIONS.pop(sid, None)


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return _err("MALFORMED_JSON")
    if not isinstance(ev, dict):
        return _err("MALFORMED_JSON")
    # Run detached from the request so a client disconnect never leaves a night half-done.
    task = asyncio.ensure_future(handle(ev))
    status, body = await asyncio.shield(task)
    return JSONResponse(status_code=status, content=body)


async def handle(ev):
    try:
        validate_shape(ev)
    except ValidationError as e:
        return e.status, {"error": e.code}
    _sweep()
    sid, seq, typ = ev["session_id"], ev["seq"], ev["type"]
    s = SESSIONS.get(sid)
    if s is None:
        if typ != "SESSION_START":
            return 400, {"error": "UNKNOWN_SESSION"}
        s = Session(sid, ev["config"])
        SESSIONS[sid] = s
    s.last_touch = time.monotonic()
    try:
        validate_accounts(ev, s.accounts)
    except ValidationError as e:
        return e.status, {"error": e.code}

    canon = canonical(ev)
    loop = asyncio.get_running_loop()
    async with s.cond:
        if seq in s.stored:
            c, st, body = s.stored[seq]
            return (st, body) if c == canon else (409, {"error": "PAYLOAD_MISMATCH"})
        if seq < s.next_seq:
            return 409, {"error": "STALE_SEQ"}
        if seq in s.pending:
            if s.pending[seq] != canon:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            while seq not in s.stored:
                await s.cond.wait()
            c, st, body = s.stored[seq]
            return st, body

        s.pending[seq] = canon
        compile_task = None
        if typ == "SESSION_START":
            compile_task = asyncio.ensure_future(compile_ruleset(ev["config"]["rules"]))
        elif typ == "RULES_UPDATE":
            compile_task = asyncio.ensure_future(compile_ruleset(ev["rules"]))

        # wait for our turn; give up missing seqs after the gap timeout
        while s.next_seq < seq:
            now = loop.time()
            if s.gap_deadline is None:
                s.gap_deadline = now + s.gap_s
            remaining = s.gap_deadline - now
            if remaining <= 0 and s.next_seq not in s.pending:
                lowest = min(p for p in s.pending if p >= s.next_seq)
                log.info("session %s: giving up seq %d..%d", sid, s.next_seq, lowest - 1)
                s.next_seq = lowest
                s.gap_deadline = None
                s.cond.notify_all()
                continue
            try:
                await asyncio.wait_for(s.cond.wait(), max(remaining, 0.05))
            except (asyncio.TimeoutError, TimeoutError):
                pass

        try:
            compiled = None
            if compile_task is not None:
                try:
                    compiled = await compile_task
                except Exception:
                    log.error("compile failed: %s", traceback.format_exc())
                    compiled = None
            status, body = s.process(ev, compiled)
        except Exception:
            log.error("process failed seq %s: %s", seq, traceback.format_exc())
            status, body = 200, dict(ACK)
        finally:
            s.pending.pop(seq, None)
            s.next_seq = max(s.next_seq, seq + 1)
            s.gap_deadline = None
        s.stored[seq] = (canon, status, body)
        s.cond.notify_all()
        return status, body
