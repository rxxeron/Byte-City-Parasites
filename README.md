# Night Watch — Byte City Bank's real-time rule engine

Team **Byte City Parasites** · RUET CSE Fest 2K27 AI Hackathon · Mission 01

An HTTP service that receives every event of many simulated banking nights, puts each night back in
order, keeps the bank's ledger, compiles the risk desk's spoken English rules into exact rules, and
answers every event synchronously.

| Endpoint | |
|---|---|
| `GET /health` | `{"status":"ok"}` |
| `POST /decide` | one event in, one decision out (Problem Statement §7–§8) |

## How it works

```
request ─► validate (400s, no state touched)
        ─► session lookup (UNKNOWN_SESSION / UNKNOWN_ACCOUNT)
        ─► duplicate? → replay stored answer, or 409 PAYLOAD_MISMATCH
        ─► already passed? → 409 STALE_SEQ
        ─► wait for its turn (per-night asyncio.Condition; give up missing seqs after gap_timeout_ms)
        ─► pipeline: money-in → frozen → funds → rules → hold capacity → freeze → apply & store
```

| Module | Role |
|---|---|
| `app/main.py` | FastAPI app, per-night ordering, gap timeout, idempotency |
| `app/validator.py` | Strict request validation (`MISSING_FIELD`, `INVALID_FIELD`, …) |
| `app/session.py` | Night state: balances, holds, hourly hold capacity, freezes, verdicts, decision pipeline |
| `app/facts.py` | Built-in facts and every history feature of the keyword table |
| `app/keywords.py` | The keyword table as data (feature = kind, event types, key, window, current-counts) |
| `app/engine.py` | Condition evaluator: strict JSON types, missing → false, NFC + lower-case `contains_any` |
| `app/compiler.py`, `app/prompt.py` | English rule text → compiled rule via Gemini (JSON mode, temperature 0), cached per text, shared in-flight calls, hedged retries over 5 models, quota-aware key rotation, background completion, strict schema check |

Design choices where the statement leaves room:

  (`DECLINE > HOLD > APPROVE`); `reason_codes` are the reasons of the matched rules whose decision won,
  in evaluation order, de-duplicated, with `NONE` dropped when a real reason is present; `matched_rules` lists every matched rule. No match → the ruleset default.
  de-duplicated, with `NONE` dropped when a real reason is present. No match → the ruleset default.
* **Gap timeout**: one timer per gap, started when the first later event starts waiting; when it
  fires, every missing seq below the lowest waiting event is given up (late copies → `409 STALE_SEQ`).
* **Duplicates** are compared on the whole payload except `received_at`.
* State is in memory, so the service runs as **one process with one worker** on an always-on host.
* **Slow compiles never cost the ruleset.** A `SESSION_START` / `RULES_UPDATE` waits up to 6.0 s of its
  8-second limit for Gemini. If the rules are still compiling then, it answers the ACK and compiling goes on
  in the background (retries with backoff, up to 150 s). The next event that reaches the rule engine waits,
  inside its own 8 seconds, for the rules; if they are still not ready it uses the rules compiled so far.
  `422 COMPILATION_FAILED` is answered only when the ruleset fails for good inside the request
  (no key, or every model out of quota).
* **Gemini quota**: rules go 4 to a call, identical texts are compiled once per process, and models and keys
  rotate. A model/key pair that answers 429 (the free tier allows 20 requests a day per model) is skipped
  until its `retryDelay` has passed.
* **Backup provider**: with `OPENROUTER_API_KEYS` set (comma-separated, rotated), OpenRouter's free models (`meta/muse-ember-1.1:free`, then
  `nvidia/nemotron-3.5-super-vl:free`, both 14/14 in `compile_check`) take over when every Gemini pair is out of
  quota, and get every other attempt once Gemini has failed twice in a compile. They answer in 7–60 s, so they
  mostly finish rulesets in the background.

## Run locally

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt pytest
echo GEMINI_API_KEYS=key1,key2 > .env       # never committed
.venv/Scripts/uvicorn app.main:app --port 8000
.venv/Scripts/python -m pytest -q tests                      # edge-case suite
.venv/Scripts/python -m tests.replay path/to/Night_Watch_Night_0.json            # needs key
.venv/Scripts/python -m tests.replay path/to/Night_Watch_Night_0.json --seed     # no key
.venv/Scripts/python -m tests.replay path/to/Night_Watch_Night_0.json https://<base-url>
```

Environment: `GEMINI_API_KEYS` (comma-separated, rotated per call; required for rule compilation), optional `GEMINI_MODELS`
(comma list, default `gemini-3-flash-preview,gemini-3.5-flash-lite,gemini-flash-lite-latest,gemini-3.5-flash,gemini-3.6-flash`),
`GEMINI_THINKING_LEVEL`, `OPENROUTER_API_KEYS`, `OPENROUTER_MODELS`, `COMPILE_CHUNK`, `COMPILE_HEDGE_S`, `COMPILE_TOTAL_BUDGET_S`, `REQUEST_BUDGET_S`.

## Deploy

Live: **https://night-watch.orangepebble-b6c687be.southeastasia.azurecontainerapps.io**

Azure Container Apps (Southeast Asia), free-tier sized: 0.25 vCPU, 0.5 GiB, exactly one replica that
never scales to zero. `bash deploy/azure.sh` packs the committed `app/` at HEAD into a secret and runs it
on the public `python:3.13-slim` image, so the live service is pinned to one commit. `GEMINI_API_KEYS`
is stored as a Container Apps secret.

Logs: `bash deploy/logs.sh` (live), `bash deploy/logs.sh history 2h`, `bash deploy/logs.sh errors 24h`.
Each request logs one `REQ` line; each Gemini call logs `AI-IN` / `AI-OUT` / `AI-ERR`; each compiled rule
logs `RULE` with its English text and its translation.

## AI coding assistants used

* **Claude Code** (Anthropic, Claude Opus) — implementation, tests, review of the plan against the spec.
* **Antigravity** (Google) — initial implementation plan.
* **Gemini API** (Google) — used at runtime to translate the desk's English rules into the rule language.

Every member has read and can explain the code.
