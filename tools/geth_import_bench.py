#!/usr/bin/env python3
"""Compare persistent, in-process execution of the pinned Geth devp2p chain.

Run 'cmake --build build --target geth-import-bench' followed by
'python3 tools/geth_import_bench.py build/geth-import-bench'. Requires a clean
pinned Geth checkout, Go and its module cache, and macOS or Linux. No network.
Use a disk-backed --work-dir for meaningful storage timings. To compare two
C++ builds, supply --baseline PATH to the earlier geth-import-bench executable.
That comparison uses the same pinned inputs and does not need Go.

Each sample starts from a new genesis and times payload submission, one
forkchoice per payload and shutdown. Every block is checked after reopening.
Geth uses core APIs with typed inputs and hash archive Pebble. C++ uses
Node::request with JSON objects and SQLite WAL. Language runtimes, indexes,
fsync behavior and cache policy differ. By default there are no extra sync
calls. The separate --sync-geth experiment adds two timed Pebble WAL barriers
per block. This does not change Geth's handling of safe and finalized labels.
Use --cpp-wal-sync normal to time periodic synchronization in the C++ helper.
This changes its power-loss guarantees and leaves the baseline unchanged.
This synthetic corpus includes a very large receipt and cannot rank clients
for general workloads. HTTP, startup and post-run checks are outside timing.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
from statistics import median, stdev
import subprocess
import sys
import tempfile

from geth_chain import SOURCE, check
from upstream_vectors import read_blob, reference_pins


def build_geth(repo, pin, target):
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GOPROXY="off",
               GOWORK="off", GOTOOLCHAIN="local")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()

    check("Geth checkout", git("rev-parse", "HEAD"), pin)
    check("Geth changes", git("status", "--porcelain"), "")
    source = Path(__file__).resolve().parent / "geth" / "import_bench" / "main.go"
    subprocess.run(["go", "build", "-mod=readonly", "-o", target, source],
                   cwd=repo, env=env, check=True)


def sample(cmd, resources):
    if not resources:
        return json.loads(subprocess.check_output(cmd))
    # The importers time only submission, fork choice and close. Linux
    # resource counters also cover startup and the post-reopen checks.
    with tempfile.TemporaryFile() as output:
        with subprocess.Popen(cmd, stdout=output) as proc:
            _, status, usage = os.wait4(proc.pid, 0)
            proc.returncode = os.waitstatus_to_exitcode(status)
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, cmd)
        output.seek(0)
        result = json.load(output)
    result["process"] = dict(peakRSSKiB=usage.ru_maxrss, fsOutputBytes=usage.ru_oublock * 512,
                             cpuSeconds=usage.ru_utime + usage.ru_stime)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("helper", type=Path)
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    reference = parser.add_mutually_exclusive_group()
    reference.add_argument("--baseline", type=Path, help="compare with a second C++ helper")
    reference.add_argument("--sync-geth", action="store_true",
                           help="time a Geth SyncKeyValue after each payload and fork choice")
    parser.add_argument("--work-dir", type=Path, default=Path.cwd())
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--pairs", type=int, default=5)
    parser.add_argument("--resources", action="store_true",
                        help="record Linux process counters, paired ratios and file hashes")
    parser.add_argument("--cpp-wal-sync", choices=("full", "normal"), default="full")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 64 or args.pairs < 1:
        parser.error("expected 1..64 workers and at least one pair")
    if args.resources and (sys.platform != "linux" or args.pairs < 2):
        parser.error("--resources requires Linux and at least two pairs")
    pin = reference_pins()["ethereum/go-ethereum"]
    with tempfile.TemporaryDirectory(dir=args.work_dir.resolve()) as work:
        root = Path(work)
        if args.baseline:
            commands = {"baseline": args.baseline.resolve(), "cpp": args.helper.resolve()}
            if commands["cpp"].samefile(commands["baseline"]):
                parser.error("baseline and candidate must be different files")
        else:
            commands = {"cpp": args.helper.resolve(), "geth": root / "reference"}
            build_geth(args.geth, pin, commands["geth"])
        genesis, payloads = root / "genesis.json", root / "newpayload.json"
        for file in (genesis, payloads):
            file.write_bytes(read_blob(args.geth, pin, f"{SOURCE}/{file.name}", text=False))
        calls = json.loads(payloads.read_bytes())
        check("genesis and payload count", len(calls), 601)
        expected = dict(blocks=len(calls) - 1, head=calls[-1]["params"][0]["blockHash"],
                        transactions=sum(len(m["params"][0]["transactions"]) for m in calls[1:]))
        samples = []
        extra = {}
        if args.resources:
            files = dict(commands, genesis=genesis, payloads=payloads)
            extra["sha256"] = {name: hashlib.sha256(path.read_bytes()).hexdigest()
                               for name, path in files.items()}
            extra["cpus"] = sorted(os.sched_getaffinity(0))
        for i in range(-1, args.pairs):
            pair = {}
            for name in list(commands)[::1 if i % 2 == 0 else -1]:
                with tempfile.TemporaryDirectory(dir=root) as trial:
                    cmd = [commands[name], genesis, payloads, Path(trial) / "db", str(args.jobs)]
                    if name == "geth" and args.sync_geth:
                        cmd.append("--sync-writes")
                    if name == "cpp" and args.cpp_wal_sync == "normal":
                        cmd.append("normal")
                    result = sample(cmd, args.resources)
                if name == "cpp":
                    check("C++ WAL synchronization", result.pop("walSync", "full"), args.cpp_wal_sync)
                if name == "geth":
                    check("Geth WAL barriers", result.pop("walBarriers"),
                          2 * expected["blocks"] if args.sync_geth else 0)
                for key, value in expected.items():
                    check(f"{name} {key}", result.pop(key), value)
                pair[name] = result
            if i >= 0:  # Discard one warmup pair.
                samples.append(pair)
    medians = {
        name: {phase: {k: median(sample[name][phase][k] for sample in samples)
                       for k in ("cpu", "wall")}
               for phase in ("submit", "choose", "close", "total")} for name in commands}
    mode = {"gethWalBarriersPerBlock": 2 if args.sync_geth else 0} if not args.baseline else {}
    mode["cppWalSync"] = args.cpp_wal_sync
    if args.resources:
        ref = "baseline" if args.baseline else "geth"
        ratios = [row[ref]["total"]["wall"] / row["cpp"]["total"]["wall"] for row in samples]
        extra["pairedSpeed"] = dict(reference=ref, median=median(ratios), low=min(ratios),
                                    high=max(ratios), cppWins=sum(r > 1 for r in ratios))
        extra["wallStdDevSeconds"] = {
            name: stdev(row[name]["total"]["wall"] for row in samples) for name in commands}
        extra["medianProcess"] = {
            name: {key: median(row[name]["process"][key] for row in samples)
                   for key in samples[0][name]["process"]} for name in commands}
    print(json.dumps(dict(geth=pin, jobs=args.jobs, pairs=args.pairs, **expected, **mode,
                          medianSeconds=medians, samplesSeconds=samples, **extra), indent=2))


if __name__ == "__main__":
    main()
