# Night Watch — Byte City Bank's real-time rule engine

Team **Byte City Parasites** · RUET CSE Fest 2K27 AI Hackathon · Mission 01

Live: **https://night-watch.orangepebble-b6c687be.southeastasia.azurecontainerapps.io**

An HTTP service that receives every event of many simulated banking nights, puts each night back in
order, keeps the bank's ledger, compiles the risk desk's spoken English rules into exact rules, and
answers every event synchronously, within 8 seconds.

| Endpoint | |
|---|---|
| `GET /health` | `{"status":"ok"}` |
| `POST /decide` | one event in, one decision out (Problem Statement §7–§8) |

## 1. The system at a glance

```mermaid
flowchart LR
    G["Grader<br/>several nights at once"] -->|"HTTPS<br/>POST /decide"| I["Azure Container Apps<br/>ingress"]
    I --> A["FastAPI + uvicorn<br/>1 replica · 1 worker"]
    A <--> S[("Night state in memory<br/>balances · holds · freezes<br/>event history")]
    A --> C["Rule compiler"]
    C <--> K[("Cache<br/>rule text → compiled rule")]
    C -->|"first choice"| GM["Gemini API<br/>5 models · rotating keys"]
    C -->|"backup"| OR["OpenRouter<br/>free models"]
```

All state lives in memory, so the service runs as **one process with one worker** on one replica that
never scales to zero. Every night of the grader reaches the same state.

## 2. The life of one request

```mermaid
flowchart TD
    R(["POST /decide"]) --> V{"Valid JSON<br/>and fields?"}
    V -->|"no"| E1["400 MALFORMED_JSON · MISSING_FIELD<br/>INVALID_FIELD · UNKNOWN_TYPE<br/>no state touched, seq not used"]
    V -->|"yes"| L{"Known session<br/>and account?"}
    L -->|"no"| E2["400 UNKNOWN_SESSION<br/>UNKNOWN_ACCOUNT"]
    L -->|"yes"| D{"This seq<br/>seen before?"}
    D -->|"same payload<br/>received_at ignored"| RP["Replay the stored answer"]
    D -->|"different payload"| E3["409 PAYLOAD_MISMATCH"]
    D -->|"no"| P{"seq already<br/>passed?"}
    P -->|"yes"| E4["409 STALE_SEQ"]
    P -->|"no"| W["Wait for its turn<br/>per-night asyncio.Condition"]
    W --> X["Process in seq order<br/>store the answer"]
    X --> OK(["200 decision"])
```

## 3. Putting a night back in order

Events can arrive out of order. Each one waits until every earlier seq has been processed. A seq
that never comes is given up after the night's `gap_timeout_ms`.

```mermaid
sequenceDiagram
    participant G as Grader
    participant N as One night
    G->>N: seq 4 (SIM_SWAP)
    Note over N: seq 3 not here yet, so seq 4 waits
    G->>N: seq 3 (LOGIN)
    N-->>G: seq 3 answered
    N-->>G: seq 4 answered, in order
    G->>N: seq 9
    Note over N: seq 8 missing, gap timer starts
    Note over N: gap_timeout_ms passes, seq 8 is given up
    N-->>G: seq 9 answered
    G->>N: seq 8 arrives late
    N-->>G: 409 STALE_SEQ
```

There is one timer per gap, started when the first later event starts waiting. When it fires, every
missing seq below the lowest waiting event is given up.

## 4. How each event is decided

```mermaid
flowchart TD
    E(["Event, in seq order"]) --> T{"Event type"}
    T -->|"LOGIN · SIM_SWAP · DEVICE_CHANGE<br/>PASSWORD_RESET · BENEFICIARY_ADD<br/>SESSION_END"| ACK["ACK<br/>recorded for history features"]
    T -->|"SESSION_START · RULES_UPDATE"| RC["Compile the rules<br/>see section 5"]
    T -->|"ANALYST_VERDICT"| HV["Settle a hold<br/>see section 6"]
    T -->|"SALARY_CREDIT · REMITTANCE_IN"| IN["APPROVE<br/>credit the account, even if frozen"]
    T -->|"TRANSFER · MFS_CASHOUT<br/>CARD_TXN · BILL_PAY"| FZ{"Account<br/>frozen?"}
    FZ -->|"yes"| D1["DECLINE · ACCOUNT_FROZEN<br/>rules not run"]
    FZ -->|"no"| FU{"Enough available<br/>balance?"}
    FU -->|"no"| D2["DECLINE · INSUFFICIENT_FUNDS<br/>rules not run"]
    FU -->|"yes"| RU["Run the rules in priority order<br/>strictest match wins:<br/>DECLINE > HOLD > APPROVE"]
    RU --> HC{"HOLD, and this hour's<br/>hold capacity used up?"}
    HC -->|"yes"| HX["APPROVE<br/>HOLD_CAPACITY_EXCEEDED"]
    HC -->|"no"| FR{"DECLINE from a rule<br/>that freezes?"}
    FR -->|"yes"| FA["Add FREEZE action<br/>freeze the account"]
    FR -->|"no"| AP["Apply and store"]
    HX --> AP
    FA --> AP
    AP --> OUT(["APPROVE: debit, credit an internal receiver<br/>HOLD: reserve the amount<br/>DECLINE: no money moves"])
```

How the rule engine reads a rule:

| Situation | What happens |
|---|---|
| Types | Strict JSON types: `true` never equals `1`, `"5"` never equals `5` |
| A fact is missing | Every comparison on it is false, `neq` included; only `is_missing` matches |
| `contains_any` | Case-insensitive, Unicode-normalized (NFC) |
| Several rules match | Strictest decision wins (`DECLINE > HOLD > APPROVE`). `reason_codes` are the reasons of the rules whose decision won, in evaluation order, de-duplicated, with `NONE` dropped when a real reason is present. `matched_rules` lists every matched rule. |
| A matched rule has `stop` | Later rules are not evaluated |
| No rule matches | The ruleset's default decision and reason |

## 5. Turning the desk's English into exact rules

```mermaid
flowchart TD
    RS(["SESSION_START or RULES_UPDATE<br/>rules spoken in English"]) --> CA{"Each text<br/>compiled before?"}
    CA -->|"yes"| RD["Use the cached rule"]
    CA -->|"no"| CH["New texts, 4 per call"]
    CH --> PK["Pick a model and key<br/>skip pairs out of quota"]
    PK --> GE["Gemini<br/>JSON mode · temperature 0"]
    GE -->|"still running after 5 s"| BK["Backup request<br/>to OpenRouter"]
    GE -->|"429 or error"| PK
    GE -->|"answer"| CK{"Valid against<br/>the keyword table?"}
    BK --> CK
    CK -->|"no"| PK
    CK -->|"yes"| SV["Cache it by text"]
    SV --> RD
    RD --> RE{"Whole ruleset<br/>ready within 6 s?"}
    RE -->|"yes"| A1(["ACK with the new rules"])
    RE -->|"no"| A2(["ACK on time<br/>compiling goes on in the background"])
    PK -->|"no keys, or every model<br/>out of quota"| F(["422 COMPILATION_FAILED"])
```

* **The prompt** (`app/prompt.py`) teaches the model the desk's conventions (Rule Language §1.7), how
  "it is not the case that" nests, and which lookalike features are easy to confuse, such as
  `f.payers_60m` and `f.senders_to_cp_60m`.
* **Slow compiles never cost the ruleset.** After the ACK, compiling goes on in the background, with
  retries and backoff for up to 150 s. The next event that reaches the rule engine waits for the rules
  inside its own 8 seconds. If they are still not ready, it uses the rules compiled so far.
* **Quota.** Identical texts are compiled once per process. A model/key pair that answers 429 (the free
  tier allows 20 requests a day per model) is skipped until its `retryDelay` has passed.
* **Backup provider.** With `OPENROUTER_API_KEYS` set, OpenRouter's free models
  (`meta/muse-ember-1.1:free`, then `nvidia/nemotron-3.5-super-vl:free`, both 14/14 in `compile_check`)
  take over when every Gemini pair is out of quota. They also get every other attempt once Gemini has
  failed twice in a compile, and every backup request made while a Gemini call is still running.

## 6. Holds and analyst verdicts

```mermaid
stateDiagram-v2
    [*] --> Held : HOLD, amount reserved
    Held --> Refunded : FRAUD verdict
    Held --> Paid : LEGIT verdict
    Refunded --> [*]
    Paid --> [*]
```

| Step | Ledger |
|---|---|
| HOLD | The amount leaves the available balance and is reserved. Each hold uses one slot of `hold_capacity_per_hour` for that Dhaka hour. |
| FRAUD verdict | The amount goes back to the sender. The payee of the transfer the verdict refers to is marked `counterparty.confirmed_fraud` for later rules. |
| LEGIT verdict | The money stays out. For an internal transfer, the receiver is credited now. |

## 7. Code map

```mermaid
flowchart LR
    M["main.py<br/>HTTP, ordering, gap timeout,<br/>duplicates"] --> VA["validator.py<br/>400 checks"]
    M --> SE["session.py<br/>ledger, holds, freezes,<br/>verdicts, pipeline"]
    SE --> FA["facts.py<br/>built-in facts and<br/>history features"]
    FA --> KW["keywords.py<br/>the keyword table as data"]
    SE --> EN["engine.py<br/>condition evaluator"]
    M --> CO["compiler.py + prompt.py<br/>English → rule"]
    CO --> KW
```

## 8. How it was tested

```mermaid
flowchart TD
    U["tests/test_core.py · tests/test_api.py<br/>30 unit tests, no network"] --> CC["tests/compile_check.py<br/>14 tricky rule translations<br/>on every model"]
    CC --> BB["test_suite/<br/>black-box suites against<br/>a running service"]
    BB --> N0["tests/replay.py<br/>Night 0 replayed against<br/>the live URL: 7/7"]
```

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

```mermaid
flowchart LR
    H["git HEAD<br/>committed app/"] -->|"deploy/azure.sh<br/>packs app/ as a secret"| AZ["Azure Container Apps<br/>python:3.13-slim<br/>0.25 vCPU · 0.5 GiB · 1 replica"]
    KS[("Container Apps secrets<br/>GEMINI_API_KEYS<br/>OPENROUTER_API_KEYS")] --> AZ
    AZ --> LA[("Log Analytics<br/>REQ · AI-IN · AI-OUT · RULE")]
```

Azure Container Apps (Southeast Asia), free-tier sized, with exactly one replica that never scales to
zero. `bash deploy/azure.sh` refuses to run with uncommitted changes in `app/` or `requirements.txt`, so the live service is
pinned to one commit.

Logs: `bash deploy/logs.sh` (live), `bash deploy/logs.sh history 2h`, `bash deploy/logs.sh errors 24h`.
Each request logs one `REQ` line; each model call logs `AI-IN` / `AI-OUT` / `AI-ERR`; each compiled rule
logs `RULE` with its English text and its translation.

## AI coding assistants used

* **Claude Code** (Anthropic, Claude Opus) — implementation, tests, review of the plan against the spec.
* **Antigravity** (Google) — initial implementation plan and black-box test suites.
* **Gemini API** (Google) — used at runtime to translate the desk's English rules into the rule language.
* **OpenRouter free models** — runtime backup for the same translation.

Every member has read and can explain the code.
