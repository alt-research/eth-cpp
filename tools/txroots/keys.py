"""Reproduce or audit the three C++ index-key variants on identical transactions."""
import argparse
from itertools import permutations
import json
from pathlib import Path
import re
from statistics import median
import subprocess

from crossover import DOCS, PASSES, inputs_for
from run import sha

NAMES = ("base", "inline", "singleton")
ORDERS = list(permutations(NAMES)) * 3


def summarize(result):
    executables = result["sha256"]
    if set(executables) != set(NAMES) or len(set(executables.values())) != len(NAMES) or any(
            not re.fullmatch("[a-f0-9]{64}", value) for value in executables.values()):
        raise ValueError("expected three distinct binaries")
    if result["warmup"] != 8:
        raise ValueError("incorrect warmup")
    expected = json.loads((DOCS / "tx-roots-cmake.json").read_bytes())["sessions"][0]["measurements"]
    totals = {}
    for label, count in PASSES.items():
        entry = result[label]
        if entry["sha256"] != expected[label]["input_sha256"] or entry["passes"] != count:
            raise ValueError(f"unexpected {label} input or pass count")
        rows = entry["samples"]
        if len(rows) != len(ORDERS):
            raise ValueError("incorrect number of samples")
        for row, order in zip(rows, ORDERS):
            if row["order"] != list(order) or set(row["ns"]) != set(NAMES):
                raise ValueError("incorrect variant or execution order")
            if any(type(t) is not int or t <= 0 for t in row["ns"].values()):
                raise ValueError("invalid duration")
        totals[label] = {}
        for name in NAMES:
            ratios = [r["ns"]["base"] / r["ns"][name] for r in rows]
            totals[label][name] = dict(
                ms=median(r["ns"][name] for r in rows) / count / 1e6,
                paired_speed=median(ratios), wins=sum(r > 1 for r in ratios))
    return totals


def run(args):
    programs = dict(zip(NAMES, (p.resolve() for p in args.run)))
    inputs = inputs_for(args, programs["base"])
    result = dict(sha256={n: sha(p.read_bytes()) for n, p in programs.items()}, warmup=8)
    for label in ("mainnet", "geth"):
        count = PASSES[label]
        rows = []
        for order in ORDERS:
            times = {n: int(subprocess.check_output([programs[n], "8", str(count)],
                                                    input=inputs[label], timeout=10)) for n in order}
            rows.append(dict(order=list(order), ns=times))
        result[label] = dict(sha256=sha(inputs[label]), passes=count, samples=rows)
    result["summary"] = summarize(result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", type=Path, nargs=3, metavar=("BASE", "INLINE", "SINGLETON"))
    mode.add_argument("--check", nargs="?", type=Path, const=DOCS / "tx-roots-keys.json")
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    parser.add_argument("--blocks", type=Path, default=Path(".cache/blocks"))
    args = parser.parse_args()
    if args.check:
        result = json.loads(args.check.read_bytes())
        if result["summary"] != summarize(result):
            raise ValueError("incorrect paired comparison")
        print("Verified 36 three-way C++ comparisons")
    else:
        print(json.dumps(run(args), indent=2))
