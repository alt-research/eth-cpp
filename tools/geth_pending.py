#!/usr/bin/env python3
"""Compare pending filters and WebSocket subscriptions to Geth's actual pool feed."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from upstream_vectors import reference_pins

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from engine import TO, ZERO, fc, start
from rpc_extra import websocket


def reference(repo, work):
    pin = reference_pins()["ethereum/go-ethereum"]
    current = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    if current != pin or subprocess.check_output(["git", "status", "--porcelain"], cwd=repo):
        raise ValueError(f"need clean Geth checkout at {pin}")
    package = "core/txpool/legacypool"
    source = ROOT / "tools/geth/pending/events_test.go"
    overlay, output = work / "overlay.json", work / "feed.jsonl"
    overlay.write_text(json.dumps({"Replace": {str(repo / package / "ethcpp_test.go"): str(source)}}))
    tests = ("EthCppPending|PendingTxFilter|PendingTxFilterFullTx|Queue|Queue2|"
             "Replacement|ReplacementDynamicFee|ReorgResetWithDirtyAccount")
    subprocess.run(["go", "test", "-mod=readonly", "-count=1", "-overlay", overlay,
                    "-run", f"^Test({tests})$", "./" + package, "./eth/filters"],
                   cwd=repo, check=True, env=dict(os.environ, ETHCPP_PENDING_OUT=str(output)))
    return [json.loads(line) for line in output.read_text().splitlines()]


def compare(client, work, steps):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = sock.getsockname()
    with start(work / "chain", client, extra=("--rpc-port", str(address[1]), "--testing")) as rpc, \
            websocket(address) as ws:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        filters = [rpc("eth_newPendingTransactionFilter", flag) for flag in (None, True)]
        subs = [ws("eth_subscribe", "newPendingTransactions", flag)["result"] for flag in (False, True)]
        for i, step in enumerate(steps):
            if step["action"] == "mine":
                rpc("testing_commitBlockV1", attrs, [step["raw"]])
            elif step["action"] == "rollback":
                result = rpc("engine_forkchoiceUpdatedV3", fc(origin), None)
                assert result["payloadStatus"]["status"] == "VALID", result
            elif step["rejected"]:
                rpc("eth_sendRawTransaction", step["raw"], error=-32000)
            else:
                assert rpc("eth_sendRawTransaction", step["raw"]) == step["hash"]
            assert rpc("txpool_status") == {k: hex(step[k]) for k in ("pending", "queued")}, i
            rows = step["notifications"]
            for expected, fid, sub in zip(([tx["hash"] for tx in rows], rows), filters, subs):
                actual = rpc("eth_getFilterChanges", fid)
                assert actual == expected, (i, actual, expected)
                for item in expected:
                    event = ws()
                    assert event == dict(jsonrpc="2.0", method="eth_subscription",
                                         params=dict(subscription=sub, result=item)), (i, event, item)
        for sub in subs:
            assert ws("eth_unsubscribe", sub)["result"] is True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        steps = reference(args.geth.resolve(), Path(tmp))
        assert len(steps) == 12 and any(s["rejected"] for s in steps)
        compare(args.client.resolve(), Path(tmp), steps)
    total = sum(len(s["notifications"]) for s in steps)
    print(f"{len(steps)} pool and head changes, {total} pending events matched Geth in hash and full HTTP/WS modes")


if __name__ == "__main__":
    main()
