#!/usr/bin/env python3
"""Night Watch automated black-box HTTP test runner.

Usage:
    python test_suite/run_tests.py --base-url http://127.0.0.1:8000
    python test_suite/run_tests.py --base-url https://your-service.example.com --fail-fast
    python test_suite/run_tests.py --base-url http://127.0.0.1:8000 --filter night_0
    python test_suite/run_tests.py --list
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from collections import defaultdict
from pathlib import Path

# Ensure sibling modules in test_suite/ are importable regardless of CWD
sys.path.insert(0, str(Path(__file__).resolve().parent))

from client import AssertionFailure, NightWatchClient, TestCase  # noqa: E402
import test_01_night0_and_health  # noqa: E402
import test_02_validation  # noqa: E402
import test_03_ledger  # noqa: E402
import test_04_rule_engine  # noqa: E402
import test_05_facts_and_features  # noqa: E402
import test_06_ooo_idempotency_concurrency_isolation  # noqa: E402
import test_07_adversarial  # noqa: E402
import test_08_chaos_and_edge_cases  # noqa: E402
import test_09_deep_bug_hunt  # noqa: E402
import test_10_keyword_table_sweep  # noqa: E402
import test_11_deep_traps_part2  # noqa: E402
import test_12_concurrent_compile_storm  # noqa: E402
import test_13_ruthless_brutal_final  # noqa: E402

ALL_SUITES = [
    ("01_night0_and_health", test_01_night0_and_health.TESTS),
    ("02_validation", test_02_validation.TESTS),
    ("03_ledger", test_03_ledger.TESTS),
    ("04_rule_engine", test_04_rule_engine.TESTS),
    ("05_facts_and_features", test_05_facts_and_features.TESTS),
    ("06_ooo_idempotency_concurrency_isolation", test_06_ooo_idempotency_concurrency_isolation.TESTS),
    ("07_adversarial", test_07_adversarial.TESTS),
    ("08_chaos_and_edge_cases", test_08_chaos_and_edge_cases.TESTS),
    ("09_deep_bug_hunt", test_09_deep_bug_hunt.TESTS),
    ("10_keyword_table_sweep", test_10_keyword_table_sweep.TESTS),
    ("11_deep_traps_part2", test_11_deep_traps_part2.TESTS),
    ("12_concurrent_compile_storm", test_12_concurrent_compile_storm.TESTS),
    ("13_ruthless_brutal_final", test_13_ruthless_brutal_final.TESTS),
]


def collect_tests(suite_filter: str | None, name_filter: str | None, skip_slow: bool) -> list[tuple[str, TestCase]]:
    selected: list[tuple[str, TestCase]] = []
    for suite_name, tests in ALL_SUITES:
        if suite_filter and suite_filter.lower() not in suite_name.lower():
            continue
        for tc in tests:
            if skip_slow and tc.slow:
                continue
            if name_filter and name_filter.lower() not in tc.name.lower() and name_filter.lower() not in tc.dimension.lower():
                continue
            selected.append((suite_name, tc))
    return selected


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description="Night Watch black-box HTTP test suite")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Base URL of Night Watch service")
    parser.add_argument("--suite", default=None, help="Run only suites matching substring")
    parser.add_argument("--filter", default=None, help="Run only tests/dimensions matching substring")
    parser.add_argument("--skip-slow", action="store_true", help="Skip gap-timeout slow tests")
    parser.add_argument("--fail-fast", action="store_true", help="Stop on first failure")
    parser.add_argument("--timeout", type=float, default=8.0, help="Per-request HTTP timeout in seconds (default 8.0)")
    parser.add_argument("--list", action="store_true", help="List all tests without running")
    parser.add_argument("--compact", action="store_true", help="Hide per-request details (shown by default)")
    args = parser.parse_args()

    selected = collect_tests(args.suite, args.filter, args.skip_slow)

    if args.list:
        print(f"Total tests: {len(selected)}")
        for suite_name, tc in selected:
            slow_tag = " [slow]" if tc.slow else ""
            print(f"  [{tc.dimension:22s}] {suite_name}::{tc.name}{slow_tag}")
        return 0

    if not selected:
        print("No tests matched the given filters.")
        return 1

    client = NightWatchClient(args.base_url, timeout=args.timeout)
    print(f"Running {len(selected)} Night Watch test(s) against {args.base_url} (timeout={args.timeout}s)\n")

    def _print_trace(entries: list[dict]) -> None:
        for idx, e in enumerate(entries, 1):
            seq_s = f"seq={e['seq']} " if e["seq"] is not None else ""
            body = e["body"]
            if e["path"] == "/health":
                summary = json.dumps(body, ensure_ascii=False) if body is not None else e["raw_text"]
            elif isinstance(body, dict) and "error" in body:
                summary = f"error={body.get('error')}"
            elif isinstance(body, dict):
                parts = [
                    f"decision={body.get('decision')}",
                    f"reasons={body.get('reason_codes')}",
                    f"matched={body.get('matched_rules')}",
                ]
                if body.get("actions"):
                    parts.append(f"actions={body.get('actions')}")
                if body.get("balance_after") is not None:
                    parts.append(f"bal={body.get('balance_after')}")
                if body.get("facts"):
                    parts.append(f"facts={json.dumps(body['facts'], ensure_ascii=False, sort_keys=True)}")
                summary = " | ".join(parts)
            else:
                summary = e["raw_text"][:160]
            print(f"        #{idx:02d} {e['method']} {e['path']} {seq_s}{e['type']} -> HTTP {e['status']} ({e['elapsed_ms']:.0f} ms) | {summary}")

    passed = 0
    failed = 0
    dim_stats: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [passed, total]
    failures: list[tuple[str, str]] = []
    all_req_ms: list[float] = []

    t_all = time.perf_counter()
    for suite_name, tc in selected:
        dim_stats[tc.dimension][1] += 1
        client.clear_trace()
        t0 = time.perf_counter()
        try:
            tc.fn(client)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            trace = client.drain_trace()
            all_req_ms.extend(e["elapsed_ms"] for e in trace)
            passed += 1
            dim_stats[tc.dimension][0] += 1
            print(f"  PASS  [{tc.dimension:22s}] {tc.name} ({len(trace)} reqs, {dt_ms:.0f} ms)")
            if not args.compact:
                _print_trace(trace)
        except AssertionFailure as exc:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            trace = client.drain_trace()
            all_req_ms.extend(e["elapsed_ms"] for e in trace)
            failed += 1
            print(f"  FAIL  [{tc.dimension:22s}] {tc.name} ({len(trace)} reqs, {dt_ms:.0f} ms)")
            print(f"        -> {exc}")
            _print_trace(trace)
            failures.append((f"{suite_name}::{tc.name}", str(exc)))
            if args.fail_fast:
                break
        except Exception as exc:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            trace = client.drain_trace()
            all_req_ms.extend(e["elapsed_ms"] for e in trace)
            failed += 1
            tb = traceback.format_exc(limit=3).strip().splitlines()[-1]
            print(f"  ERROR [{tc.dimension:22s}] {tc.name} ({len(trace)} reqs, {dt_ms:.0f} ms)")
            print(f"        -> {type(exc).__name__}: {exc} ({tb})")
            _print_trace(trace)
            failures.append((f"{suite_name}::{tc.name}", f"{type(exc).__name__}: {exc}"))
            if args.fail_fast:
                break

    total_s = time.perf_counter() - t_all
    print("\n" + "=" * 72)
    print("SUMMARY BY DIMENSION")
    print("=" * 72)
    for dim, (p, tot) in dim_stats.items():
        status = "OK" if p == tot else "FAIL"
        print(f"  {dim:24s} {p:2d}/{tot:<2d}  {status}")
    print("-" * 72)
    avg_ms = sum(all_req_ms) / len(all_req_ms) if all_req_ms else 0.0
    max_ms = max(all_req_ms) if all_req_ms else 0.0
    print(f"TOTAL: {passed}/{passed + failed} passed, {failed} failed in {total_s:.2f}s | {len(all_req_ms)} HTTP reqs (avg={avg_ms:.0f} ms, max={max_ms:.0f} ms)")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
