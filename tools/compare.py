#!/usr/bin/env python3
"""Alternate CLI invocations on the same uncompressed witnesses and compare every result."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time


def measured(args, sample):
    # wait4 reaps just this worker, even during concurrent shard replays.
    # Capture to files so a full stdout or stderr pipe cannot stall the child.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        with subprocess.Popen(args, stdout=out, stderr=err) as proc:
            _, status, usage = os.wait4(proc.pid, 0)
            proc.returncode = os.waitstatus_to_exitcode(status)
        sample.update(user_seconds=usage.ru_utime, system_seconds=usage.ru_stime,
                      peak_rss_kib=usage.ru_maxrss, major_faults=usage.ru_majflt,
                      inputs=usage.ru_inblock, outputs=usage.ru_oublock)
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(args, proc.returncode,
                                           out.read().decode(), err.read().decode(errors="replace"))


def invoke(cmd, files, sample=None):
    result = (measured(cmd + files, sample) if sample is not None
              else subprocess.run(cmd + files, capture_output=True, text=True))
    if result.returncode:
        raise RuntimeError(result.stderr[-1600:] + result.stdout[-500:])
    rows = re.findall(r"^(\d+) (0x[0-9a-f]{64}) is valid, with (\d+) gas$", result.stdout, re.M)
    if len(rows) != len(files):
        raise RuntimeError("Expected one validated block per file. " + result.stdout[-400:])
    return rows


def run(cmd, files, cpus, sample=None):
    workers = [dict() if sample is not None else None for _ in range(len(cpus) or 1)]
    start = time.perf_counter()
    if cpus:
        # Give single-file CLIs balanced shards. Assign large witnesses first,
        # keeping the input index so the final comparison is in caller order.
        rows = [None] * len(files)
        sizes = [Path(path).stat().st_size for path in files]
        loads = [0] * len(cpus)
        shards = [[] for _ in cpus]
        for i in sorted(range(len(files)), key=sizes.__getitem__, reverse=True):
            worker = min(range(len(cpus)), key=loads.__getitem__)
            shards[worker].append(i)
            loads[worker] += sizes[i]
        with ThreadPoolExecutor(len(cpus)) as executor:
            futures = [executor.submit(invoke, ["taskset", "-c", cpu] + cmd, [files[i] for i in shard], worker)
                       for cpu, shard, worker in zip(cpus, shards, workers)]
            for shard, future in zip(shards, futures):
                for index, row in zip(shard, future.result()):
                    rows[index] = row
    else:
        rows = invoke(cmd, files, workers[0])
    elapsed = time.perf_counter() - start
    if len(set(x[0] for x in rows)) != len(files):
        raise RuntimeError("duplicate output block")
    if sample is not None:
        # Peak RSS is per process. Shard peaks need not occur simultaneously.
        sample.update(cpu_seconds=sum(w["user_seconds"] + w["system_seconds"] for w in workers),
                      max_process_rss_kib=max(w["peak_rss_kib"] for w in workers),
                      workers=workers)
    return elapsed, rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client")
    p.add_argument("reference")
    p.add_argument("files", nargs="+")
    p.add_argument("--rounds", type=int, default=5)
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--batch", action="store_true")
    p.add_argument("--resources", action="store_true",
                   help="Report Linux wait4 CPU, peak RSS and I/O counters per timed worker")
    p.add_argument("--cpus", help="Linux CPU affinity, e.g. 2,3,4,5")
    p.add_argument("--reference-name", default="eth-rattle", choices=["eth-rattle", "geth", "ethrex", "previous"])
    partition = p.add_mutually_exclusive_group()
    partition.add_argument("--shard-reference", action="store_true",
                           help="For batch comparisons use one reference process per CPU")
    partition.add_argument("--shard-both", action="store_true",
                           help="Give both clients identical size-balanced shards, one process per CPU")
    args = p.parse_args()
    if args.resources and not sys.platform.startswith("linux"):
        p.error("--resources requires Linux for KiB RSS accounting")
    cpus = args.cpus.split(",") if args.cpus else []
    if args.rounds < 1 or not 1 <= args.jobs <= 64 or any(not f.endswith(".json") for f in args.files):
        p.error("need positive rounds, 1–64 jobs and uncompressed .json files")
    if cpus and (not all(c.isdecimal() for c in cpus) or len(set(map(int, cpus))) != len(cpus)):
        p.error("expected distinct CPU numbers")
    sharded = args.shard_reference or args.shard_both
    if sharded and (not args.batch or len(cpus) != args.jobs or len(cpus) > len(args.files)):
        p.error("sharding needs --batch with one CPU per job and at least one file per job")
    ref = args.reference_name
    if ref == "previous" and args.shard_reference:
        p.error("both C++ clients already use the same batch scheduler")
    if cpus:
        os.sched_setaffinity(0, set(map(int, cpus)))
        if os.sched_getaffinity(0) != set(map(int, cpus)):
            p.error("requested CPUs are unavailable")
    flags = ["replay", "--jobs", str(1 if args.shard_both else args.jobs)]
    if args.batch and not args.shard_both:
        flags.append("--batch")
    commands = {"eth-cpp": [args.client] + flags,
                ref: [args.reference] + (flags if ref == "previous" else [])}
    times = {k: [] for k in commands}
    resources = {k: [] for k in commands}
    expected = None
    for i in range(args.rounds + 1):
        for name in (list(commands) if i % 2 else list(reversed(commands))):
            shards = cpus if args.shard_both or (name == ref and sharded) else []
            sample = {} if args.resources else None
            seconds, rows = run(commands[name], args.files, shards, sample)
            if expected is None:
                expected = rows
            if rows != expected:
                raise RuntimeError("block, hash or gas mismatch")
            if i:
                times[name].append(seconds)
                if sample is not None:
                    resources[name].append(sample)
    gas = sum(int(row[2]) for row in expected)
    medians = {k: statistics.median(v) for k, v in times.items()}
    print(json.dumps(dict(first=expected[0][0], last=expected[-1][0], count=len(expected), gas=gas,
        jobs=args.jobs, batch=args.batch, cpus=args.cpus, rounds=args.rounds, seconds=times,
        sharded_reference=sharded, sharded_client=args.shard_both,
        reference_assignment=("size" if sharded else "client" if ref == "previous" else "ordered"),
        outputs_sha256=hashlib.sha256("".join(" ".join(row) + "\n" for row in expected).encode()).hexdigest(),
        inputs_sha256=hashlib.sha256(b"".join(hashlib.sha256(Path(f).read_bytes()).digest() for f in args.files)).hexdigest(),
        binary_sha256={k: hashlib.sha256(Path(v[0]).read_bytes()).hexdigest() for k, v in commands.items()},
        median_mgas_s={k: gas / 1e6 / v for k, v in medians.items()},
        throughput_ratio=medians[ref] / medians["eth-cpp"],
        **({"resources": resources} if args.resources else {})), indent=2))


if __name__ == "__main__":
    main()
