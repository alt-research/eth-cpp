#!/usr/bin/env python3
"""Compare Engine parameter errors with Erigon's pinned engine_test_runner_test.go."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

from besu_engine import rpc
from consensus_vectors import ERIGON, node
from geth_chain import check, request
from upstream_vectors import read_blob, reference_pins


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    args = parser.parse_args()
    pin = reference_pins()[ERIGON]
    path = "execution/tests/testdata/engine/bal_cross_block_ripemd160_state_leak.json"
    test = json.loads(read_blob(args.refs / "erigon", pin, path))["bal_cross_block_ripemd160_state_leak"]
    first, last = [row["params"] for row in test["engineNewPayloads"]]
    malformed = [dict(first[0], blockHash="0xzz"), *first[1:]]
    cases = (("malformed_hash", 5, malformed, -32602),
             ("extra_param", 5, [*first, "0x"], -32602),
             ("wrong_fork", 4, last, -38005))
    results, passed = {}, 0
    for label, version, params, expected in cases:
        with tempfile.TemporaryDirectory() as work, node(args.client.resolve(), Path(work), test) as proc:
            # Erigon appends each altered call to a fresh copy of the valid sequence.
            for i, valid in enumerate((first, last), 1):
                response = request(proc, dict(jsonrpc="2.0", id=i, method="engine_newPayloadV5", params=valid))
                check("original payload", response,
                      dict(status="VALID", latestValidHash=valid[0]["blockHash"], validationError=None))
            method = f"engine_newPayloadV{version}"
            response = rpc(proc, dict(jsonrpc="2.0", id=3, method=method, params=params))
            check("RPC response", (response["jsonrpc"], response["id"]), ("2.0", 3))
            success = response.get("error", {}).get("code") == expected and "result" not in response
            passed += success
            results[label] = dict(expected=expected, matched=success, response=response)
    print(json.dumps(dict(pin=pin, passed=passed, failed=len(cases)-passed, cases=results), indent=2))
    return int(passed != len(cases))


if __name__ == "__main__":
    sys.exit(main())
