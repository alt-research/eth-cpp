#!/usr/bin/env python3
"""Time authenticated receipt, transaction and log queries on the same signed block."""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from engine import LOG_CONTRACT, ZERO, extended_genesis, fc, start


def run(client, calls, repeat, reference, sweep=False):
    genesis = extended_genesis()
    for call in calls:
        genesis["alloc"][call["sender"]] = {"balance": "1000000000000000000"}
    with tempfile.TemporaryDirectory() as folder, start(Path(folder), client, genesis, keep_alive=sweep) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        ids = [rpc("eth_sendRawTransaction", call["raw"]) for call in calls]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient="0x" + "11" * 20,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(head), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        head = block["blockHash"]
        if (block["transactions"] != [call["raw"] for call in calls] or
                rpc("engine_newPayloadV3", block, [], ZERO)["status"] != "VALID" or
                rpc("engine_forkchoiceUpdatedV3", fc(head), None)["payloadStatus"]["status"] != "VALID"):
            raise RuntimeError("failed to import workload")
        if sweep:
            # Establish the oracle via the block APIs before the first indexed
            # query. Move in both directions and then visit every ID out of order.
            full = rpc("eth_getBlockByNumber", "latest", True)
            receipts = rpc("eth_getBlockReceipts", "latest")
            expected = dict(full_block=full, all_receipts=receipts)
            if (full["hash"] != head or [t["hash"] for t in full["transactions"]] != ids or
                    [r["transactionHash"] for r in receipts] != ids or
                    any(len(r["logs"]) != 2 or r["status"] != "0x1" for r in receipts) or
                    (reference is not None and reference != expected)):
                raise RuntimeError("different block or receipts")
            times = {}
            for method, rows in (("eth_getTransactionReceipt", receipts),
                                 ("eth_getTransactionByHash", full["transactions"]),
                                 ("eth_getRawTransactionByHash", block["transactions"])):
                elapsed = 0
                for k in range(repeat):
                    step, start_index = ((1, 0), (-1, len(ids) - 1), (37, 19))[k % 3]
                    for j in range(len(ids)):
                        i = (start_index + j * step) % len(ids)
                        begin = time.perf_counter_ns()
                        result = rpc(method, ids[i])
                        elapsed += time.perf_counter_ns() - begin
                        if result != rows[i]:
                            raise RuntimeError(f"inconsistent {method} at {i}")
                times[method] = elapsed / 1e6 / (repeat * len(ids))
            return times, expected
        topic = "0x" + "00" * 12 + calls[-1]["sender"][2:]
        queries = {
            "full_block": ("eth_getBlockByNumber", "latest", True),
            "all_receipts": ("eth_getBlockReceipts", "latest"),
            "last_transaction": ("eth_getTransactionByHash", ids[-1]),
            "last_receipt": ("eth_getTransactionReceipt", ids[-1]),
            "one_log": ("eth_getLogs", {"address": LOG_CONTRACT, "topics": [topic]}),
            "absent_log": ("eth_getLogs", {"topics": [ZERO]}),
        }
        # Warm caches, then compare the decoded results of every timed query.
        expected = {name: rpc(*args) for name, args in queries.items()}
        receipts = expected["all_receipts"]
        if (expected["full_block"]["hash"] != head or len(receipts) != len(ids) or
                [r["transactionHash"] for r in receipts] != ids or
                any(len(r["logs"]) != 2 or r["status"] != "0x1" for r in receipts) or
                expected["last_transaction"] != expected["full_block"]["transactions"][-1] or
                expected["last_receipt"] != receipts[-1] or expected["absent_log"] or
                expected["one_log"] != [receipts[-1]["logs"][0]]):
            raise RuntimeError("unexpected receipt or event")
        if reference is not None and reference != expected:
            raise RuntimeError("different RPC responses")
        ms = {}
        for name, args in queries.items():
            elapsed = 0
            for _ in range(repeat):
                begin = time.perf_counter_ns()
                result = rpc(*args)
                elapsed += time.perf_counter_ns() - begin
                if result != expected[name]:
                    raise RuntimeError(f"inconsistent {name}")
            ms[name] = elapsed / 1e6 / repeat
        return ms, expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate")
    parser.add_argument("previous")
    parser.add_argument("calls", type=Path, help="JSON output of tools/geth/logs/main.go")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--repeat", type=int, default=32)
    parser.add_argument("--sweep", action="store_true",
                        help="look up all 128 IDs per method and repetition over keep-alive HTTP")
    args = parser.parse_args()
    calls = json.loads(args.calls.read_text())
    if args.rounds < 1 or args.repeat < 1 or len(calls) != 128:
        parser.error("need 128 calls and positive rounds and repeat counts")
    clients = {"eth-cpp": args.candidate, "previous": args.previous}
    results = {name: [] for name in clients}
    reference = None
    for i in range(args.rounds):
        for name in list(clients)[::1 if i % 2 == 0 else -1]:
            row, reference = run(clients[name], calls, args.repeat, reference, args.sweep)
            results[name].append(row)
    medians = {name: {query: statistics.median(row[query] for row in rows) for query in rows[0]}
               for name, rows in results.items()}
    print(json.dumps(dict(rounds=args.rounds, repeat=args.repeat, sweep=args.sweep,
                          head=reference["full_block"]["hash"],
                          inputs_sha256=hashlib.sha256(args.calls.read_bytes()).hexdigest(),
                          binary_sha256={name: hashlib.sha256(Path(exe).read_bytes()).hexdigest()
                                         for name, exe in clients.items()},
                          mean_ms=results, median_ms=medians), indent=2))


if __name__ == "__main__":
    main()
