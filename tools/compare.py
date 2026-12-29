#!/usr/bin/env python3
"""Alternate whole CLI invocations on the same uncompressed witnesses and compare all results."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import time


def run(cmd, files):
    start = time.perf_counter()
    result = subprocess.run(cmd + files, capture_output=True, text=True)
    elapsed = time.perf_counter() - start
    if result.returncode:
        raise RuntimeError(result.stderr[-1600:] + result.stdout[-500:])
    rows = re.findall(r"^(\d+) (0x[0-9a-f]{64}) is valid, with (\d+) gas$", result.stdout, re.M)
    if len(rows) != len(files) or len(set(x[0] for x in rows)) != len(files):
        raise RuntimeError("Expected one unique validated block per file. " + result.stdout[-400:])
    return elapsed, rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client")
    p.add_argument("reference")
    p.add_argument("files", nargs="+")
    p.add_argument("--rounds", type=int, default=5)
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--batch", action="store_true")
    p.add_argument("--cpus", help="Linux CPU affinity, e.g. 2,3,4,5")
    args = p.parse_args()
    if args.cpus:
        os.sched_setaffinity(0, set(map(int, args.cpus.split(","))))
    if args.rounds < 1 or any(not f.endswith(".json") for f in args.files):
        p.error("need positive rounds and uncompressed .json files")
    commands = {"eth-cpp": [args.client, "replay", "--jobs", str(args.jobs)] + (["--batch"] if args.batch else []),
                "eth-rattle": [args.reference]}
    times = {k: [] for k in commands}
    expected = None
    for i in range(args.rounds + 1):
        for name in (list(commands) if i % 2 else list(reversed(commands))):
            seconds, rows = run(commands[name], args.files)
            if expected is None:
                expected = rows
            if rows != expected:
                raise RuntimeError("block, hash or gas mismatch")
            if i:
                times[name].append(seconds)
    gas = sum(int(row[2]) for row in expected)
    medians = {k: statistics.median(v) for k, v in times.items()}
    print(json.dumps(dict(first=expected[0][0], last=expected[-1][0], count=len(expected), gas=gas,
        jobs=args.jobs, batch=args.batch, cpus=args.cpus, rounds=args.rounds, seconds=times,
        binary_sha256={k: hashlib.sha256(Path(v[0]).read_bytes()).hexdigest() for k, v in commands.items()},
        median_mgas_s={k: gas / 1e6 / v for k, v in medians.items()},
        throughput_ratio=medians["eth-rattle"] / medians["eth-cpp"]), indent=2))


if __name__ == "__main__":
    main()
