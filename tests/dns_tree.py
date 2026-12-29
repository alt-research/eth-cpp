"""Offline signed DNS discovery test with an in-memory zone and loopback ETH."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from discovery import wait_for
from engine import ZERO, TO, fc, start

ROOT = Path(__file__).resolve().parents[1]


def helper(folder):
    geth = ROOT / ".cache/refs/go-ethereum"
    sources = list((ROOT / "tools/geth/rlpx").glob("*.go")) + [Path(__file__).with_name("dns_tree_test.go")]
    files = [shutil.copy(source, folder) for source in sources]
    binary = folder / "resolver-test"
    subprocess.run(["go", "test", "-mod=readonly", "-c", "-o", binary, *files], cwd=geth, check=True)
    zone = folder / "zone.json"
    os.environ["ETHCPP_TEST_ZONE"] = str(zone)
    subprocess.run([binary, "-test.v"], check=True, timeout=15)
    return binary, json.loads(zone.read_text())["URL"]


def check(folder):
    binary, url = helper(folder)
    flags = ["--transport", binary, "--discovery-tree", url, "--connections", "2"]
    cmd = [sys.argv[1], "serve", "--data", folder / "bad", "--genesis", ROOT / "tests/genesis.json",
           "--port", "0"]
    for options in (flags + ["--p2p-port", "0"], flags + ["--peers", "ignored"],
                    flags + ["--local-discovery"], flags + ["--discovery-tree", url] * 4,
                    ["--transport", sys.argv[2], "--discovery-tree", "enrtree://bad@nodes.example.invalid"]):
        p = subprocess.run(cmd + options, capture_output=True, timeout=10)
        assert p.returncode != 0 and b"listen" not in p.stdout, p

    with start(folder / "source", extra=["--p2p-port", "0", "--transport", sys.argv[2]]) as maker:
        os.environ["ETHCPP_TEST_PEER"] = maker("admin_nodeInfo")["enode"]
        head = maker("eth_getBlockByNumber", "latest", False)["hash"]
        for n in range(1, 69):
            attrs = dict(timestamp=hex(12 * n), prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[
                             dict(index=hex(n), validatorIndex="0x0", address=TO, amount="0x1")])
            choice = maker("engine_forkchoiceUpdatedV3", fc(head), attrs)
            block = maker("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
            assert maker("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
            head = block["blockHash"]
        maker("engine_forkchoiceUpdatedV3", fc(head), None)
        for mode in ("full", "snap"):
            with start(folder / mode, extra=[*flags, "--sync", mode]) as node:
                if mode == "full":
                    wait_for(lambda: node("net_peerCount") == "0x1")
                selection = node("engine_forkchoiceUpdatedV3", fc(head), None)
                assert selection["payloadStatus"]["status"] == "SYNCING"
                wait_for(lambda: node("eth_getBlockByNumber", "latest", False)["hash"] == head)
                wait_for(lambda: node("net_peerCount") == maker("net_peerCount") == "0x1")
                assert node("eth_getBlockByNumber", "latest", False)["stateRoot"] == block["stateRoot"]
                assert node("eth_getBalance", TO, "latest") == hex(68 * 10**9)
                floor = node("eth_capabilities")["state"]["oldestBlock"]
                assert floor == ("0x0" if mode == "full" else "0x4"), floor



if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        check(Path(tmp))
    print("Signed DNS discovery passed with loopback full and Snap imports")
