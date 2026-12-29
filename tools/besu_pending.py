#!/usr/bin/env python3
"""Check Besu's pending pool predicates with signed Cancun and Prague acceptance inputs."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile

from besu_engine import fixtures, rpc
from geth_chain import check, request
from upstream_vectors import reference_pins


METHOD = "txpool_besuPendingTransactions"


def exercise(client, spec, rows, folder, suite):
    genesis, chain = folder / "genesis.json", folder / "empty.rlp"
    genesis.write_text(json.dumps(spec))
    chain.write_bytes(b"")
    sends = [(name, row) for name, row in rows if row["request"]["method"] == "eth_sendRawTransaction"]
    check(suite + " signed input count", len(sends), 7 if suite == "cancun" else 3)
    with subprocess.Popen([client, "rpc-fixtures", genesis, chain], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as proc:
        def call(method, *params):
            return request(proc, dict(jsonrpc="2.0", id=1, method=method, params=params))

        # Isolate the signed submissions at genesis. The upstream Engine suite
        # interleaves block production, which drains the entries being inspected.
        for name, row in sends:
            check(name, rpc(proc, row["request"]), row["response"])
        expected = [row["response"]["result"] for _, row in sends]
        transactions = call(METHOD)
        check("ordered hashes", [tx["hash"] for tx in transactions], expected)
        for (name, row), tx in zip(sends, transactions):
            [wire] = row["request"]["params"]
            check(name + " pooled bytes", tx["raw"], wire)
            pending = call("eth_getTransactionByHash", tx["hash"])
            key = tx["publicKey"]
            check(name + " public key length", len(key), 130)
            check(name + " sender", "0x" + call("web3_sha3", key)[-40:], tx["from"])
            check(name + " pending fields", tx, dict(pending, raw=wire, publicKey=key))
            if "maxFeePerGas" in tx:
                check(name + " pending gas price", tx["gasPrice"], tx["maxFeePerGas"])

        # Port TxPoolBesuPendingTransactionsTest predicates. Besu generates its
        # own sample pool in Java, so the expected subsets here use our inputs.
        sample = transactions[-1]
        check("limit", call(METHOD, 1), transactions[:1])
        same_sender = [tx for tx in transactions if tx["from"] == sample["from"]]
        for limit in (None, 100):
            check("sender", call(METHOD, limit, {"from": {"eq": sample["from"]}}), same_sender)
        check("limit after filters", call(METHOD, 1, {"nonce": {"eq": sample["nonce"]}}), [sample])
        cheap = [tx for tx in transactions if int(tx["gasPrice"], 16) < 2**32]
        check("gas price range", call(METHOD, None, {"gasPrice": {"lt": "0x100000000"}}), cheap)
        if suite == "prague":
            [dynamic] = cheap
            check("dynamic fee transaction", dynamic["type"], "0x2")
            exact = {"gasPrice": {"eq": dynamic["maxFeePerGas"]}}
            check("fee cap match", call(METHOD, None, exact), [dynamic])
        for args in ([-1], [None, {"from": {"invalid": sample["from"]}}],
                     [None, {"from": {"eq": sample["from"], "lt": sample["from"]}}],
                     [None, {"from": {"lt": sample["from"]}}], [None, {"to": {"lt": sample["to"]}}]):
            got = rpc(proc, dict(jsonrpc="2.0", id=2, method=METHOD, params=args))
            check("invalid parameters", got.get("error", {}).get("code"), -32602)
        check("pool unchanged", [tx["hash"] for tx in call("txpool_besuTransactions")], expected)
        print(f"{suite} matched {len(sends)} submissions, full pooled bytes and pending filters")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--besu", type=Path, default=Path(".cache/refs/besu"))
    args = parser.parse_args()
    pin = reference_pins()["besu-eth/besu"]
    with tempfile.TemporaryDirectory() as directory:
        for suite in ("cancun", "prague"):
            spec, [rows] = fixtures(args.besu, pin, suite)
            exercise(args.client.resolve(), spec, rows, Path(directory), suite)


if __name__ == "__main__":
    main()
