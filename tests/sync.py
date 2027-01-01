"""Exercise Engine-driven Orbit peer recovery, offline replay and bad input."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import tempfile
import time

from engine import start, TO, ZERO

GENESIS = "0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6"
HEAD = "0x99e819e38d977c84549f1b1648c29207bd7b6b68efd1e52386158e4ca3d0ce92"
PARENT = "0x9e6ae6d73961fc64022fe75497f2a21e1bd375c356a6a39ff04d566caf5fb35c"


def check_snap(root, args, genesis, network, source):
    """Compare a Snap/2 replica against the full execution of these same blocks."""
    choice = dict(headBlockHash=HEAD, safeBlockHash=PARENT, finalizedBlockHash=GENESIS)
    pivot = 201 - 64
    with start(root, args.client, genesis, [*network, "--sync", "snap"]) as replica:
        result = replica("engine_forkchoiceUpdatedV5", choice, None)
        assert result["payloadStatus"]["status"] == "SYNCING", result
        until = time.monotonic() + 120
        while replica("eth_blockNumber") != hex(201):
            assert time.monotonic() < until, "timed out importing Orbit snapshot"
            time.sleep(0.2)
        bounds = replica("eth_capabilities")
        assert bounds["state"]["oldestBlock"] == hex(pivot), bounds
        assert bounds["receipts"]["oldestBlock"] == hex(pivot + 1), bounds
        for n in range(pivot - 31, pivot + 1):
            assert replica("debug_getRawBlockAccessList", hex(n)) == source("debug_getRawBlockAccessList", hex(n))
        assert replica("eth_getBlockByNumber", "safe", False)["hash"] == PARENT
        assert replica("eth_getBlockByNumber", "latest", False)["hash"] == HEAD
        assert replica("eth_syncing") is False
    with start(root, args.client, genesis, ["--orbit"]) as replica:
        for tag in (hex(pivot), "latest"):
            header = source("eth_getBlockByNumber", tag, False)
            assert replica("eth_getBlockByNumber", tag, False) == header
            proof = ("eth_getProof", header["miner"], [], tag)
            assert replica(*proof) == source(*proof)
        for tag in (hex(pivot + 1), "latest"):
            assert replica("eth_getBlockReceipts", tag) == source("eth_getBlockReceipts", tag)
    print("Orbit Snap/2 matched full execution at pivot 137 and head 201, including all 32 access lists")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--genesis", type=Path, default=Path(".cache/orbit/genesis-spec.json"))
    peers = p.add_mutually_exclusive_group(required=True)
    peers.add_argument("--peers", type=Path)
    peers.add_argument("--cache", type=Path, help="seed a local RLPx peer from hash-named RLP blocks")
    p.add_argument("--transport", type=Path, default=Path("build/eth-rlpx"))
    p.add_argument("--native", action="store_true", help="test a BOGOTA=OFF build")
    p.add_argument("--snap", action="store_true", help="compare a Snap/2 replica with the full --cache source")
    args = p.parse_args()
    if args.snap and not args.cache:
        p.error("--snap requires --cache for an independent full-execution comparison")
    genesis = json.loads(args.genesis.read_bytes())
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as nodes:
        root = Path(tmp)
        if args.native:
            disabled = subprocess.run(
                [args.client, "serve", "--orbit", "--genesis", args.genesis, "--port", "0",
                 "--data", root / "disabled"], env=dict(os.environ, ETHCPP_NATIVE_BOGOTA="0"),
                capture_output=True, text=True, timeout=5)
            assert disabled.returncode == 2 and "ETHCPP_NATIVE_BOGOTA=1" in disabled.stderr, disabled
            os.environ["ETHCPP_NATIVE_BOGOTA"] = "1"
        if args.cache:
            assert args.cache.is_dir(), args.cache
            # Only the source sees the cache. The fresh replica must retrieve
            # all 201 headers and bodies over the actual loopback RLPx session.
            source = root / "source"
            source.mkdir()
            subprocess.run([args.client, "sync", "--genesis", args.genesis, "--cache", args.cache,
                            "--db", source / "chain.sqlite", "--hash", HEAD, "--height", "201"],
                           check=True, stdout=subprocess.DEVNULL)
            # A named server and a replica using the original --orbit alias
            # must negotiate the same chain and fork over RLPx.
            opts = ["--devnet", "orb-devnet-1", "--p2p-port", "0", "--transport", args.transport]
            peer = nodes.enter_context(start(source, args.client, genesis, opts))
            assert peer("eth_getBlockByNumber", "latest", False)["hash"] == HEAD
            args.peers = root / "loopback.txt"
            args.peers.write_text(peer("admin_nodeInfo")["enode"] + "\n")
        network = ["--orbit", "--peers", args.peers, "--transport", args.transport]
        if args.snap:
            check_snap(root, args, genesis, network, peer)
            return
        with start(root, args.client, genesis, network) as call:
            assert call("eth_blockNumber") == "0x0"
            fc = dict(headBlockHash=HEAD, safeBlockHash=PARENT, finalizedBlockHash=GENESIS)
            result = call("engine_forkchoiceUpdatedV5", fc, None)
            assert result["payloadStatus"]["status"] == "SYNCING"
            until = time.monotonic() + 120
            while call("eth_blockNumber") != "0xc9":
                assert time.monotonic() < until, "timed out on ancestor retrieval"
                time.sleep(0.2)
            assert call("eth_getBlockByNumber", "safe", False)["hash"] == PARENT
            top = call("eth_getBlockByNumber", "latest", False)
            assert top["hash"] == HEAD
            assert call("eth_syncing") is False
            identity = {"to": "0x" + "00" * 19 + "04", "data": "0xabcd"}
            assert call("eth_call", identity, "latest") == "0xabcd"
            estimate = call("eth_estimateGas", identity, "latest")
            assert 12000 < int(estimate, 16) < 21000, estimate
            assert call("eth_call", dict(identity, gas=estimate)) == "0xabcd"
            assert call("eth_createAccessList", identity, "latest") == dict(accessList=[], gasUsed=estimate)
            if args.native:
                # The native recorder captures accesses to cold accounts,
                # including a BALANCE read without a corresponding storage key.
                target, other = "0x" + "66" * 20, "0x" + "77" * 20
                code = "0x73" + other[2:] + "315f5260205ff3"
                access = call("eth_createAccessList", {"to": target}, "latest", {target: {"code": code}})
                assert access["accessList"] == [dict(address=other, storageKeys=[])], access
                opts = {"tracer": "callTracer"}
                traced = call("debug_traceCall", identity, "latest", opts)
                assert traced["output"] == identity["data"] and traced["gasUsed"] == estimate
                block = call("eth_getBlockByNumber", "0x1", False)
                traces = call("debug_traceBlockByNumber", "0x1", opts)
                assert traces == call("debug_traceBlockByHash", block["hash"], opts)
                assert [row["txHash"] for row in traces] == block["transactions"]
                if traces:
                    tx = block["transactions"][-1]
                    assert traces[-1]["result"] == call("debug_traceTransaction", tx, opts)
                simulated, = call("eth_simulateV1", {"blockStateCalls": [{"calls": [identity]}]},
                                  "latest")
                assert simulated["parentHash"] == HEAD
                assert simulated["calls"][0]["returnData"] == identity["data"]
            receipts = call("eth_getBlockReceipts", "latest")
            assert len(receipts) == len(top["transactions"]) > 0
            # The two-dimensional block gas total differs from cumulative
            # receipt gas. These values were cross-checked against the EL RPC.
            assert top["gasUsed"] == "0x110e898"
            assert receipts[-1]["transactionHash"] == "0x1f9fa6baded4c61298fdbe3c1bdcaff98d5a7a1eab9b21e00ffeee861f3dcbd5"
            assert receipts[-1]["cumulativeGasUsed"] == "0x1350c76"
            assert receipts[-1]["gasUsed"] == "0xa333"
            call("eth_sendRawTransaction", "0x06c0", error=-32602)
            attrs = dict(timestamp=hex(int(top["timestamp"], 16) + 12), prevRandao=ZERO,
                         suggestedFeeRecipient=TO, withdrawals=[], parentBeaconBlockRoot=ZERO,
                         slotNumber=hex(int(top["slotNumber"], 16) + 1), targetGasLimit=top["gasLimit"],
                         inclusionListTransactions=[])
            candidate = call("engine_forkchoiceUpdatedV5", fc, attrs)
            proposal = call("engine_getPayloadV6", candidate["payloadId"])
            payload = proposal["executionPayload"]
            assert payload["parentHash"] == HEAD and payload["transactions"] == []
            inputs = [[], ZERO, proposal["executionRequests"], []]
            invalid = dict(payload, stateRoot=ZERO)
            assert call("engine_newPayloadV6", invalid, *inputs)["status"] == "INVALID"
            reply = call("engine_newPayloadV6", payload, *inputs)
            assert reply["status"] == "VALID" and reply["inclusionListSatisfied"] is True, reply
            assert call("eth_blockNumber") == "0xc9"  # No new forkchoice yet.
            assert call("engine_forkchoiceUpdatedV5", fc, None)["payloadStatus"]["status"] == "VALID"
        # Orbit 2 has the same chain ID. Reject reopening this verified Orbit 1
        # database under its name, then confirm the original head is intact.
        wrong = subprocess.run([args.client, "serve", "--devnet", "orb-devnet-2",
                                "--genesis", args.genesis, "--data", root, "--port", "0"],
                               capture_output=True, text=True, timeout=10)
        assert wrong.returncode == 2 and "wrong genesis" in wrong.stderr, wrong
        with start(root, args.client, genesis, ["--orbit"]) as call:
            assert call("eth_getBlockByNumber", "latest", False)["hash"] == HEAD
            assert call("eth_getBlockByNumber", "earliest", False)["hash"] == GENESIS
        cache = root / "blocks"
        assert len(list(cache.glob("*.rlp"))) == 201
        base = [args.client, "sync", "--genesis", args.genesis, "--cache", cache,
                "--db", root / "other.sqlite", "--hash", HEAD]
        def run(n):
            return subprocess.run([*base, "--height", str(n)], capture_output=True, text=True)
        assert run(202).returncode != 0
        f = cache / (HEAD + ".rlp")
        raw = f.read_bytes()
        f.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        bad = run(201)
        assert bad.returncode != 0 and "block 201" in bad.stderr, bad.stderr
        assert [int(s.split()[0]) for s in bad.stdout.splitlines()] == list(range(1, 193))
        f.write_bytes(raw)
        result = run(201)
        assert result.returncode == 0, result.stderr
        assert [int(s.split()[0]) for s in result.stdout.splitlines()] == list(range(193, 202))
        # A crash can leave a partially written WAL. Reopening must yield a
        # whole number of groups and resume at the exact next block.
        interrupted = [*base, "--height", "201", "--commit-interval", "16"]
        crash_db = root / "interrupted.sqlite"
        interrupted[interrupted.index("--db") + 1] = crash_db
        with subprocess.Popen(interrupted, stdout=subprocess.PIPE, text=True) as child:
            assert child.stdout.readline().startswith("1 ")
            child.kill()
            child.wait()
        completed = subprocess.check_output(interrupted, text=True)
        rows = [int(s.split()[0]) for s in completed.splitlines()]
        assert rows and rows[0] > 1 and (rows[0] - 1) % 16 == 0
        assert rows == list(range(rows[0], 202))
        again = run(201)
        assert again.returncode == 0 and "executed 0 blocks" in again.stderr
        args_audit = [args.client, "audit", root / "other.sqlite", args.genesis]
        report = json.loads(subprocess.check_output(args_audit))
        assert report["latest"]["hash"] == HEAD and report["blocksAfterGenesis"] == 201
        # Concatenated binary transaction hashes from the independent Orbit RPC captures.
        assert report["transactions"] == 21159
        assert report["sha256OfOrderedTransactionHashes"] == (
            "0x870b53f94db3a2e50c1b5e274c805007b4c1e8fdd9da8e9f666e21d95e9ab75e")
        assert report == json.loads(subprocess.check_output([args.client, "audit", crash_db, args.genesis]))
        audit = subprocess.run([*args_audit, "--rows"], check=True, capture_output=True, text=True)
        assert json.loads(audit.stderr) == report
        assert audit.stdout == bad.stdout + result.stdout
        for jobs in (1, 3, 8):
            again = subprocess.run([*args_audit, "--rows", "--jobs", str(jobs)],
                                   check=True, capture_output=True, text=True)
            assert (again.stdout, again.stderr) == (audit.stdout, audit.stderr)
        for flags in (["--unknown"], ["--jobs"], ["--jobs", "0"], ["--jobs", "65"],
                      ["--jobs", "3x"], ["--jobs", "2", "--jobs", "2"], ["--rows", "--rows"]):
            assert subprocess.run([*args_audit, *flags], capture_output=True).returncode != 0
        with sqlite3.connect(root / "other.sqlite") as db:
            db.execute("UPDATE kv SET v=? WHERE k=?", (b"\xc0", b"r" + bytes.fromhex(HEAD[2:])))
        db.close()
        bad = subprocess.run(args_audit, capture_output=True, text=True)
        assert bad.returncode != 0 and "stored receipts" in bad.stderr
        # Failure in the final, partially filled worker batch must propagate.
        corrupt = subprocess.run([*args_audit, "--jobs", "3", "--rows"],
                                 capture_output=True, text=True)
        assert corrupt.returncode != 0 and "stored receipts" in corrupt.stderr
        assert audit.stdout.startswith(corrupt.stdout) and len(corrupt.stdout) < len(audit.stdout)
        assert "sha256OfOrderedTransactionHashes" not in corrupt.stderr
        print("Engine peer recovery, payload round trip, safe head, restart, corrupt data and resume passed")


if __name__ == "__main__":
    main()
