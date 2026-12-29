#!/usr/bin/env python3
"""Replay Geth and Erigon native trace inputs and report the first difference in each."""
import collections
import json
from pathlib import Path
import subprocess
import sys

from besu_tests import diff

ROOTS = {"go-ethereum": "eth", "erigon": "execution/tracing"}
TRACERS = {
    "call_tracer": "callTracer",
    "call_tracer_withLog": "callTracer",
    "call_tracer_flat": "flatCallTracer",
    "prestate_tracer": "prestateTracer",
    "prestate_tracer_with_diff_mode": "prestateTracer",
}


def configure(case):
    # A trace has just one context. Evaluate each historical fork predicate
    # at its block, including the out-of-order schedules in synthetic tests.
    genesis = case["genesis"]
    number = int(str(case["context"]["number"]), 0)
    cfg = {}
    for key, value in genesis["config"].items():
        if value is None:
            continue
        if key.lower() == "istanbulblock":
            key = "istanbulBlock"
        if key.endswith("Block"):
            if int(str(value), 0) > number:
                continue
            value = 0
        cfg[key] = value
    if cfg.get("terminalTotalDifficultyPassed") and not int(str(case["context"]["difficulty"]), 0):
        cfg["terminalTotalDifficulty"] = 0
    genesis["config"] = cfg


def flat_rows(rows):
    # The upstream flatCallTrace struct explicitly tags these fields json:"-".
    for row in rows:
        for key in ("transactionHash", "transactionPosition", "blockHash", "blockNumber", "time"):
            row.pop(key, None)


def typed_flat(rows):
    # Geth and Erigon marshal flatCallTrace structs before equality checks.
    # Missing scalar fields on non-pointer structs get the type's zero value.
    address = "0x" + 40 * "0"
    for row in rows:
        action = row["action"]
        for key in ("author", "address", "from", "to", "refundAddress"):
            action.setdefault(key, address)
        for key in ("gas", "balance", "value"):
            action.setdefault(key, "0x0")
        for key in ("init", "input"):
            action.setdefault(key, "0x")
        if row.get("result") is None:
            row["result"] = {}
        result = row["result"]
        result.setdefault("address", address)
        result.setdefault("gasUsed", "0x0")
        result.setdefault("code", "0x")
        result.setdefault("output", "0x")


def main():
    results = {}
    failed = 0
    with subprocess.Popen([sys.argv[1]], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for name, subdir in ROOTS.items():
            root = Path(".cache/refs") / name / subdir / "tracers/internal/tracetest/testdata"
            results[name] = {}
            for folder, tracer in TRACERS.items():
                counts = collections.Counter()
                for path in sorted((root / folder).glob("*.json")):
                    case = json.loads(path.read_bytes())
                    configure(case)
                    expected = case.pop("result")
                    case["tracer"] = tracer
                    print(json.dumps(case), file=proc.stdin, flush=True)
                    reply = json.loads(proc.stdout.readline())
                    if "error" in reply:
                        mismatch = reply["error"]
                    else:
                        if tracer == "flatCallTracer":
                            flat_rows(reply["result"])
                            flat_rows(expected)
                        mismatch = diff(reply["result"], expected)
                    if mismatch and tracer == "flatCallTracer" and "result" in reply:
                        typed_flat(reply["result"])
                        typed_flat(expected)
                        if not diff(reply["result"], expected):
                            counts["matchedAfterZeroDefaults"] += 1
                    if mismatch:
                        print(f"{name}/{folder}/{path.name}", mismatch, file=sys.stderr)
                        failed += 1
                    counts["failed" if mismatch else "passed"] += 1
                if not counts:
                    raise ValueError(f"missing fixtures in {root / folder}")
                results[name][folder] = dict(counts)
        proc.stdin.close()
        if proc.wait():
            raise RuntimeError("trace driver failed")
    print(json.dumps(results, indent=2))
    return int(failed != 0)


if __name__ == "__main__":
    sys.exit(main())
