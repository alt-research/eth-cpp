#!/usr/bin/env python3
"""Measure a complete Engine build, lookup, import and head update on disposable chains."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from engine import HASH_CONTRACT, ZERO, extended_genesis, fc, start


def run(client, count, warmup, keep_alive=False):
    with tempfile.TemporaryDirectory() as folder, start(
            Path(folder), client, extended_genesis(), keep_alive=keep_alive) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        chain = [head]
        times = []
        for i in range(warmup + count):
            attrs = dict(timestamp=hex(12 * (i + 1)), prevRandao=ZERO, parentBeaconBlockRoot=ZERO,
                         suggestedFeeRecipient="0x" + "11" * 20, withdrawals=[
                             dict(index=hex(i * 8 + j), validatorIndex=hex(j),
                                  address=f"0x{4096 + (i * 8 + j) % 128:040x}", amount="0x1")
                             for j in range(8)])
            begin = time.perf_counter_ns()
            choice = rpc("engine_forkchoiceUpdatedV3", fc(head), attrs)
            block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
            accepted = rpc("engine_newPayloadV3", block, [], ZERO)
            selected = rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
            ms = (time.perf_counter_ns() - begin) / 1e6
            if (choice["payloadStatus"]["status"] != "VALID" or block["parentHash"] != head or
                    accepted["status"] != "VALID" or selected["payloadStatus"]["status"] != "VALID" or
                    selected["payloadStatus"]["latestValidHash"] != block["blockHash"]):
                raise RuntimeError(f"failed Engine cycle at height {i + 1}")
            head = block["blockHash"]
            chain.append(head)
            if i >= warmup:
                times.append(ms)
        # The genesis test contract returns BLOCKHASH(calldataload(0)).
        for distance in (1, 255, 256, 257, 0):
            height = warmup + count - distance
            call = {"to": HASH_CONTRACT, "input": f"0x{height:064x}"}
            expected = chain[height] if 1 <= distance <= 256 else ZERO
            if rpc("eth_call", call, "latest") != expected:
                raise RuntimeError(f"wrong BLOCKHASH for distance {distance}")
        if rpc("eth_getBlockByNumber", "latest", False)["hash"] != head:
            raise RuntimeError("head mismatch")
        return times, chain


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate")
    parser.add_argument("previous")
    parser.add_argument("--warmup", type=int, default=256)
    parser.add_argument("--blocks", type=int, default=128)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--keep-alive", action="store_true",
                        help="reuse a connection for sequential Engine calls in each round")
    args = parser.parse_args()
    if args.warmup < 256 or args.blocks < 1 or args.rounds < 1:
        parser.error("need at least 256 warmup blocks, one timed block and one round")
    clients = {"eth-cpp": args.candidate, "previous": args.previous}
    results = {name: [] for name in clients}
    reference = None
    for n in range(args.rounds):
        for name in list(clients)[::1 if n % 2 == 0 else -1]:
            times, chain = run(clients[name], args.blocks, args.warmup, args.keep_alive)
            if reference is None:
                reference = chain
            if chain != reference:
                raise RuntimeError("clients generated different block hashes")
            results[name].append(dict(elapsed_ms=sum(times), median_ms=statistics.median(times),
                                      p95_ms=sorted(times)[(95 * len(times) - 1) // 100]))
    rates = {name: args.blocks * 1000 / statistics.median(row["elapsed_ms"] for row in runs)
             for name, runs in results.items()}
    print(json.dumps(dict(warmup=args.warmup, blocks=args.blocks, rounds=args.rounds, head=reference[-1],
                          keep_alive=args.keep_alive,
                          binary_sha256={name: hashlib.sha256(Path(exe).read_bytes()).hexdigest()
                                         for name, exe in clients.items()},
                          times=results, median_cycles_s=rates,
                          throughput_ratio=rates["eth-cpp"] / rates["previous"]), indent=2))


if __name__ == "__main__":
    main()
