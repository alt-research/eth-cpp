#!/usr/bin/env python3
"""Measure sequential authenticated Engine HTTP requests on fresh local chains."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile

from geth_rpc_bench import SOURCE, check, encode, launch, read_blob, reference_pins, request


ZERO = "0x" + "00" * 32


def digest(data):
    return hashlib.sha256(encode(data)).hexdigest()


def valid(response, tip):
    check("status", response["status"], "VALID")
    check("latest valid", response["latestValidHash"], tip)


def prepare(source, pin, count):
    def load(key):
        return json.loads(read_blob(source, pin, f"{SOURCE}/{key}.json", text=False))

    head, fcu, payloads = load("headblock"), load("headfcu"), load("newpayload")
    rows = []
    for msg in payloads[1:]:
        tip = msg["params"][0]["blockHash"]
        pointer = dict.fromkeys(fcu["params"][0], tip)
        version = {"2": 2, "3": 3, "4": 3, "5": 4}[msg["method"][-1]]
        select = request(f"engine_forkchoiceUpdatedV{version}", pointer, *([None] * (2 if version == 4 else 1)))
        rows.append((tip, request(msg["method"], *msg["params"]), select))
    check("chain length", len(rows), 600)
    requests = []
    for i in range(count):
        withdrawals = [dict(index=hex(8*i+j), validatorIndex=hex(j),
                            address=f"0x{4096+(8*i+j)%128:040x}", amount="0x1") for j in range(8)]
        attrs = dict(timestamp=hex(6012+12*i), slotNumber=hex(565+i),
                     suggestedFeeRecipient="0x" + "11"*20, prevRandao=ZERO,
                     parentBeaconBlockRoot=ZERO, targetGasLimit="0x5f5e100",
                     withdrawals=withdrawals)
        requests.append((attrs, request(fcu["method"], fcu["params"][0], attrs, None)))
    return encode(load("genesis")), head, rows, requests


def exercise(engine, api, head, rows, requests):
    check("starting height", api.call("eth_blockNumber"), "0x0")
    times = dict(newPayload=[], select=[], build=[], getPayloadV6=[])
    for tip, submit, select in rows:
        status, elapsed = engine.rpc(submit)
        valid(status, tip)
        times["newPayload"].append(elapsed)
        choice, elapsed = engine.rpc(select)
        valid(choice["payloadStatus"], tip)
        check("no payload", choice.get("payloadId"), None)
        times["select"].append(elapsed)
    ids, built = set(), []
    for attrs, body in requests:
        choice, elapsed = engine.rpc(body)
        valid(choice["payloadStatus"], head["hash"])
        key = choice["payloadId"]
        if not key or key in ids:
            raise ValueError("expected a distinct build ID")
        ids.add(key)
        times["build"].append(elapsed)
        env, elapsed = engine.rpc(request("engine_getPayloadV6", key))
        times["getPayloadV6"].append(elapsed)
        p = env["executionPayload"]
        for field in ("withdrawals", "timestamp", "slotNumber", "prevRandao"):
            check(field, p[field], attrs[field])
        check("parent", p["parentHash"], head["hash"])
        check("transactions", p["transactions"], [])
        check("recipient", p["feeRecipient"], attrs["suggestedFeeRecipient"])
        built.append(env)
    for env in built:
        p = env["executionPayload"]
        valid(engine.call("engine_newPayloadV5", p, [], ZERO, env["executionRequests"]), p["blockHash"])
    api.conn.close()
    for tag in ("latest", "safe", "finalized"):
        actual = api.call("eth_getBlockByNumber", tag, False)
        for key in ("number", "hash", "stateRoot", "transactionsRoot", "receiptsRoot"):
            check(key, actual[key], head[key])
    return times, built


def run(args):
    pin = reference_pins()["ethereum/go-ethereum"]
    version = subprocess.check_output([args.geth.resolve(), "version"], text=True)
    fields = dict(line.split(": ", 1) for line in version.splitlines() if ": " in line)
    check("Geth revision", fields.get("Git Commit"), pin)
    data, head, rows, requests = prepare(args.source, pin, args.proposals)
    names = ["cpp", "geth"]
    clients, expected, records = {}, {}, []
    resource_pairs = []
    for index in range(-1, args.rounds):
        resources = {}
        record = {}
        for name in names[::1 if index % 2 == 0 else -1]:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                genesis = root / "genesis.json"
                genesis.write_bytes(data)
                exe = getattr(args, name).resolve()
                usage = {} if args.process_usage else None
                with launch(exe, name, root, genesis, pin, args.geth_cache,
                            usage=usage) as (engine, api, info):
                    check("client", info, clients.setdefault(name, info))
                    times, built = exercise(engine, api, head, rows, requests)
                    check("repeatability", digest(built), digest(expected.setdefault(name, built)))
                    # Replay the other client's complete proposals without a fork choice.
                    for other, prior in expected.items():
                        if name != other:
                            for env in prior:
                                p = env["executionPayload"]
                                valid(engine.call("engine_newPayloadV5", p, [], ZERO,
                                                  env["executionRequests"]), p["blockHash"])
                    record[name] = {k: statistics.mean(v)/1000 for k, v in times.items()}
                    record[name]["import"] = record[name]["newPayload"] + record[name]["select"]
                    record[name]["proposal"] = record[name]["build"] + record[name]["getPayloadV6"]
                if args.process_usage:
                    if not usage or usage["cpu_s"] <= 0 or usage["peak_rss_bytes"] <= 0:
                        raise RuntimeError(f"{name} missing wait4 process usage")
                    resources[name] = usage
        if index < 0:
            for cpp, geth in zip(expected["cpp"], expected["geth"]):
                def comparable(env):
                    # Miner branding changes the header hash even for identical execution.
                    p = dict(env["executionPayload"])
                    del p["extraData"], p["blockHash"]
                    return dict(env, executionPayload=p)
                check("proposal fields", comparable(cpp), comparable(geth))
        else:
            records.append(record)
            if args.process_usage:
                resource_pairs.append(resources)
    summary = {}
    for label in records[0]["cpp"]:
        ratios = [r["geth"][label]/r["cpp"][label] for r in records]
        summary[label] = dict(median_us={n: statistics.median(r[n][label] for r in records)
                                         for n in names},
                              paired_geth_over_cpp=statistics.median(ratios),
                              cpp_faster_rounds=sum(r > 1 for r in ratios))
    extras = {n: sorted({p["executionPayload"]["extraData"] for p in v}) for n, v in expected.items()}
    result = dict(clients=clients, pin=pin, head=head["hash"], blocks=len(rows),
                proposals=args.proposals, rounds=args.rounds, geth_cache=args.geth_cache,
                extraData=extras, envelopes_sha256={n: digest(v) for n, v in expected.items()},
                round_mean_us=records, workloads=summary)
    if args.process_usage:
        stats = {}
        for label in ("cpu_s", "peak_rss_bytes"):
            ratios = [r["geth"][label]/r["cpp"][label] for r in resource_pairs]
            stats[label] = dict(median={n: statistics.median(r[n][label] for r in resource_pairs)
                                        for n in names},
                                paired_geth_over_cpp=statistics.median(ratios),
                                cpp_lower_rounds=sum(r > 1 for r in ratios))
        result.update(process_usage=stats, round_usage=resource_pairs)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpp", type=Path, required=True)
    parser.add_argument("--geth", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--proposals", type=int, default=64)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--geth-cache", type=int, default=64)
    parser.add_argument("--process-usage", action="store_true",
                        help="macOS wait4 CPU and peak RSS of each server from startup to exit")
    options = parser.parse_args()
    if options.process_usage and (sys.platform != "darwin" or not hasattr(os, "wait4")):
        parser.error("--process-usage requires macOS wait4 (ru_maxrss in bytes)")
    if min(options.proposals, options.rounds) < 1:
        parser.error("rounds and proposals must be positive")
    print(json.dumps(run(options), indent=2))
