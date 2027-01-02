#!/usr/bin/env python3
"""Replay Geth's devp2p test chain offline through RLP import and the Engine API."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from upstream_vectors import read_blob, reference_pins

SOURCE = "cmd/devp2p/internal/ethtest/testdata"
FIELDS = {"feeRecipient": "miner", "prevRandao": "mixHash", "blockNumber": "number",
          "blockHash": "hash"}


def check(name, actual, expected):
    if actual != expected:
        raise ValueError(f"{name} got {str(actual)[:140]}, expected {str(expected)[:140]}")


def request(proc, msg):
    print(json.dumps(msg), file=proc.stdin, flush=True)
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError(f"client exited during {msg['method']} {msg['id']}")
    response = json.loads(line)
    check(msg["method"], response["id"], msg["id"])
    if "result" not in response:
        raise ValueError(f"{msg['method']} {msg['id']} failed with {response}")
    return response["result"]


def check_chain(call, payloads, head, chain, roots=None):
    counts = Counter()
    offset = 0
    for i, msg in enumerate(payloads):
        payload = msg["params"][0]
        number = hex(i)
        check("sequence", payload["blockNumber"], number)
        block = call("eth_getBlockByNumber", number, False)
        for k, value in payload.items():
            if k == "transactions":
                check(f"block {i} transaction count", len(block[k]), len(value))
                check(f"block {i} raw transactions", call("debug_getRawTransactions", number), value)
                receipts = call("eth_getBlockReceipts", number) if value else []
                check(f"block {i} receipt order", [r["transactionHash"] for r in receipts], block[k])
                for index, tx in enumerate(value):
                    txid = block[k][index]
                    check(f"block {i} receipt {index}", call("eth_getTransactionReceipt", txid),
                          receipts[index])
                    counts["receipts_by_hash"] += 1
                    raw = call("eth_getRawTransactionByBlockNumberAndIndex", number, hex(index))
                    check(f"block {i} tx {index}", raw, tx)
                    obj = call("eth_getTransactionByBlockNumberAndIndex", number, hex(index))
                    check(f"block {i} tx {index} by hash", call("eth_getTransactionByHash", txid), obj)
                    check(f"block {i} raw {index} by hash", call("eth_getRawTransactionByHash", txid), tx)
                    found = call("eth_getTransactionBySenderAndNonce", obj["from"], obj["nonce"])
                    check(f"block {i} tx {index} by sender", found, obj)
                    counts["transactions"] += 1
            elif k == "blockAccessList":
                check(f"block {i} BAL", call("debug_getRawBlockAccessList", number), value)
                counts["block_access_lists"] += 1
            else:
                check(f"block {i} {k}", block.get(FIELDS.get(k, k)), value)
        counts["withdrawals"] += len(payload["withdrawals"])
        if i:
            if roots is not None:
                expected = roots[block["hash"]]
                check(f"block {i} Geth root count", len(expected or []), len(block["transactions"]))
                check(f"block {i} intermediate roots",
                      call("debug_intermediateRoots", block["hash"]), expected)
                counts["intermediate_roots"] += len(expected or [])
            raw = bytes.fromhex(call("debug_getRawBlock", number).removeprefix("0x"))
            check(f"block {i} RLP", raw, chain[offset:offset + len(raw)])
            offset += len(raw)
            counts["blocks"] += 1
    check("chain.rlp bytes", offset, len(chain))
    latest = call("eth_getBlockByNumber", "latest", False)
    for key, value in head.items():
        check(f"head {key}", latest[key], value)
    return counts


def check_state(call, state):
    counts = Counter()
    for address, account in state["accounts"].items():
        check(address + " code", call("eth_getCode", address, "latest"), account.get("code", "0x"))
        nonce, balance = hex(account["nonce"]), hex(int(account["balance"]))
        check(address + " account", call("eth_getAccount", address, "latest"),
              dict(nonce=nonce, balance=balance, storageRoot=account["root"], codeHash=account["codeHash"]))
        check(address + " info", call("eth_getAccountInfo", address, "latest"),
              dict(nonce=nonce, balance=balance, code=account.get("code", "0x")))
        storage = account.get("storage", {})
        keys = list(storage)
        for start in range(0, max(len(keys), 1), 128):
            chunk = keys[start:start+128]
            proof = call("eth_getProof", address, chunk, "latest")
            check(address + " multiproof", call("eth_getMultiProof", [[address, chunk]], "latest"), [proof])
            for k, value in dict(address=address.lower(), balance=balance,
                                 nonce=nonce, storageHash=account["root"],
                                 codeHash=account["codeHash"]).items():
                check(f"{address} {k}", proof[k], value)
            check("slot count", len(proof["storageProof"]), len(chunk))
            for entry, key in zip(proof["storageProof"], chunk):
                check("slot key", entry["key"], key)
                check(f"{address} slot {key}", entry["value"], hex(int(storage[key], 16)))
                counts["slots"] += 1
        counts["accounts"] += 1
    return counts


def check_receipts(call, info):
    counts = Counter()
    delegation = info["tx-eip7702"]
    auth = call("eth_getTransactionByHash", delegation["authorizeTx"])
    check("authorization transaction", auth["type"], "0x4")
    check("delegation target", auth["authorizationList"][0]["address"], delegation["proxyAddr"])
    check("delegation marker", call("eth_getCode", delegation["account"], "latest"),
          "0xef0100" + delegation["proxyAddr"].removeprefix("0x"))
    counts["delegations"] += 1
    for name, entries in info.items():
        if name.startswith("deploy-"):
            receipts = call("eth_getBlockReceipts", entries["block"])
            check(name, [r["contractAddress"] for r in receipts], [entries["contract"]])
            counts["deployment_receipts"] += 1
        if name.startswith("tx-request-"):
            receipt = call("eth_getTransactionReceipt", entries["txhash"])
            check(name, receipt["blockNumber"], entries["block"])
            check(name, receipt["transactionHash"], entries["txhash"])
            counts["request_receipts"] += 1
        if not isinstance(entries, list):
            continue
        for tx in entries:
            h = tx["txhash"]
            receipt = call("eth_getTransactionReceipt", h)
            for k, v in {"transactionHash": h, "from": tx["sender"], "blockNumber": tx["block"],
                         "transactionIndex": hex(tx["indexInBlock"])}.items():
                check(f"{h} {k}", receipt[k], v)
            if "logtopic0" in tx:
                # txinfo records intended log topics even if a transaction
                # failed. Each block's receiptsRoot is checked against Geth.
                if receipt["status"] == "0x0":
                    check(h + " failed emission", receipt["logs"], [])
                    counts["failed_emissions"] += 1
                else:
                    topics = [tx["logtopic0"], tx["logtopic1"]]
                    check(h + " topics", receipt["logs"][0]["topics"][:2], topics)
                    counts["log_topic_pairs"] += 1
            counts["indexed_receipts"] += 1
    return counts


def check_rejected(call, payload, method, extra, counts):
    """Keep the Geth body and parent intact, changing only the state commitment."""
    from ancestor import change

    valid = payload["blockHash"]
    header = bytes.fromhex(call("debug_getRawHeader", valid)[2:])
    root = "0x" + format(int(payload["stateRoot"], 16) ^ 1, "064x")
    sibling, _ = change(call, (payload, header), 3, "stateRoot", root)
    rejected = sibling["blockHash"]
    result = call(method, sibling, *extra)
    check(rejected, result["status"], "INVALID")
    # Paris reports the zero hash for the fixture's PoW genesis parent.
    parent = call("eth_getBlockByHash", payload["parentHash"], False)
    check("parent hash", parent["hash"], payload["parentHash"])
    latest = "0x" + "00" * 32 if int(parent["difficulty"], 16) else parent["hash"]
    check("latest valid hash", result["latestValidHash"], latest)
    options = {"tracer": "callTracer"}
    expected = call("debug_traceBlockByHash", valid, options)
    check("canonical trace length", len(expected), len(payload["transactions"]))
    check("rejected trace", call("debug_traceBadBlock", rejected, options), expected)
    check("rejected sibling", call("eth_getBlockByHash", rejected, False), None)
    counts["rejected_blocks"] += 1
    counts["rejected_transactions"] += len(expected)


def replay(command, engine, payloads, fcu, head, chain, state, info, roots=None, rejected=False):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        def call(method, *params):
            return request(proc, dict(jsonrpc="2.0", id=1, method=method, params=params))

        counts = Counter()
        if engine:
            # Genesis is built from genesis.json. Only child payloads go to newPayload.
            check("initial height", call("eth_blockNumber"), "0x0")
            for msg in payloads[1:]:
                result = request(proc, msg)
                check(msg["id"], result["status"], "VALID")
                check(msg["id"], result["latestValidHash"], msg["params"][0]["blockHash"])
                counts[msg["method"]] += 1
                if rejected:
                    check_rejected(call, msg["params"][0], msg["method"], msg["params"][1:], counts)
            result = request(proc, fcu)["payloadStatus"]
            check("forkchoice", result["status"], "VALID")
            check("forkchoice hash", result["latestValidHash"], head["hash"])
            counts[fcu["method"]] += 1
        counts.update(check_chain(call, payloads, head, chain, roots))
        counts.update(check_state(call, state))
        counts.update(check_receipts(call, info))
        proc.stdin.close()
        check("client exit", proc.wait(), 0)
        return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    parser.add_argument("--intermediate-roots", type=Path,
                        help="compare every post-transaction state root with Geth's tracer export")
    parser.add_argument("--trace-rejected", action="store_true",
                        help="submit a bad state root sibling for each Engine payload and compare traces")
    args = parser.parse_args()
    if args.trace_rejected:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    pin = reference_pins()["ethereum/go-ethereum"]

    def load(file):
        return read_blob(args.geth, pin, f"{SOURCE}/{file}", text=False)

    head, payloads, fcu, state, info = (json.loads(load(f + ".json")) for f in
                                       ("headblock", "newpayload", "headfcu", "headstate", "txinfo"))
    check("payloads including genesis", len(payloads), 601)
    check("head state root", head["stateRoot"], "0x" + state["root"])
    chain = load("chain.rlp")
    roots = None
    if args.intermediate_roots:
        roots = json.loads(args.intermediate_roots.read_bytes())
        check("Geth root export blocks", len(roots), len(payloads) - 1)
    report = dict(geth=pin, head=head["hash"], root=head["stateRoot"])
    with tempfile.TemporaryDirectory() as folder:
        genesis = Path(folder) / "genesis.json"
        genesis.write_bytes(load("genesis.json"))
        blocks = Path(folder) / "chain.rlp"
        for mode in ("rlp", "engine"):
            blocks.write_bytes(chain if mode == "rlp" else b"")
            command = [args.client.resolve(), "rpc-fixtures", genesis, blocks]
            report[mode] = replay(command, mode == "engine", payloads, fcu, head, chain, state, info,
                                  roots, args.trace_rejected)
    for category, count in report["rlp"].items():
        check(category, report["engine"][category], count)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
