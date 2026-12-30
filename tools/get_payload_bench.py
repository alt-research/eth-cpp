#!/usr/bin/env python3
"""Compare authenticated engine_getPayloadV6 for the same frozen Amsterdam build."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile

from geth_rpc_bench import check, encode, launch, request

TESTS = Path(__file__).resolve().parents[1] / "tests"
sys.path.insert(0, str(TESTS))
from blobs import data, digest, encode as rlp, group
from engine import TO, ZERO, fc


def fixture():
    genesis = json.loads((TESTS / "genesis.json").read_bytes())
    f = json.loads((TESTS / "blob.json").read_bytes())
    genesis["alloc"][f["sender"]] = {"balance": "0xde0b6b3a7640000"}
    genesis["config"].update(pragueTime=0, osakaTime=0, amsterdamTime=0, bpo1Time=0, bpo2Time=0)
    for a in ("0x00000961ef480eb55e80d19ad83579a64c007002", "0x0000bbddc7ce488642fb579f8b00f3a590007251",
              "0x0000bff46984e3725691fa540a8c7589300d8282", "0x000064d678505ad48f8ccb093bc65613800e8282"):
        genesis["alloc"][a] = {"balance": "0x0", "code": "0x00"}
    blob = bytearray(131072)
    for i in range(31, len(blob), 32):
        blob[i] = i * 19 % 256
    wire = "0x03" + group(data(f["payload"])[1:], b"\x01", group(rlp(blob)),
                          group(rlp(data(f["commitment"]))),
                          group(*(rlp(data(p)) for p in f["proofs"]))).hex()
    check("wrapper", digest(wire), f["wrappers"][1])
    attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO, parentBeaconBlockRoot=ZERO,
                 slotNumber="0x1", targetGasLimit=genesis["gasLimit"],
                 withdrawals=[dict(index=hex(i), validatorIndex=hex(i), address=f"0x{4096+i:040x}",
                                   amount="0x1") for i in range(8)])
    return genesis, attrs, f, wire, "0x" + blob.hex()


def run(args):
    genesis, attrs, marker, wire, raw = fixture()
    names = ["prior", "retained"]
    cases = ["empty", "blob"]
    records = {c: [] for c in cases}
    clients, expected, sizes = {}, {}, {}
    for index in range(args.rounds):
        for case in cases[::1 if index % 4 < 2 else -1]:
            blob = case == "blob"
            order = names[::1 if index % 2 == 0 else -1]
            with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
                root = Path(folder)
                spec = root / "genesis.json"
                spec.write_bytes(encode(genesis))
                engines = {}
                for name in order:
                    executable = getattr(args, name).resolve()
                    engine, api, info = stack.enter_context(launch(executable, name, root, spec, None, None))
                    check("build", info, clients.setdefault(name, info))
                    head = api.call("eth_getBlockByNumber", "latest", False)["hash"]
                    if blob:
                        check("signed blob", engine.call("eth_sendRawTransaction", wire), marker["txHash"])
                    choice = engine.call("engine_forkchoiceUpdatedV4", fc(head), attrs, None)
                    check("forkchoice", choice["payloadStatus"]["status"], "VALID")
                    body = request("engine_getPayloadV6", choice["payloadId"])
                    env, _ = engine.rpc(body)
                    block = env["executionPayload"]
                    check("parent", block["parentHash"], head)
                    check("withdrawals", block["withdrawals"], attrs["withdrawals"])
                    check("transactions", block["transactions"], [marker["payload"]] if blob else [])
                    check("bundle", env["blobsBundle"],
                          dict(blobs=[raw] if blob else [], proofs=marker["proofs"] if blob else [],
                               commitments=[marker["commitment"]] if blob else []))
                    check("full envelope", env, expected.setdefault(case, env))
                    sizes[case] = len(encode(dict(jsonrpc="2.0", id=1, result=env)))
                    engines[name] = engine, body
                # Both handlers have resolved the build before the first sample.
                times = {n: [] for n in names}
                for i in range(-args.warmup, args.repeat):
                    # Stay below each HTTP server's per-connection request cap.
                    if i == -args.warmup or i % 64 == 0:
                        for engine, body in engines.values():
                            engine.conn.close()
                            check("prime", engine.rpc(body)[0], expected[case])
                    for name in order[::1 if i % 2 == 0 else -1]:
                        engine, body = engines[name]
                        sock = engine.conn.sock
                        env, elapsed = engine.rpc(body)
                        check("full envelope", env, expected[case])
                        if i >= 0:
                            if not sock or sock is not engine.conn.sock:
                                raise ValueError("connection was not reused")
                            times[name].append(elapsed)
                for engine, _ in engines.values():
                    env = expected[case]
                    p = env["executionPayload"]
                    valid = engine.call("engine_newPayloadV5", p, [marker["blobHash"]] if blob else [],
                                        ZERO, env["executionRequests"])
                    check("replay", valid["status"], "VALID")
                    check("replay hash", valid["latestValidHash"], p["blockHash"])
                records[case].append(dict(first=order[0], mean_us={
                    n: statistics.mean(times[n])/1000 for n in names}))
        print("checked pair", index + 1, file=sys.stderr, flush=True)
    summary = {}
    for case, rows in records.items():
        ratios = [r["mean_us"]["prior"]/r["mean_us"]["retained"] for r in rows]
        summary[case] = dict(median_mean_us={n: statistics.median(r["mean_us"][n] for r in rows)
                                             for n in names},
                             paired_prior_over_retained=statistics.median(ratios),
                             retained_lower=sum(v > 1 for v in ratios),
                             by_first={n: statistics.median(v for r, v in zip(rows, ratios)
                                                            if r["first"] == n) for n in names})
    return dict(clients=clients, rounds=args.rounds, repeat=args.repeat, warmup=args.warmup,
                envelope_sha256={k: hashlib.sha256(encode(v)).hexdigest() for k,v in expected.items()},
                canonical_rpc_bytes=sizes, summary=summary, pairs=records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("prior","retained"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--repeat", type=int, default=128)
    parser.add_argument("--warmup", type=int, default=8)
    args = parser.parse_args()
    if (args.rounds < 4 or args.rounds % 4 or args.repeat <= 0 or args.repeat % 2 or args.warmup < 1):
        parser.error("rounds must be a positive multiple of four, repeat positive and even, warmup positive")
    print(json.dumps(run(args), indent=2))
