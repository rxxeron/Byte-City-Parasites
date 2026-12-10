"""Suite 01: /health endpoint and exact Night 0 (P-03) replay."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from client import (
    NightWatchClient,
    TestCase,
    assert_ack,
    assert_eq,
    assert_money_decision,
    assert_true,
    make_sid,
)


def _find_night_0_path() -> Path:
    env_path = os.environ.get("NIGHT_0_PATH")
    if env_path:
        return Path(env_path)
    here = Path(__file__).resolve().parent
    candidates = [
        here / "Night_Watch_Night_0.json",
        here.parent / "problem-pack" / "problem_set" / "Night_Watch_Night_0.json",
        here.parent.parent / "problem-pack" / "problem_set" / "Night_Watch_Night_0.json",
    ]
    for p in candidates:
        if p.exists():
            return p
    return candidates[1]


NIGHT_0_PATH = _find_night_0_path()


def test_health_endpoint(client: NightWatchClient) -> None:
    resp = client.health()
    assert_eq(resp.status, 200, "health status")
    assert_true(isinstance(resp.body, dict), f"health body not JSON: {resp.raw_text}")
    assert_eq(resp.body.get("status"), "ok", "health status field")


def test_night_0_practice_replay(client: NightWatchClient) -> None:
    """Replay Night_Watch_Night_0.json with its real out-of-order wave [4, 3]."""
    assert_true(NIGHT_0_PATH.exists(), f"Night 0 file not found at {NIGHT_0_PATH}")
    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    deliveries = copy.deepcopy(data["deliveries"])

    # Use a fresh session_id so this test can be re-run repeatedly
    sid = make_sid("N0-P03")
    for d in deliveries:
        d["event"]["session_id"] = sid

    by_seq = {d["event"]["seq"]: d for d in deliveries}

    # seq 1: SESSION_START (alone, wait for ACK)
    r1 = client.decide(by_seq[1]["event"])
    assert_ack(r1, "Night0 seq=1 SESSION_START")

    # seq 2: LOGIN (failed)
    r2 = client.decide(by_seq[2]["event"])
    assert_ack(r2, "Night0 seq=2 LOGIN")

    # OOO wave: [4, 3] sent concurrently with 50ms stagger (<= 100ms per spec)
    wave_events = [by_seq[4]["event"], by_seq[3]["event"]]
    wave_resps = client.send_wave(wave_events, stagger_ms=50.0)
    assert_ack(wave_resps[0], "Night0 seq=4 SIM_SWAP (OOO)")
    assert_ack(wave_resps[1], "Night0 seq=3 LOGIN (OOO)")

    # seq 5: RULES_UPDATE (R-2)
    r5 = client.decide(by_seq[5]["event"])
    assert_ack(r5, "Night0 seq=5 RULES_UPDATE")

    # seq 6: TRANSFER 15000 -> HOLD by R-ATO-03
    exp6 = by_seq[6]["body"]
    r6 = client.decide(by_seq[6]["event"])
    assert_money_decision(
        r6,
        decision=exp6["decision"],
        reason_codes=exp6["reason_codes"],
        matched_rules=exp6["matched_rules"],
        actions=exp6["actions"],
        balance_after=exp6["balance_after"],
        expected_facts=exp6["facts"],
        exact_facts=True,
        label="Night0 seq=6 TRANSFER",
    )

    # seq 7: SESSION_END
    r7 = client.decide(by_seq[7]["event"])
    assert_ack(r7, "Night0 seq=7 SESSION_END")


TESTS: list[TestCase] = [
    TestCase("health_returns_200_ok", "Health", test_health_endpoint),
    TestCase("night_0_p03_exact_replay_with_ooo_wave", "Night 0", test_night_0_practice_replay),
]
