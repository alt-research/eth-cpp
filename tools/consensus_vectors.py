#!/usr/bin/env python3
"""Check pinned Nethermind and Erigon fixtures and EthereumJS mainnet envelopes offline."""
import argparse
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from ethrex_vectors import data, require, rlp, transaction
from geth_chain import check, request
from upstream_vectors import read_blob, reference_pins

NET = "NethermindEth/nethermind"
ERIGON = "erigontech/erigon"
JS = "ethereumjs/ethereumjs-monorepo"
SOURCES = {
    "storage": (NET, "src/Nethermind/Ethereum.Blockchain.Block.Test/StorageOnlyAccounts", 12, 16),
    "reorg": (NET, "src/Nethermind/Ethereum.Basic.Test/Fixtures", 1, 1),
    "bal": (ERIGON, "execution/tests/testdata/engine", 2, 2),
}
BLOCKS = {24476000: 273, 24476001: 376, 24476003: 239, 24476004: 279, 24476005: 109, 24476009: 313}


def fixtures(client, folder, files, cases, control=None):
    run = subprocess.run([client, "fixtures", folder, "--jobs", "2"], text=True, capture_output=True)
    result = re.fullmatch(r"(\d+) passed, (\d+) failed, 0 skipped in (\d+) files\n", run.stdout)
    require(result is not None, f"unexpected fixture output: {run.stdout} {run.stderr}")
    passed, failed, count = map(int, result.groups())
    check("fixture counts", (count, passed + failed), (files, cases))
    check("fixture exit", run.returncode, int(bool(failed)))
    if control:
        require(failed == cases and control in run.stderr, f"negative control {control}: {run.stderr}")
    elif run.stderr:
        print(run.stderr, end="", file=sys.stderr)
    return dict(passed=passed, failed=failed)


@contextmanager
def node(client, root, test=None):
    # Standalone post-Merge engines, one per input. Never bind an HTTP port.
    genesis, chain = root / "genesis.json", root / "chain.rlp"
    config = dict(chainId=1, terminalTotalDifficulty=0, shanghaiTime=0, cancunTime=0,
                  pragueTime=0, osakaTime=0, bpo1Time=0, bpo2Time=0)
    if test is None:
        spec = dict(config=config, alloc={}, gasLimit=60000000)
        chain.write_bytes(b"")
    else:
        check("network", (test["network"], int(test["config"]["chainid"], 16)), ("Amsterdam", 1))
        config["amsterdamTime"] = 0
        spec = dict(test["genesisBlockHeader"], config=config, alloc=test["pre"])
        chain.write_bytes(b"".join(data(b["rlp"]) for b in test.get("blocks", [])))
    genesis.write_text(json.dumps(spec))
    with tempfile.TemporaryFile(mode="w+") as log:
        with subprocess.Popen([client, "rpc-fixtures", genesis, chain], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=log, text=True) as proc:
            try:
                yield proc
            finally:
                proc.stdin.close()
                if proc.wait() != 0:
                    log.seek(0)
                    raise RuntimeError(log.read().strip() or f"RPC exit {proc.returncode}")


def erigon(call, rows):
    # Erigon execution/tests/engine_test_runner_test.go. Separate invalid
    # commitments from malformed-RPC parameters and unknown-parent results.
    if len(rows) == 2:
        late = rows[1]["params"]
        check("unknown parent", call("engine_newPayloadV5", *late),
              dict(status="SYNCING", latestValidHash=None, validationError=None))
    for i, row in enumerate(rows):
        args = row["params"]
        body = args[0]
        if i == 1:
            wrong = dict(body, blockAccessList=rows[0]["params"][0]["blockAccessList"])
            check("reused list", call("engine_newPayloadV5", wrong, *args[1:]),
                  dict(status="INVALID", latestValidHash=None, validationError="payload hash mismatch"))
        outcome = call("engine_newPayloadV" + row["newPayloadVersion"], *args)
        if "validationError" in row:
            check("fixture error", row["validationError"], "BlockException.INVALID_BLOCK_ACCESS_LIST")
            check("rejection", (outcome["status"], outcome["latestValidHash"]), ("INVALID", body["parentHash"]))
            require(str(outcome["validationError"]).startswith("block access list computed "), "wrong rejection")
            check("invalid block stored", call("eth_getBlockByHash", body["blockHash"], False), None)
        else:
            check("acceptance", outcome,
                  dict(status="VALID", latestValidHash=body["blockHash"], validationError=None))
            check("raw BAL", call("debug_getRawBlockAccessList", body["blockHash"]), body["blockAccessList"])
            check("transactions", call("debug_getRawTransactions", body["blockHash"]), body["transactions"])


def readback(client, root, target):
    counts = Counter()
    for path in sorted(target.glob("*.json")):
        for name, test in json.loads(path.read_bytes()).items():
            try:
                with node(client, root, test) as proc:
                    def call(method, *args):
                        return request(proc, dict(jsonrpc="2.0", id=1, method=method, params=args))

                    genesis = call("eth_getBlockByNumber", "0x0", False)
                    check("genesis", genesis["hash"], test["genesisBlockHeader"]["hash"])
                    if "engineNewPayloads" in test:
                        erigon(call, test["engineNewPayloads"])
                    else:
                        for block in test["blocks"]:
                            key = block["blockHeader"]["hash"]
                            check("raw RLP", call("debug_getRawBlock", key), block["rlp"])
                        check("tip", call("eth_getBlockByNumber", "latest", False)["hash"], test["lastblockhash"])
                    key = dict(blockHash=test["lastblockhash"])
                    for address, account in test["postState"].items():
                        for field, method in (("balance", "eth_getBalance"), ("nonce", "eth_getTransactionCount")):
                            check(field, call(method, address, key), hex(int(account[field], 16)))
                        check("code", call("eth_getCode", address, key), account["code"])
                        for slot, value in account["storage"].items():
                            actual = call("eth_getStorageAt", address, slot, key)
                            check("storage", actual, f"0x{int(value, 16):064x}")
                counts["passed"] += 1
                counts["accounts"] += len(test["postState"])
                counts["slots"] += sum(len(a["storage"]) for a in test["postState"].values())
            except (RuntimeError, ValueError, BrokenPipeError) as exc:
                print(f"readback {name}: {exc}", file=sys.stderr)
                counts["failed"] += 1
    return dict(passed=counts["passed"], failed=counts["failed"],
                accounts=counts["accounts"], slots=counts["slots"])


def original_suite(client, repo, pin, name, root):
    _, folder, count, cases = SOURCES[name]
    paths = subprocess.check_output(
        ["git", "-C", repo, "ls-tree", "-r", "--name-only", pin, "--", folder],
        env=dict(os.environ, GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1"), text=True)
    files = [p for p in paths.splitlines() if p.endswith(".json")]
    check(name, len(files), count)
    target = root / name
    target.mkdir()
    for i, path in enumerate(files):
        (target / f"{i}.json").write_bytes(read_blob(repo, pin, path, text=False))
    result = fixtures(client, target, count, cases)
    if name == "reorg":
        # Same three changes as Nethermind's EngineReorgHarnessTests.cs.
        source = json.loads((target / "0.json").read_bytes())
        for indexes, value, reason in (
                ((5, "latest"), "a1", "block \"latest\" expected"),
                ((1, "branches", "applied", 0, "latest"), "genesis", "block \"latest\" expected"),
                ((4, "expect", 0, "status"), "VALID", "unexpected newPayload selfparent")):
            changed = deepcopy(source)
            cursor = next(iter(changed.values()))["steps"]
            for key in indexes[:-1]:
                cursor = cursor[key]
            cursor[indexes[-1]] = value
            test = root / "control.json"
            test.write_text(json.dumps(changed))
            fixtures(client, test, 1, 1, reason)
        result["negative_controls"] = 3
    else:
        result["readback"] = readback(client, root, target)
        check("RPC fixture count", result["readback"]["passed"] + result["readback"]["failed"], cases)
    return result


def envelope(tx):
    # Use only the RPC transaction's supplied signature and authorizations.
    kind = int(tx["type"], 16)
    require(tx["chainId"] == "0x1" and tx["to"] is not None, "unexpected chain or creation")
    if kind in (2, 3):
        return transaction(tx)
    if kind == 0:
        values = [int(tx[k], 16) for k in ("nonce", "gasPrice", "gas")]
    else:
        require(kind == 4 and tx["v"] == tx["yParity"], "unexpected transaction type or parity")
        values = [int(tx[k], 16) for k in ("chainId", "nonce", "maxPriorityFeePerGas", "maxFeePerGas", "gas")]
    values.extend([data(tx["to"]), int(tx["value"], 16), data(tx["input"])])
    if kind == 4:
        values.append([[data(e["address"]), list(map(data, e["storageKeys"]))] for e in tx["accessList"]])
        values.append([[int(a["chainId"], 16), data(a["address"]),
                        *(int(a[k], 16) for k in ("nonce", "yParity", "r", "s"))]
                       for a in tx["authorizationList"]])
    values.extend(int(tx[k], 16) for k in ("v", "r", "s"))
    return (bytes([kind]) if kind else b"") + rlp(values)


def intrinsic(tx):
    # EthereumJS packages/tx/src/{params,capabilities/legacy}.ts for Osaka.
    # Its separate EIP-7623 calldata floor is a gas-limit check.
    calldata = data(tx["input"])
    zeros = calldata.count(0)
    tokens = zeros + 4 * (len(calldata) - zeros)
    access = sum(2400 + 1900 * len(row["storageKeys"]) for row in tx.get("accessList", []))
    gas = 21000 + 4 * tokens + access + 25000 * len(tx.get("authorizationList", []))
    require(int(tx["gas"], 16) >= max(gas, 21000 + 10 * tokens), "insufficient gas")
    return hex(gas)


def check_payload(proc, block, encoded, hashes):
    # Hash the saved header with its original trie roots. newPayload then
    # recomputes transaction and withdrawal roots and must get the same hash.
    fields = ("parentHash sha3Uncles miner stateRoot transactionsRoot receiptsRoot logsBloom difficulty "
              "number gasLimit gasUsed timestamp extraData mixHash nonce baseFeePerGas withdrawalsRoot "
              "blobGasUsed excessBlobGas parentBeaconBlockRoot requestsHash").split()
    quantities = {"difficulty", "number", "gasLimit", "gasUsed", "timestamp", "baseFeePerGas",
                  "blobGasUsed", "excessBlobGas"}
    header = [int(block[k], 16) if k in quantities else data(block[k]) for k in fields]
    msg = dict(jsonrpc="2.0", id=1, method="web3_sha3", params=["0x" + rlp(header).hex()])
    check("header hash", request(proc, msg), block["hash"])
    # None of these blocks has execution requests. There is no local parent.
    check("requests", block["requestsHash"], "0x" + hashlib.sha256(b"").hexdigest())
    check("blob gas", int(block["blobGasUsed"], 16), len(hashes) * 131072)
    payload = {k: block[k] for k in (
        "parentHash", "stateRoot", "receiptsRoot", "logsBloom", "gasLimit", "gasUsed", "timestamp",
        "extraData", "baseFeePerGas", "withdrawals", "blobGasUsed", "excessBlobGas")}
    payload.update(blockHash=block["hash"], blockNumber=block["number"], prevRandao=block["mixHash"],
                   feeRecipient=block["miner"], transactions=encoded)

    def send(body, expected):
        args = [body, expected, block["parentBeaconBlockRoot"], []]
        return request(proc, dict(jsonrpc="2.0", id=1, method="engine_newPayloadV4", params=args))

    def reject(body, expected, why):
        check(why, send(body, expected), dict(status="INVALID", latestValidHash=None, validationError=why))

    reject(dict(payload, transactions=encoded[::-1]), hashes, "payload hash mismatch")
    if hashes:
        reject(payload, hashes[1:], "blob versioned hashes")
    check(block["hash"], send(payload, hashes), dict(status="SYNCING", latestValidHash=None, validationError=None))


def mainnet(client, repo, pin, root):
    target = root / "transactions"
    target.mkdir()
    kinds, bodies = Counter(), Counter()
    seen = set()
    with node(client, root) as proc:
        for height, count in BLOCKS.items():
            block = json.loads(read_blob(repo, pin, f"packages/vm/examples/data/block{height}.json"))
            check("height", block["number"], hex(height))
            check("transactions", len(block["transactions"]), count)
            rows, encoded, hashes = {}, [], []
            for i, tx in enumerate(block["transactions"]):
                check("block", (tx["blockHash"], tx["blockNumber"], tx["transactionIndex"]),
                      (block["hash"], block["number"], hex(i)))
                seen.add(tx["hash"])
                kinds[tx["type"]] += 1
                hashes.extend(tx.get("blobVersionedHashes", []))
                raw = "0x" + envelope(tx).hex()
                encoded.append(raw)
                result = dict(hash=tx["hash"], sender=tx["from"], intrinsicGas=intrinsic(tx))
                rows[f"{height}/{i}"] = dict(txbytes=raw, result=dict(Osaka=result))
            (target / f"{height}.json").write_text(json.dumps(rows))
            try:
                check_payload(proc, block, encoded, hashes)
            except ValueError as exc:
                print(f"block {height}: {exc}", file=sys.stderr)
                bodies["failed"] += 1
            else:
                bodies["passed"] += 1
                bodies["negative_controls"] += 1 + bool(hashes)
    check("distinct signed transactions", len(seen), sum(BLOCKS.values()))
    check("transaction types", kinds, {"0x0": 292, "0x2": 1285, "0x3": 7, "0x4": 5})
    result = fixtures(client, target, len(BLOCKS), len(seen))
    control = root / "control.json"
    sample = next(iter(rows.values()))
    for key, reason in (("hash", "transaction hash"), ("sender", "sender"), ("intrinsicGas", "intrinsic gas")):
        altered = deepcopy(sample)
        fields = altered["result"]["Osaka"]
        value = fields[key]
        fields[key] = "0x" + format(int(value, 16) ^ 1, f"0{len(value)-2}x")
        control.write_text(json.dumps({"control": altered}))
        fixtures(client, control, 1, 1, reason)
    result.update(types=kinds, negative_controls=3,
                  payload_checks=dict(passed=bodies["passed"], failed=bodies["failed"],
                                      negative_controls=bodies["negative_controls"]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    parser.add_argument("--suite", choices=(*SOURCES, "mainnet"), action="append")
    args = parser.parse_args()
    pins, results = reference_pins(), {}
    with tempfile.TemporaryDirectory() as work:
        for name in dict.fromkeys(args.suite or [*SOURCES, "mainnet"]):
            slug = JS if name == "mainnet" else SOURCES[name][0]
            repo, client = args.refs / slug.split("/")[1], args.client.resolve()
            result = (mainnet(client, repo, pins[slug], Path(work)) if name == "mainnet"
                      else original_suite(client, repo, pins[slug], name, Path(work)))
            results[name] = dict(pin=pins[slug], **result)
    print(json.dumps(results, indent=2))
    return int(any(r["failed"] or r.get("payload_checks", {}).get("failed")
                   or r.get("readback", {}).get("failed")
                   for r in results.values()))


if __name__ == "__main__":
    sys.exit(main())
