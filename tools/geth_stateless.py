#!/usr/bin/env python3
"""Cross-replay real RLP witnesses between pinned Geth and C++ on the devp2p chain."""
import argparse
from collections import Counter
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import tempfile

from geth_chain import SOURCE, check, request
from upstream_vectors import read_blob, reference_pins

ZERO = "0x" + 64 * "0"


def propose(source, msg, row, config):
    payload, *rest = msg["params"]
    height = int(payload["blockNumber"], 16)
    timestamp = int(payload["timestamp"], 16)
    version = int(msg["method"][-1])
    fcu = {2: 2, 3: 3, 4: 3, 5: 4}[version]
    getter = 6 if fcu == 4 else version
    if version == 4 and timestamp >= config["osakaTime"]:
        getter = 5
    method = f"engine_forkchoiceUpdatedWithWitnessV{fcu}"

    def rpc(name, *params):
        return request(source, dict(msg, method=name, params=params))

    parent = dict(headBlockHash=payload["parentHash"], safeBlockHash=ZERO, finalizedBlockHash=ZERO)
    attrs = {key: payload[key] for key in ("prevRandao", "timestamp", "withdrawals")}
    attrs["suggestedFeeRecipient"] = payload["feeRecipient"]
    if rest:
        attrs["parentBeaconBlockRoot"] = rest[1]
    if fcu == 4:
        attrs.update(slotNumber=payload["slotNumber"], targetGasLimit=payload["gasLimit"])
    check("builder parent", rpc(method, parent, None)["payloadStatus"]["status"], "VALID")
    txs = payload["transactions"]
    if height == 12:
        # This is the first Prague block. Admission still follows its Cancun
        # parent, so use the set-code transaction as a negative control.
        tx, = [tx for tx in txs if tx.startswith("0x04")]
        submitted = dict(msg, method="eth_sendRawTransaction", params=[tx])
        print(json.dumps(submitted), file=source.stdin, flush=True)
        response = json.loads(source.stdout.readline())
        check("admission response ID", response["id"], submitted["id"])
        check("pre-Prague admission", response["error"]["code"], -32000)
        if "TYPE_NOT_SUPPORTED" not in response["error"]["message"]:
            raise ValueError(f"unexpected pre-Prague rejection: {response}")
        txs = []
    for tx in txs:
        rpc("eth_sendRawTransaction", row["Pooled"] if tx.startswith("0x03") else tx)
    choice = rpc(method, parent, attrs)
    check("proposal status", choice["payloadStatus"]["status"], "VALID")
    env = rpc(f"engine_getPayloadV{getter}", choice["payloadId"])
    block = env["executionPayload"]
    check(f"proposal #{height} transactions", block["transactions"], txs)
    if height != 12:
        for field in ("stateRoot", "receiptsRoot", "gasUsed", "logsBloom", "withdrawals",
                      "blockAccessList", "blobGasUsed", "excessBlobGas"):
            check(f"proposal #{height} {field}", block.get(field), payload.get(field))
        check(f"proposal #{height} requests", env.get("executionRequests"), rest[2] if version >= 4 else None)
    return env, getter


def replay(client, helper, genesis, blocks, payloads, proposals):
    counts = Counter()
    built = Counter()
    config = json.loads(genesis.read_bytes())["config"]
    empty = genesis.with_name("empty.rlp")
    empty.write_bytes(b"")
    with ExitStack() as stack:
        def launch(*args):
            return stack.enter_context(subprocess.Popen(args, stdin=subprocess.PIPE,
                                                        stdout=subprocess.PIPE, text=True))

        # One client imports normally. The stateless client never sees any
        # imported block, so even the immediate parent is unknown after #1.
        source = launch(client, "rpc-fixtures", genesis, empty)
        target = launch(client, "rpc-fixtures", genesis, empty)
        reference = launch(helper, genesis, blocks, *(["--proposals"] if proposals else []))
        for i, msg in enumerate(payloads[1:], 1):
            payload, *rest = msg["params"]
            tag = msg["method"].removeprefix("engine_newPayload")
            check("sequence", payload["blockNumber"], hex(i))
            line = reference.stdout.readline()
            if not line:
                raise RuntimeError(f"Geth failed to produce witness at {i}")
            row = json.loads(line)
            check("Geth import", row["Hash"], payload["blockHash"])

            # Pinned catalyst/witness_fork_test.go blanks these two roots
            # before replay. Echoing the supplied values must fail this test.
            blank = dict(payload, stateRoot=ZERO, receiptsRoot=ZERO)
            query = dict(msg, method="engine_executeStatelessPayload" + tag,
                         params=[blank, *rest, row["Witness"]])
            expected = dict(status="VALID", validationError=None, stateRoot=payload["stateRoot"],
                            receiptsRoot=payload["receiptsRoot"])
            check(f"C++ replay #{i}", request(target, query), expected)
            if proposals:
                env, getter = propose(source, msg, row, config)
                built[f"V{getter}"] += 1
            result = request(source, dict(msg, method="engine_newPayloadWithWitness" + tag))
            check("C++ import status", result["status"], "VALID")
            check("C++ import hash", result["latestValidHash"], row["Hash"])
            if proposals and i != 12:
                check(f"proposal #{i} witness", env["witness"], result["witness"])
            print(json.dumps(result["witness"]), file=reference.stdin, flush=True)
            if proposals:
                print(json.dumps(env), file=reference.stdin, flush=True)
            line = reference.stdout.readline()
            if not line:
                raise RuntimeError(f"Geth failed to replay C++ witness at {i}")
            check(f"Geth replay #{i}", json.loads(line), [payload["stateRoot"], payload["receiptsRoot"]])
            counts[tag] += 1
        check("isolated replay head", request(target, dict(jsonrpc="2.0", id=1,
              method="eth_blockNumber", params=[])), "0x0")
        check("isolated last block", request(target, dict(jsonrpc="2.0", id=2,
              method="eth_getBlockByHash", params=[row["Hash"], False])), None)
        for proc in (source, target, reference):
            proc.stdin.close()
            check("process exit", proc.wait(timeout=10), 0)
    check("fork counts", counts, {"V2": 5, "V3": 6, "V4": 24, "V5": 565})
    if proposals:
        check("proposal counts", built, {"V2": 5, "V3": 6, "V4": 6, "V5": 18, "V6": 565})
    return counts, built


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("helper", type=Path, help="tools/geth/stateless/main.go built with pinned Geth")
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    parser.add_argument("--proposals", action="store_true",
                        help="also verify witnesses from C++ payload construction in Geth")
    args = parser.parse_args()
    pin = reference_pins()["ethereum/go-ethereum"]

    def load(file):
        return read_blob(args.geth, pin, f"{SOURCE}/{file}", text=False)

    payloads = json.loads(load("newpayload.json"))
    check("payloads including genesis", len(payloads), 601)
    with tempfile.TemporaryDirectory() as folder:
        genesis, blocks = Path(folder) / "genesis.json", Path(folder) / "chain.rlp"
        genesis.write_bytes(load("genesis.json"))
        blocks.write_bytes(load("chain.rlp"))
        counts, built = replay(args.client.resolve(), args.helper.resolve(), genesis, blocks, payloads,
                               args.proposals)
    report = dict(geth=pin, witnesses_each_direction=counts)
    if args.proposals:
        report.update(getPayloadWitnesses=built, matchedFixtureExecution=sum(built.values()) - 1,
                      emptyPragueControl=12)
    print(json.dumps(report))


if __name__ == "__main__":
    main()
