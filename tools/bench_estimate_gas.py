#!/usr/bin/env python3
"""Compare two eth-cpp estimators over local RPC fixture pipes on Prague and Amsterdam."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
from statistics import median
import subprocess
import tempfile
from time import perf_counter_ns


def fixture(path, amsterdam):
    genesis = Path(__file__).resolve().parents[1] / "tests/genesis.json"
    spec = json.loads(genesis.read_text())
    spec["config"].update(pragueTime=0)
    if amsterdam:
        spec["config"].update(osakaTime=0, bpo1Time=0, bpo2Time=0, amsterdamTime=0)
    write, clear, restore, branch = ("0x" + byte * 20 for byte in ("0b", "0c", "0d", "0e"))
    pushed = "0x" + "0f" * 20
    threshold = "f000" if amsterdam else "4000"
    spec["alloc"].update({
        pushed: dict(balance="0x0", code="0x665af1f2f4faf0f55000"),
        write: dict(balance="0x0", code="0x600160005500"),
        clear: dict(balance="0x0", code="0x600060005500", storage={"0x0": "0x1"}),
        restore: dict(balance="0x0", code="0x6001600055600060005500"),
        branch: dict(balance="0x0", code="0x61" + threshold + "5a11600957005b6001600055600160005260206000f3"),
    })
    (path / "genesis.json").write_text(json.dumps(spec))
    (path / "blocks.rlp").write_bytes(b"")
    return {
        "transfer": dict(to="0x" + "00" * 19 + "42"),
        "empty-create": {},
        "deploy": dict(data="0x6001600c60003960016000f300"),
        "read": dict(to="0x" + "09" * 20),
        "push-data": dict(to=pushed),
        "write": dict(to=write),
        "clear": dict(to=clear),
        "set-clear": dict(to=restore),
        "branch": dict(to=branch, gas=hex(130000 if amsterdam else 50000)),
    }


def measure(proc, query, expected, calls):
    # Small groups bound the amount of outstanding pipe data. Check every
    # reply outside the timer so JSON decoding does not mask execution time.
    replies = []
    start = perf_counter_ns()
    for offset in range(0, calls, 16):
        count = min(16, calls - offset)
        proc.stdin.write(query * count)
        proc.stdin.flush()
        replies.extend(proc.stdout.readline() for _ in range(count))
    elapsed = perf_counter_ns() - start
    for line in replies:
        if line != expected:
            raise ValueError((proc.args[0], query, expected, line))
    return elapsed / calls / 1000


def compare(args, path, fork):
    cases = fixture(path, fork == "amsterdam")
    with ExitStack() as stack:
        clients = []
        for binary in (args.before, args.after):
            cmd = [binary.resolve(), "rpc-fixtures", path / "genesis.json", path / "blocks.rlp"]
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            clients.append(stack.enter_context(proc))
        for name, tx in cases.items():
            request = dict(jsonrpc="2.0", id=1, method="eth_estimateGas", params=[tx])
            query = (json.dumps(request) + "\n").encode()
            clients[0].stdin.write(query)
            clients[0].stdin.flush()
            expected = clients[0].stdout.readline()
            gas = int(json.loads(expected)["result"], 16)
            for client in clients:
                measure(client, query, expected, 16)
            timings = [[], []]
            for i in range(args.rounds):
                for j in (i % 2, 1 - i % 2):
                    timings[j].append(measure(clients[j], query, expected, args.calls))
            before, after = map(median, timings)
            print(f"{fork},{name},{gas},{before:.3f},{after:.3f},{before/after:.3f}", flush=True)
        for client in clients:
            client.stdin.close()
            if client.wait(timeout=10):
                raise RuntimeError(client.args[0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--rounds", type=int, default=9)
    parser.add_argument("--calls", type=int, default=512, help="requests per round")
    args = parser.parse_args()
    if min(args.calls, args.rounds) < 1:
        parser.error("calls and rounds must be positive")
    print("fork,case,gas,before_median_us,after_median_us,speedup")
    with tempfile.TemporaryDirectory() as work:
        for fork in ("prague", "amsterdam"):
            compare(args, Path(work), fork)
