#!/usr/bin/env python3
"""Measure complete Engine cycles or repeated forkchoice and newPayload requests on disposable chains."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from engine import HASH_CONTRACT, LOG_CALLS, RAW, TO, ZERO, extended_genesis, fc, start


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


def retry(client, count, warmup, keep_alive):
    with tempfile.TemporaryDirectory() as folder, start(
            Path(folder), client, extended_genesis(), keep_alive=keep_alive) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc("eth_sendRawTransaction", RAW)
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        request = ("engine_forkchoiceUpdatedV3", fc(head), attrs)
        first = rpc(*request)
        if first["payloadStatus"]["status"] != "VALID" or not first["payloadId"]:
            raise RuntimeError("initial build failed")
        times = []
        for i in range(warmup + count):
            begin = time.perf_counter_ns()
            choice = rpc(*request)
            ms = (time.perf_counter_ns() - begin) / 1e6
            if choice != first:
                raise RuntimeError("forkchoice retry changed payload ID or status")
            if i >= warmup:
                times.append(ms)
        response = rpc("engine_getPayloadV3", first["payloadId"])
        block = response["executionPayload"]
        if block["parentHash"] != head or block["transactions"] != [RAW]:
            raise RuntimeError("retried proposal has unexpected parent or transactions")
        return times, response


def payload_retry(client, count, warmup, keep_alive, bogota):
    import inclusion
    spec = inclusion.genesis() if bogota else extended_genesis()
    with tempfile.TemporaryDirectory() as folder, start(
            Path(folder), client, spec, keep_alive=keep_alive) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        calls = [raw for _, raw in LOG_CALLS]
        for raw in calls:
            rpc("eth_sendRawTransaction", raw)
        if bogota:
            built = inclusion.build(rpc, head, inclusion.attrs(1, calls))
            request = ("engine_newPayloadV6", built["executionPayload"], [], ZERO,
                       built["executionRequests"], calls)
        else:
            attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[])
            choice = rpc("engine_forkchoiceUpdatedV3", fc(head), attrs)
            built = rpc("engine_getPayloadV3", choice["payloadId"])
            request = ("engine_newPayloadV3", built["executionPayload"], [], ZERO)
        block = built["executionPayload"]
        first = rpc(*request)
        if (sorted(block["transactions"]) != sorted(calls) or first["status"] != "VALID" or
                first["latestValidHash"] != block["blockHash"] or
                (bogota and first["inclusionListSatisfied"] is not True)):
            raise RuntimeError("invalid initial execution")
        times = []
        for i in range(warmup + count):
            begin = time.perf_counter_ns()
            result = rpc(*request)
            elapsed = (time.perf_counter_ns() - begin) / 1e6
            if result != first:
                raise RuntimeError("payload retry changed status")
            if i >= warmup:
                times.append(elapsed)
        if rpc("eth_getBlockByNumber", "latest", False)["hash"] != head:
            raise RuntimeError("submitting a payload changed fork choice")
        return times, (block, first)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate")
    parser.add_argument("previous")
    parser.add_argument("--warmup", type=int, default=256)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--blocks", type=int, default=128)
    mode.add_argument("--retries", type=int, help="time this many identical forkchoice requests per round")
    mode.add_argument("--payload-retries", type=int,
                      help="time this many newPayload submissions after a successful import")
    parser.add_argument("--bogota", action="store_true",
                        help="use V6 with a two-entry list instead of V3 for --payload-retries")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--keep-alive", action="store_true",
                        help="reuse a connection for sequential Engine calls in each round")
    args = parser.parse_args()
    if args.bogota and args.payload_retries is None:
        parser.error("--bogota requires --payload-retries")
    if args.bogota:
        os.environ["ETHCPP_NATIVE_BOGOTA"] = "1"
    repeated = args.retries is not None or args.payload_retries is not None
    if args.payload_retries is not None:
        from functools import partial
        count = args.payload_retries
        measure = partial(payload_retry, bogota=args.bogota)
    else:
        count = args.retries if repeated else args.blocks
        measure = retry if repeated else run
    if args.warmup < 0 or count < 1 or args.rounds < 1:
        parser.error("need nonnegative warmup and positive measurement and round counts")
    if not repeated and args.warmup < 256:
        parser.error("complete Engine cycles need at least 256 warmup blocks for BLOCKHASH")
    clients = {"eth-cpp": args.candidate, "previous": args.previous}
    results = {name: [] for name in clients}
    reference = None
    for n in range(args.rounds):
        for name in list(clients)[::1 if n % 2 == 0 else -1]:
            times, output = measure(clients[name], count, args.warmup, args.keep_alive)
            if reference is None:
                reference = output
            if output != reference:
                raise RuntimeError("clients generated different Engine results")
            results[name].append(dict(elapsed_ms=sum(times), median_ms=statistics.median(times),
                                      p95_ms=sorted(times)[(95 * len(times) - 1) // 100]))
    rates = {name: count * 1000 / statistics.median(row["elapsed_ms"] for row in runs)
             for name, runs in results.items()}
    if args.payload_retries is not None:
        summary = dict(payload_retries=count, method="engine_newPayloadV6" if args.bogota
                       else "engine_newPayloadV3", block=reference[0]["blockHash"],
                       gas=int(reference[0]["gasUsed"], 16), median_retries_s=rates)
    elif repeated:
        summary = dict(retries=count, proposal=reference["executionPayload"]["blockHash"],
                       median_retries_s=rates)
    else:
        summary = dict(blocks=count, head=reference[-1], median_cycles_s=rates)
    print(json.dumps(dict(warmup=args.warmup, rounds=args.rounds, **summary, keep_alive=args.keep_alive,
                          binary_sha256={name: hashlib.sha256(Path(exe).read_bytes()).hexdigest()
                                         for name, exe in clients.items()},
                          times=results,
                          throughput_ratio=rates["eth-cpp"] / rates["previous"]), indent=2))


if __name__ == "__main__":
    main()
