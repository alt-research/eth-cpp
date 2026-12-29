#!/usr/bin/env python3
"""Time fresh imports of a pinned peer cache. Compare every execution row."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


def measure(exe, args):
    with tempfile.TemporaryDirectory(dir=args.workdir) as d:
        db = Path(d) / "chain.sqlite"
        output = Path(d) / "report"
        cmd = [exe, "sync", "--genesis", args.genesis, "--cache", args.cache, "--db", db,
               "--height", str(args.height), "--hash", args.hash, "--jobs", str(args.jobs)]
        with output.open("wb") as log:
            start = time.perf_counter()
            with subprocess.Popen(cmd, stdout=log) as proc:
                _, rc, usage = os.wait4(proc.pid, 0)
                elapsed = time.perf_counter() - start
                proc.returncode = os.waitstatus_to_exitcode(rc)
                if proc.returncode:
                    raise subprocess.CalledProcessError(proc.returncode, cmd)
        rows = output.read_bytes()
        rss = usage.ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
        return rows, dict(seconds=elapsed, peak_mib=rss, db_bytes=db.stat().st_size)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("previous", type=Path)
    parser.add_argument("--height", type=int, default=600)
    parser.add_argument("--hash", default="0xb70ea45adb906daa98ea77f03d2947744d7d6c2d6f9f871a414052ada55e9690")
    parser.add_argument("--genesis", type=Path, default=Path(".cache/orbit-node/genesis.json"))
    parser.add_argument("--cache", type=Path, default=Path(".cache/orbit-node/blocks"))
    parser.add_argument("--workdir", type=Path, default=Path(".cache"))
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if min(args.height, args.rounds, args.jobs) < 1:
        parser.error("positive height, rounds and jobs required")
    programs = dict(previous=args.previous.resolve(), candidate=args.candidate.resolve())
    samples = {k: [] for k in programs}
    baseline = None
    for i in range(args.rounds + 1):
        for name in (list(programs) if i % 2 else list(reversed(programs))):
            rows, stats = measure(programs[name], args)
            if baseline is None:
                baseline = rows
                blocks = [row.split() for row in rows.decode().splitlines()]
                if ([int(row[0]) for row in blocks] != list(range(1, args.height + 1))
                        or blocks[-1][1] != args.hash):
                    raise ValueError("unexpected import range")
            if rows != baseline:
                raise ValueError("mismatched execution")
            if i:
                samples[name].append(stats)
    medians = {name: statistics.median(v["seconds"] for v in runs) for name, runs in samples.items()}
    print(json.dumps(dict(height=args.height, hash=args.hash, jobs=args.jobs, rounds=args.rounds,
                          transactions=sum(int(b[2]) for b in blocks), gas=sum(int(b[3]) for b in blocks),
                          rows_sha256=hashlib.sha256(baseline).hexdigest(),
                          binaries={k: hashlib.sha256(v.read_bytes()).hexdigest() for k, v in programs.items()},
                          samples=samples, median_seconds=medians,
                          speedup=medians["previous"] / medians["candidate"]), indent=2))


if __name__ == "__main__":
    main()
