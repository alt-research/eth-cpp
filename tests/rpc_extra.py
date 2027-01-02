"""Offline regression tests for polling, wallet helpers and execution witnesses."""
import base64
import http.client
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path

from engine import (HASH_CONTRACT, LOG_CALLS, LOG_CONTRACT, RAW, SENDER, TO, ZERO,
                    extended_genesis, fc, start)
from inclusion import genesis as fork_genesis
from prune import head as set_head, proposal, submit
from wallet import AUTH, DEV_FILE, LEGACY


def public_devnets(directory):
    directory.mkdir()
    spec = directory / "genesis.json"
    data = directory / "node"
    genesis = fork_genesis()
    genesis["config"].update(chainId=708091751, bogotaTime=0,
                             depositContractAddress="0x00000000219ab540356cbb839cbe05303d7705fa")
    spec.write_text(json.dumps(genesis))

    def reject(message, *flags):
        result = subprocess.run([sys.argv[1], "serve", "--genesis", spec, "--data", data,
                                 "--port", "0", *flags], env=dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"),
                                capture_output=True, text=True, timeout=5)
        assert result.returncode == 2 and message in result.stderr, result
        assert not (data / "jwt.hex").exists()

    orbit = ("--devnet", "orb-devnet-2")
    hegota = ("--devnet", "hegota-devnet-1")
    reject("missing --devnet name", "--devnet")
    reject("missing --devnet name", "--devnet", "")
    reject("choose only one", "--orbit", *orbit)
    reject("choose only one", *orbit, "--orbit")
    reject("choose only one", *orbit, *hegota)
    reject("public devnet conflicts", *orbit, "--mainnet-archive")
    reject("public devnet conflicts", "--testing", "--fixture-chain", spec, *hegota)
    reject("unknown public devnet", "--devnet", "orb-devnet-99")
    reject("unexpected devnet chain ID", *hegota)
    # Matching chain IDs and schedules must never admit a different allocation.
    reject("wrong genesis", "--orbit")
    reject("wrong genesis", "--devnet", "orb-devnet-1")
    reject("wrong genesis", *orbit)
    genesis["config"].update(chainId=702633016, bogotaTime=1798564140)
    spec.write_text(json.dumps(genesis))
    reject("wrong genesis", *hegota)
    genesis["config"]["hegotaTime"] = genesis["config"].pop("bogotaTime")
    spec.write_text(json.dumps(genesis))
    reject("wrong genesis", *hegota)
    genesis["config"]["hegotaTime"] += 1
    spec.write_text(json.dumps(genesis))
    reject("unexpected devnet chain ID or Bogota activation", *hegota)
    with closing(sqlite3.connect(data / "chain.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM kv").fetchone() == (0,)


def listener_ports(directory):
    # Even when another listener allows port sharing, the two RPC servers
    # must never join it. Each process needs an independent data directory.
    def rejected(name, *ports):
        result = subprocess.run([sys.argv[1], "serve", "--genesis", Path(__file__).with_name("genesis.json"),
                                 "--data", directory / name, *ports],
                                capture_output=True, timeout=5, text=True)
        assert result.returncode and "port unavailable" in result.stderr, result
        assert "listening" not in result.stdout, result

    with socket.socket() as listener:
        if hasattr(socket, "SO_REUSEPORT"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = str(listener.getsockname()[1])
        rejected("engine", "--port", port)
        rejected("public", "--port", "0", "--rpc-port", port)
    rejected("duplicate", "--port", port, "--rpc-port", port)

    # Repeated restarts may reuse a fixed public port. The Engine listener
    # must still get a separate ephemeral port and serve admin requests.
    for _ in range(3):
        with start(directory / "restart", extra=("--rpc-port", port)) as rpc:
            assert rpc("admin_pruneStatus")["mode"] == "archive"


def fill_fields(directory):
    directory.mkdir()
    genesis = extended_genesis()
    genesis["config"]["pragueTime"] = 0
    method = "eth_fillTransaction"
    with start(directory, genesis=genesis, keep_alive=True) as rpc:
        # execution-apis allows mixed-case addresses and a one- or two-digit
        # byte for the type, while quantities must use minimal lowercase hex.
        target = "0x" + "aB" * 20
        tx = {"from": SENDER, "to": target, "nonce": "0x0", "gas": "0x186a0", "input": "0xa0"}
        expected = rpc(method, dict(tx, type="0x2"))
        assert expected["tx"]["to"] == target.lower()
        assert rpc(method, dict(tx, type="0x02", data=tx["input"])) == expected
        assert rpc(method, dict(tx, to=None))["tx"]["to"] is None
        for field in ("gas", "value", "nonce", "gasPrice", "maxFeePerGas", "maxPriorityFeePerGas"):
            for bad in (1, "1", "0x01", "0xA"):
                rpc(method, dict(tx, **{field: bad}), error=-32602)
        for bad in ({"type": "0x002"}, {"chainId": 31337}, {"from": SENDER[2:]},
                    {"to": TO[2:]}, {"input": "a0"}, {"input": "0xAB"}):
            rpc(method, dict(tx, **bad), error=-32602)

        entry = dict(address=target, storageKeys=[ZERO])
        assert rpc(method, dict(tx, accessList=[entry]))["tx"]["accessList"] == [
            dict(entry, address=target.lower())]
        for change in (dict(extra=1), dict(address=TO[2:]), dict(storageKeys=[ZERO[2:]]),
                       dict(storageKeys=["0x" + "AB" * 32])):
            rpc(method, dict(tx, accessList=[dict(entry, **change)]), error=-32602)
        blob = dict(tx, blobVersionedHashes=["0x01" + "ab" * 31])
        rpc(method, dict(blob, maxFeePerBlobGas="0x01"), error=-32602)
        rpc(method, dict(tx, blobVersionedHashes=["0x01" + "AB" * 31]), error=-32602)
        auth = rpc(method, dict(tx, authorizationList=[AUTH]))
        assert rpc(method, dict(tx, authorizationList=[dict(AUTH, yParity="0x00")])) == auth
        for change in (dict(nonce=0), dict(yParity="0x000"), dict(r="0x00"), dict(address=TO[2:])):
            rpc(method, dict(tx, authorizationList=[dict(AUTH, **change)]), error=-32602)
    print("Unsigned transaction field encodings, aliases and nested lists passed")


def call_fields(directory):
    directory.mkdir()
    g = extended_genesis()
    g["config"]["pragueTime"] = 0
    target = "0x" + "aB" * 20
    tx = {"from": SENDER, "to": target, "gas": "0x186a0", "input": "0xa0"}
    entry = dict(address=target, storageKeys=[ZERO])
    invalid = [{"type": "0x002"}, {"type": 2}, {"nonce": "0x10000000000000000"},
               {"from": SENDER[2:]}, {"to": target[2:]}, {"input": "a0"}, {"data": "0xA0"},
               {"accessList": [dict(entry, extra=True)]}, {"accessList": [dict(entry, address=TO[2:])]},
               {"accessList": [dict(entry, storageKeys=[ZERO[2:]])]},
               {"blobVersionedHashes": ["0x01" + "AB" * 31]},
               {"authorizationList": [dict(AUTH, nonce=0)]}]
    for field in ("gas", "value", "nonce", "gasPrice", "maxFeePerGas",
                  "maxPriorityFeePerGas", "maxFeePerBlobGas", "chainId"):
        invalid.extend({field: bad} for bad in (1, "1", "0x01", "0xA"))
    with start(directory, genesis=g, keep_alive=True) as rpc:
        for method in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
            expected = rpc(method, tx)
            # A valid type hint and a well-formed nonce do not change the call.
            for kind in ("0x2", "0x02", "0xff"):
                assert rpc(method, dict(tx, type=kind, nonce="0x7", data=tx["input"])) == expected
            for change in invalid:
                rpc(method, dict(tx, **change), error=-32602)
            rpc(method, dict(tx, nonce=1), ZERO, error=-32602)
            rpc(method, tx, ZERO, error=-32001)
            rpc(method, dict(tx, nonceKeys=[]), error=-32602)

    from unittest.mock import patch
    from bogota_tracing import install
    from inclusion import attrs
    bogota = directory / "bogota"
    bogota.mkdir()
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(
            bogota, genesis=fork_genesis(), keep_alive=True) as rpc:
        install(rpc, rpc("eth_getBlockByNumber", "latest", False)["hash"], attrs(1, []))
        call = {"from": SENDER, "to": TO, "gas": "0x186a0"}
        for method in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
            assert rpc(method, dict(call, nonceKeys=[])) == rpc(method, call)
            for change in (dict(nonce=0), dict(gas="0x0186a0"), dict(input="a0")):
                rpc(method, dict(call, nonceKeys=[], **change), error=-32602)
    print("Public call transaction encodings, type hints, nested lists and validation order passed")


def blob_fee_without_hashes(directory):
    # execution-apis checks the same diagnostic on both sides of Cancun.
    directory.mkdir()
    for fork in ("shanghai", "cancun"):
        genesis = extended_genesis()
        if fork == "shanghai":
            del genesis["config"]["cancunTime"]
        data = directory / fork
        data.mkdir()
        with start(data, genesis=genesis, keep_alive=True) as rpc:
            tx = {"from": SENDER, "to": TO, "maxFeePerBlobGas": "0x1"}
            for method in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
                for extra in ({}, dict(blobVersionedHashes=[]), dict(maxFeePerBlobGas="0x0"),
                              dict(gasPrice="0x1")):
                    error = rpc(method, dict(tx, **extra), "latest", error=-32000)
                    assert error["message"] == "maxFeePerBlobGas specified without blobVersionedHashes", error
                rpc(method, dict(tx, blobVersionedHashes=["0x01"]), "latest", error=-32602)
    print("Blob fee cap without hashes rejected before and after Cancun")


def blob_fill_limits(directory):
    # Explicit gas skips estimation but cannot make an oversized transaction
    # valid. Prague allows nine before Osaka caps each transaction at six.
    directory.mkdir()
    genesis, blocks = directory / "genesis.json", directory / "empty.rlp"
    blocks.write_bytes(b"")
    config = dict(chainId=1, terminalTotalDifficulty=0, shanghaiTime=0)
    for fork, maximum in (("cancun", 6), ("prague", 9), ("osaka", 6),
                          ("bpo1", 6), ("bpo2", 6), ("amsterdam", 3)):
        config[fork + "Time"] = 0
        if fork == "amsterdam":
            # The chain's block limit can be lower than the per-tx cap.
            config["blobSchedule"] = {fork: dict(target=2, max=3, baseFeeUpdateFraction=5007716)}
        spec = dict(config=config, gasLimit=60000000, alloc={SENDER: {"balance": hex(10**24)}})
        genesis.write_text(json.dumps(spec))
        calls = []
        for count in (maximum, maximum + 1):
            hashes = ["0x01" + f"{i:062x}" for i in range(count)]
            tx = {"from": SENDER, "to": TO, "blobVersionedHashes": hashes, "maxFeePerBlobGas": "0x4"}
            calls.extend([("eth_estimateGas", tx), ("eth_fillTransaction", tx),
                          ("eth_fillTransaction", dict(tx, gas="0x186a0"))])
        query = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=[tx])) + "\n"
                        for i, (method, tx) in enumerate(calls))
        output = subprocess.check_output([sys.argv[1], "rpc-fixtures", genesis, blocks],
                                         input=query, text=True, timeout=10)
        gas, estimated, explicit, limit, over, explicit_over = map(json.loads, output.splitlines())
        for valid in (estimated, explicit):
            assert valid["result"]["tx"]["blobVersionedHashes"] == calls[0][1]["blobVersionedHashes"], fork
        assert estimated["result"]["tx"]["gas"] == gas["result"]
        assert explicit["result"]["tx"]["gas"] == "0x186a0"
        assert limit["error"]["code"] == -32000, fork
        assert explicit_over.get("error") == over.get("error") == limit["error"], fork
    print("Fork-specific blob limits with and without explicit gas passed")


def besu_pending(directory):
    directory.mkdir()
    method = "txpool_besuPendingTransactions"
    with start(directory, genesis=extended_genesis(), keep_alive=True) as rpc:
        assert rpc(method) == []
        other, log_raw = LOG_CALLS[1]
        hashes = [rpc("eth_sendRawTransaction", raw) for raw in (RAW, log_raw)]
        before = rpc("txpool_content")
        rows = rpc(method)
        assert [row["hash"] for row in rows] == hashes
        for row, raw, sender in zip(rows, (RAW, log_raw), (SENDER, other)):
            pending = rpc("eth_getTransactionByHash", row["hash"])
            assert row == dict(pending, raw=raw, publicKey=row["publicKey"])
            assert len(row["publicKey"]) == 130 and row["from"] == sender
            assert rpc("web3_sha3", row["publicKey"])[-40:] == sender[2:]
        # The first fixture's public point, without the uncompressed 04 prefix.
        assert rows[0]["publicKey"] == (
            "0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
            "483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8")
        assert rpc(method, 0) == []
        assert rpc(method, 1) == rows[:1]
        assert rpc(method, None, None) == rows
        assert rpc(method, 10, {"unknown": {}, "nonce": {}}) == rows
        assert rpc(method, None, {"from": {"eq": SENDER}}) == rows[:1]
        assert rpc(method, 1, {"from": {"eq": other}, "to": {"eq": LOG_CONTRACT},
                               "gas": {"GT": "0x5208"}, "nonce": {"eq": "0x0"},
                               "gasPrice": {"lt": "0x100000000"}, "value": {"eq": "0x0"}}) == rows[1:]
        assert rpc(method, 1, {"value": {"gt": "0x0"}, "gas": {"lt": "0xea60"}}) == rows[:1]
        assert rpc(method, None, {"to": {"action": "contract_creation"}}) == []
        assert rpc(method, None, {"nonce": {"gt": "0x0"}}) == []
        assert rpc(method, None, {"gasPrice": {"lt": "0x77359400"}}) == []
        for params in ((-1,), (2**31,), (1.5,), ("1",), (True,), (0, {}, {}), (1, []),
                       (None, {"from": {"eq": SENDER, "lt": SENDER}}),
                       (None, {"from": {"invalid": SENDER}}), (None, {"from": {"lt": SENDER}}),
                       (None, {"to": {"lt": TO}}), (None, {"to": {"eq": "0x01"}}),
                       (None, {"nonce": {"eq": -1}}), (None, {"gas": {"action": "0x1"}})):
            rpc(method, *params, error=-32602)
        assert rpc("txpool_content") == before and rpc(method) == rows
    # A multi-frame transaction has no single public key or creation destination.
    from unittest.mock import patch
    from frame import signed
    from bogota_tracing import install
    from inclusion import attrs
    frames = directory / "frames"
    frames.mkdir()
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(
            frames, genesis=fork_genesis(), keep_alive=True) as rpc:
        install(rpc, rpc("eth_getBlockByNumber", "latest", False)["hash"], attrs(1, []))
        raw, digest = signed(0)
        assert rpc("eth_sendRawTransaction", raw) == digest
        pending = rpc("eth_getTransactionByHash", digest)
        assert rpc(method, None, {"from": {"eq": SENDER}}) == [dict(pending, raw=raw)]
        assert rpc(method, None, {"to": {"action": "contract_creation"}}) == []
    print("Besu pending filters, exact signed bytes, public keys and invalid parameters passed")


def call_chain_id(directory):
    directory.mkdir()
    # Plain calls use a legacy envelope before London. In eth_simulateV1
    # an explicit gasPrice can select that same envelope on later forks.
    tx = {"from": SENDER, "to": TO, "gas": "0x186a0", "gasPrice": "0x77359400"}
    config = dict(chainId=31337, berlinBlock=0, terminalTotalDifficulty=10**15)
    berlin = dict(config=config, gasLimit="0x1c9c380", difficulty="0x100000",
                  alloc={SENDER: dict(balance="1000000000000000000")})

    def probes(call):
        for method in ("eth_call", "eth_estimateGas", "eth_createAccessList", "debug_traceCall"):
            yield method, [call, "latest"]
        yield "trace_call", [call, ["trace"]]
        yield "trace_callMany", [[[tx, ["trace"]], [call, ["trace"]]]]
        for strict in (False, True):
            plan = dict(blockStateCalls=[dict(calls=[tx, call])], validation=strict)
            yield "eth_simulateV1", [plan, "latest"]

    genesis, blocks = directory / "genesis.json", directory / "empty.rlp"
    blocks.write_bytes(b"")
    calls = [tx, dict(tx, chainId="0x7a69"), dict(tx, chainId="0x0"), dict(tx, chainId="0x1")]
    groups = list(zip(*(probes(call) for call in calls)))
    requests = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p)) + "\n"
                       for group in groups for i, (m, p) in enumerate(group))
    for spec in (berlin, extended_genesis()):
        genesis.write_text(json.dumps(spec))
        output = subprocess.check_output([sys.argv[1], "rpc-fixtures", genesis, blocks],
                                         input=requests, text=True, timeout=10)
        replies = list(map(json.loads, output.splitlines()))
        assert len(replies) == len(groups) * 4
        for i, group in enumerate(groups):
            plain, matching, zero, wrong = replies[4 * i:4 * i + 4]
            assert plain["result"] == matching["result"], group
            for invalid in (zero, wrong):
                assert invalid.get("error", {}).get("code") == -32000, (group[0][0], invalid)


def protocol_version(directory):
    directory.mkdir()
    genesis = fork_genesis()
    genesis["config"] = dict(extended_genesis()["config"], pragueTime=0, osakaTime=12)
    method = "eth_protocolVersion"
    with start(directory, genesis=genesis, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        assert rpc("debug_chainConfig") == genesis["config"]
        rpc("debug_chainConfig", None, error=-32602)
        rpc("debug_chainConfig", "latest", error=-32602)
        initial = rpc("eth_config")
        assert rpc("eth_config", "0xb") == initial
        future = rpc("eth_config", "0xc")
        assert future == dict(current=initial["next"], next=None, last=None)
        assert initial["next"] == initial["last"]
        assert "P256VERIFY" not in initial["current"]["precompiles"]
        assert "P256VERIFY" in future["current"]["precompiles"]
        assert rpc(method) == "0x47"
        rpc(method, "latest", error=-32602)
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(origin), attrs)
        result = rpc("engine_getPayloadV5", choice["payloadId"])
        block = result["executionPayload"]
        assert rpc("engine_newPayloadV4", block, [], ZERO, result["executionRequests"])["status"] == "VALID"
        # Import alone does not change the version. Follow forkchoice in both directions.
        assert rpc(method) == "0x47"
        for tip, expected in ((block["blockHash"], "0x48"), (origin, "0x47")):
            set_head(rpc, tip)
            assert rpc(method) == expected
            assert rpc("eth_config") == (initial if tip == origin else future)
            assert rpc("eth_config", "0xb") == initial
            assert rpc("eth_config", "0xc") == future
            assert rpc("debug_chainConfig") == genesis["config"]


def balance_changes(directory):
    directory.mkdir()
    spec = extended_genesis()
    # RAW transfers 123456 wei, consumes 21000 gas and pays 2 gwei per gas.
    # Fund it exactly so the post-block map must preserve the zero balance.
    spec["alloc"][SENDER]["balance"] = str(123456 + 21000 * 2_000_000_000)
    method = "reth_getBalanceChangesInBlock"
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc(method, error=-32602)
        rpc(method, "latest", None, error=-32602)
        rpc(method, "pending", error=-32602)
        rpc(method, {"blockHash": origin, "requireCanonical": 1}, error=-32602)
        rpc(method, "earliest", error=-32000)
        rpc(method, ZERO, error=-32001)
        empty = submit(rpc, proposal(rpc, origin, 1, amount=0))
        side = submit(rpc, proposal(rpc, origin, 2, amount=3))
        assert rpc(method, empty) == {}
        assert rpc(method, side) == {TO: hex(3_000_000_000)}
        rpc("eth_sendRawTransaction", RAW)
        block = proposal(rpc, origin, 3)
        tip = submit(rpc, block)
        set_head(rpc, tip)
        fees = 21000 * (2_000_000_000 - int(block["baseFeePerGas"], 16))
        expected = {SENDER: "0x0", TO: hex(123456 + fees + 1_000_000_000)}
        for tag in ("latest", "0x1", tip, {"blockNumber": "0x1"},
                    {"blockHash": tip, "requireCanonical": True}):
            assert rpc(method, tag) == expected
        rpc(method, {"blockHash": side, "requireCanonical": True}, error=-32000)
        assert rpc(method, {"blockHash": side}) == {TO: hex(3_000_000_000)}
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == tip
        set_head(rpc, side)
        assert rpc(method, "0x1") == {TO: hex(3_000_000_000)}
        assert rpc(method, tip) == expected
    with start(directory, genesis=spec) as rpc:
        assert rpc(method, tip) == expected
        assert rpc(method, "latest") == {TO: hex(3_000_000_000)}


def erigon_system(directory):
    directory.mkdir()
    spec = extended_genesis()
    # The genesis time is itself a fork. Prague and Osaka coincide, and
    # Amsterdam is scheduled after both blob parameter changes.
    spec["timestamp"] = "0xc"
    spec["config"].update(cancunTime=12, pragueTime=72, osakaTime=72, bpo1Time=96,
                          bpo2Time=108, amsterdamTime=120, mergeNetsplitBlock=7,
                          mergeBlock=3, terminalBlock=4)
    number = "erigon_blockNumber"
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        forks = dict(genesis=origin, heightForks=[7], timeForks=[72, 96, 108, 120])
        assert rpc("erigon_forks") == forks
        rpc("erigon_forks", None, error=-32602)

        def fork_id(*transitions):
            data = bytes.fromhex(origin[2:]) + b"".join(n.to_bytes(8, "big") for n in transitions)
            return f"0x{zlib.crc32(data):08x}"

        config = "eth_config"
        latest = rpc(config)
        # Erigon starts from zero at or before genesis. The last height
        # transition supplies the activation until the first time fork.
        early = rpc(config, "0x0")
        assert rpc(config, "0xc") == early
        assert early["current"]["activationTime"] == 7
        assert early["current"]["forkId"] == fork_id(7)
        assert early["current"]["blobSchedule"] is None
        assert early["next"]["activationTime"] == 12
        assert early["next"]["forkId"] == fork_id(7, 12)
        assert early["next"]["blobSchedule"]["target"] == 3
        assert early["last"]["forkId"] == fork_id(7, 12, 72, 96, 108, 120)
        # After genesis, omit the genesis-time transition and count
        # simultaneous Prague and Osaka once.
        osaka = rpc(config, hex(72))
        assert rpc(config, hex(71))["next"] == osaka["current"]
        assert osaka["current"]["activationTime"] == 72
        assert osaka["current"]["forkId"] == fork_id(7, 72)
        assert osaka["next"]["forkId"] == fork_id(7, 72, 96)
        assert osaka["next"]["blobSchedule"]["target"] == 10
        assert rpc(config, hex(108))["current"]["blobSchedule"]["target"] == 14
        assert osaka["last"]["forkId"] == fork_id(7, 72, 96, 108, 120)
        assert "BUILDER_DEPOSIT_CONTRACT_ADDRESS" in osaka["last"]["systemContracts"]
        for value in (120, 2**64 - 1):
            assert rpc(config, hex(value)) == dict(current=osaka["last"], next=None, last=None)
        for bad in (True, 72, "72", "0x", "0x00", "0xz", "-0x1", hex(2**64), [], {}):
            rpc(config, bad, error=-32602)
        rpc(config, "0x0", None, error=-32602)
        assert rpc(config, None) == rpc(config) == latest
        assert rpc("erigon_forks") == forks
        for tag in ("safe", "finalized"):
            error = rpc(number, tag, error=-39001)
            assert error["message"] == f'block "{tag}" not available (head block: 0)'
        assert rpc(number) == rpc(number, "earliest") == "0x0"
        for value in (0, 1, 13, 2**63 - 1):
            for arg in (value, hex(value), hex(value).upper()):
                assert rpc(number, arg) == hex(value)
        for bad in ("1", "0x00", "0x", True, 1.5, -1, 2**63, hex(2**63), {}, []):
            rpc(number, bad, error=-32602)
        rpc(number, "latest", None, error=-32602)
        first = submit(rpc, proposal(rpc, origin, 2))
        assert rpc(number) == "0x0"
        set_head(rpc, first, origin)
        assert rpc(number, "safe") == rpc(number, "finalized") == "0x0"
        second = submit(rpc, proposal(rpc, first, 3))
        state = dict(fc(second, first), safeBlockHash=second)
        assert rpc("engine_forkchoiceUpdatedV3", state, None)["payloadStatus"]["status"] == "VALID"
        assert rpc(number, "safe") == "0x2"
        assert rpc(number, "finalized") == "0x1"
        assert rpc(number) == rpc("eth_blockNumber") == "0x2"
        for arg in (None, "null", "latest", "latestExecuted", "pending"):
            assert rpc(number, arg) == "0x2"
        assert rpc("erigon_forks") == forks


def fee_forks(directory):
    directory.mkdir()
    genesis, blocks = directory / "genesis.json", directory / "empty.rlp"
    blocks.write_bytes(b"")
    queries = [("eth_feeHistory", ["0x1", "latest", []]), ("eth_baseFee", []),
               ("eth_gasPrice", []), ("eth_blobBaseFee", [])]
    data = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p)) + "\n"
                   for i, (m, p) in enumerate(queries))
    # The first London block has a fixed fee even with an empty parent.
    for height, current, projected in ((2, 0, 0), (1, 0, 10**9), (0, 10**9, 875_000_000)):
        config = dict(chainId=31337, berlinBlock=0, londonBlock=height, terminalTotalDifficulty=10**15)
        genesis.write_text(json.dumps(dict(config=config, gasLimit="0x1c9c380",
                                           difficulty="0x100000", alloc={})))
        output = subprocess.check_output([sys.argv[1], "rpc-fixtures", genesis, blocks],
                                         input=data, text=True, timeout=10)
        history, base, price, blob = [json.loads(line)["result"] for line in output.splitlines()]
        assert history["baseFeePerGas"] == [hex(current), hex(projected)], (height, history)
        assert base == price == hex(projected)
        assert history["baseFeePerBlobGas"] == ["0x0", blob] and blob == "0x0"

    # A timestamp fork uses the parent's schedule for the projection. With
    # 64 excess blobs, Cancun projects 61 at fraction 3338477. Prague instead
    # starts with 58 at fraction 5007716, then projects 52 at that fraction.
    g = fork_genesis()
    g["config"] = dict(extended_genesis()["config"], pragueTime=12)
    g["excessBlobGas"] = hex(64 * 131072)
    with start(directory, genesis=g) as rpc:
        assert rpc("debug_getRawExecutionRequests", "latest") is None
        before = rpc("eth_feeHistory", "0x1", "latest", [])
        assert before["baseFeePerBlobGas"] == ["0xc", "0xa"]
        assert rpc("eth_blobBaseFee") == "0xa"
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(head), attrs)
        result = rpc("engine_getPayloadV4", choice["payloadId"])
        block = result["executionPayload"]
        assert block["excessBlobGas"] == hex(58 * 131072)
        assert rpc("engine_newPayloadV4", block, [], ZERO, result["executionRequests"])["status"] == "VALID"
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        assert rpc("debug_getRawExecutionRequests", "latest") == result["executionRequests"] == []
        assert rpc("debug_getRawExecutionRequests", head) is None
        assert rpc("eth_feeHistory", "0x1", "0x0", []) == before
        after = rpc("eth_feeHistory", "0x2", "latest", [])
        assert after["baseFeePerBlobGas"] == ["0xc", "0x4", "0x3"]
        assert rpc("eth_blobBaseFee") == "0x3"
    print("London and Prague fee projections passed")


def fee_queries(directory):
    directory.mkdir()
    key = directory / "dev.key"
    key.write_text(DEV_FILE)
    key.chmod(0o400)
    method = "eth_feeHistory"
    with start(directory, genesis=extended_genesis(), extra=("--wallet-key", str(key))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        empty = dict(oldestBlock="0x0", baseFeePerGas=[], gasUsedRatio=[])
        assert rpc(method, "0x0", "latest", []) == empty
        assert rpc(method, 0, "pending", [50]) == empty
        genesis = rpc(method, "0x1", "earliest", [])
        for count in (1, "1", "0xffffffffffffffff"):
            assert rpc(method, count, "0x0") == genesis
            assert rpc(method, count, "latest", None) == genesis
        for bad in (origin, ZERO, {"blockHash": origin}, {"blockNumber": "0x0"},
                    "0x00", "0xA", "0x8000000000000000", 0, False, None):
            rpc(method, "0x1", bad, [], error=-32602)
        for bad in ("0x", "0x01", "0xA", "0X1", "0x10000000000000000", -1, True):
            rpc(method, bad, "latest", [], error=-32602)
        for tag in ("0x1", "finalized", "safe"):
            rpc(method, "0x1", tag, [], error=-32001)

        # Changing the pool at the same canonical height must replace the
        # pending sample. Two equal gas weights distinguish changed percentiles.
        pending = rpc(method, "0x2", "pending", [50])
        assert pending["reward"] == [["0x0"], ["0x0"]]
        prices = (2_000_000_000, 4_000_000_000)
        for nonce, price in enumerate(prices):
            rpc("eth_sendTransaction", dict(LEGACY, nonce=hex(nonce), gasPrice=hex(price)))
        points = [0, 50, 50.001, 50.01, 100]
        warm = rpc(method, "0x2", "pending", points)
        low, high = [hex(price - int(warm["baseFeePerGas"][1], 16)) for price in prices]
        # 42000 * 50.001 / 100 truncates to 21000, still the first transfer.
        assert warm["reward"] == [["0x0"] * 5, [low, low, low, high, high]]
        assert rpc(method, "0x1", "latest", []) == genesis
        tip = submit(rpc, proposal(rpc, origin, 1, amount=0))
        set_head(rpc, tip, tip)
        for tag in ("latest", "safe", "finalized", "0x1"):
            assert rpc(method, "0x2", tag, points) == warm
            assert rpc(method, "0x1", tag, [0, 100])["reward"] == [[low, high]]
            assert rpc(method, "0x1", tag, [100])["reward"] == [[high]]
            assert "reward" not in rpc(method, "0x1", tag, [])
            assert rpc("eth_maxPriorityFeePerGas") == low

        # Equal tips can be adjacent or interleaved in transaction order.
        # Four low, two middle and two high prices split the gas at 50% and 75%.
        for nonce, price in enumerate((2, 2, 5, 2, 3, 3, 5, 2), 2):
            rpc("eth_sendTransaction", dict(LEGACY, nonce=hex(nonce), gasPrice=hex(price * 10**9)))
        second = submit(rpc, proposal(rpc, tip, 2, amount=0))
        set_head(rpc, second, tip)
        result = rpc(method, "0x1", "latest", [0, 50, 50.001, 75, 75.001, 100])
        base = int(result["baseFeePerGas"][0], 16)
        low, middle, high = [hex(price * 10**9 - base) for price in (2, 3, 5)]
        assert result["reward"] == [[low, low, middle, middle, high, high]]
        assert rpc(method, "0x1", "latest", [0, 100])["reward"] == [[low, high]]
        assert rpc("eth_maxPriorityFeePerGas") == low
        assert rpc(method, "0x2", "0x1", points) == warm
    print("Fee history parameters, pending samples and exact weighted percentiles passed")


def fee_retention(directory):
    directory.mkdir()
    with start(directory) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc("eth_sendRawTransaction", RAW)
        pivot = submit(rpc, proposal(rpc, origin, 1))
        set_head(rpc, pivot)
        set_head(rpc, submit(rpc, proposal(rpc, pivot, 2)))
        assert rpc("erigon_getLogsByHash", pivot) == [[]]
        headers = rpc("eth_feeHistory", "0x3", "latest", [])
        newest = rpc("eth_feeHistory", "0x1", "latest", [50])
        assert newest["oldestBlock"] == "0x2" and newest["reward"] == [["0x0"]]
        assert int(rpc("eth_maxPriorityFeePerGas"), 16) > 0

    # Recreate Snap's retained data at pivot 1. The pivot body survives,
    # but receipt history begins at 2. No live peer or sync is needed here.
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db, db:
        db.execute("INSERT INTO kv VALUES(?, ?)", (b"snapshot", bytes.fromhex("c20101")))
        receipt = b"r" + bytes.fromhex(pivot[2:])
        deleted = db.execute("DELETE FROM kv WHERE k=?", (receipt,))
        assert deleted.rowcount == 1
    with start(directory) as rpc:
        assert rpc("eth_capabilities")["receipts"]["oldestBlock"] == "0x2"
        assert rpc("eth_feeHistory", "0x3", "latest", []) == headers
        assert rpc("eth_feeHistory", "0x3", "latest", [50]) == newest
        pending = rpc("eth_feeHistory", "0x4", "pending", [50])
        assert pending["oldestBlock"] == "0x2" and pending["reward"] == [["0x0"], ["0x0"]]
        assert rpc("eth_feeHistory", "0x4", "pending", [])["oldestBlock"] == "0x0"
        rpc("eth_feeHistory", "0x1", "0x1", [50], error=4444)
        rpc("ots_getBlockDetails", 1, error=-32001)
        rpc("ots_getBlockDetailsByHash", pivot, error=-32001)
        # Missing receipt history takes precedence over a negative bloom,
        # even when a later block in the requested range is available.
        rpc("erigon_getLogsByHash", pivot, error=4444)
        rpc("erigon_getBlockReceiptsByBlockHash", pivot, error=4444)
        rpc("erigon_getLogs", {}, error=4444)
        # Erigon resolves earliest to the oldest retained block. The
        # resulting single-block range still lacks its receipt history.
        bound = dict(fromBlock="0x1", toBlock="earliest")
        assert rpc("eth_capabilities")["blocks"]["oldestBlock"] == "0x1"
        assert rpc("erigon_getHeaderByNumber", "earliest")["hash"] == pivot
        assert rpc("erigon_blockNumber", "earliest") == "0x1"
        assert rpc("erigon_blockNumber", "0x0") == "0x0"
        assert rpc("erigon_getHeaderByNumber", 0)["hash"] == origin
        assert rpc("erigon_getHeaderByHash", origin)["number"] == "0x0"
        assert rpc("erigon_getBlockByTimestamp", 12, False)["hash"] == pivot
        rpc("erigon_getLogs", bound, error=4444)
        rpc("erigon_getLatestLogs", bound, {}, error=4444)
        assert rpc("erigon_getLogs", dict(fromBlock="0x2")) == []
        rpc("erigon_getLatestLogs", {}, {"blockCount": 1}, error=4444)
        assert rpc("erigon_getLatestLogs", {"fromBlock": "0x2"}, {}) == []
        rpc("eth_getLogs", dict(blockHash=pivot, topics=[ZERO]), error=4444)
        rpc("eth_getLogs", dict(fromBlock="0x1", toBlock="latest"), error=4444)
        rpc("eth_getLogs", dict(fromBlock="0x1", toBlock="0x3"), error=-32602)
        assert rpc("eth_getLogs", dict(fromBlock="0x2")) == []
        assert rpc("eth_maxPriorityFeePerGas") == "0x0"
        assert rpc("eth_gasPrice") == rpc("eth_baseFee")
    print("Fee history and suggestions respect the Snap receipt boundary")


def storage_values(directory):
    directory.mkdir()
    g = extended_genesis()
    high = 1 << 248
    maximum = (1 << 256) - 1
    stored = {0: 42, 1: 30, 16: 55, high: 17, maximum: 21}
    g["alloc"][LOG_CONTRACT]["storage"] = {hex(k): hex(v) for k, v in stored.items()}
    g["alloc"][HASH_CONTRACT]["storage"] = {"0x0": "0x8"}
    method = "eth_getStorageValues"

    def word(n):
        return f"0x{n:064x}"

    with start(directory, genesis=g, keep_alive=True) as rpc:
        # bytesMax32 permits 0..64 hex digits. Different encodings of
        # one key still have distinct positions in the response.
        keys = ["0x", "0x10", "0x00", hex(high), hex(maximum)]
        keys += ["0x" + "1".zfill(width) for width in range(1, 65)]
        numbers = [int(key[2:] or "0", 16) for key in keys]
        values = [word(stored[n]) for n in numbers]
        requests = {LOG_CONTRACT: keys, HASH_CONTRACT: ["0x0"] * 17, TO: ["0x"], SENDER: []}
        expected = {LOG_CONTRACT: values, HASH_CONTRACT: [word(8)] * 17, TO: [ZERO], SENDER: []}
        assert rpc(method, requests) == rpc(method, requests, {"blockNumber": "0x0"}) == expected
        assert [rpc("eth_getStorageAt", LOG_CONTRACT, k) for k in keys] == values
        proof = rpc("eth_getProof", LOG_CONTRACT, keys)["storageProof"]
        assert [word(int(p["value"], 16)) for p in proof] == values
        echoes = [word(n) if len(k) >= 65 else hex(n) for k, n in zip(keys, numbers)]
        assert [p["key"] for p in proof] == echoes
        # Reversing the list puts the wide form of slot 1 before its short forms.
        assert rpc("eth_getProof", LOG_CONTRACT, keys[::-1])["storageProof"] == proof[::-1]
        targets = [[account, [ZERO] * 17] for account in (LOG_CONTRACT, HASH_CONTRACT, TO)]
        multi = rpc("eth_getMultiProof", targets)
        assert len(multi) == len(targets)
        for result, (account, _), expected in zip(multi, targets, (42, 8, 0)):
            item = rpc("eth_getProof", account, [ZERO])["storageProof"][0]
            assert item["value"] == hex(expected)
            assert result["storageProof"] == [item] * 17
        rpc("eth_getMultiProof", [[LOG_CONTRACT, ["0x1"]]], error=-32602)

        # Check the entire request before accessing even an unknown block.
        for malformed in ("", "10", "a" * 64, "0xgg", "0x1\0f", "0x" + "0" * 65, 0, None):
            rpc(method, {LOG_CONTRACT: ["0x", malformed]}, ZERO, error=-32602)
            rpc("eth_getStorageAt", LOG_CONTRACT, malformed, ZERO, error=-32602)
            rpc("eth_getProof", LOG_CONTRACT, [malformed], ZERO, error=-32602)
        for bad in ({}, {TO: [], LOG_CONTRACT: []}, {TO: "0x1"}, {TO[2:]: ["0x"]}):
            rpc(method, bad, ZERO, error=-32602)
        rpc(method, {LOG_CONTRACT: ["0x1"]}, ZERO, error=-32001)
        # The cap counts every supplied slot, across account boundaries.
        slots = [hex(i) for i in range(1024)]
        assert rpc(method, {LOG_CONTRACT: slots})[LOG_CONTRACT] == [
            word(stored.get(i, 0)) for i in range(1024)]
        rpc(method, {LOG_CONTRACT: slots + ["0x"]}, error=-32005)
        proof = rpc("eth_getProof", LOG_CONTRACT, slots)["storageProof"]
        assert [p["key"] for p in proof] == slots
        assert [p["value"] for p in proof] == [hex(stored.get(i, 0)) for i in range(1024)]
        # Match execution-apis and geth for malformed keys. Do not reflect large inputs.
        too_long = "0x" + "00" * 32 + "01"
        length_error = "storage key too long (want at most 32 bytes)"
        for invalid, expected in [("0xzz", 'invalid hex in storage key: "0xzz"'),
                                  (too_long, f'{length_error}: "{too_long}"'),
                                  ("0x" + "0" * 4096, length_error)]:
            for name, arg in (("eth_getProof", ["0x", invalid]), ("eth_getStorageAt", invalid)):
                err = rpc(name, LOG_CONTRACT, arg, ZERO, error=-32602)
                assert err["message"] == expected, err
        err = rpc("eth_getProof", LOG_CONTRACT, slots + ["0x"], ZERO, error=-32602)
        assert err["message"] == "too many storage keys requested (max 1024, got 1025)"
        rpc(method, {LOG_CONTRACT: slots[:512], TO: ["0x"] * 513}, error=-32005)
    print("Storage batches, slot widths, order, proof keys and aggregate limits passed")


def code_by_hash(directory):
    # Reth crates/rpc/rpc/src/debug.rs debug_code_by_hash resolves the
    # optional block before looking up the contract's original bytecode.
    directory.mkdir()
    key = directory / "dev.key"
    key.write_text(DEV_FILE)
    key.chmod(0o400)
    method = "debug_codeByHash"
    creator = "ots_getContractCreator"
    with start(directory, genesis=extended_genesis(), extra=("--wallet-key", str(key)),
               keep_alive=True) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)
        reader = "0x" + "09" * 20
        code = rpc("eth_getCode", reader)
        digest = rpc("eth_getProof", reader, [])["codeHash"]
        assert code != "0x" and rpc(method, digest) == code
        assert rpc("ots_hasCode", reader) is True
        assert rpc("ots_hasCode", SENDER) is False
        assert rpc("ots_hasCode", TO) is False
        for address in (SENDER, TO, reader):
            assert rpc(creator, address) is None
        for args in ((), (ZERO,), (reader, "latest")):
            rpc(creator, *args, error=-32602)
        for args in ((), (reader[2:],), (reader, "latest", None), (ZERO,)):
            rpc("ots_hasCode", *args, error=-32602)
        for tag in (None, "earliest", "latest", "pending", head["hash"], {"blockNumber": "0x0"},
                    {"blockHash": head["hash"], "requireCanonical": True}):
            assert rpc(method, digest, tag) == code
            assert rpc("ots_hasCode", reader, tag) is True
        assert rpc(method, ZERO) is None
        assert rpc(method, head["stateRoot"]) is None
        rpc(method, error=-32602)
        rpc(method, digest, "latest", None, error=-32602)
        for bad in (None, 123, digest[2:], digest[:-2], digest[:-1] + "g", digest + "00"):
            rpc(method, bad, ZERO, error=-32602)
        for tag in invalid_selectors(head["hash"]):
            if tag is not None:
                rpc(method, digest, tag, error=-32602)
                rpc("ots_hasCode", reader, tag, error=-32602)
        rpc(method, ZERO, {"blockHash": ZERO}, error=-32001)
        rpc("ots_hasCode", reader, {"blockHash": ZERO}, error=-32001)

        # Deploy a runtime that also encodes an RLP list. Only code markers
        # distinguish it from trie nodes in the pending and committed stores.
        runtime = "0xc100"
        created = rpc("web3_sha3", runtime)
        deploy = dict(LEGACY, gas="0x20000", input="0x61c1005f526002601ef3")
        del deploy["to"]
        tx = rpc("eth_sendTransaction", deploy)
        address = "0x" + rpc("web3_sha3", "0xd694" + SENDER[2:] + "80")[-40:]
        assert rpc("ots_hasCode", address, "pending") is True
        assert rpc(creator, address) is None
        assert rpc("ots_hasCode", address) is False
        assert rpc(method, created, "pending") == runtime
        assert rpc(method, created) is None
        pending = rpc("eth_getBlockByNumber", "pending", False)
        assert rpc(method, pending["stateRoot"], "pending") is None
        block = submit(rpc, proposal(rpc, head["hash"], 1, amount=0))
        strict = dict(blockHash=block, requireCanonical=True)
        rpc(method, created, strict, error=-32000)
        rpc("ots_hasCode", address, strict, error=-32000)
        assert rpc("ots_hasCode", address, dict(strict, requireCanonical=False)) is True
        assert rpc(creator, address) is None
        assert rpc(method, created, dict(strict, requireCanonical=False)) == runtime
        # A stored side block is available by hash before fork choice selects it.
        details = rpc("ots_getBlockDetailsByHash", block)
        assert details["block"]["hash"] == block
        assert rpc("ots_getBlockDetails", "latest")["block"]["hash"] == head["hash"]
        rpc("ots_getBlockDetails", 1, error=-32001)
        set_head(rpc, block)
        assert details == rpc("ots_getBlockDetails", 1) == rpc("ots_getBlockDetails", "0x1")
        deployed = rpc("eth_getTransactionReceipt", tx)["contractAddress"]
        assert deployed == address and rpc("ots_hasCode", deployed, strict) is True
        assert rpc(creator, deployed) == dict(hash=tx, creator=SENDER)
        assert rpc("ots_hasCode", deployed, "earliest") is False
        page = rpc("ots_getBlockTransactions", 1, 0, 1)
        assert page == rpc("ots_getBlockTransactions", "0x1", 0, 1)
        assert page["fullblock"]["hash"] == block
        assert page["fullblock"]["transactions"][0]["input"] == deploy["input"][:10]
        assert page["receipts"][0]["contractAddress"] == deployed
        assert rpc("eth_getTransactionByHash", tx)["input"] == deploy["input"]
        assert rpc(method, created, strict) == rpc("eth_getCode", deployed) == runtime


def nested_creator(directory):
    directory.mkdir()
    key = directory / "dev.key"
    key.write_text(DEV_FILE)
    key.chmod(0o400)
    factory, wrapper, delegated = ("0x" + byte * 20 for byte in ("21", "22", "23"))
    chain = extended_genesis()
    init = "60015f5360015ff3"  # Return one byte of runtime code.
    # CREATE2 with salt zero, then revert if calldata was empty.
    factory_code = "0x67" + init + "5f525f600860185ff55036601a575f5ffd5b00"
    # Catch the factory's revert, so transaction status alone cannot exclude this CREATE2.
    wrapper_code = "0x5f5f5f5f5f73" + factory[2:] + "5af15000"
    chain["alloc"].update({
        factory: dict(balance="0x0", code=factory_code),
        wrapper: dict(balance="0x0", code=wrapper_code),
        delegated: dict(balance="0x0", code="0xef0100" + factory[2:]),
    })
    method = "ots_getContractCreator"
    with start(directory, genesis=chain, extra=("--wallet-key", str(key))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        preimage = "0xff" + factory[2:] + ZERO[2:] + rpc("web3_sha3", "0x" + init)[2:]
        target = "0x" + rpc("web3_sha3", preimage)[-40:]
        call = dict(LEGACY, gas="0x40000", value="0x0")
        reverted = rpc("eth_sendTransaction", dict(call, to=wrapper))
        valid = rpc("eth_sendTransaction", dict(call, to=factory, input="0x01", nonce="0x1"))
        block = submit(rpc, proposal(rpc, origin, 1, amount=0))
        set_head(rpc, block)
        assert rpc("eth_getTransactionReceipt", reverted)["status"] == "0x1"
        trace = rpc("trace_transaction", reverted)
        assert trace[1]["error"] == "Reverted" and trace[2]["result"]["address"] == target
        assert rpc("eth_getCode", target) == "0x01"
        assert rpc(method, target) == dict(hash=valid, creator=factory)
        assert rpc(method, factory) is None
        assert rpc("ots_hasCode", delegated) and rpc(method, delegated) is None
        tip = submit(rpc, proposal(rpc, block, 2, amount=0))
        set_head(rpc, tip)
        assert rpc(method, target) == dict(hash=valid, creator=factory)
        set_head(rpc, origin)
        assert rpc(method, target) is None
        set_head(rpc, tip)
        assert rpc(method, target) == dict(hash=valid, creator=factory)


def pending_sample(directory):
    directory.mkdir()
    chain = extended_genesis()
    # Force parent + 1 independent of wall-clock rounding between calls.
    chain["timestamp"] = "0x100000000"
    # Each sender increments the same slot once, then returns the new value.
    chain["alloc"][LOG_CONTRACT]["code"] = "0x6000546001018060005560005260206000f3"
    with start(directory, genesis=chain) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        assert rpc("eth_getHeaderByNumber", "pending") is None
        assert rpc("eth_getBlockByNumber", "pending", False)["transactions"] == []
        assert rpc("eth_getBlockReceipts", "pending") == []
        assert rpc("debug_traceBlockByNumber", "pending") == []
        assert rpc("trace_block", "pending") == []
        assert rpc("trace_replayBlockTransactions", "pending", ["trace"]) == []
        ids = []
        for _, raw in LOG_CALLS:
            ids.append(rpc("eth_sendRawTransaction", raw))
            assert rpc("eth_getBlockTransactionCountByNumber", "pending") == hex(len(ids))
        tag = "pending"
        block = rpc("eth_getBlockByNumber", tag, True)
        assert block["parentHash"] == origin and block["number"] == "0x1"
        assert block["timestamp"] == "0x100000001"
        for name in ("erigon_getHeaderByNumber", "ots_getHeaderByNumber"):
            header = rpc(name, "pending")
            assert header["hash"] == block["hash"] and "transactions" not in header
        # Before genesis and after the canonical tip both clamp to genesis here.
        for stamp in (0, "0x100000001"):
            assert rpc("erigon_getBlockByTimestamp", stamp, False)["hash"] == origin
        assert rpc("eth_getBlockByNumber", tag, False) == dict(block, transactions=ids)
        assert rpc("eth_getBlockByHash", block["hash"], False) is None
        assert rpc("debug_getRawTransactions", tag) == [raw for _, raw in LOG_CALLS]
        receipts = rpc("eth_getBlockReceipts", tag)
        assert [r["transactionHash"] for r in receipts] == ids
        empty_issuance = dict(blockReward="0x0", uncleReward="0x0", issuance="0x0")
        genesis = rpc("ots_getBlockDetails", "earliest")
        assert genesis == rpc("ots_getBlockDetailsByHash", origin)
        assert genesis["issuance"] == empty_issuance and genesis["totalFees"] == "0x0"
        slim_block = dict(block, transactionCount=len(ids))
        del slim_block["transactions"]
        paid = sum(int(r["gasUsed"], 16) * int(r["effectiveGasPrice"], 16) for r in receipts)
        assert paid > 0
        assert rpc("ots_getBlockDetails", tag) == dict(
            block=slim_block, issuance=empty_issuance, totalFees=hex(paid))
        rpc("ots_getBlockDetailsByHash", block["hash"], error=-32001)
        rpc("ots_getBlockDetailsByHash", ZERO, error=-32001)
        rpc("ots_getBlockDetailsByHash", tag, error=-32602)
        rpc("ots_getBlockDetails", error=-32602)
        rpc("ots_getBlockDetails", tag, True, error=-32602)
        method = "ots_getBlockTransactions"
        slim = [dict({k: v for k, v in r.items() if k not in ("logs", "logsBloom")},
                     timestamp=int(block["timestamp"], 16)) for r in receipts]
        maximum = (1 << 64) - 1
        for number, size, expected in ((0, 1, slice(1, 2)), (1, 1, slice(0, 1)),
                                       (2, 1, slice(0)), (0, 0, slice(0)),
                                       (maximum, maximum, slice(0)), (0, maximum, slice(None))):
            rows = [dict(tx, input=tx["input"][:10]) for tx in block["transactions"][expected]]
            assert rpc(method, tag, number, size) == {
                "fullblock": dict(block, transactionCount=len(ids), transactions=rows),
                "receipts": slim[expected],
            }
        for args in [(tag, 0), (tag, 0, 1, 2), (tag, -1, 1), (tag, 0, -1),
                     (tag, "0x0", 1), (tag, 0, True), (tag, 0, 1.5)]:
            rpc(method, *args, error=-32602)
        rpc(method, 1, 0, 1, error=-32001)
        for i, tx in enumerate(block["transactions"]):
            assert tx["hash"] == ids[i] and tx["blockHash"] == block["hash"]
            assert rpc("eth_getTransactionByBlockNumberAndIndex", tag, hex(i)) == tx
            assert rpc("eth_getRawTransactionByBlockNumberAndIndex", tag, hex(i)) == LOG_CALLS[i][1]
            assert rpc("eth_getTransactionByHash", ids[i])["blockHash"] is None
            assert rpc("eth_getTransactionReceipt", ids[i]) is None
        assert rpc("eth_getTransactionByBlockNumberAndIndex", tag, "0x2") is None
        call = {"to": LOG_CONTRACT}
        word = lambda n: "0x" + f"{n:064x}"
        assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, tag) == word(2)
        slots = {LOG_CONTRACT: ["0x", "0x1", ZERO]}
        writes = {LOG_CONTRACT: [word(2), ZERO, word(2)]}
        assert rpc("eth_getStorageValues", slots, tag) == writes
        proof = rpc("eth_getProof", LOG_CONTRACT, [ZERO], tag)
        assert proof["storageProof"][0]["value"] == "0x2"
        assert rpc("eth_getMultiProof", [[LOG_CONTRACT, [ZERO]]], tag) == [proof]
        assert rpc("eth_call", call, tag) == word(3)
        def trace_sample(selector):
            debug = rpc("debug_traceBlockByNumber", selector, {"tracer": "callTracer"})
            located = rpc("trace_block", selector)
            replayed = rpc("trace_replayBlockTransactions", selector, ["trace", "stateDiff", "vmTrace"])
            return debug, located, replayed

        debug, located, replayed = trace_sample(tag)
        assert [row["txHash"] for row in debug] == ids
        assert [row["transactionHash"] for row in located] == ids
        assert [row["transactionHash"] for row in replayed] == ids
        assert all(row["blockHash"] == block["hash"] for row in located)
        for i, row in enumerate(replayed):
            assert row["output"] == debug[i]["result"]["output"] == word(i + 1)
            assert row["vmTrace"]["code"] == chain["alloc"][LOG_CONTRACT]["code"]
        assert rpc("trace_transaction", ids[0]) is None
        rpc("debug_traceTransaction", ids[0], error=-32000)
        rpc("debug_traceBlockByHash", block["hash"], error=-32000)
        rpc("trace_block", block["hash"], error=-32001)
        traces = [[call, ["trace", "stateDiff"]]] * 2
        sequence = rpc("trace_callMany", traces, tag)
        assert [item["output"] for item in sequence] == [word(3), word(4)]
        assert rpc("trace_call", *traces[0], tag) == sequence[0]
        override = {LOG_CONTRACT: {"stateDiff": {ZERO: word(41)}}}
        changed = rpc("trace_callMany", traces, tag, override)
        assert [item["output"] for item in changed] == [word(42), word(43)]
        parent = {"to": HASH_CONTRACT, "input": word(1)}
        assert rpc("trace_call", parent, [], tag, None, {"number": "0x2"})["output"] == block["hash"]
        raw = LOG_CALLS[0][1]
        prior = rpc("trace_rawTransaction", raw, ["trace"], "earliest")
        assert prior == rpc("trace_rawTransaction", raw, ["trace"])
        rpc("trace_rawTransaction", raw, ["trace"], tag, error=-32000)
        rpc("trace_rawTransaction", raw, ["trace"], None, {}, error=-32602)
        fee_args = ("0x2", tag, [0, 50, 100])
        fees = rpc("eth_feeHistory", *fee_args)
        assert len(fees["reward"]) == 2 and int(fees["reward"][1][0], 16) > 0
        assert fees["baseFeePerGas"][1] == block["baseFeePerGas"]
        assert rpc("eth_feeHistory", "0x1", tag, [])["oldestBlock"] == block["number"]
        # A simulated grandchild must read both the pending hash and its
        # canonical parent, even though only one header exists on disk.
        block_hash = lambda n: {"to": HASH_CONTRACT, "input": word(n)}
        calls = [call, block_hash(0), block_hash(1)]
        plan = {"blockStateCalls": [{"calls": calls}, {"calls": [call]}]}
        simulated = rpc("eth_simulateV1", plan, tag)
        assert simulated[0]["number"] == "0x2" and simulated[0]["parentHash"] == block["hash"]
        assert [c["returnData"] for c in simulated[0]["calls"]] == [word(3), origin, block["hash"]]
        assert simulated[1]["calls"][0]["returnData"] == word(4)
        for i, expected in enumerate([origin, block["hash"]]):
            assert rpc("eth_call", block_hash(i), tag, {}, {"number": "0x2"}) == expected
        assert rpc("eth_call", call, tag, {LOG_CONTRACT: {"stateDiff": {ZERO: word(5)}}}) == word(6)
        for index in (0, 1):
            trace = rpc("debug_traceCall", call, tag, {"txIndex": hex(index)})
            assert int(trace["returnValue"], 16) == index + 1
        assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, "latest") == ZERO
        assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, tag) == word(2)
        observed = [(m, args, rpc(m, *args, tag)) for m, args in (
            ("eth_getBlockReceipts", []), ("debug_getRawHeader", []), ("debug_getRawBlock", []),
            ("debug_getRawReceipts", []), ("eth_getBalance", [SENDER]), ("eth_getAccount", [SENDER]),
            ("eth_getAccountInfo", [SENDER]), ("eth_getCode", [LOG_CONTRACT]),
            ("eth_getProof", [LOG_CONTRACT, [ZERO]]), ("eth_estimateGas", [call]),
            ("eth_createAccessList", [call]))]
        assert rpc("eth_blockNumber") == "0x0" and rpc("txpool_status")["pending"] == "0x2"
        attrs = dict(timestamp=block["timestamp"], suggestedFeeRecipient="0x" + "00" * 20,
                     parentBeaconBlockRoot=ZERO, prevRandao=ZERO, withdrawals=[])
        handle = rpc("engine_forkchoiceUpdatedV3", fc(origin), attrs)["payloadId"]
        proposal = rpc("engine_getPayloadV3", handle)["executionPayload"]
        assert proposal["blockHash"] == block["hash"]
        set_head(rpc, submit(rpc, proposal))
        assert rpc("eth_getBlockByNumber", "latest", True) == block
        assert trace_sample("latest") == (debug, located, replayed)
        assert rpc("trace_callMany", traces) == sequence
        assert rpc("trace_rawTransaction", raw, ["trace"], {"blockHash": origin}) == prior
        assert rpc("eth_simulateV1", plan, "latest") == simulated
        assert rpc("eth_feeHistory", "0x2", "latest", [0, 50, 100]) == fees
        for method, args, expected in observed:
            assert rpc(method, *args, "latest") == expected, method
        assert rpc("eth_getBlockTransactionCountByNumber", tag) == "0x0"
        assert rpc("eth_getBlockByNumber", tag, False)["parentHash"] == block["hash"]
        set_head(rpc, origin)
        assert rpc("eth_getStorageValues", slots) == {LOG_CONTRACT: [ZERO] * 3}
        assert rpc("eth_getStorageValues", slots, {"blockHash": block["hash"]}) == writes
        rpc("eth_getStorageValues", slots, {"blockHash": block["hash"], "requireCanonical": True},
            error=-32000)
        assert trace_sample(tag) == (debug, located, replayed)
        assert rpc("eth_getBlockByNumber", tag, True) == block
        assert rpc("trace_callMany", traces, tag) == sequence
        assert rpc("eth_feeHistory", *fee_args) == fees
        assert rpc("eth_simulateV1", plan, tag) == simulated
        assert rpc("eth_getTransactionReceipt", ids[0]) is None
    print("Pending block, prefix traces, state, raw encodings and rollback matched Engine execution")


def invalid_log_filters(origin):
    # execution-apis Filter, BlockNumberOrTagForRange and EIP-234.
    yield from (None, [], "latest", 0)
    for key in ("fromBlock", "toBlock"):
        yield {"blockHash": origin, key: "0x0"}
        yield {"blockhash": origin, key: "0x0"}
        for value in (None, 0, "0", "0x", "0x00", "0xA", "pending", origin,
                      {"blockNumber": "0x0"}, {"blockHash": origin}, "0x8000000000000000"):
            yield {key: value}
    yield {"fromBlock": "0x1", "toBlock": "earliest"}
    for value in (None, "0x1", origin[2:], "0x" + "AA" * 32):
        yield {"blockHash": value}
        yield {"blockhash": value}
    for value in (origin, ZERO):
        yield {"blockHash": origin, "blockhash": value}
    for value in (TO[2:], [TO, TO[2:]], [None], [0]):
        yield {"address": value}
    for value in ([ZERO[2:]], [[ZERO, ZERO[2:]]], ["0x" + "AA" * 32],
                  [["0x12", None]], [[None, 0]], [ZERO] * 5):
        yield {"topics": value}


def log_criteria(directory):
    directory.mkdir()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        address = reservation.getsockname()
    with start(directory, genesis=extended_genesis(), keep_alive=True,
               extra=("--rpc-port", str(address[1]))) as rpc, websocket(address) as ws:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        get = "eth_getLogs"
        rpc(get, error=-32602)
        rpc(get, {}, {}, error=-32602)
        invalid = list(invalid_log_filters(origin))
        for query in invalid:
            rpc(get, query, error=-32602)
            rpc("eth_newFilter", query, error=-32602)
            assert ws("eth_subscribe", "logs", query)["error"]["code"] == -32602
        # EIP-234 distinguishes an unknown block from a known block with no matches.
        for key in ("blockHash", "blockhash"):
            assert rpc(get, {key: origin}) == []
            for missing in (ZERO, "0x" + "ab" * 32):
                query = {key: missing, "address": [], "topics": [[ZERO]]}
                expected = dict(code=-32000, message="Block not found.", data=missing)
                assert rpc(get, query, error=-32000) == expected
                fixed = rpc("eth_newFilter", query)
                assert rpc("eth_getFilterLogs", fixed, error=-32000) == expected
                assert rpc("eth_getFilterChanges", fixed) == []
                assert rpc("eth_uninstallFilter", fixed)
                # Validate the full filter before attempting the lookup.
                rpc(get, dict(query, topics=["0x1"]), error=-32602)
        rpc("eth_getBalance", TO, {"blockHash": ZERO}, error=-32001)
        for tag in ("safe", "finalized"):
            rpc(get, {"fromBlock": tag}, error=-32602)

        # A watcher can be registered in advance. Direct queries must
        # reject future ranges in full, even with no matching addresses.
        query = dict(fromBlock="0x1", toBlock="0x2", topics=[[None, ZERO]],
                     address=["0x" + LOG_CONTRACT[2:].upper()])
        beyond = "block range extends beyond current head block"
        reversed_range = "invalid block range params"
        assert rpc(get, query, error=-32602)["message"] == beyond
        assert rpc(get, {"fromBlock": "0x1"}, error=-32602)["message"] == reversed_range
        watcher = rpc("eth_newFilter", query)
        sub = ws("eth_subscribe", "logs", query)["result"]
        assert rpc("eth_getFilterLogs", watcher) == []
        for method in ("eth_getFilterLogs", "eth_getFilterChanges", "eth_uninstallFilter"):
            for bad in (int(watcher, 16), watcher[2:], "0x0" + watcher[2:]):
                rpc(method, bad, error=-32602)

        blocks, events = [origin], []
        for n, (_, raw) in enumerate(LOG_CALLS, 1):
            tx = rpc("eth_sendRawTransaction", raw)
            blocks.append(submit(rpc, proposal(rpc, blocks[-1], n)))
            if n == 1:
                fixed = ws("eth_subscribe", "logs", dict(blockhash=blocks[1]))["result"]
            set_head(rpc, blocks[-1])
            added = rpc("eth_getTransactionReceipt", tx)["logs"]
            assert len(added) == 2
            events.extend(added)
            assert rpc("eth_getFilterLogs", watcher) == events
            assert rpc("eth_getFilterChanges", watcher) == added
            assert rpc("eth_getFilterChanges", watcher) == []
            for event in added:
                assert ws()["params"] == {"subscription": sub, "result": event}
            if n == 1:
                for event in added:
                    assert ws()["params"] == {"subscription": fixed, "result": event}
                assert rpc(get, query, error=-32602)["message"] == beyond
        assert ws("eth_unsubscribe", fixed)["result"]

        set_head(rpc, blocks[2], blocks[1])
        assert rpc(get, query) == events
        assert rpc(get, dict(fromBlock="safe", toBlock="finalized")) == events[:2]
        assert rpc(get, dict(fromBlock="finalized")) == events
        assert rpc(get, dict(fromBlock="latest", toBlock="safe"), error=-32602)["message"] == reversed_range
        assert rpc(get, dict(toBlock="0x1"), error=-32602)["message"] == reversed_range
        assert rpc(get, dict(address=None, topics=None)) == events[2:]
        # Ethrex logs_filter_parse_canonicalizes_wildcard_topics_and_enforces_caps.
        # These events have exactly one topic. A wildcard never removes a position.
        nulls = [None] * 256
        for group in ([None] + [ZERO] * 127, [ZERO] * 127 + [None], nulls):
            query = dict(topics=[group])
            assert rpc(get, query) == events[2:]
            identifier = rpc("eth_newFilter", query)
            assert rpc("eth_getFilterLogs", identifier) == events[2:]
            assert rpc("eth_uninstallFilter", identifier)
        assert rpc(get, dict(topics=[nulls, [ZERO, None]])) == []
        for group in ([None, "0x12"], ["0x12", None]):
            rpc(get, dict(topics=[group]), error=-32602)
        # Check both halves of every topic byte, including embedded NUL
        # and non-ASCII text with the right encoded byte count.
        mixed = "0123456789abcdef" * 4
        assert rpc(get, dict(topics=[["0x" + mixed]])) == []
        for i in range(64):
            bad = "0x" + mixed[:i] + ("A" if i % 2 else "g") + mixed[i + 1:]
            rpc(get, dict(topics=[[bad]]), error=-32602)
        for bad in ("0X" + mixed, "0x\x00" + mixed[1:], "0xé" + mixed[2:]):
            rpc(get, dict(topics=[[bad, None]]), error=-32602)
        assert rpc(get, dict(blockHash=blocks[1], topics=[[]])) == events[:2]
        assert rpc(get, dict(blockhash=blocks[1], topics=[[]])) == events[:2]
        exact = rpc("eth_newFilter", dict(blockHash=blocks[1]))
        assert rpc("eth_getFilterLogs", exact) == events[:2]
        assert rpc("eth_uninstallFilter", exact)
        assert rpc("eth_uninstallFilter", watcher)
        assert ws("eth_unsubscribe", sub)["result"]
    print("Log bounds, mixed-case addresses, wildcards, polling and WebSocket criteria passed")


def erigon_logs(directory):
    directory.mkdir()
    genesis = extended_genesis()
    # Each transaction emits LOG0, LOG1(caller), LOG2(caller, 2), LOG1(3).
    genesis["alloc"][LOG_CONTRACT]["code"] = (
        "0x60006000a03360006000a160023360006000a2600360006000a1")
    latest, grouped = "erigon_getLatestLogs", "erigon_getLogsByHash"
    ascending = "erigon_getLogs"
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        address = reservation.getsockname()
    with start(directory, genesis=genesis, keep_alive=True,
               extra=("--rpc-port", str(address[1]))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        assert rpc(grouped, origin) == []
        assert rpc(grouped, ZERO) is None
        assert rpc(latest, {}, {}) == []
        assert rpc(ascending, {}) == []
        for args in ((), (None,), ([],), ({}, {})):
            rpc(ascending, *args, error=-32602)
        rpc(ascending, dict(blockHash=ZERO), error=-32000)
        for args in ((), (origin[2:],), (origin, 0)):
            rpc(grouped, *args, error=-32602)
        for args in ((), ({},), ({}, None), ([], {}), ({}, {}, {})):
            rpc(latest, *args, error=-32602)
        for opts in (dict(logCount="0x1"), dict(logCount=10001), dict(blockCount=2049),
                     dict(blockCount=-1), dict(ignoreTopicsOrder="true")):
            rpc(latest, {}, opts, error=-32602)
        rpc(latest, {}, dict(logCount=1, blockCount=1), error=-32000)
        rpc(latest, dict(blockHash=ZERO), {}, error=-32000)
        for bad in (dict(blockHash=origin, toBlock="latest"), dict(fromBlock="0x00"),
                    dict(toBlock="safe"), dict(fromBlock="finalized"), dict(toBlock="pending"),
                    dict(fromBlock="0x1", toBlock="0x0"), dict(address=[TO] * 1025),
                    dict(topics=[[ZERO] * 1025])):
            rpc(latest, bad, {}, error=-32602)
            rpc(ascending, bad, error=-32602)

        ids = [rpc("eth_sendRawTransaction", raw) for _, raw in LOG_CALLS]
        block = submit(rpc, proposal(rpc, origin, 1))
        set_head(rpc, block)
        rows = [rpc("eth_getTransactionReceipt", tx)["logs"] for tx in ids]
        assert [len(group) for group in rows] == [4, 4]
        assert rpc(grouped, block) == rows
        assert rpc(ascending, dict(blockHash=block)) == rows[0] + rows[1]
        # Newest transaction first, ascending emission order within
        # each transaction. A partial last transaction keeps its tail.
        desc = rows[1] + rows[0]
        assert [int(x["logIndex"], 16) for x in desc] == [4, 5, 6, 7, 0, 1, 2, 3]
        assert rpc(latest, dict(blockHash=block), {}) == desc
        assert rpc(latest, {}, dict(logCount=1)) == rows[1][-1:]
        assert rpc(latest, {}, dict(logCount=5)) == rows[1] + rows[0][-1:]
        assert rpc(latest, {}, dict(blockCount=0, logCount=0)) == desc
        two, three = (f"0x{n:064x}" for n in (2, 3))
        assert rpc(latest, dict(topics=[two]), {}) == []
        unordered = dict(ignoreTopicsOrder=True)
        assert rpc(latest, dict(topics=[two]), unordered) == desc[2::4]
        assert rpc(latest, dict(topics=[None]), unordered) == desc
        assert rpc(latest, dict(topics=[[None, two]]), unordered) == desc
        assert rpc(latest, dict(topics=[[None, two], three]), unordered) == desc[3::4]
        assert rpc(ascending, dict(topics=[[None, two]])) == rows[0][1:] + rows[1][1:]
        assert rpc(ascending, dict(topics=[None, two])) == [rows[0][2], rows[1][2]]
        assert rpc(latest, dict(address=TO, topics=[two]), unordered) == []
        wide = dict(topics=[[ZERO], [three], None, None, two])
        assert rpc(latest, wide, unordered) == rows[1][2:] + rows[0][2:]
        rpc(latest, wide, {}, error=-32602)
        rpc(ascending, wide, error=-32602)
        # An empty tip does not count toward a page of matching blocks.
        tip = submit(rpc, proposal(rpc, block, 2))
        set_head(rpc, tip)
        assert rpc(grouped, tip) == []
        by_time = "erigon_getBlockByTimestamp"
        # Erigon rounds forward across empty slots and clamps future timestamps.
        for stamp, height in ((0, 0), (1, 1), ("00011", 1), ("0xC", 1), (12, 1),
                              ("13", 2), ("0x18", 2), (2**64 - 1, 2)):
            for full in (False, True):
                assert rpc(by_time, stamp, full) == rpc("eth_getBlockByNumber", hex(height), full)
        for stamp in (None, True, -1, 0.5, "pending", "0x00", "0x", "", "12.0",
                      "0x10000000000000000", "18446744073709551616", "12s"):
            rpc(by_time, stamp, False, error=-32602)
        for args in ((), (12,), (12, 0), (12, False, False)):
            rpc(by_time, *args, error=-32602)
        by_number, by_hash = "erigon_getHeaderByNumber", "erigon_getHeaderByHash"
        header = rpc("eth_getHeaderByNumber", "0x1")
        assert rpc(by_hash, block) == rpc(by_number, 1) == rpc("ots_getHeaderByNumber", 1) == header
        for tag in ("latest", "latestExecuted", None, "null", 2, "0x2"):
            assert rpc(by_number, tag)["hash"] == tip
        for tag in ("1", -1, False, "0x01", 2**63):
            rpc(by_number, tag, error=-32602)
        rpc(by_number, 3, error=-32000)
        assert rpc("ots_getHeaderByNumber", 3) is None
        rpc(by_hash, ZERO, error=-32000)
        rpc(by_hash, "latest", error=-32602)
        for name in (by_hash, by_number, "ots_getHeaderByNumber"):
            rpc(name, error=-32602)
            rpc(name, block, True, error=-32602)
        assert rpc(latest, {}, {}) == desc
        assert rpc(latest, dict(fromBlock="latest"), {}) == []
        assert rpc(ascending, {}) == rows[0] + rows[1]
        assert rpc(ascending, dict(fromBlock="latest")) == []
        assert rpc(ascending, dict(toBlock="0x5")) == rows[0] + rows[1]
        assert rpc(ascending, dict(fromBlock="0xffffffff", toBlock="0xffffffff")) == []
        above = dict(fromBlock="0x100000000", toBlock="0x100000000")
        rpc(ascending, above, error=-32602)
        assert rpc(latest, above, {}) == []
        assert rpc(latest, dict(fromBlock="earliest", toBlock="0x1"), {}) == desc
        # A future upper bound scans the available overlap. Omitting
        # that bound defaults to the tip, so fromBlock alone can reverse it.
        assert rpc(latest, dict(toBlock="0x5"), {}) == desc
        assert rpc(latest, dict(fromBlock="0x3", toBlock="0x5"), {}) == []
        rpc(latest, dict(fromBlock="0x3"), {}, error=-32602)
        with websocket(address) as ws:
            assert ws(grouped, block)["result"] == rows
            assert ws(ascending, {})["result"] == rows[0] + rows[1]
            assert ws(latest, {}, {"logCount": 1})["result"] == rows[1][-1:]
            assert ws("erigon_unknown")["error"]["code"] == -32601
    print("Erigon grouped logs, newest pages, transaction tails and unordered topics passed")


def log_page_limit(directory):
    directory.mkdir()
    key = directory / "dev.key"
    key.write_text(DEV_FILE)
    key.chmod(0o400)
    genesis = extended_genesis()
    # A loop that emits 10,001 LOG0 events tests both the output cap
    # and the last page without transferring the full receipt.
    genesis["alloc"][LOG_CONTRACT]["code"] = "0x6127115b60006000a0600190038060035700"
    with start(directory, genesis=genesis, extra=("--wallet-key", str(key))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc("eth_sendTransaction", dict(LEGACY, to=LOG_CONTRACT, value="0x0", gas=hex(5_000_000)))
        block = submit(rpc, proposal(rpc, origin, 1, amount=0))
        set_head(rpc, block)
        latest = "erigon_getLatestLogs"
        tail = rpc(latest, {}, dict(logCount=3))
        assert [int(row["logIndex"], 16) for row in tail] == [9998, 9999, 10000]
        assert rpc(latest, {}, dict(logCount=1)) == tail[-1:]
        rpc(latest, {}, dict(blockCount=1), error=-32602)
        rpc("erigon_getLogs", {}, error=-32602)
        rpc("erigon_getLogsByHash", block, error=-32005)
        rpc("eth_getLogs", dict(blockHash=block), error=-32005)
    print("Log pages keep the last matching events past the full response cap")


def log_reorg(directory):
    directory.mkdir()
    alt = directory / "other"
    alt.mkdir()
    genesis = extended_genesis()
    with start(directory, genesis=genesis) as rpc, start(alt, genesis=genesis) as other:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]

        def branch(node, txs):
            parent, events = origin, []
            for n, raw in enumerate(txs, 1):
                if raw:
                    tx = node("eth_sendRawTransaction", raw)
                block = proposal(node, parent, n)
                parent = submit(node, block)
                set_head(node, parent)
                if node is other:
                    submit(rpc, block)
                if raw:
                    events.extend(node("eth_getTransactionReceipt", tx)["logs"])
            return parent, events

        first, a = branch(rpc, [raw for _, raw in LOG_CALLS])
        second, b = branch(other, [None, LOG_CALLS[0][1]])
        assert len(a) == 4 and len(b) == 2
        query = dict(fromBlock="earliest", address=LOG_CONTRACT)
        sub = rpc("eth_newFilter", query)
        # EIP-1474's spelling must keep tracking this exact hash across reorgs.
        pinned = rpc("eth_newFilter", dict(blockhash=first))
        history = ("eth_feeHistory", "0x3", "latest", [0, 50, 100])
        branches = {first: rpc(*history), second: other(*history)}
        assert branches[first]["reward"] != branches[second]["reward"]
        by_hash = {tip: (rpc("eth_getBlockByHash", tip, True), rpc("eth_getBlockReceipts", tip))
                   for tip in (first, second)}
        canonical_receipts = "erigon_getBlockReceiptsByBlockHash"
        assert rpc(canonical_receipts, origin) == []
        assert rpc(canonical_receipts, ZERO, error=-32000)["message"] == "block not found " + ZERO[2:]
        for args in ((), ("pending",), (dict(blockHash=first),), (first, False)):
            rpc(canonical_receipts, *args, error=-32602)
        # Warm both heights, replace them at the same numbers, then rewind.
        for tip, expected in ((first, a), (second, b), (first, a)):
            set_head(rpc, tip)
            old = second if tip == first else first
            assert rpc("erigon_getHeaderByNumber", 2)["hash"] == tip
            assert rpc("erigon_getHeaderByHash", old)["hash"] == old
            assert rpc("erigon_getBlockByTimestamp", 13, True) == by_hash[tip][0]
            for selector in ("latest", "0x2"):
                assert rpc("eth_getBlockByNumber", selector, True) == by_hash[tip][0]
                assert rpc("eth_getBlockReceipts", selector) == by_hash[tip][1]
            assert rpc("eth_getBlockByHash", old, True) == by_hash[old][0]
            assert rpc("eth_getBlockReceipts", {"blockHash": old}) == by_hash[old][1]
            rows = rpc(canonical_receipts, tip)
            assert rows == by_hash[tip][1] and rows[0]["logs"] == expected[-2:]
            assert all(log["blockTimestamp"] == "0x18" for log in rows[0]["logs"])
            error = rpc(canonical_receipts, old, error=-32000)
            assert error["message"] == f"the hash {old} is not cannonical"
            rpc("eth_getBlockReceipts", {"blockHash": old, "requireCanonical": True}, error=-32000)
            assert rpc(*history) == branches[tip]
            assert rpc("eth_maxPriorityFeePerGas") == branches[tip]["reward"][-1][1]
            # The same signed transaction moves from height 1 to 2. Its
            # detached sibling must disappear from canonical receipt lookups.
            shared, detached = a[0]["transactionHash"], a[2]["transactionHash"]
            receipt = rpc("eth_getTransactionReceipt", shared)
            assert receipt["logs"] == expected[:2]
            assert rpc("eth_getTransactionByHash", shared)["blockHash"] == expected[0]["blockHash"]
            # A warm result belongs to one canonical location, never to a
            # request ID. Compare individual replies with the batch path.
            lookups = [dict(jsonrpc="2.0", id=identifier, method=method, params=[shared])
                       for identifier, method in (('tx"\\\n', "eth_getTransactionByHash"),
                                                  (None, "eth_getTransactionReceipt"))]
            batch = rpc.post(json.dumps(lookups))
            assert batch[0]["result"]["blockHash"] == expected[0]["blockHash"]
            assert batch[1]["result"] == receipt
            for item, reply in zip(lookups, batch):
                assert reply["id"] == item["id"]
                assert rpc.post(json.dumps(item)) == reply
                rpc(item["method"], shared, None, error=-32602)
            sibling = rpc("eth_getTransactionReceipt", detached)
            if tip == first:
                assert sibling["logs"] == a[2:]
            else:
                assert sibling is None
            assert rpc("eth_getLogs", query) == expected
            assert rpc("eth_getFilterLogs", sub) == expected
            assert rpc("eth_getLogs", dict(blockHash=first)) == a[-2:]
            assert rpc("eth_getLogs", dict(blockHash=second)) == b
            assert rpc("eth_getFilterLogs", pinned) == a[-2:]
            # Erigon checks canonicality even after a cache hit. Its
            # block limit counts only blocks with matching logs.
            assert rpc("erigon_getLogsByHash", tip) == [expected[-2:]]
            rpc("erigon_getLogsByHash", old, error=-32603)
            rpc("erigon_getLatestLogs", dict(blockHash=old), {}, error=-32000)
            rpc("erigon_getLogs", dict(blockHash=old), error=-32000)
            rpc("erigon_getLatestLogs", dict(blockhash=old), {}, error=-32000)
            rpc("erigon_getLogs", dict(blockhash=old), error=-32000)
            assert rpc("erigon_getLogs", query) == expected
            latest = "erigon_getLatestLogs"
            assert rpc(latest, query, {}) == expected[-2:]
            assert rpc(latest, query, dict(blockCount=2)) == expected[-2:] + expected[:-2]
            assert rpc(latest, query, dict(logCount=3)) == expected[-2:] + expected[-3:-2]
            # A detached hash used as a range endpoint must never return
            # the canonical branch's logs at the same block number.
            rpc("eth_getLogs", dict(fromBlock=second), error=-32602)
        changes = rpc("eth_getFilterChanges", sub)
        assert changes == ([dict(log, removed=True) for log in a[2:] + a[:2]] + b +
                           [dict(log, removed=True) for log in b] + a)
        assert rpc("eth_getFilterChanges", pinned) == [dict(log, removed=True) for log in a[-2:]] + a[-2:]
        assert rpc("eth_uninstallFilter", pinned)
        assert rpc("eth_uninstallFilter", sub)
    print("Log ranges, detached blocks and removed log order across equal-height reorgs passed")


def pool_origins(directory):
    directory.mkdir()
    stats, entries = "txpool_besuStatistics", "txpool_besuTransactions"
    empty = dict(maxSize=4096, localCount=0, remoteCount=0)
    with start(directory) as rpc:
        assert rpc(stats) == empty and rpc(entries) == []
        for method in (stats, entries):
            rpc(method, "latest", error=-32602)
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        begin = time.time_ns() // 1_000_000
        digest = rpc("eth_sendRawTransaction", RAW)
        end = time.time_ns() // 1_000_000
        [entry] = rpc(entries)
        stamp = entry["addedToPoolAt"]
        assert stamp.endswith("Z")
        when = datetime.fromisoformat(stamp[:-1] + "+00:00")
        assert when.microsecond % 1000 == 0 and begin <= round(when.timestamp() * 1000) <= end
        assert entry == dict(hash=digest, isReceivedFromLocalSource=True, addedToPoolAt=stamp)
        assert rpc("eth_sendRawTransaction", RAW) == digest
        assert rpc(entries) == [entry] and rpc(stats) == dict(empty, localCount=1)
        set_head(rpc, submit(rpc, proposal(rpc, origin, 1)))
        assert rpc(stats) == empty and rpc("txpool_besuPendingTransactions") == []
        set_head(rpc, origin)
        [restored] = rpc("txpool_besuPendingTransactions")
        assert restored["raw"] == RAW
        assert rpc(stats) == dict(empty, localCount=1)

    # A database from before origin tracking has only the original journal.
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db, db:
        db.execute("DROP TRIGGER clear_pending_remote")
        db.execute("DROP TABLE pending_remote")
    with start(directory) as rpc:
        assert rpc(entries)[0]["hash"] == digest
        assert rpc("txpool_besuPendingTransactions") == [restored]
        assert rpc(stats) == dict(empty, localCount=1)
    print("Pool admission, duplicates, rollback and older journal recovery passed")


def estimate_hints(directory):
    from unittest.mock import patch
    directory.mkdir()
    estimate = "eth_estimateGas"
    tx = {"from": SENDER, "to": TO}
    # Pre-Amsterdam, even a plain transfer needs at least 21,000 gas.
    with start(directory, keep_alive=True) as rpc:
        for gas in ("0x0", "0x1", "0x5207"):
            hint = dict(tx, gas=gas)
            assert rpc(estimate, hint) == "0x5208"
            assert rpc(estimate, dict(hint, to=None)) == hex(53000)
            for method in ("eth_call", "eth_createAccessList"):
                rpc(method, hint, error=-32000)
        # A usable hint remains binding. An estimate must execute the
        # overridden contract and propagate reverts, even with a low hint.
        hint = dict(tx, gas="0x1")
        state = {TO: {"code": "0x6000545000"}}
        quote = rpc(estimate, hint, "latest", state)
        assert int(quote, 16) > 21000 and quote == rpc(estimate, tx, "latest", state)
        assert rpc("eth_call", dict(tx, gas=quote), "latest", state) == "0x"
        rpc(estimate, dict(tx, gas="0x5208"), "latest", state, error=-32000)
        rpc(estimate, hint, "latest", {TO: {"code": "0x60006000fd"}}, error=3)
        rpc(estimate, hint, "latest", None, {"gasLimit": "0x5207"}, error=-32000)
        priced = dict(hint, gasPrice=hex(10**9))
        funds = 21000 * 10**9
        assert rpc(estimate, priced, "latest", {SENDER: {"balance": hex(funds)}}) == "0x5208"
        rpc(estimate, priced, "latest", {SENDER: {"balance": hex(funds - 1)}}, error=-32000)
    with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP="20999"), start(directory / "cap") as rpc:
        rpc(estimate, dict(tx, gas="0x1"), error=-32000)


def exact_estimates(directory, *, amsterdam=False):
    directory.mkdir()
    genesis = extended_genesis()
    genesis["config"].update(pragueTime=0)
    if amsterdam:
        genesis["config"].update(osakaTime=0, bpo1Time=0, bpo2Time=0, amsterdamTime=0)
    with start(directory, genesis=genesis, keep_alive=True) as rpc:
        def verify(tx, expected, output="0x", **account):
            args = ["latest", {TO: account}] if account else []
            gas = rpc("eth_estimateGas", tx, *args)
            assert gas == hex(expected), (tx, gas, expected)
            # Re-running the estimator with its own result as the ceiling
            # must succeed. A smaller ceiling must fail even with refunds.
            exact = dict(tx, gas=gas)
            assert rpc("eth_estimateGas", exact, *args) == gas
            assert rpc("eth_call", exact, *args) == output
            for method in ("eth_call", "eth_estimateGas"):
                rpc(method, dict(tx, gas=hex(expected - 1)), *args, error=-32000)

        # Amsterdam charges 1,530 state gas per new byte, including 120
        # bytes for a new account and 64 bytes for a new storage slot.
        base = 15000 if amsterdam else 21000
        if amsterdam:
            # EIP-2780 permits a 12,000-gas self-transfer. Above this
            # floor the hint stays binding even if the recipient costs more.
            tx = {"from": SENDER, "to": SENDER}
            for gas in (11999, 12000):
                assert rpc("eth_estimateGas", dict(tx, gas=hex(gas))) == hex(12000)
            assert rpc("eth_estimateGas", dict(tx, to=TO, gas=hex(11999))) == hex(base)
            rpc("eth_estimateGas", dict(tx, to=TO, gas=hex(12000)), error=-32000)
        # Geth's devp2p callenv fixture stores seven environment words.
        # Two initial/final pushes, seven 14-gas steps and seven new
        # memory words cost 6 + 7 * 14 + 7 * 3 = 125 gas beyond intrinsic.
        fields = ("43", "46", "41", "48", "44", "32", "34")
        code = "0x6000" + "".join(op + "8152602001" for op in fields) + "6000f3"
        output = rpc("eth_call", dict(to=TO), "latest", {TO: dict(code=code)})
        assert len(output) == 2 + 7 * 64
        assert int(output[66:130], 16) == genesis["config"]["chainId"]
        verify(dict(to=TO), base + 125, output, code=code)

        create = 24000 + 120 * 1530 if amsterdam else 53000
        verify({}, create)
        verify(dict(data="0x00"), create + 6)
        verify(dict(data="0x6001600c60003960016000f300"), 209334 if amsterdam else 53398, "0x00")
        # The EIP-7623 calldata floor applies even when execution stops immediately.
        verify(dict(to=TO, data="0x" + "aa" * 128), base + 128 * (64 if amsterdam else 40), code="0x00")

        # The post-refund bill cannot fund the SSTORE that earns the refund.
        one = "0x" + "00" * 31 + "01"
        clear = dict(code="0x600060005500", state={ZERO: one})
        peak = base + 6 + (12100 if amsterdam else 5000)
        verify(dict(to=TO), peak, **clear)
        trace = rpc("debug_traceCall", dict(to=TO), "latest", dict(stateOverrides={TO: clear}))
        assert not trace["failed"] and trace["gas"] == peak - min(peak // 5, 11616 if amsterdam else 4800)

        # EIP-2200 requires more than 2,300 gas before the second
        # SSTORE can restore the slot and unlock any refund.
        store = 12100 + 64 * 1530 if amsterdam else 22100
        verify(dict(to=TO), base + 12 + store + 2301, code="0x6001600055600060005500")

        # With ample gas the contract writes slot zero and returns one.
        # At high - 1 the write path runs out of gas. A much lower
        # limit reaches STOP before the write and succeeds again.
        threshold = "f000" if amsterdam else "4000"
        code = "0x61" + threshold + "5a11600957005b6001600055600160005260206000f3"
        high = base + store + 46
        args = ["latest", {TO: dict(code=code)}]
        assert rpc("eth_call", dict(to=TO, gas=hex(high)), *args) == one
        error = rpc("eth_call", dict(to=TO, gas=hex(high - 1)), *args, error=-32000)
        assert error["message"] == "out of gas"
        verify(dict(to=TO, gas=hex(130000 if amsterdam else 50000)), base + 21, code=code)
        # PUSH data may resemble GAS and nested calls. A truncated
        # PUSH32 pads the missing bytes with zeros and falls off the end.
        markers = "5af1f2f4faf0f5"
        verify(dict(to=TO), base + 5, code="0x66" + markers + "5000")
        verify(dict(to=TO), base + 3, code="0x7f" + markers)
        # The GAS immediately following PUSH2 remains executable even
        # when the operand's last byte also spells GAS.
        gas_branch = code.replace(threshold, threshold[:2] + "5a", 1)
        verify(dict(to=TO, gas=hex(130000 if amsterdam else 50000)), base + 21, code=gas_branch)
        assert rpc("eth_getCode", TO) == "0x"
        assert rpc("eth_getStorageAt", TO, ZERO, "latest") == ZERO


def overrides(directory):
    def word(n):
        return "0x" + format(n, "064x")

    directory.mkdir()
    genesis = extended_genesis()
    genesis["config"].update(pragueTime=12)
    with start(directory, genesis=genesis, keep_alive=True) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)
        state_selectors(rpc, head["hash"])
        block_lookups(rpc, head["hash"])
        tag = dict(blockHash=head["hash"], requireCanonical=True)
        reader = "0x" + "09" * 20
        call = {"from": SENDER, "to": reader}
        original = rpc("eth_getProof", reader, [ZERO], tag)
        # Reth account and multiproof extensions preserve address order and
        # repeated slots. Check both absence and membership against EIP-1186.
        account = rpc("eth_getAccount", reader, tag)
        assert account == dict(balance=original["balance"], nonce=original["nonce"],
                               storageRoot=original["storageHash"], codeHash=original["codeHash"])
        assert rpc("eth_getAccountInfo", reader, tag) == dict(
            balance=original["balance"], nonce=original["nonce"], code=rpc("eth_getCode", reader, tag))
        assert rpc("eth_getAccount", TO, tag) is None
        assert rpc("eth_getAccountInfo", TO, tag) == dict(balance="0x0", nonce="0x0", code="0x")
        targets = [[reader, [ZERO, word(1), ZERO]], [TO, [ZERO]], [reader, []], [SENDER, []]]
        expected = [rpc("eth_getProof", addr, slots, tag) for addr, slots in targets]
        assert rpc("eth_getMultiProof", targets, tag) == expected
        assert rpc("eth_getMultiProof", targets) == expected
        assert rpc("eth_getMultiProof", []) == []
        for invalid in (None, [reader], [[reader, None]], [[reader, ["0x1"]]],
                        [[reader, ["0x" + "gg" * 32]]], [[reader, []]] * 1025,
                        [[reader, [ZERO] * 1024], [TO, [ZERO]]]):
            rpc("eth_getMultiProof", invalid, error=-32602)
        for name in ("eth_getAccount", "eth_getAccountInfo"):
            rpc(name, reader, error=-32602)
        assert rpc("eth_call", call, tag) == word(42)
        assert rpc("eth_call", call, tag, {reader: {"state": {}}}) == ZERO
        assert rpc("eth_call", call, tag, {reader: {"stateDiff": {word(1): word(3)}}}) == word(42)
        assert rpc("eth_call", call, tag, {reader: {"stateDiff": {ZERO: word(17)}}}) == word(17)
        # A temporary code override can read both its own balance and storage.
        account = {TO: dict(code="0x475f54015f5260205ff3", balance="0x4", nonce="0x2",
                            state={ZERO: word(8)})}
        target = dict(call, to=TO)
        assert rpc("eth_call", target, None, account) == word(12)
        access = rpc("eth_createAccessList", target, tag, account)
        assert access["accessList"] == [dict(address=TO, storageKeys=[ZERO])], access
        # Ethrex field_names_are_case_insensitive. Keep wire data and
        # storage keys intact while matching the per-account options.
        mixed = {TO: dict(Code=account[TO]["code"], Balance="0x4", NONCE="0x2",
                          StateDiff={ZERO: word(8)})}
        assert rpc("eth_call", target, tag, mixed) == word(12)
        assert rpc("eth_createAccessList", target, tag, mixed) == access
        assert rpc("eth_estimateGas", target, tag, mixed) == rpc("eth_estimateGas", target, tag, account)
        assert rpc("debug_traceCall", target, tag, dict(stateOverrides=mixed))["returnValue"] == word(12)
        assert rpc("trace_call", target, [], tag, mixed)["output"] == word(12)
        assert rpc("eth_call", call, tag, {reader: {"sTaTe": {}}}) == ZERO
        for invalid in (dict(Balance="0x1", balance="0x2"), dict(StateDiff={}, STATE={}),
                        dict(NONCE=hex(1 << 64)), dict(stAtEDiFF={ZERO: "0x1"})):
            rpc("eth_call", target, tag, {TO: invalid}, error=-32602)
        err = rpc("eth_call", target, tag, {TO: dict(BalanceOf="0x1")}, error=-32602)
        assert "BalanceOf" in err["message"], err
        # BASEFEE and BLOBBASEFEE are independent of the stored header.
        fees = {TO: {"code": "0x485f524a60205260405ff3"}}
        prices = dict(baseFeePerGas="0xb", blobBaseFee="0x7")
        assert rpc("eth_call", dict(target, gasPrice="0xc"), tag, fees, prices) == word(11) + word(7)[2:]
        # Return only at timestamp 7. Every gas-estimator trial needs the overrides.
        conditional = {TO: {"code": "0x42600714600a575f5ffd5b00"}}
        rpc("eth_call", target, tag, conditional, error=3)
        block = dict(time="0x7", number="0x1")
        gas = rpc("eth_estimateGas", target, tag, conditional, block)
        assert int(gas, 16) > 21000
        assert rpc("eth_call", dict(target, gas=gas), tag, conditional, block) == "0x"
        assert rpc("eth_call", dict(to=HASH_CONTRACT, input=ZERO), tag, None, block) == head["hash"]
        for name in ("eth_call", "eth_estimateGas"):
            rpc(name, target, tag, None, {"time": "0xc"}, error=-32000)
            rpc(name, target, tag, None, {"unsupported": "0x1"}, error=-32602)
        for name in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
            rpc(name, target, tag, {TO: dict(state={}, stateDiff={})}, error=-32602)
            rpc(name, target, tag, [], error=-32602)
            rpc(name, target, tag, {TO: dict(movePrecompileToAddress=reader)}, error=-32000)
        # This fork precedes Prague. The identity precompile can be moved,
        # while 0x0b (BLS12_G1ADD) is still an ordinary account.
        identity = "0x" + "00" * 19 + "04"
        inactive = "0x" + "00" * 19 + "0b"
        moved = {identity: dict(movePrecompileToAddress=reader, code="0x5f545f5260205ff3",
                                state={ZERO: word(7)})}
        source = dict(call, to=identity, input="0x1234")
        mixed_move = {identity: dict(MovePrecompileToAddress=reader, CoDe=moved[identity]["code"],
                                     STATE={ZERO: word(7)})}
        assert rpc("eth_call", dict(source, to=reader), tag, mixed_move) == "0x1234"
        assert rpc("eth_call", source, tag, mixed_move) == word(7)
        rpc("eth_call", source, tag, {**mixed_move, reader: {}}, error=-32000)
        for name in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
            rpc(name, source, tag, {inactive: dict(movePrecompileToAddress=reader)}, error=-32000)
        assert rpc("eth_call", dict(source, to=reader), tag, moved) == "0x1234"
        gas = rpc("eth_estimateGas", source, tag, moved)
        assert rpc("eth_call", dict(source, gas=gas), tag, moved) == word(7)
        access = rpc("eth_createAccessList", source, tag, moved)
        assert access["accessList"] == [dict(address=identity, storageKeys=[ZERO])], access
        trace = rpc("debug_traceCall", source, tag, dict(stateOverrides=moved))
        assert trace["returnValue"] == word(7)
        assert rpc("eth_call", source, tag) == "0x1234"
        rpc("eth_createAccessList", target, tag, account, block, error=-32602)
        assert rpc("eth_getProof", reader, [ZERO], tag) == original
        assert rpc("eth_getBalance", TO, tag) == rpc("eth_getTransactionCount", TO, tag) == "0x0"
        assert rpc("eth_getCode", TO, tag) == "0x"
        assert rpc("eth_getBlockByNumber", "latest", False) == head

    # BPO activation changes the blob schedule without changing the EVM revision.
    bpo = directory / "bpo"
    bpo.mkdir()
    genesis["config"].update(pragueTime=0, osakaTime=0, bpo1Time=12, bpo2Time=24)
    with start(bpo, genesis=genesis) as rpc:
        for name in ("eth_call", "eth_estimateGas"):
            rpc(name, target, "latest", None, dict(time="0xb"))
            for stamp in ("0xc", "0x18"):
                rpc(name, target, "latest", None, dict(time=stamp), error=-32000)


def check(directory):
    with start(directory) as rpc:
        genesis = rpc("eth_getBlockByNumber", "earliest", False)
        origin = genesis["hash"]
        assert rpc("eth_accounts") == []
        assert rpc("eth_coinbase") == "0x" + "00" * 20
        rpc("eth_accounts", SENDER, error=-32602)
        rpc("eth_coinbase", "latest", error=-32602)
        # Ethrex web3_sha3 vectors exercise Keccak padding and strict DATA syntax.
        assert rpc("web3_sha3", "0x") == "0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
        assert rpc("web3_sha3", "0x68656c6c6f20776f726c64") == (
            "0x47173285a8d7341e5e972fc677286384f802f8ef42a5ec5f03bbfa254cb01fad")
        for params in [[], ["0x00", "0x00"], ["68656c6c6f"], ["0x123"], ["0xzz"], [1]]:
            rpc("web3_sha3", *params, error=-32602)
        for mode, known, unknown in [("Number", "latest", "0x42"), ("Hash", origin, ZERO)]:
            count = "eth_getUncleCountByBlock" + mode
            uncle = "eth_getUncleByBlock" + mode + "AndIndex"
            assert rpc(count, known) == "0x0"
            assert rpc(count, unknown) is None
            assert rpc(uncle, known, "0x0") is None
            assert rpc(uncle, unknown, "0x0") is None
            rpc(count, known, "0x0", error=-32602)
            rpc(uncle, known, error=-32602)
            rpc(uncle, known, "0x10000000000000000", error=-32602)
        # Cancun blocks have no BAL. This differs from an unknown block and
        # from Amsterdam genesis (an empty RLP list).
        for method in ("eth_getBlockAccessList", "debug_getRawBlockAccessList",
                       "eth_getBlockAccessListByBlockNumber", "eth_getBlockAccessListRaw"):
            rpc(method, "latest", error=-32001)
        rpc("eth_getBlockAccessListByBlockHash", origin, error=-32001)
        assert rpc("eth_getBlockAccessList", "pending") is None
        assert rpc("eth_getBlockAccessList", "0x42") is None
        rpc("debug_getRawBlockAccessList", "0x42", error=-32001)

        call = {"from": SENDER, "to": TO, "gas": "0x5208"}
        legacy = rpc("eth_fillTransaction", dict(call, gasPrice="0x1"))
        assert legacy["tx"]["type"] == "0x0"
        assert legacy["raw"] == "0xdf800182520894" + TO[2:] + "8080808080"
        for kind, fields in [
            (1, dict(gasPrice="0x1", accessList=[])),
            (2, dict(maxFeePerGas="0x10")),
            (3, dict(blobVersionedHashes=["0x01" + "00" * 31])),
        ]:
            filled = rpc("eth_fillTransaction", dict(call, **fields))
            assert filled["raw"].startswith("0x0" + str(kind))
            tx = filled["tx"]
            assert tx["type"] == hex(kind) and tx["from"] == SENDER
            assert tx["nonce"] == tx["v"] == tx["r"] == tx["s"] == "0x0"
            assert tx["chainId"] == "0x7a69" and tx["gas"] == call["gas"]
        for extra in [dict(chainId="0x1"), dict(gasPrice="0x1", maxFeePerGas="0x2"),
                      dict(type="0x0", accessList=[]), dict(input="0x12", data="0x34")]:
            rpc("eth_fillTransaction", dict(call, **extra), error=-32602)
        assert rpc("txpool_inspect") == {"pending": {}, "queued": {}}
        rpc("eth_subscribe", "newHeads", error=-32601)
        rpc("eth_newFilter", {"topics": [ZERO] * 5}, error=-32602)
        rpc("eth_newFilter", {"blockHash": origin, "fromBlock": "0x0"}, error=-32602)
        logs = rpc("eth_newFilter", {"fromBlock": "0x1"})
        heads = rpc("eth_newBlockFilter")
        pending = rpc("eth_newPendingTransactionFilter", True)
        assert rpc("eth_getFilterLogs", logs) == []
        txid = rpc("eth_sendRawTransaction", RAW)
        rpc("eth_sendRawTransaction", RAW)
        by_sender = "eth_getTransactionBySenderAndNonce"
        # Reth's Otterscan lookup accepts a JSON u64 and excludes the pool.
        mined_hash = "ots_getTransactionBySenderAndNonce"
        assert rpc(mined_hash, SENDER, 0) is None
        for nonce in (None, True, -1, 0.5, "0", "0x0", 2**64):
            rpc(mined_hash, SENDER, nonce, error=-32602)
        for args in ((SENDER,), (SENDER, 0, False), (SENDER[2:], 0), (ZERO, 0)):
            rpc(mined_hash, *args, error=-32602)
        assert rpc(by_sender, SENDER, "0x0") == rpc("eth_getTransactionByHash", txid)
        assert rpc(by_sender, SENDER[:12] + SENDER[12:].upper(), "0x0")["hash"] == txid
        assert rpc(by_sender, SENDER, "0x1") is None
        assert rpc(by_sender, TO, "0x0") is None
        rpc(by_sender, SENDER, error=-32602)
        rpc(by_sender, SENDER[2:], "0x0", error=-32602)
        for nonce in (0, "0", "0x", "0x00", "0x10000000000000000"):
            rpc(by_sender, SENDER, nonce, error=-32602)
        assert rpc("debug_getRawTransactions", "latest") == []
        assert rpc("debug_getRawTransactions", ZERO) == []
        rpc("debug_getRawTransactions", error=-32602)
        assert rpc("eth_fillTransaction", call)["tx"]["nonce"] == "0x1"
        assert rpc("txpool_inspect")["pending"][SENDER]["0"].endswith("21000 gas × 2000000000 wei")
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(origin), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        method = "engine_newPayloadWithWitnessV3"
        assert method in rpc("engine_exchangeCapabilities", [])
        assert rpc(method, block, [ZERO], ZERO)["status"] == "INVALID"
        assert rpc("debug_getBadBlocks") == []
        answer = rpc(method, block, [], ZERO)
        assert answer["status"] == "VALID" and answer["witness"].startswith("0xf")
        # EIP-1898 accepts a known side block unless the caller requests canonicality.
        side = dict(blockHash=block["blockHash"], requireCanonical=False)
        strict = dict(side, requireCanonical=True)
        queries = [("eth_getProof", [SENDER, []]), ("eth_getBalance", [SENDER]),
                   ("eth_getTransactionCount", [SENDER]), ("eth_getCode", [SENDER]),
                   ("eth_getStorageAt", [TO, ZERO]), ("eth_getStorageValues", [{TO: [ZERO]}]),
                   ("eth_call", [call]), ("eth_estimateGas", [call]), ("eth_createAccessList", [call]),
                   ("eth_simulateV1", [{"blockStateCalls": [{"calls": [call]}]}]),
                   ("eth_getAccount", [SENDER]), ("eth_getAccountInfo", [SENDER]),
                   ("eth_getMultiProof", [[[SENDER, []], [TO, [ZERO]]]])]
        for name, params in queries:
            rpc(name, *params, strict, error=-32000)
            rpc(name, *params, dict(strict, blockHash=ZERO), error=-32001)
        prior = [rpc(name, *params, side) for name, params in queries]
        assert rpc("debug_getRawTransactions", side) == [RAW]
        assert rpc(mined_hash, SENDER, 0) is None
        rpc("debug_getRawTransactions", strict, error=-32000)
        assert prior[2] == "0x1" and rpc("eth_getTransactionCount", SENDER, "latest") == "0x0"
        assert rpc("eth_getFilterChanges", heads) == []
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        assert prior == [rpc(name, *params, strict) for name, params in queries]
        assert rpc("debug_getRawTransactions", strict) == [RAW]
        mined = rpc("eth_getTransactionByHash", txid)
        assert mined["blockHash"] == block["blockHash"] and rpc(by_sender, SENDER, "0x0") == mined
        assert rpc(mined_hash, SENDER, 0) == txid
        assert rpc(mined_hash, SENDER[:12] + SENDER[12:].upper(), 0) == txid
        assert rpc(mined_hash, SENDER, 2**64 - 1) is None
        assert rpc(mined_hash, TO, 0) is None
        assert rpc("eth_getFilterChanges", heads) == [block["blockHash"]]
        assert rpc("eth_getFilterChanges", heads) == []
        [tx] = rpc("eth_getFilterChanges", pending)
        assert tx["hash"] == txid and tx["blockHash"] is None
        assert rpc("eth_getFilterChanges", pending) == []
        assert rpc("eth_uninstallFilter", pending)
        assert not rpc("eth_uninstallFilter", pending)
        rpc("eth_getFilterChanges", pending, error=-32000)
        witness = rpc("debug_executionWitness", "0x1")
        assert witness["headers"] == [rpc("debug_getRawHeader", "0x0")]
        assert witness == rpc("debug_executionWitnessByBlockHash", block["blockHash"])
        # Keccak of this fixture's block header with its state root replaced.
        digest = "0xf7480e4d040ead89e0bff7aa41d70af4ada1299f80bae8a6057fdd427ae76133"
        bad = dict(block, stateRoot="0x" + "ab" * 32, blockHash=digest)
        invalid = rpc(method, bad, [], ZERO)
        assert invalid["status"] == "INVALID" and "witness" not in invalid
        assert rpc("eth_coinbase") == "0x" + "00" * 20
        assert rpc("web3_sha3", rpc("debug_getRawHeader", block["blockHash"])) == block["blockHash"]
        assert (directory / "bad" / f"0000000001-1-{digest}.txt").read_text().startswith(
            f"block 1 {digest}\nafter {origin}\n")
    # Even if the local index has a stray list, a Cancun payload body
    # must have a null blockAccessList (Amsterdam Engine API, both V2 methods).
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db, db:
        key = b"a" + bytes.fromhex(block["blockHash"][2:])
        db.execute("INSERT INTO kv(k,v) VALUES(?,?)", (key, b"\xc0"))
    with start(directory) as rpc:
        body = dict(transactions=block["transactions"], withdrawals=block["withdrawals"], blockAccessList=None)
        assert rpc("engine_getPayloadBodiesByHashV2", [block["blockHash"]]) == [body]
        assert rpc("engine_getPayloadBodiesByRangeV2", "0x1", "0x1") == [body]
        assert rpc(by_sender, SENDER, "0x0") == mined
        assert rpc(mined_hash, SENDER, 0) == txid
        [entry] = rpc("debug_getBadBlocks")
        assert entry["hash"] == digest and entry["block"]["stateRoot"] == bad["stateRoot"]
        assert entry["block"]["transactions"] == [txid]
        assert rpc("eth_getBlockByHash", digest, False) is None
        rpc("eth_getFilterChanges", heads, error=-32000)


def invalid_selectors(origin):
    # execution-apis BlockNumberOrTagOrHash and Geth's
    # TestBlockNumberOrHash_UnmarshalJSON reject padded quantities.
    return ["0x", "0x00", "0x01", "0xA", "invalidtag", 0, True, None, [], {},
            {"blockNumber": 0}, {"blockNumber": "0"}, {"blockNumber": "latest"}, {"blockNumber": "0x00"},
            {"blockNumber": "0x0", "requireCanonical": False},
            {"blockHash": origin, "blockNumber": "0x0"}, {"blockHash": origin, "extra": 0},
            {"blockHash": origin[2:]}, {"blockHash": "0x1"}, {"blockHash": "0x" + "AA" * 32},
            {"blockHash": origin, "requireCanonical": False, "extra": 0},
            {"blockHash": ZERO, "requireCanonical": "false"},
            {"blockHash": ZERO, "requireCanonical": 0}, {"blockHash": ZERO, "requireCanonical": None}]


def state_addresses(rpc, origin):
    # execution-apis schemas/base-types.yaml allows mixed-case addresses.
    mixed = SENDER[:10] + SENDER[10:].upper()
    tag = dict(blockHash=origin, requireCanonical=True)
    missing = dict(blockHash=ZERO, requireCanonical=True)
    for method, args in (("eth_getBalance", []), ("eth_getCode", []),
                         ("eth_getTransactionCount", []), ("eth_getStorageAt", ["0x0"]),
                         ("eth_getProof", [["0x0"]])):
        expected = rpc(method, SENDER, *args)
        assert rpc(method, mixed, *args, tag) == expected
        rpc(method, mixed, *args, missing, error=-32001)
        for bad in (SENDER[2:], mixed[2:], "0X" + SENDER[2:], SENDER[:-1], SENDER + "00",
                    SENDER[:-1] + "g", None, 0):
            # The caller error takes priority over a missing block or state.
            rpc(method, bad, *args, missing, error=-32602)
        rpc(method, SENDER[2:], *args, error=-32602)


def state_selectors(rpc, origin):
    state_addresses(rpc, origin)
    # Exercise the same selector across direct reads, proof construction,
    # call simulation and receipt lookup. Malformed input wins over a miss.
    # Keep the child before the Prague activation in this override fixture.
    child = dict(calls=[{"to": TO}], blockOverrides={"time": "0x1"})
    methods = [("eth_getBalance", [SENDER]), ("eth_getCode", [TO]),
               ("eth_getTransactionCount", [SENDER]), ("eth_getStorageAt", [TO, "0x0"]),
               ("eth_getStorageValues", [{TO: [ZERO]}]), ("eth_getProof", [TO, []]),
               ("eth_call", [{"to": TO}]), ("eth_estimateGas", [{"to": TO}]),
               ("eth_createAccessList", [{"to": TO}]),
               ("eth_simulateV1", [{"blockStateCalls": [child]}]),
               ("eth_getBlockReceipts", [])]
    for name, args in methods:
        expected = rpc(name, *args, "latest")
        for tag in (origin, {"blockHash": origin, "requireCanonical": True}, {"blockNumber": "0x0"}):
            assert rpc(name, *args, tag) == expected
        for tag in invalid_selectors(origin):
            if tag is None and name in ("eth_call", "eth_estimateGas", "eth_createAccessList", "eth_simulateV1"):
                assert rpc(name, *args, tag) == expected  # Optional block defaults to latest.
                continue
            rpc(name, *args, tag, error=-32602)
        for tag in ({"blockNumber": "0x10000000000000000"}, {"blockHash": ZERO}):
            if name == "eth_getBlockReceipts":
                assert rpc(name, *args, tag) is None
            elif name == "eth_simulateV1" and "blockNumber" in tag:
                rpc(name, *args, tag, error=-32000)  # Preserve the future-number simulation error.
            else:
                rpc(name, *args, tag, error=-32001)
    print("EIP-1898 selectors, unknown blocks and invalid params matched across state RPCs")


def block_lookups(rpc, origin):
    # ByNumber takes a quantity or tag. ByHash takes only a full hash.
    pairs = [("eth_getBlockBy", [False]), ("eth_getHeaderBy", []),
             ("eth_getBlockTransactionCountBy", []), ("eth_getUncleCountByBlock", []),
             ("eth_getTransactionByBlock", ["0x0"]), ("eth_getRawTransactionByBlock", ["0x0"]),
             ("eth_getUncleByBlock", ["0x0"])]
    for prefix, args in pairs:
        indexed = args == ["0x0"]
        suffix = "AndIndex" if indexed else ""
        number = prefix + "Number" + suffix
        hashed = prefix + "Hash" + suffix
        assert rpc(number, "0x0", *args) == rpc(hashed, origin, *args)
        for tag in ({"blockHash": origin}, {"blockNumber": "0x0"}, ZERO, "0x00", 0):
            rpc(number, tag, *args, error=-32602)
        for tag in (origin[2:], "0x" + "AB" * 32, "0x1", "latest", {"blockHash": origin}):
            rpc(hashed, tag, *args, error=-32602)
        # A 64-digit quantity is an unknown height even if it spells
        # the hash of an existing block. Padded numbers are malformed.
        if origin[2] == "0":
            rpc(number, origin, *args, error=-32602)
        else:
            assert rpc(number, origin, *args) is None
        assert rpc(number, "0x1" + "0" * 64, *args) is None
        if indexed:
            for method, tag in ((number, "0x1"), (hashed, ZERO)):
                for index in (0, "0", "0x00", "0xA", None, "0x10000000000000000"):
                    rpc(method, tag, index, error=-32602)
                assert rpc(method, tag, "0xffffffffffffffff") is None

    # Required parameters are validated before the DB lookup.
    for method, tag in (("eth_getBlockByNumber", "0x1"), ("eth_getBlockByHash", ZERO)):
        for args in ([], [1], ["false"], [None], [True, False]):
            rpc(method, tag, *args, error=-32602)
        assert rpc(method, tag, False) is None
    for method in ("eth_getTransactionByHash", "eth_getTransactionReceipt",
                   "eth_getRawTransactionByHash", "debug_getRawTransaction"):
        rpc(method, origin[2:], error=-32602)
        rpc(method, ZERO, "0x0", error=-32602)
    for method in ("debug_getRawHeader", "debug_getRawBlock", "debug_getRawReceipts"):
        assert rpc(method, origin) == rpc(method, "0x0")
        rpc(method, ZERO, False, error=-32602)
    print("Block number, hash, hydration and transaction index types passed")


def reth_bal(rpc, origin, block, rows):
    # Pinned Reth rpc-eth-api/src/core.rs accepts B256, BlockNumberOrTag
    # and BlockId respectively. The raw path reports missing headers.
    by_hash = "eth_getBlockAccessListByBlockHash"
    by_number = "eth_getBlockAccessListByBlockNumber"
    raw = "eth_getBlockAccessListRaw"
    digest, encoded = block["blockHash"], block["blockAccessList"]
    for method, arg in ((by_hash, origin), (by_number, "0x0"), (raw, origin)):
        rpc(method, error=-32602)
        rpc(method, arg, False, error=-32602)
        rpc(method, None, error=-32602)
    for arg in ("0x0", "latest", "pending", dict(blockHash=origin), origin[2:], "0x" + "gg" * 32):
        rpc(by_hash, arg, error=-32602)
    for arg in (digest, dict(blockNumber="0x0"), 0, "0x00", "0x10000000000000000", "unknown"):
        rpc(by_number, arg, error=-32602)
    assert rpc(by_hash, origin) == rpc(by_number, "earliest") == []
    assert rpc(by_hash, ZERO) is None
    for tag in ("0x1", "0xffffffffffffffff", "pending", "safe", "finalized"):
        assert rpc(by_number, tag) is None
    assert rpc(by_number, "latest") == [] and rpc(by_hash, digest) == rows
    assert rpc(raw, dict(blockNumber="0x0")) == "0xc0"
    assert rpc(raw, dict(blockHash=digest)) == encoded
    rpc(raw, dict(blockHash=digest, requireCanonical=True), error=-32000)
    rpc(raw, dict(blockHash=ZERO, requireCanonical=1), error=-32602)
    for tag in ("pending", ZERO, "0x1"):
        rpc(raw, tag, error=-32001)


def check_bal_selectors(rpc, origin, block, rows):
    reth_bal(rpc, origin, block, rows)
    invalid = invalid_selectors(origin)
    methods = [("eth_getBlockAccessList", [], rows),
               ("debug_getRawBlockAccessList", "0xc0", block["blockAccessList"])]
    side = dict(blockHash=block["blockHash"])
    strict = dict(side, requireCanonical=True)
    # Besu's block-access-list fixtures compare the complete error object.
    bad = dict(code=-32602, message="Invalid block param (block not found)")
    for method, empty, expected in methods:
        assert rpc(method, error=-32602) == bad
        assert rpc(method, "latest", "0x0", error=-32602) == bad
        for selector in invalid:
            assert rpc(method, selector, error=-32602) == bad
        # A selector object belongs inside the positional parameter array.
        request = dict(jsonrpc="2.0", id=4, method=method, params={"blockNumber": "0x0"})
        outer = dict(code=-32602, message="params must be an array")
        assert rpc.post(json.dumps(request)) == dict(jsonrpc="2.0", id=4, error=outer)
        for selector in ("earliest", dict(blockNumber="0x0"), dict(blockHash=origin, requireCanonical=True)):
            assert rpc(method, selector) == empty
        # A number beyond the chain's index range cannot resolve to a low
        # block by truncation. The raw getter has no nullable result.
        for selector in ("pending", "safe", "finalized", ZERO, "0x10000000000000000",
                         dict(blockNumber="0x10000000000000001"), dict(blockNumber="0x" + "f" * 64)):
            if method == "eth_getBlockAccessList":
                assert rpc(method, selector) is None
            else:
                assert rpc(method, selector, error=-32001) == dict(code=-32001, message="Resource not found")
        assert rpc(method, side) == rpc(method, dict(side, requireCanonical=False)) == expected
        rpc(method, strict, error=-32000)
    # Resolving a hash depends on canonicality at request time.
    rpc("engine_forkchoiceUpdatedV4", fc(block["blockHash"], block["blockHash"]), None)
    for method, _, expected in methods:
        for selector in (strict, "safe", "finalized", "latest", {"blockNumber": "0x1"}):
            assert rpc(method, selector) == expected
    for tag in ("0x1", "latest", "safe", "finalized"):
        assert rpc("eth_getBlockAccessListByBlockNumber", tag) == rows
    assert rpc("eth_getBlockAccessListRaw", strict) == block["blockAccessList"]
    print("BAL selectors, pending, out-of-range numbers and canonicality passed")


def amsterdam(directory):
    directory.mkdir()
    g = extended_genesis()
    g["config"].update(pragueTime=0, osakaTime=0, amsterdamTime=0, bpo1Time=0, bpo2Time=0)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                    "0x0000bbddc7ce488642fb579f8b00f3a590007251",
                    "0x0000bff46984e3725691fa540a8c7589300d8282",
                    "0x000064d678505ad48f8ccb093bc65613800e8282"):
        g["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    # Store 42 in existing slot 1 and read slot 2. Both arrive in the BAL
    # as short RLP integers but are 32-byte data in the JSON response.
    g["alloc"][LOG_CONTRACT].update(code="0x602a6001556002545000", storage={"0x1": "0x7"})
    with start(directory, genesis=g, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        assert rpc("debug_getRawBlockAccessList", origin) == "0xc0"
        assert rpc("eth_getBlockAccessList", "0x0") == []
        rpc("eth_sendRawTransaction", LOG_CALLS[0][1])
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[], targetGasLimit=g["gasLimit"],
                     slotNumber="0x1")
        choice = rpc("engine_forkchoiceUpdatedV4", fc(origin), attrs)
        result = rpc("engine_getPayloadV6", choice["payloadId"])
        block = result["executionPayload"]
        status = rpc("engine_newPayloadWithWitnessV5", block, [], ZERO, result["executionRequests"])
        assert status["status"] == "VALID"
        assert rpc("debug_getRawBlockAccessList", block["blockHash"]) == block["blockAccessList"]
        rows = rpc("eth_getBlockAccessList", block["blockHash"])
        [account] = [row for row in rows if row["address"] == LOG_CONTRACT]
        assert account["storageReads"] == ["0x" + "00" * 31 + "02"], account
        assert account["storageChanges"] == [
            {"key": "0x" + "00" * 31 + "01", "changes": [
                {"index": "0x1", "value": "0x" + "00" * 31 + "2a"}]}]
        check_bal_selectors(rpc, origin, block, rows)
        changes = "reth_getBalanceChangesInBlock"
        tip = block["blockHash"]
        addresses = {row["address"] for row in rows}
        assert {SENDER, TO, LOG_CONTRACT} <= addresses
        expected = {}
        for address in addresses:
            balance = rpc("eth_getBalance", address, tip)
            if balance != rpc("eth_getBalance", address, origin):
                expected[address] = balance
        assert expected and LOG_CONTRACT not in expected
        assert rpc(changes, tip) == expected == rpc(changes, "latest")
        body = dict(transactions=block["transactions"], withdrawals=block["withdrawals"])
        complete = dict(body, blockAccessList=block["blockAccessList"])
        assert rpc("engine_getPayloadBodiesByHashV2", [block["blockHash"]]) == [complete]
        assert rpc("engine_getPayloadBodiesByRangeV2", "0x1", "0x1") == [complete]

    # The block and parent state are retained. Lose only the local access list,
    # first by dropping the row and then by substituting a stale empty list.
    path = directory / "chain.sqlite"
    block_id = bytes.fromhex(block["blockHash"][2:])
    key = b"a" + block_id
    # With the access list intact, a missing post-state must fall back
    # to execution against the parent without repairing the database.
    root_key = b"s" + bytes.fromhex(block["stateRoot"][2:])
    with closing(sqlite3.connect(path)) as db, db:
        root, = db.execute("SELECT v FROM kv WHERE k=?", (root_key,)).fetchone()
        assert db.execute("DELETE FROM kv WHERE k=?", (root_key,)).rowcount == 1
    with start(directory, genesis=g, keep_alive=True) as rpc:
        assert rpc(changes, tip) == expected
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO kv(k,v) VALUES(?,?)", (root_key, root))
    for stale in (False, True):
        with closing(sqlite3.connect(path)) as db, db:
            if stale:
                db.execute("INSERT INTO kv(k,v) VALUES(?,?)", (key, b"\xc0"))
            else:
                assert db.execute("DELETE FROM kv WHERE k=?", (key,)).rowcount == 1
        with start(directory, genesis=g, keep_alive=True) as rpc:
            # V2 preserves order, duplicates and body data without exposing
            # the missing or stale BAL. Debug can still re-execute it.
            partial = dict(body, blockAccessList=None)
            ids = [block["blockHash"], ZERO, block["blockHash"]]
            assert rpc("engine_getPayloadBodiesByHashV2", ids) == [partial, None, partial]
            assert rpc("engine_getPayloadBodiesByRangeV2", "0x1", "0x2") == [partial]
            assert rpc("debug_getRawBlockAccessList", block["blockHash"]) == block["blockAccessList"]
            assert rpc("eth_getBlockAccessList", "latest") == rows
            assert rpc("eth_getBlockAccessListByBlockNumber", "latest") == rows
            assert rpc("eth_getBlockAccessListByBlockHash", block["blockHash"]) == rows
            assert rpc("eth_getBlockAccessListRaw", "latest") == block["blockAccessList"]
            assert rpc(changes, tip) == expected
            assert rpc("eth_getStorageAt", LOG_CONTRACT, "0x1") == "0x" + "2a".zfill(64)
        with closing(sqlite3.connect(path)) as db:
            # Read-only recovery never writes back the reconstructed list.
            stored = db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
            assert stored == ((b"\xc0",) if stale else None)

    # A corrupt body cannot produce a verified result or a caller parameter error.
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("UPDATE kv SET v=x'c0' WHERE k=?", (b"b" + block_id,)).rowcount == 1
    with start(directory, genesis=g, keep_alive=True) as rpc:
        for method in ("eth_getBlockAccessList", "debug_getRawBlockAccessList",
                       "eth_getBlockAccessListByBlockHash", "eth_getBlockAccessListRaw",
                       "debug_getRawExecutionRequests", changes):
            rpc(method, block["blockHash"], error=-32603)
        rpc("eth_getBlockAccessListByBlockNumber", "latest", error=-32603)
    print("Missing and stale block access lists recovered without persisting execution writes")


@contextmanager
def websocket(address, expected=101, authority=None, extra="", close_reason=None, close_code=1011):
    authority = authority or "127.0.0.1:" + str(address[1])
    with socket.create_connection(address, timeout=3) as connection:
        key = base64.b64encode(os.urandom(16)).decode()
        upgrade = (f"GET / HTTP/1.1\r\nHost: {authority}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                   f"Sec-WebSocket-Key: {key}\r\n{extra}\r\n")
        connection.sendall(upgrade.encode())
        with connection.makefile("rb") as reader:
            status = reader.readline().split()[1]
            assert int(status) == expected, status
            while reader.readline() not in (b"\r\n", b""):
                pass

            def send(body):
                data = json.dumps(body).encode()
                size = bytes([128 + len(data)]) if len(data) < 126 else b"\xfe" + len(data).to_bytes(2, "big")
                mask = os.urandom(4)
                framed = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
                connection.sendall(b"\x81" + size + mask + framed)

            def call(method=None, *params):
                if method is not None:
                    send(method if isinstance(method, list) else dict(
                        jsonrpc="2.0", id=1, method=method, params=params))
                first, size = reader.read(2)
                assert first == 0x81 and size <= 126
                if size == 126:
                    size = int.from_bytes(reader.read(2), "big")
                return json.loads(reader.read(size))

            call.send = send
            yield call
            if close_reason is not None:
                first, size = reader.read(2)
                assert first == 0x88 and size <= 125
                code = close_code.to_bytes(2, "big")
                assert reader.read(size) == code + close_reason.encode()
                connection.sendall(bytes([0x88, 0x82, 1, 2, 3, 4, code[0] ^ 1, code[1] ^ 2]))
            elif expected == 101:
                # Close with code 1000 and a four-byte mask.
                connection.sendall(bytes([0x88, 0x82, 1, 2, 3, 4, 2, 234]))
                assert reader.read(4) == bytes([0x88, 2, 3, 232])


def read_arity(public):
    # execution-apis eth/client.yaml and eth/capabilities.yaml, EIP-1474 web3.
    methods = ("web3_clientVersion", "net_version", "net_listening", "net_peerCount",
               "eth_chainId", "eth_syncing", "eth_blockNumber", "eth_capabilities")
    for method in methods:
        request = dict(jsonrpc="2.0", method=method)
        replies = public([dict(request, id=0), dict(request, id=1, params=[]),
                          dict(request, id=2, params=[None]), dict(request, id=3, params=["latest"])])
        assert len(replies) == 4
        by_id = {reply["id"]: reply for reply in replies}
        assert by_id[0]["result"] == by_id[1]["result"], method
        for i in (2, 3):
            reply = by_id[i]
            assert "error" in reply and "result" not in reply, (method, reply)
            assert reply["error"]["code"] == -32602, (method, reply)


def rpc_notifications(directory):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        address = reservation.getsockname()
    notice = dict(jsonrpc="2.0", method="web3_clientVersion")
    unknown = dict(notice, method="test_echo", params=["x", 99])
    with start(directory, extra=("--rpc-port", str(address[1])), keep_alive=True) as rpc, \
            closing(http.client.HTTPConnection(*address, timeout=3)) as conn:
        def public(body):
            conn.request("POST", "/", json.dumps(body), {"Content-Type": "application/json"})
            reply = conn.getresponse()
            assert reply.status == 200
            data = reply.read()
            if not data:
                return None
            result = json.loads(data)
            assert result is not None
            return result

        read_arity(public)

        # Besu JsonRpcHttpServiceTest.notification, nullId and batchRequestWithNotifications.
        assert public(notice) is None
        sock = conn.sock
        version = rpc("web3_clientVersion")
        assert public(dict(notice, id=None)) == dict(jsonrpc="2.0", id=None, result=version)
        assert public([dict(notice, id=2), notice, dict(notice, id=3, method="net_version")]) == [
            dict(jsonrpc="2.0", id=2, result=version), dict(jsonrpc="2.0", id=3, result="31337")]
        # Geth and Erigon rpc/testdata/reqresp-batch.js. Even failed calls are silent.
        assert public([unknown]) is None
        assert public(dict(notice, method="eth_getBlockByNumber", params=["latest", False])) is None
        assert public([notice, unknown, dict(notice, method="eth_getBalance", params=[])]) is None
        assert public([notice] * 32) is None
        assert public([notice] * 33)["error"]["code"] == -32600
        assert public([])["error"]["code"] == -32600
        assert sock and conn.sock is sock

        invalid = [None, {}, {"jsonrpc": "2.0"}, dict(notice, jsonrpc="1.0"),
                   dict(notice, method=42), dict(notice, params=3), dict(notice, params=None)]
        malformed = public([notice, *invalid, unknown, dict(notice, id="ok")])
        assert len(malformed) == len(invalid) + 1
        for reply in malformed[:-1]:
            assert reply["id"] is None and reply["error"]["code"] == -32600
        assert malformed[-1] == dict(jsonrpc="2.0", id="ok", result=version)
        missing = public({"id": 1})
        assert missing["id"] == 1 and missing["error"]["code"] == -32600
        assert public(dict(notice, id="bad", params=42))["error"]["code"] == -32600
        assert public(dict(notice, id=3, method="eth_getBalance", params=[]))["error"]["code"] == -32602

        # An invalid ID must not dispatch the call. A missing ID must dispatch it.
        unregister = dict(notice, method="eth_uninstallFilter", params=[rpc("eth_newBlockFilter")])
        for bad in (True, False, [], {}):
            reply = public(dict(unregister, id=bad))
            assert reply["id"] is None and reply["error"]["code"] == -32600
        assert public(dict(unregister, id=None))["result"] is True
        unregister["params"] = [rpc("eth_newBlockFilter")]
        assert public(unregister) is None
        assert public(dict(unregister, id="again"))["result"] is False

        # Authentication runs before classifying a notification.
        unregister["params"] = [rpc("eth_newBlockFilter")]
        rpc.post(json.dumps(unregister), forged=True)
        assert rpc("eth_getFilterChanges", *unregister["params"]) == []
        rpc.post(json.dumps([unregister, unknown]), notification=True)
        assert not rpc("eth_uninstallFilter", *unregister["params"])
        assert rpc.post(json.dumps([notice, dict(notice, id=7)])) == [
            dict(jsonrpc="2.0", id=7, result=version)]

        # A subsequent call is a barrier. No empty WebSocket frame may precede it.
        with websocket(address) as ws:
            sub = ws("eth_subscribe", "newHeads")["result"]
            ws.send(dict(notice, method="eth_unsubscribe", params=[sub]))
            ws.send([notice, unknown])
            assert ws("eth_unsubscribe", sub) == dict(jsonrpc="2.0", id=1, result=False)
            assert ws([notice, dict(notice, id=None)]) == [dict(jsonrpc="2.0", id=None, result=version)]
    print("JSON-RPC notifications, batch filtering, IDs, authentication and socket reuse passed")


def graceful_shutdown(directory):
    directory.mkdir()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        address = reservation.getsockname()
    extra = ("--rpc-port", str(address[1]), "--rpc-txsync-max-ms", "60000",
             "--retain-states", "3", "--prune-interval", "3")
    method = "eth_sendRawTransactionSync"

    def public(raw):
        body = dict(jsonrpc="2.0", id=1, method=method, params=[raw, 60000])
        with closing(http.client.HTTPConnection(*address, timeout=5)) as conn:
            conn.request("POST", "/", json.dumps(body), {"Content-Type": "application/json"})
            reply = conn.getresponse()
            assert reply.status == 200
            return json.loads(reply.read())["error"]

    genesis = extended_genesis()
    with start(directory, genesis=genesis, extra=extra) as rpc, ThreadPoolExecutor(2) as pool:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        tip = submit(rpc, proposal(rpc, origin, 1))
        set_head(rpc, tip)
        other = LOG_CALLS[1][1]
        hashes = [rpc("web3_sha3", raw) for raw in (RAW, other)]
        with websocket(address, close_reason="server stopping", close_code=1001) as ws:
            assert ws("eth_blockNumber")["result"] == "0x1"
            waits = [pool.submit(rpc, method, RAW, 60000, error=-32000), pool.submit(public, other)]
            until = time.monotonic() + 3
            while rpc("txpool_status")["pending"] != "0x2":
                assert time.monotonic() < until
                time.sleep(.01)
            assert not any(wait.done() for wait in waits)
            rpc.process.terminate()
        for wait, tx in zip(waits, hashes):
            assert wait.result(timeout=3) == dict(code=-32000, message="server shutting down", data=tx)
        assert rpc.process.wait(timeout=3) == 0

    # Verify a clean close before SQLite has any opportunity to recover on reopen.
    wal = directory / "chain.sqlite-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    with start(directory, genesis=genesis, extra=extra) as rpc:
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == tip
        assert [rpc("eth_getRawTransactionByHash", tx) for tx in hashes] == [RAW, other]
        rpc.process.send_signal(signal.SIGINT)
        assert rpc.process.wait(timeout=3) == 0
    # Engine-only shutdown immediately after the listener announcement.
    with start(directory, genesis=genesis) as rpc:
        rpc.process.terminate()
        assert rpc.process.wait(timeout=3) == 0
    print("Clean Engine and RPC shutdown, receipt cancellation and durable restart passed")


def websocket_checks(directory):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        address = reservation.getsockname()
    with start(directory, extra=("--rpc-port", str(address[1]))) as engine:
        with websocket(address, 403, extra="Origin: https://example.org\r\n"), \
                websocket(address, 403, "example.org"):
            pass
        with ExitStack() as stack:
            clients = []
            for _ in range(4):
                call = stack.enter_context(websocket(address))
                assert call("eth_chainId")["result"] == "0x7a69"
                assert call("eth_protocolVersion")["result"] == "0x47"
                clients.append(call)
            assert clients[0]("eth_subscribe", "unknown")["error"]["code"] == -32602
            assert clients[0]("debug_subscribe", "traceChain", "0x0", "latest")["error"]["code"] == -32601
            assert clients[0]("debug_unsubscribe", "0x1")["error"]["code"] == -32601
            assert clients[0]("engine_exchangeCapabilities", [])["error"]["code"] == -32601
            assert clients[0]("debug_codeByHash", ZERO)["error"]["code"] == -32601
            assert clients[0]("debug_chainConfig")["error"]["code"] == -32601
            assert clients[0]("debug_intermediateRoots", ZERO)["error"]["code"] == -32601
            assert clients[0]("debug_traceBadBlock", ZERO)["error"]["code"] == -32601
            assert clients[0]("reth_getBalanceChangesInBlock", ZERO)["error"]["code"] == -32601
            assert clients[0]("ots_getTransactionError", ZERO)["error"]["code"] == -32601
            assert clients[0]("ots_getContractCreator", SENDER)["error"]["code"] == -32601
            assert clients[0]("ots_traceTransaction", ZERO)["error"]["code"] == -32601
            assert clients[0]("ots_getInternalOperations", ZERO)["error"]["code"] == -32601
            assert clients[0]("ots_hasCode", SENDER)["result"] is False
            genesis = clients[0]("erigon_getBlockByTimestamp", 0, False)["result"]
            assert clients[0]("erigon_blockNumber")["result"] == "0x0"
            assert clients[0]("erigon_forks")["result"] == dict(
                genesis=genesis["hash"], heightForks=[], timeForks=None)
            assert clients[0]("erigon_getBlockReceiptsByBlockHash", genesis["hash"])["result"] == []
            for name in ("erigon_getHeaderByNumber", "ots_getHeaderByNumber"):
                assert clients[0](name, 0)["result"]["hash"] == genesis["hash"]
            assert clients[0]("erigon_getHeaderByHash", genesis["hash"])["result"]["number"] == "0x0"
            empty = clients[0]("ots_getBlockTransactions", "earliest", 0, 1)["result"]
            assert empty["fullblock"]["transactionCount"] == 0 and empty["receipts"] == []
            details = clients[0]("ots_getBlockDetails", "earliest")["result"]
            assert clients[0]("ots_getBlockDetailsByHash", details["block"]["hash"])["result"] == details
            assert clients[0]("ots_getTransactionBySenderAndNonce", SENDER, 0)["result"] is None
            assert clients[0]("ots_unknown")["error"]["code"] == -32601
            assert clients[0]("debug_getRawTransactions", "latest")["result"] == []
            method = "debug_getRawExecutionRequests"
            assert clients[0](method, "latest")["result"] == engine(method, "latest")
            for method in ("txpool_besuStatistics", "txpool_besuTransactions",
                           "txpool_besuPendingTransactions"):
                assert clients[0](method)["result"] == engine(method)
            sub = clients[0]("eth_subscribe", "newHeads")["result"]
            assert not clients[1]("eth_unsubscribe", sub)["result"]
            assert clients[0]("eth_unsubscribe", sub)["result"]
            with websocket(address, 503):
                pass
            # Ordinary HTTP and Engine requests still have workers.
            conn = http.client.HTTPConnection(*address, timeout=3)
            body = json.dumps(dict(jsonrpc="2.0", id=1, method="eth_chainId", params=[]))
            conn.request("POST", "/", body, {"Content-Type": "application/json"})
            assert json.loads(conn.getresponse().read())["result"] == engine("eth_chainId")
            conn.close()
        with websocket(address) as call:
            assert call("eth_chainId")["result"] == "0x7a69"
            assert call("eth_subscribe", "newPendingTransactions", {})["error"]["code"] == -32602
            ids = [call("eth_subscribe", "newPendingTransactions", flag)["result"]
                   for flag in (None, True)]
            digest = engine("eth_sendRawTransaction", RAW)
            pending = engine("eth_getTransactionByHash", digest)
            assert pending["blockTimestamp"] is None
            for sub, expected in zip(ids, (digest, pending)):
                assert call()["params"] == {"subscription": sub, "result": expected}
            for sub in ids:
                assert call("eth_unsubscribe", sub)["result"]


def receipt_subscriptions(directory):
    directory.mkdir()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        address = reservation.getsockname()
    with start(directory, genesis=extended_genesis(),
               extra=("--rpc-port", str(address[1]))) as rpc, websocket(address) as ws:
        subscribe = ("eth_subscribe", "transactionReceipts")
        for query in ({"transactionHash": ZERO}, {"transactionHashes": [], "address": TO}):
            assert ws(*subscribe, query)["error"]["code"] == -32602
        for hashes in (None, ZERO, [None], [ZERO[2:]], [ZERO, "0x" + "AA" * 32],
                       [ZERO, "0x01"], [ZERO] * 201):
            assert ws(*subscribe, {"transactionHashes": hashes})["error"]["code"] == -32602

        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        ids = [rpc("eth_sendRawTransaction", raw) for _, raw in LOG_CALLS]
        block = proposal(rpc, origin, 1)
        assert len(block["transactions"]) == 2
        all_ids = [ws(*subscribe, *args)["result"] for args in
                   ((), ({},), ({"transactionHashes": []},))]
        single = ws(*subscribe, {"transactionHashes": [ids[1]] * 200})["result"]
        miss = ws(*subscribe, {"transactionHashes": [ZERO]})["result"]
        set_head(rpc, submit(rpc, block))
        receipts = rpc("eth_getBlockReceipts", "latest")
        assert len(receipts) == 2
        expected = {sub: receipts for sub in all_ids}
        expected[single] = [rpc("eth_getTransactionReceipt", ids[1])]
        while expected:
            event = ws()
            assert event["method"] == "eth_subscription"
            params = event["params"]
            assert params["result"] == expected.pop(params["subscription"])
        # A non-matching filter must not have sent an extra notification.
        assert ws("eth_unsubscribe", miss)["result"]


def intermediate_roots(directory):
    from ancestor import change
    from frame import rlp
    from peer_packets import data

    directory.mkdir()
    method = "debug_intermediateRoots"
    spec = extended_genesis()
    spec["alloc"][LOG_CONTRACT]["code"] = "0x5f546001015f5500"  # increment storage slot zero
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        assert rpc(method, origin, error=-32000)["message"] == "genesis is not traceable"
        assert rpc(method, ZERO, error=-32000)["message"] == f"block {ZERO} not found"
        for args in ((), ("latest",), (origin[2:],), (origin, []), (origin, None, None)):
            rpc(method, *args, error=-32602)

        def sibling(n, withdrawals):
            attrs = dict(timestamp="0xc", prevRandao=f"0x{n:064x}", suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=withdrawals)
            job = rpc("engine_forkchoiceUpdatedV3", fc(origin), attrs)
            block = rpc("engine_getPayloadV3", job["payloadId"])["executionPayload"]
            submit(rpc, block)
            return block

        empty = sibling(0, [])
        assert rpc(method, empty["blockHash"]) is None  # Geth's nil slice
        rpc("eth_sendRawTransaction", LOG_CALLS[0][1])
        one = sibling(1, [])
        rpc("eth_sendRawTransaction", LOG_CALLS[1][1])
        two = sibling(2, [])
        paid = sibling(3, [dict(index="0x0", validatorIndex="0x1", address=TO, amount="0x1")])
        assert one["transactions"] == two["transactions"][:1]
        assert paid["transactions"] == two["transactions"] == [raw for _, raw in LOG_CALLS]
        expected = [one["stateRoot"], two["stateRoot"]]
        assert len(set(expected + [paid["stateRoot"]])) == 3
        assert rpc(method, one["blockHash"]) == expected[:1]
        assert rpc(method, two["blockHash"], None) == expected
        assert rpc(method, paid["blockHash"], dict(timeout="2s")) == expected
        rpc(method, paid["blockHash"], dict(timeout="0s"), error=-32000)
        assert rpc("eth_blockNumber") == "0x0"
        set_head(rpc, paid["blockHash"])
        assert rpc(method, paid["blockHash"]) == expected

        # Retain a bad sibling with a repeated sender nonce. The two-key
        # transaction trie branches at nibble 8 (RLP 0) and 0 (RLP 1).
        def hashed(value):
            return rpc("web3_sha3", "0x" + rlp(value).hex())

        branch = [b""] * 17
        raw = data(one["transactions"][0])
        branch[8] = data(hashed([b"\x30", raw]))
        branch[0] = data(hashed([b"\x31", raw]))
        header = data(rpc("debug_getRawHeader", two["blockHash"]))
        trace = "debug_traceBadBlock"
        for digest in (ZERO, two["blockHash"], paid["blockHash"]):
            assert rpc(trace, digest, error=-32000)["message"] == f"bad block {digest} not found"
        for args in ((), ("latest",), (origin[2:],), (origin, []), (origin, None, None)):
            rpc(trace, *args, error=-32602)

        # Corrupt only the state commitment. Both signed storage increments
        # should replay from the parent in order even though import failed.
        wrong, _ = change(rpc, (two, header), 3, "stateRoot", "0x" + "ab" * 32)
        assert rpc("engine_newPayloadV3", wrong, [], ZERO)["status"] == "INVALID"
        rejected = wrong["blockHash"]
        logs = rpc("debug_traceBlockByHash", two["blockHash"])
        assert len(logs) == 2 and all(row["result"]["structLogs"] for row in logs)
        assert rpc(trace, rejected) == rpc(trace, rejected, None) == logs
        opts = dict(tracer="callTracer")
        calls = rpc("debug_traceBlockByHash", two["blockHash"], opts)
        assert rpc(trace, rejected, opts) == calls
        rpc(trace, rejected, dict(timeout="0s"), error=-32000)
        assert rpc("eth_getBlockByHash", rejected, False) is None

        bad, _ = change(rpc, (two, header), 4, "transactionsRoot", hashed(branch))
        del bad["transactionsRoot"]
        bad["transactions"] = one["transactions"] * 2
        reply = rpc("engine_newPayloadV3", bad, [], ZERO)
        assert reply["status"] == "INVALID" and "tx 1" in reply["validationError"], reply
        assert rpc(method, bad["blockHash"]) == expected[:1]
        # Only intermediateRoots may return a partial result for invalid nonce.
        rpc(trace, bad["blockHash"], opts, error=-32000)
        assert rpc("eth_getBlockByNumber", "latest", False)["stateRoot"] == paid["stateRoot"]
    with start(directory, genesis=spec) as rpc:
        assert rpc(method, bad["blockHash"]) == expected[:1]
        assert rpc(trace, rejected, opts) == calls


def trace_chain(directory):
    from unittest.mock import patch
    from bogota_tracing import install
    from frame import signed
    from inclusion import attrs

    def listen():
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            address = reservation.getsockname()
        return address, ("--rpc-port", str(address[1]), "--rpc-trace")

    def event(sub, n, rows):
        item = dict(block=hex(n), hash=ids[n], traces=rows)
        return dict(jsonrpc="2.0", method="debug_subscription", params=dict(subscription=sub, result=item))

    subscribe = "debug_subscribe", "traceChain"
    address, extra = listen()
    directory.mkdir()
    with start(directory, genesis=extended_genesis(), extra=(*extra, "--retain-states", "2")) as rpc:
        ids = [rpc("eth_getBlockByNumber", "latest", False)["hash"]]
        hashes = []
        for n, raw in enumerate((RAW, None, LOG_CALLS[1][1], None), 1):
            if raw:
                hashes.append(rpc("eth_sendRawTransaction", raw))
            ids.append(submit(rpc, proposal(rpc, ids[-1], n)))
            set_head(rpc, ids[-1])
        before = rpc("eth_getBlockByNumber", "latest", False)
        rpc(*subscribe, "0x0", "latest", error=-32601)
        config = dict(tracer="callTracer", tracerConfig={"withLog": True})
        with websocket(address) as call, websocket(address) as other:
            assert call("ots_getTransactionError", hashes[0])["result"] == "0x"
            assert len(call("debug_intermediateRoots", ids[1])["result"]) == 1
            assert call("debug_traceBadBlock", ids[1])["error"]["code"] == -32000
            assert call("reth_getBalanceChangesInBlock", ids[2])["result"] == {
                TO: rpc("eth_getBalance", TO, "0x2")}
            assert call("ots_getContractCreator", SENDER)["result"] is None
            assert call("ots_getTransactionError", ZERO)["result"] is None
            assert call("ots_traceTransaction", ZERO)["result"] is None
            assert call("ots_getInternalOperations", ZERO)["result"] == []
            assert call("ots_traceTransaction", hashes[0])["result"][0]["depth"] == 0
            # Match Geth's TestTraceChain transfer row. Skip empty block
            # two, but always send block four to signal the end.
            reply = call(*subscribe, "earliest", "latest")
            assert "result" in reply, reply
            sub = reply["result"]
            tx = dict(gas=21000, failed=False, returnValue="0x", structLogs=[])
            assert call() == event(sub, 1, [dict(txHash=hashes[0], result=tx)])
            assert call() == event(sub, 3, rpc("debug_traceBlockByHash", ids[3]))
            assert call() == event(sub, 4, [])
            assert other("debug_unsubscribe", sub)["error"]["code"] == -32000
            assert call("debug_unsubscribe", sub)["result"]
            assert call("debug_unsubscribe", sub)["error"]["code"] == -32000
            assert call("debug_subscribe", "newHeads")["error"]["code"] == -32601
            assert call("eth_subscribe", "traceChain")["error"]["code"] == -32602
            assert call("debug_traceChain", "0x0", "0x4")["error"]["code"] == -32601
            for args in [(), ("0x0",), ("0x00", "0x4"), ("0x0", "pending"), (ids[0], "0x2"),
                         ("0x1", "0x2", []), ("0x1", "0x2", dict(tracer="unknown")),
                         ("0x1", "0x2", dict(limit=-1)), ("0x1", "0x2", dict(timeout="bad")),
                         ("0x0", "0x2", dict(tracerConfig={"extra": "x" * 16384}))]:
                assert call(*subscribe, *args)["error"]["code"] == -32602, args
            for args in [("0x0", "0x5"), ("0x3", "0x2"), ("latest", "latest")]:
                assert call(*subscribe, *args)["error"]["code"] == -32000, args

            # A single connection can replay two ranges in order and still
            # receive ordinary events. IDs remain valid through completion.
            batch = [dict(jsonrpc="2.0", id=i, method=method, params=params)
                     for i, (method, *params) in enumerate([
                         ("eth_subscribe", "newHeads"), (*subscribe, "0x1", "0x3", config),
                         (*subscribe, "0x0", "0x2", None)])]
            heads, a, b = [r["result"] for r in call(batch)]
            assert call() == event(b, 1, [dict(txHash=hashes[0], result=tx)])
            assert call() == event(a, 3, rpc("debug_traceBlockByHash", ids[3], config))
            assert call() == event(b, 2, [])
            assert not call("eth_unsubscribe", a)["result"]
            assert call("debug_unsubscribe", a)["result"] and call("debug_unsubscribe", b)["result"]
            assert rpc("eth_getBlockByNumber", "latest", False) == before
            ids.append(submit(rpc, proposal(rpc, ids[-1], 5)))
            set_head(rpc, ids[-1], ids[-1])
            head = call()["params"]
            assert head["subscription"] == heads and head["result"]["hash"] == ids[-1]
            assert call("eth_unsubscribe", heads)["result"]
            assert rpc("admin_prune")["oldestBlock"] == "0x4"
            assert call("ots_getTransactionError", hashes[0])["error"]["code"] == -32000
            assert call("debug_intermediateRoots", ids[1])["error"]["code"] == -32000
            assert call("reth_getBalanceChangesInBlock", ids[4])["error"]["code"] == 4444
            assert call("ots_traceTransaction", hashes[0])["error"]["code"] == -32000
            assert call("ots_getInternalOperations", hashes[0])["error"]["code"] == -32000
            assert call(*subscribe, "0x3", "0x5")["error"]["message"] == "parent state unavailable"
            sub = call(*subscribe, "0x4", "finalized")["result"]
            assert call() == event(sub, 5, [])
            # A cancellation within a batch must prevent even the first
            # notification. IDs are sequential within this connection.
            next_id = hex(int(sub, 16) + 1)
            replies = call([dict(jsonrpc="2.0", id=1, method="debug_subscribe",
                                 params=["traceChain", "0x4", "safe"]),
                            dict(jsonrpc="2.0", id=2, method="debug_unsubscribe", params=[next_id])])
            assert [r["result"] for r in replies] == [next_id, True]
            assert call("eth_blockNumber")["result"] == "0x5"

            # The shared limit includes active eth streams and completed
            # debug streams. Releasing an ID makes room immediately.
            reg = [dict(jsonrpc="2.0", id=i, method="eth_subscribe", params=["newHeads"])
                   for i in range(32)]
            for i in range(4):
                group = other(reg)
                assert len(group) == 32 and all("result" in r for r in group)
            assert other(*subscribe, "0x4", "0x5")["error"]["code"] == -32005
            assert other("eth_unsubscribe", group[0]["result"])["result"]
            done = other(*subscribe, "0x4", "0x5")["result"]
            assert other() == event(done, 5, [])
            assert other("eth_subscribe", "newHeads")["error"]["code"] == -32005
            assert other("debug_unsubscribe", done)["result"]
            assert other("eth_subscribe", "newHeads")["result"]

    # Once the subscription ID has been sent, a block exceeding the replay
    # budget closes the stream instead of sending an incomplete trace.
    address, extra = listen()
    with patch.dict(os.environ, ETHCPP_TRACE_BYTES="64"), start(
            directory / "small", extra=extra) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc("eth_sendRawTransaction", RAW)
        set_head(rpc, submit(rpc, proposal(rpc, parent, 1)))
        current = rpc("eth_getBlockByNumber", "latest", False)
        rpc("debug_intermediateRoots", current["hash"], error=-32000)
        with websocket(address, close_reason="trace exceeds response budget") as call:
            assert call(*subscribe, "0x0", "0x1")["result"]

    address, extra = listen()
    bogota = directory / "bogota"
    bogota.mkdir()
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(
            bogota, genesis=fork_genesis(), extra=extra) as rpc, websocket(address) as call:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        activation = install(rpc, parent, attrs(1, []))["hash"]
        raw, txid = signed(0)
        assert rpc("eth_sendRawTransaction", raw) == txid
        block = install(rpc, activation, attrs(2, [LOG_CALLS[1][1]]))
        assert txid in block["transactions"]
        ids = [parent, activation, block["hash"]]
        rows = rpc("debug_traceBlockByHash", ids[2], config)
        assert len(rows) == 2 and [r["txHash"] for r in rows] == block["transactions"]
        roots = rpc("debug_intermediateRoots", ids[2])
        assert len(roots) == 2 and roots[-1] == block["stateRoot"], roots
        sub = call(*subscribe, "0x0", "latest", config)["result"]
        assert call() == event(sub, 2, rows)
    print("Geth traceChain WebSocket ranges, replay, pruning and budgets passed")


def historical(chain):
    # Block 3 in the pinned execution-apis fixture includes a block 2 ommer.
    block_hash = "0xd69523419c14a8c91d66477868b5ac215d792b4ea7047542fc6e20d48f50db75"
    uncle_hash = "0x3447c2d516ee2e8f5a3a3d5b430b4b6562066b7e2fa083e6951ca2c7145dd6e4"
    queries = [
        ("eth_getBlockByNumber", ["0x3", False]),
        ("eth_getUncleCountByBlockNumber", ["0x3"]),
        ("eth_getUncleCountByBlockHash", [block_hash]),
        ("eth_getUncleByBlockNumberAndIndex", ["0x3", "0x0"]),
        ("eth_getUncleByBlockHashAndIndex", [block_hash, "0x0"]),
        ("eth_getUncleByBlockHashAndIndex", [block_hash, "0x1"]),
        ("ots_getBlockDetails", [3]),
        ("ots_getBlockDetailsByHash", [block_hash]),
        ("eth_getBlockReceipts", ["0x3"]),
    ]
    data = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p)) + "\n"
                   for i, (m, p) in enumerate(queries))
    data += json.dumps({"query": """{
        block(number:3) {
            transactionCount ommerCount ommers { ...Header }
            ommerAt(index:0) { ...Header } pastEnd:ommerAt(index:1) { hash }
        }
    }
    fragment Header on Block {
        hash number rawHeader parent { hash }
        transactionCount transactions { hash } transactionAt(index:0) { hash }
        ommerCount ommers { hash } ommerAt(index:0) { hash }
    }"""}) + "\n"

    def replay(requests):
        result = subprocess.run([sys.argv[1], "rpc-fixtures", chain / "genesis.json", chain / "chain.rlp"],
                                input=requests, capture_output=True, text=True, timeout=20, check=True)
        return list(map(json.loads, result.stdout.splitlines()))

    replies = replay(data)
    graph = replies.pop()
    block, count, by_hash, uncle, by_index, absent, details, hashed, receipts = [
        row["result"] for row in replies]
    # Frontier pays 5 ETH, 1/32 for inclusion and 7/8 to the one-generation ommer.
    base = 5 * 10**18
    miner, ommer = base + base // 32, base * 7 // 8
    assert details == hashed
    assert details["issuance"] == dict(blockReward=hex(miner), uncleReward=hex(ommer),
                                       issuance=hex(miner + ommer))
    assert details["block"]["uncles"] == [uncle_hash]
    assert details["block"]["transactionCount"] == len(block["transactions"])
    assert details["totalFees"] == hex(sum(
        int(r["gasUsed"], 16) * int(r["effectiveGasPrice"], 16) for r in receipts))
    assert block["hash"] == block_hash and block["uncles"] == [uncle_hash]
    assert count == by_hash == "0x1"
    assert uncle == by_index and uncle["hash"] == uncle_hash and uncle["number"] == "0x2"
    assert uncle["size"] == "0x20d" and uncle["uncles"] == [] and "transactions" not in uncle
    assert absent is None
    # Only the header of this ommer is available. Never use the canonical
    # block at height 2 to fill in the ommer's body or fabricate empty lists.
    assert graph["status"] == 200, graph
    raw = graph["body"]["data"]["block"]["ommerAt"]["rawHeader"]
    expected = dict(number="0x2", hash=uncle_hash, rawHeader=raw, parent=dict(hash=uncle["parentHash"]),
                    transactionCount=None, transactionAt=None, transactions=None,
                    ommerCount=None, ommerAt=None, ommers=None)
    assert graph["body"] == {"data": {"block": dict(
        transactionCount=hex(len(block["transactions"])), ommerCount=count,
        ommers=[expected], ommerAt=expected, pastEnd=None)}}
    digest, = replay(json.dumps(dict(jsonrpc="2.0", id=0, method="web3_sha3", params=[raw])) + "\n")
    assert digest["result"] == uncle_hash
    print("Historical ommer count, header RLP, nullable body and index lookups passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(Path(folder))
        fill_fields(Path(folder) / "fill-fields")
        call_fields(Path(folder) / "call-fields")
        blob_fee_without_hashes(Path(folder) / "blob-fee-without-hashes")
        blob_fill_limits(Path(folder) / "blob-fill")
        call_chain_id(Path(folder) / "call-chain-id")
        protocol_version(Path(folder) / "protocol-version")
        balance_changes(Path(folder) / "balance-changes")
        erigon_system(Path(folder) / "erigon-system")
        fee_forks(Path(folder) / "fees")
        fee_queries(Path(folder) / "fee-queries")
        fee_retention(Path(folder) / "fee-retention")
        storage_values(Path(folder) / "storage-values")
        code_by_hash(Path(folder) / "code-by-hash")
        nested_creator(Path(folder) / "nested-creator")
        pending_sample(Path(folder) / "pending-sample")
        log_criteria(Path(folder) / "log-criteria")
        erigon_logs(Path(folder) / "erigon")
        log_page_limit(Path(folder) / "log-page-limit")
        log_reorg(Path(folder) / "log-reorg")
        pool_origins(Path(folder) / "origins")
        besu_pending(Path(folder) / "besu-pending")
        estimate_hints(Path(folder) / "estimate-hints")
        exact_estimates(Path(folder) / "estimates")
        exact_estimates(Path(folder) / "estimates-amsterdam", amsterdam=True)
        overrides(Path(folder) / "overrides")
        amsterdam(Path(folder) / "amsterdam")
        public_devnets(Path(folder) / "public-devnets")
        listener_ports(Path(folder) / "listener-ports")
        rpc_notifications(Path(folder) / "notifications")
        graceful_shutdown(Path(folder) / "shutdown")
        websocket_checks(Path(folder) / "ws")
        receipt_subscriptions(Path(folder) / "ws-receipts")
        intermediate_roots(Path(folder) / "intermediate")
        trace_chain(Path(folder) / "trace-chain")
    print("RPC calls, overrides, EIP-1898, witness, polling, WebSocket and bad block persistence passed")
    if len(sys.argv) > 2:
        historical(Path(sys.argv[2]))
