#!/usr/bin/env python3
"""Compare traceChain WebSocket streams with a pinned, offline Geth test chain."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.dont_write_bytecode = True
from geth_offline import add_geth_args, isolated_geth

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from engine import SENDER, start
from rpc_extra import websocket


def compare(client, folder, runner, env, raw_blocks):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = sock.getsockname()
    port = str(address[1])
    extra = ("--rpc-port", port, "--rpc-trace")
    with start(folder, client, extra=(*extra, "--testing")) as rpc:
        tests = "TraceChain|EthCppTraceChain"
        if raw_blocks:
            tests += "|TraceBlock|TraceBlockWithBasefee"
        runtime = dict(env, ETHCPP_TRACE_PORT=port, ETHCPP_TRACE_RAW_BLOCKS=str(int(raw_blocks)))
        subprocess.run([runner, "-test.v", "-test.timeout=60s", f"-test.run=^Test({tests})$"],
                       check=True, cwd=folder, env=runtime, timeout=90)
        if rpc("eth_getTransactionCount", SENDER, "latest") != hex(1276):
            raise RuntimeError("wrong sender nonce after replay")
        # Geth's Unsubscribe hides the server's return value. Check it on
        # the wire, then close the socket through the normal handshake.
        with websocket(address) as ws:
            sub = ws("debug_subscribe", "traceChain", "0x34", "latest")["result"]
            last = ws()
            head = rpc("eth_getBlockByNumber", "latest", False)
            result = dict(block="0x35", hash=head["hash"], traces=[])
            if last != dict(jsonrpc="2.0", method="debug_subscription",
                            params=dict(subscription=sub, result=result)):
                raise RuntimeError(f"unexpected end notification {last}")
            if ws("debug_unsubscribe", sub).get("result") is not True:
                raise RuntimeError("unsubscribe failed")
            if ws("debug_unsubscribe", sub).get("error", {}).get("code") != -32000:
                raise RuntimeError("subscription still present")
    # An accepted subscription with too small a budget must terminate
    # explicitly, without a partial result or a successful end marker.
    with patch.dict(os.environ, ETHCPP_TRACE_BYTES="64"), start(folder, client, extra=extra), \
            websocket(address, close_reason="trace exceeds response budget") as ws:
        if "result" not in ws("debug_subscribe", "traceChain", "0x0", "latest"):
            raise RuntimeError("subscription refused before replay")
    print(f"{client} passed Geth traceChain, unsubscribe and close checks")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path, nargs="+", help="one or more eth-cpp executables")
    parser.add_argument("--raw-blocks", action="store_true",
                        help="also compare debug_traceBlock replay of all 53 RLP blocks")
    add_geth_args(parser)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        source, env = isolated_geth(args.geth.resolve(), work, args.modcache.resolve(), args.build_cache)
        overlay, runner = work / "overlay.json", work / "tracers.test"
        target = source / "eth/tracers/ethcpp_trace_chain_test.go"
        test = ROOT / "tools/geth/tracechain/chain_test.go"
        overlay.write_text(json.dumps({"Replace": {str(target): str(test)}}))
        subprocess.run(["go", "test", "-c", "-overlay", overlay, "-o", runner, "./eth/tracers"],
                       check=True, cwd=source, env=env, timeout=300)
        for i, client in enumerate(args.client):
            compare(client.resolve(), work / f"client-{i}", runner, env, args.raw_blocks)


if __name__ == "__main__":
    main()
