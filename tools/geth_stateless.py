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


def replay(client, helper, genesis, blocks, payloads):
    counts = Counter()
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
        reference = launch(helper, genesis, blocks)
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
            result = request(source, dict(msg, method="engine_newPayloadWithWitness" + tag))
            check("C++ import status", result["status"], "VALID")
            check("C++ import hash", result["latestValidHash"], row["Hash"])
            print(json.dumps(result["witness"]), file=reference.stdin, flush=True)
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
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("helper", type=Path, help="tools/geth/stateless/main.go built with pinned Geth")
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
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
        counts = replay(args.client.resolve(), args.helper.resolve(), genesis, blocks, payloads)
    print(json.dumps(dict(geth=pin, witnesses_each_direction=counts)))


if __name__ == "__main__":
    main()
