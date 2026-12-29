#!/usr/bin/env python3
"""Replay Besu's decoded and raw block access list RPC fixtures offline."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from besu_engine import rpc
from besu_tests import diff
from geth_chain import check, request
from upstream_vectors import read_blob, reference_pins

BASE = "ethereum/api/src/test/resources/org/hyperledger/besu/ethereum/api/jsonrpc"
HIVE = "testutil/src/main/resources/hive"


def inputs(repo, pin, before):
    # Follow BlockAccessList[PreAmsterdam]JsonRpcHttpBySpecTest. The Bonsai
    # default setup uses BlockTestUtil.supplyHiveTestChainResources().
    if before:
        genesis = json.loads(read_blob(repo, pin, f"{HIVE}/testGenesis.json"))
        blocks = read_blob(repo, pin, f"{HIVE}/testBlockchain.blocks", text=False)
        # Besu's config omits the Merge height. The London block is the first
        # PoS header and already includes the Shanghai withdrawals root.
        genesis["config"]["mergeNetsplitBlock"] = genesis["config"]["londonBlock"]
    else:
        base = f"{BASE}/testing_buildBlockV1/chain-data"
        genesis = json.loads(read_blob(repo, pin, f"{base}/genesis.json"))
        blocks = read_blob(repo, pin, f"{base}/blocks.bin", text=False)
        genesis["config"].setdefault("osakaTime", 0)
        genesis["config"]["testPreSlotHeaders"] = True
    rows = {}
    for namespace, count in zip(("eth", "debug"), (3, 2) if before else (9, 8)):
        path = f"{BASE}/{namespace}/block-access-list" + ("-pre-amsterdam" if before else "")
        files = subprocess.check_output(
            ["git", "-C", repo, "ls-tree", "-r", "--name-only", pin, "--", path],
            env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL=""), text=True)
        paths = [line for line in files.splitlines() if line.endswith(".json")]
        check(path, len(paths), count)
        for name in paths:
            rows[Path(name).name] = json.loads(read_blob(repo, pin, name))
    check("cases", len(rows), 5 if before else 17)
    return genesis, blocks, rows


def compare(proc, before, original, rows):
    def call(method, *args):
        return request(proc, dict(jsonrpc="2.0", id=0, method=method, params=args))

    tip = 34 if before else 10
    check("height", call("eth_blockNumber"), hex(tip))
    # The Hive stream starts at genesis, the Amsterdam stream at block 1.
    raw = b"".join(bytes.fromhex(call("debug_getRawBlock", hex(i))[2:])
                   for i in range(0 if before else 1, tip + 1))
    check("RLP stream", raw, original)
    if not before:
        for i in range(tip + 1):
            header = call("eth_getBlockByNumber", hex(i), False)
            encoded = call("debug_getRawBlockAccessList", header["hash"])
            check(f"BAL commitment {i}", call("web3_sha3", encoded), header["blockAccessListHash"])

    failures = []
    for name, row in rows.items():
        actual, expected = rpc(proc, row["request"]), row["response"]
        # Keep even error wording and JSON type differences visible.
        if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
            print(name, diff(actual, expected) or "JSON types differ", file=sys.stderr)
            failures.append(name)
    return dict(passed=len(rows)-len(failures), failed=len(failures), differences=failures,
                raw_blocks=tip + int(before), bal_commitments=0 if before else tip + 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--besu", type=Path, default=Path(".cache/refs/besu"))
    args = parser.parse_args()
    pin = reference_pins()["besu-eth/besu"]
    suites = {}
    with tempfile.TemporaryDirectory() as work:
        spec, chain = Path(work) / "genesis.json", Path(work) / "chain.rlp"
        for before in (True, False):
            genesis, raw, rows = inputs(args.besu, pin, before)
            spec.write_text(json.dumps(genesis))
            chain.write_bytes(raw)
            with subprocess.Popen([args.client.resolve(), "rpc-fixtures", spec, chain],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
                suites["pre_amsterdam" if before else "amsterdam"] = compare(proc, before, raw, rows)
                proc.stdin.close()
                check("client exit", proc.wait(), 0)
    passed, failed = (sum(s[k] for s in suites.values()) for k in ("passed", "failed"))
    print(json.dumps(dict(pin=pin, passed=passed, failed=failed, suites=suites), indent=2))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
