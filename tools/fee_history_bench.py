#!/usr/bin/env python3
"""Compare eth_feeHistory using signed transfers and independent expected rows."""
import argparse
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from engine import extended_genesis, start
from prune import head, proposal, submit
from wallet import DEV_FILE, LEGACY


def populate(root, binary):
    key = root / "dev.key"
    key.write_text(DEV_FILE)
    key.chmod(0o400)
    base, gas = [10**9], [0.0]
    prices = (2_000_000_000, 4_000_000_000)
    with start(root, binary, extended_genesis(), extra=("--wallet-key", str(key)), keep_alive=True) as rpc:
        tip = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        nonce = 0
        for n in range(1, 1026):
            if n >= 896:
                for price in prices:
                    rpc("eth_sendTransaction", dict(LEGACY, nonce=hex(nonce), gasPrice=hex(price)))
                    nonce += 1
            block = proposal(rpc, tip, n, amount=0)
            used = int(block["gasUsed"], 16)
            if used != (42000 if n >= 896 else 0):
                raise RuntimeError(f"unexpected transfer gas at {n}")
            gas.append(used / int(block["gasLimit"], 16))
            base.append(int(block["baseFeePerGas"], 16))
            tip = submit(rpc, block)
            head(rpc, tip)
        base.append(int(rpc("eth_baseFee"), 16))

    def query(end, count, points):
        first = end - count + 1
        expected = dict(oldestBlock=hex(first), gasUsedRatio=gas[first:end+1],
                        baseFeePerGas=list(map(hex, base[first:end+2])),
                        baseFeePerBlobGas=["0x1"] * (count + 1), blobGasUsedRatio=[0.0] * count)
        if points:
            # Each transfer consumes 21,000 gas. Preserve the API's binary64
            # multiplication and division order before truncating the threshold.
            expected["reward"] = [
                [hex(prices[int(42000 * p / 100) > 21000] - base[n]) for p in points]
                for n in range(first, end + 1)]
        return (hex(count), "latest" if end == 1025 else hex(end), points), expected

    return tip, dict(headers=query(1025, 1024, []), shifted=query(1024, 1024, []),
                     rewards=query(1025, 128, [0, 50.001, 50.01, 100]),
                     changed=query(1025, 128, [5, 55, 75]), single=query(1025, 1, [50]))


def run(args, root):
    binaries = {"previous": args.previous.resolve(), "candidate": args.candidate.resolve()}
    for name in binaries:
        (root / name).mkdir()
    tip, queries = populate(root / "previous", binaries["previous"])
    database = root / "previous" / "chain.sqlite"
    with closing(sqlite3.connect(database)) as db:
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise RuntimeError("cannot checkpoint benchmark chain")
    shutil.copyfile(database, root / "candidate" / "chain.sqlite")
    samples = {name: {k: [] for k in ("first", *queries)} for name in binaries}
    for rnd in range(args.rounds):
        with ExitStack() as stack:
            nodes = {n: stack.enter_context(start(root / n, b, extended_genesis(), keep_alive=True))
                     for n, b in binaries.items()}
            for rpc in nodes.values():
                if rpc("eth_getBlockByNumber", "latest", False)["hash"] != tip:
                    raise RuntimeError("inconsistent head")
            for key in ("first", *queries):
                params, expected = queries["headers" if key == "first" else key]
                repeat = 1 if key == "first" else args.repeat
                elapsed = dict.fromkeys(nodes, 0)
                for i in range(repeat):
                    for name in list(nodes)[::-1 if (rnd + i) % 2 else 1]:
                        now = time.perf_counter_ns()
                        result = nodes[name]("eth_feeHistory", *params)
                        elapsed[name] += time.perf_counter_ns() - now
                        if result != expected:
                            raise RuntimeError(f"{name} disagrees with expected {key} history")
                for name in nodes:
                    samples[name][key].append(elapsed[name] / repeat / 1e6)
    return dict(head=tip, blocks=1025, transactions=260, rounds=args.rounds, repeat=args.repeat,
                binary_sha256={n: hashlib.sha256(p.read_bytes()).hexdigest() for n, p in binaries.items()},
                mean_ms=samples,
                median_ms={n: {k: statistics.median(v) for k, v in times.items()}
                           for n, times in samples.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("previous", type=Path)
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--repeat", type=int, default=8)
    args = parser.parse_args()
    if min(args.rounds, args.repeat) < 1:
        parser.error("use positive rounds and repeats")
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps(run(args, Path(folder)), indent=2))
