"""Loopback integration tests. All offline signatures are for this local chain only."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ZERO = "0x" + "00" * 32
TO = "0x" + "00" * 19 + "42"
SENDER = "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf"
RAW = ("0xf8688084773594008252089400000000000000000000000000000000000000428301e2408082f4f5"
       "a04c3ffd50016f2cbdea4e72203b2b156b8b7a3feae0d2af2bb2467071ee52439e"
       "a05a3a6bf329eec3b046a114cdeb168562b441c180af9408023dcec4d3b2bce2bd")


HASH_CONTRACT = "0x" + "0b" * 20
HASH_CALL = ("0xf88580847735940082ea60940b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b80a0"
             + "00" * 31 + "0182f4f5a04990877e984ceebcdd30000a3c07ffcc25276266946993c5a964bddb1d0c23fc"
             "a005c8ee4a107c19dbcade114bc8185afb3c81cb119675b38aeec0e5b158bc8db7")
LOG_CONTRACT = "0x" + "0c" * 20
# Each call emits two LOG1 events, with the caller and then 2 as the topics.
LOG_CALLS = [
    ("0x7e5f4552091a69125d5dfcb7b8c2659029395bdf",
     "0xf86580847735940082ea60940c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c808082f4f6a05fd10d6cc67d"
     "6be307e59a9a780e6bbbf05f5636195bc2a9df227a47a6062518a07736fd705ab24b5a096d812457cc1e31a47b"
     "6ce70f376a502a4b2c32f4350623"),
    ("0x2b5ad5c4795c026514f8317c7a215e218dccd6cf",
     "0xf86580847735940082ea60940c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c808082f4f6a0d2ef0c11f42f"
     "49cd0e37178ac6a244cd87cf020f52f90d2e268e63c1f38be545a0304b82b3094ffbde8e1b7862d1c07a4d569f"
     "d08d5632961149adab0fd49498d0"),
]


def enc(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def extended_genesis():
    # Leave the shipped development chain and its database fingerprint intact.
    genesis = json.loads(Path(__file__).with_name("genesis.json").read_text())
    genesis["alloc"].update({
        HASH_CONTRACT: {"balance": "0x0", "code": "0x6000354060005260206000f3"},
        LOG_CALLS[1][0]: {"balance": "1000000000000000000"},
        LOG_CONTRACT: {"balance": "0x0", "code": "0x3360006000a1600260006000a100"},
    })
    return genesis


@contextmanager
def start(directory, client=None, genesis=None, extra=(), *, keep_alive=False, kill_on_exit=False,
          stderr=None):
    path = Path(__file__).with_name("genesis.json")
    if isinstance(genesis, Path):
        path = genesis
    elif genesis is not None:
        path = directory / "test-genesis.json"
        path.write_text(json.dumps(genesis))
    cmd = [client or sys.argv[1], "serve", "--genesis", str(path), "--data", str(directory), "--port", "0"]
    shared = None
    proc = subprocess.Popen([*cmd, *extra], stdout=subprocess.PIPE, stderr=stderr, text=True)
    try:
        line = proc.stdout.readline()
        assert line.startswith("listening"), line
        port = int(line.rsplit(":", 1)[1])
        key = bytes.fromhex((directory / "jwt.hex").read_text()[2:])
        assert (directory / "jwt.hex").stat().st_mode & 0o077 == 0

        # Only sequential callers can reuse a single HTTPConnection.
        if keep_alive:
            shared = http.client.HTTPConnection("127.0.0.1", port, timeout=10)

        last_request = None

        def post(body, age=0, forged=False, *, notification=False):
            nonlocal last_request
            claims = json.dumps({"iat": int(time.time()) - age}).encode()
            msg = enc(b'{"alg":"HS256","typ":"JWT"}') + b"." + enc(claims)
            tag = hmac.digest(b"wrong" if forged else key, msg, "sha256")
            if shared is not None:
                # The server expires idle connections after one second. Leave
                # headroom after slow peer exchanges and never retry a POST.
                now = time.monotonic()
                if last_request is not None and now - last_request >= 0.5:
                    shared.close()
                last_request = now
            conn = shared or http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/", body, {"Authorization": "Bearer " + (msg + b"." + enc(tag)).decode(),
                                           "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            if shared is None:
                conn.close()
            if age or forged:
                assert resp.status == 401
                return
            assert resp.status == 200, data
            if notification:
                assert data == b"", data
                return
            return json.loads(data)

        def call(method, *params, age=0, forged=False, error=None):
            body = json.dumps(dict(jsonrpc="2.0", id=5, method=method, params=params))
            reply = post(body, age, forged)
            if age or forged:
                return
            assert reply["id"] == 5
            if error is not None:
                assert reply["error"]["code"] == error, reply
                return reply["error"]
            assert "result" in reply, reply
            return reply["result"]

        call.process = proc
        call.post = post
        yield call
    finally:
        if shared is not None:
            shared.close()
        if kill_on_exit:
            proc.kill()
        else:
            proc.terminate()
        status = proc.wait(timeout=10)
        if kill_on_exit:
            assert status == -signal.SIGKILL, status


def fc(head, finalized=ZERO):
    return dict(headBlockHash=head, safeBlockHash=finalized, finalizedBlockHash=finalized)


def check_database_pages(directory):
    from contextlib import closing
    import sqlite3

    for existing in (None, 4096, 8192):
        data = directory / str(existing)
        data.mkdir()
        path = data / "chain.sqlite"
        if existing:
            with closing(sqlite3.connect(path)) as db:
                db.execute(f"PRAGMA page_size={existing}")
                db.execute("VACUUM")
        with start(data) as rpc:
            genesis = rpc("eth_getBlockByNumber", "latest", False)
        with start(data) as rpc:
            assert rpc("eth_getBlockByNumber", "latest", False) == genesis
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA page_size").fetchone() == (existing or 2048,)
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def check_wal_sync(directory):
    from contextlib import closing
    from prune import head, proposal, submit
    import sqlite3

    for options in (["off"], ["normal", "--wal-sync", "full"],
                    ["normal", "--mainnet-archive"], ["normal", "--fixture-chain", "unused"]):
        failed = subprocess.run([sys.argv[1], "serve", "--data", directory, "--genesis",
                                 Path(__file__).with_name("genesis.json"), "--wal-sync", *options],
                                capture_output=True, text=True, timeout=10)
        assert failed.returncode and "--wal-sync" in failed.stderr, failed
    path = directory / "chain.sqlite"
    # SIGKILL exercises SQLite WAL recovery while the OS stays up.
    with tempfile.TemporaryFile(mode="w+") as log:
        with start(directory, extra=["--wal-sync", "normal"], kill_on_exit=True, stderr=log) as rpc:
            parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            tx = rpc("eth_sendRawTransaction", RAW)
            tip = submit(rpc, proposal(rpc, parent, 1, amount=0))
            head(rpc, tip, tip)
            receipt = rpc("eth_getTransactionReceipt", tx)
            assert receipt["blockHash"] == tip
        log.seek(0)
        assert "--wal-sync normal can lose" in log.read()
    assert Path(str(path) + "-wal").stat().st_size > 0
    for options in ([], ["--wal-sync", "full"]):
        with tempfile.TemporaryFile(mode="w+") as log:
            with start(directory, extra=options, stderr=log) as rpc:
                for tag in ("latest", "safe", "finalized"):
                    assert rpc("eth_getBlockByNumber", tag, False)["hash"] == tip
                assert rpc("eth_getTransactionReceipt", tx) == receipt
            log.seek(0)
            assert "--wal-sync normal" not in log.read()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def check_receipt_fork(directory):
    # Repeated writes to the same slot span the switch from intermediate
    # state roots to status receipts. The contract returns each new value.
    genesis = dict(config=dict(chainId=31337, byzantiumBlock=2), difficulty="0x20000",
                   gasLimit="0x1c9c380", timestamp="0x0", nonce="0x0",
                   alloc={SENDER: dict(balance="1000000000000000000"),
                          TO: dict(balance="0x0", code="0x6000546001018060005560005260206000f3",
                                   storage={"0x0": "0x2a"})})
    spec, chain = directory / "genesis.json", directory / "empty.rlp"
    spec.write_text(json.dumps(genesis))
    chain.write_bytes(b"")
    call = {"from": SENDER, "to": TO, "gas": "0x20000"}
    plan = dict(blockStateCalls=[dict(calls=[call] * 4)] * 2, returnTrieLog=True)
    req = dict(jsonrpc="2.0", method="eth_simulateV1", params=[plan, "latest"], id=1)
    output = subprocess.check_output([sys.argv[1], "rpc-fixtures", spec, chain],
                                     input=json.dumps(req) + "\n", text=True, timeout=10)
    blocks = json.loads(output)["result"]
    assert [int(c["returnData"], 16) for b in blocks for c in b["calls"]] == list(range(43, 51))
    # Independently executed with pinned Geth 3c308e7c, using unsigned
    # messages, Ethash.Finalize for block rewards and types.DeriveSha.
    assert [int(c["gasUsed"], 16) for b in blocks for c in b["calls"]] == [26080] * 4 + [26230] * 4
    assert [b["receiptsRoot"] for b in blocks] == [
        "0xb3049c839893eb92b31473db7292c58abfc564888b81de858ad70d637e5cee05",
        "0x93c44e2413047f5c7a9f843213e351f070751fa6202ed8908440bb29a1780d66",
    ]
    assert [b["stateRoot"] for b in blocks] == [
        "0x3371f436e5686b0ec5f9463de3e454aafa7b4ce0edd74f2f2588fbbce92b3a78",
        "0x05592d57e0266cb72a351eb4af8de7115ecbadb6d517605dfe7d9464c180346a",
    ]
    assert [b["transactionsRoot"] for b in blocks] == [
        "0x9266268598e8f6f8c1c4f369175041da104f933ac84b53850cafeba27929fe46",
        "0x187ca2a9bf6aaa5a12b626ef8d6659dfcf58ddc519245095d4c722405767efa3",
    ]


def check_request_contracts(folder):
    # Exercise real recipient accounts for EIP-7002 and EIP-7251, with no
    # bytecode at either of the usual mainnet addresses.
    genesis = extended_genesis()
    withdrawal, consolidation = ("0x" + x * 20 for x in ("a3", "b4"))
    genesis["config"].update(pragueTime=0, depositContractAddress=LOG_CONTRACT,
                             withdrawalRequestContractAddress=withdrawal,
                             consolidationRequestContractAddress=consolidation)
    def word(n):
        return n.to_bytes(32, "big")

    # EIP-6110 requires canonical ABI offsets and lengths. Emit distinct
    # values so reordering, padding or an incorrect emitter changes the hash.
    fields = [bytes([i]) * n for i, n in enumerate((48, 32, 8, 96, 8), 1)]
    data = b"".join(map(word, (160, 256, 320, 384, 512)))
    data += b"".join(word(len(f)) + f.ljust((len(f) + 31) // 32 * 32, b"\0") for f in fields)
    assert len(data) == 576
    topic = "649bbc62d0e31342afea4e5cd82d4049e7e1ee912fc0889aa790803be39038c5"
    # CODECOPY the data, LOG1 and stop.
    genesis["alloc"][LOG_CONTRACT]["code"] = "0x610240602e5f397f" + topic + "6102405fa100" + data.hex()
    queues = []
    for i, (account, size) in enumerate(((withdrawal, 76), (consolidation, 116)), 1):
        # Store ADDRESS in slot 0 and return it at the beginning of the request.
        genesis["alloc"][account] = dict(balance="0x0", code=f"0x305f55305f5260{size:02x}5ff3")
        queues.append(bytes([i]) + word(int(account, 16)).ljust(size, b"\0"))
    requests = [b"\0" + b"".join(fields), *queues]
    commitment = hashlib.sha256(b"".join(hashlib.sha256(r).digest() for r in requests))
    with start(folder, genesis=genesis, keep_alive=True) as rpc:
        system = rpc("eth_config")["current"]["systemContracts"]
        assert system["DEPOSIT_CONTRACT_ADDRESS"] == LOG_CONTRACT
        assert system["WITHDRAWAL_REQUEST_PREDEPLOY_ADDRESS"] == withdrawal
        assert system["CONSOLIDATION_REQUEST_PREDEPLOY_ADDRESS"] == consolidation
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        # Besu DebugGetRawExecutionRequestsTest distinguishes Prague genesis
        # from an unknown block and requires canonical nonempty request groups.
        raw = "debug_getRawExecutionRequests"
        assert rpc(raw, "earliest") == [] and rpc(raw, head) == []
        assert rpc(raw, ZERO) is None and rpc(raw, "0x1") is None
        for tag in ("safe", "finalized"):
            rpc(raw, tag, error=-39001)
        for args in ((), ("0x00",), ("latest", False), ({"blockNumber": "0x0", "blockHash": head},)):
            rpc(raw, *args, error=-32602)
        plan = {"blockStateCalls": [{"calls": [{"from": SENDER, "to": LOG_CONTRACT}]}]}
        simulated, = rpc("eth_simulateV1", plan, "latest")
        assert simulated["requestsHash"] == "0x" + commitment.hexdigest()
        assert rpc("eth_getStorageAt", withdrawal, "0x0", "latest") == ZERO
        tx = rpc("eth_sendRawTransaction", LOG_CALLS[0][1])
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        job = rpc("engine_forkchoiceUpdatedV3", fc(head), attrs)
        built = rpc("engine_getPayloadV4", job["payloadId"])
        expected = ["0x" + r.hex() for r in requests]
        assert built["executionRequests"] == expected
        block = built["executionPayload"]
        sibling_id = rpc("engine_forkchoiceUpdatedV3", fc(head), dict(attrs, timestamp="0xd"))["payloadId"]
        sibling = rpc("engine_getPayloadV4", sibling_id)
        assert sibling["executionPayload"]["blockHash"] != block["blockHash"]
        # Malformed wire requests must fail before commitment or witness checks.
        for method, suffix in (("engine_newPayloadV4", []), ("engine_newPayloadWithWitnessV4", []),
                               ("engine_executeStatelessPayloadV4", ["0x"])):
            for bad in (None, {}, ["0x"], ["0x01"], expected[::-1], [expected[0]] * 2):
                error = rpc(method, block, [], ZERO, bad, *suffix, error=-32602)
                assert error["message"] == "Invalid execution requests params"
                if bad is None:
                    assert error["data"] == "Missing required json rpc parameter at index 3"
            error = rpc(method, dict(block, withdrawals=None), [], ZERO, expected, *suffix, error=-32602)
            assert error["message"] == "Invalid withdrawals"
        # A well-formed list with a different commitment is a payload failure.
        wrong = rpc("engine_newPayloadV4", block, [], ZERO, expected[1:])
        assert wrong["status"] == "INVALID" and wrong["latestValidHash"] is None
        assert rpc("eth_getBlockByHash", block["blockHash"], False) is None
        assert rpc("engine_newPayloadV4", block, [], ZERO, expected)["status"] == "VALID"
        canonical = dict(blockHash=block["blockHash"], requireCanonical=True)
        assert rpc(raw, block["blockHash"]) == expected
        rpc(raw, canonical, error=-32000)
        assert rpc(raw, "pending") == [] and rpc("eth_blockNumber") == "0x0"
        assert rpc("eth_getStorageAt", withdrawal, "0x0", "latest") == ZERO
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        header = rpc("eth_getBlockByHash", block["blockHash"], False)
        assert header["requestsHash"] == simulated["requestsHash"]
        for selector in ("latest", "pending", "0x1", {"blockNumber": "0x1"}, canonical):
            assert rpc(raw, selector) == expected
        receipt = rpc("eth_getTransactionReceipt", tx)
        assert receipt["logs"][0]["address"] == LOG_CONTRACT
        assert receipt["logsBloom"] == header["logsBloom"] == simulated["logsBloom"]
        for account in (withdrawal, consolidation):
            assert rpc("eth_getStorageAt", account, "0x0", "latest") == "0x" + word(int(account, 16)).hex()
    # Replay must survive the loss of all in-memory proposal handles and
    # must respect the parent-state retention boundary after pruning.
    with start(folder, genesis=genesis, extra=["--retain-states", "1"]) as rpc:
        tip = block["blockHash"]
        rpc("engine_forkchoiceUpdatedV3", fc(tip, tip), None)
        assert rpc(raw, "finalized") == expected
        assert rpc("admin_prune")["oldestBlock"] == "0x1"
        assert rpc(raw, "earliest") == []
        rpc(raw, tip, error=4444)
    # A fresh process cannot use the in-memory validation cache. A canonical
    # payload still has its receipts, while its parent state is unavailable.
    with start(folder, genesis=genesis) as rpc:
        method = "engine_newPayloadV4"
        valid = dict(status="VALID", latestValidHash=tip, validationError=None)
        assert rpc(method, block, [], ZERO, expected) == valid
        bad = rpc(method, block, [ZERO], ZERO, expected)
        assert bad["status"] == "INVALID" and bad["latestValidHash"] is None
        wrong = rpc(method, block, [], ZERO, expected[1:])
        assert wrong["status"] == "INVALID" and wrong["latestValidHash"] is None
        syncing = dict(status="SYNCING", latestValidHash=None, validationError=None)
        assert rpc("engine_newPayloadWithWitnessV4", block, [], ZERO, expected) == syncing
        assert rpc(method, sibling["executionPayload"], [], ZERO, sibling["executionRequests"]) == syncing
        assert rpc(method, block, [], ZERO, expected) == valid
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == tip
        rpc(raw, tip, error=4444)


def check_transition_configuration(directory):
    method = "engine_exchangeTransitionConfigurationV1"
    own = dict(terminalTotalDifficulty="0x0", terminalBlockNumber="0x0", terminalBlockHash=ZERO)
    undecided = hex(2**256 - 2**10)
    with start(directory, keep_alive=True) as rpc:
        assert method in rpc("engine_exchangeCapabilities", [])
        assert rpc(method, own) == own
        # Read the local settings even if the CL's differ. A block number
        # alone never selects a terminal block. Ignore future fields.
        remote = dict(terminalTotalDifficulty="0xC70D808a128D7380000",
                      terminalBlockNumber="0xFFFFFFFFFFFFFFFF",
                      terminalBlockHash="0x" + "aB" * 32, extraField=True)
        assert rpc(method, remote) == own
        assert rpc(method, dict(own, terminalTotalDifficulty="0x" + "f" * 64)) == own
        assert rpc(method, dict(own, terminalBlockNumber="0x1")) == own
        for args in [(), (None,), (list(own.values()),), (own, own)]:
            rpc(method, *args, error=-32602)
        for field, invalid in (("terminalTotalDifficulty", "0x1" + "0" * 64),
                               ("terminalBlockNumber", "0x10000000000000000"),
                               ("terminalBlockHash", ZERO[:-2])):
            rpc(method, {k: v for k, v in own.items() if k != field}, error=-32602)
            for value in (None, 0, "0x", "0x00", "0X0", "0xg", invalid):
                rpc(method, dict(own, **{field: value}), error=-32602)
        body = json.dumps(dict(jsonrpc="2.0", method=method, params=[own], id=1))
        bad = body.replace('"terminalBlockHash":', r'"terminalBlock\u0048ash":null,"terminalBlockHash":')
        replies = rpc.post("[" + bad + "," + body + "]")
        assert replies[0]["error"]["code"] == -32602 and replies[1]["result"] == own

    # Omission differs from an explicit zero, including on a post-Merge chain.
    genesis = extended_genesis()
    del genesis["config"]["terminalTotalDifficulty"]
    (directory / "unset").mkdir()
    with start(directory / "unset", genesis=genesis) as rpc:
        assert rpc(method, own) == dict(own, terminalTotalDifficulty=undecided)


def check_terminal_genesis(directory):
    # The genesis itself reaches terminal total difficulty. Its encoded PoW
    # difficulty must survive a restart, while block 1 must be a PoS block.
    spec = extended_genesis()
    cfg = spec["config"]
    del cfg["shanghaiTime"], cfg["cancunTime"]
    cfg["mergeNetsplitBlock"] = 0
    cfg["terminalTotalDifficulty"] = 131072
    spec["difficulty"] = "0x20000"
    with start(directory, genesis=spec) as rpc:
        parent = rpc("eth_getBlockByNumber", "earliest", False)
        assert parent["difficulty"] == "0x20000"
        settings = dict(terminalTotalDifficulty="0x20000", terminalBlockHash=ZERO, terminalBlockNumber="0x0")
        assert rpc("engine_exchangeTransitionConfigurationV1", settings) == settings
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO)
        method = "engine_forkchoiceUpdatedV1"
        job = rpc(method, fc(parent["hash"]), attrs)
        child = rpc("engine_getPayloadV1", job["payloadId"])
        assert rpc("engine_newPayloadV1", child)["status"] == "VALID"
        assert rpc(method, fc(child["blockHash"]), None)["payloadStatus"]["status"] == "VALID"

        # Recompute the hash after changing the state root. The first
        # post-Merge block must pass the envelope check and fail execution.
        from ancestor import change
        from blobs import data

        def alter(block, index, key, value):
            header = data(rpc("debug_getRawHeader", block["blockHash"]))
            return change(rpc, (block, header), index, key, value)[0]

        submit = "engine_newPayloadV1"
        next_job = rpc(method, fc(child["blockHash"]), dict(attrs, timestamp="0x18"))
        second = rpc("engine_getPayloadV1", next_job["payloadId"])
        assert rpc(submit, second)["status"] == "VALID"
        bad = alter(child, 3, "stateRoot", ZERO)
        descendant = alter(second, 0, "parentHash", bad["blockHash"])
        assert rpc(submit, descendant)["status"] == "SYNCING"
        # Paris uses the zero hash for a PoW ancestor, including a rejection
        # discovered while a descendant is waiting for this parent.
        for payload in (bad, descendant):
            result = rpc(submit, payload)
            assert result["status"] == "INVALID" and result["latestValidHash"] == ZERO, result
            choice = rpc(method, fc(payload["blockHash"]), None)
            assert choice == dict(payloadId=None, payloadStatus=dict(
                status="INVALID", latestValidHash=ZERO, validationError="invalid ancestor")), choice
        assert rpc(submit, dict(bad, blockHash=ZERO))["latestValidHash"] is None
        # A PoS parent still identifies the exact last valid block.
        wrong = rpc(submit, alter(second, 3, "stateRoot", ZERO))
        assert wrong["status"] == "INVALID" and wrong["latestValidHash"] == child["blockHash"]
    with start(directory, genesis=spec) as rpc:
        assert rpc("eth_getBlockByNumber", "earliest", False)["hash"] == parent["hash"]
        tip = rpc("eth_getBlockByNumber", "latest", False)
        assert tip["hash"] == child["blockHash"] and tip["difficulty"] == "0x0"
        assert rpc("engine_exchangeTransitionConfigurationV1", settings) == settings

    # A genesis below TTD would require further PoW blocks.
    cfg["terminalTotalDifficulty"] += 1
    path = directory / "below-ttd.json"
    path.write_text(json.dumps(spec))
    run = subprocess.run([sys.argv[1], "serve", "--genesis", str(path),
                          "--data", str(directory / "rejected"), "--port", "0"],
                         timeout=5, capture_output=True, text=True)
    assert run.returncode != 0 and "terminal total difficulty" in run.stderr, run


def check_verified_reads(directory):
    from contextlib import closing
    import sqlite3
    from prune import proposal, submit

    # Exercise enough parent trie nodes for a range read. Each system call
    # writes the current height into 128 distinct slots of the beacon contract.
    genesis = json.loads(Path(__file__).with_name("genesis.json").read_text())
    beacon = "0x000f3df6d732807ef1319fb7b8bb8522d0beac02"
    code = "0x" + "".join(f"4360{i:02x}55" for i in range(128)) + "00"
    genesis["alloc"][beacon] = dict(balance="0x0", code=code)

    # Consecutive imports can share verified reads. A request for a witness
    # still needs the exact set for this payload, independent of older reads.
    with start(directory, genesis=genesis) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc("eth_sendRawTransaction", RAW)
        first = proposal(rpc, origin, 1)
        second = proposal(rpc, submit(rpc, first), 2)
        parent = submit(rpc, second)
        assert int(rpc("eth_getStorageAt", beacon, "0x7f", {"blockHash": parent}), 16) == 2
        child = proposal(rpc, parent, 3)
        hot = rpc("engine_newPayloadWithWitnessV3", child, [], ZERO)
        assert hot["status"] == "VALID" and hot["witness"]
    with start(directory, genesis=genesis) as rpc:
        assert rpc("engine_newPayloadWithWitnessV3", child, [], ZERO) == hot

    # A pending sample can alter a slot without changing the canonical root.
    # Warm both read paths, then modify that root's stored bytes on a journal
    # write. Reusing a stale verified node would hide the corrupted object.
    reads = directory / "rpc-reads"
    reads.mkdir()
    with start(reads, genesis=genesis) as rpc:
        root_key = "73" + rpc("eth_getBlockByNumber", "latest", False)["stateRoot"][2:]
    with closing(sqlite3.connect(reads / "chain.sqlite")) as db:
        db.execute(f"""CREATE TRIGGER damage AFTER INSERT ON pending_tx
                       BEGIN UPDATE kv SET v=x'c0' WHERE k=x'{root_key}'; END""")
    with start(reads, genesis=genesis, keep_alive=True) as rpc:
        proof = rpc("eth_getProof", beacon, ["0x7f"], "latest")
        assert int(rpc("eth_getStorageAt", beacon, "0x7f", "pending"), 16) == 1
        assert int(rpc("eth_getStorageAt", beacon, "0x7f", "latest"), 16) == 0
        assert rpc("eth_getProof", beacon, ["0x7f"], "latest") == proof
        rpc("eth_sendRawTransaction", RAW)
        rpc("eth_getStorageAt", beacon, "0x7f", "latest", error=-32603)
        rpc("eth_getProof", beacon, ["0x7f"], "latest", error=-32603)

    # A newly written node has never been authenticated on a database read.
    # Damage it during publication and ensure the child cannot use a RAM copy.
    replica = directory / "damaged"
    replica.mkdir()
    with start(replica, genesis=genesis):
        pass
    root = "73" + first["stateRoot"][2:]
    with closing(sqlite3.connect(replica / "chain.sqlite")) as db:
        db.execute(f"""CREATE TRIGGER damage AFTER INSERT ON kv WHEN NEW.k=x'{root}'
                       BEGIN UPDATE kv SET v=x'c0' WHERE k=NEW.k; END""")
    with start(replica, genesis=genesis) as rpc:
        submit(rpc, first)
        rpc("engine_newPayloadV3", second, [], ZERO, error=-32603)
        assert rpc("eth_getBlockByHash", parent, False) is None
        assert rpc("debug_getBadBlocks") == []

    # Physical row order is just a hint. Move the receipt away from the
    # state rows in one copy and use a table without rowids in the other.
    for mode in ("moved", "legacy"):
        copy = directory / mode
        copy.mkdir()
        path = copy / "chain.sqlite"
        if mode == "legacy":
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE kv(k BLOB PRIMARY KEY, v BLOB NOT NULL) WITHOUT ROWID")
        else:
            with start(copy, genesis=genesis):
                pass
            with closing(sqlite3.connect(path)) as db:
                db.execute("""CREATE TRIGGER move AFTER INSERT ON kv WHEN substr(NEW.k,1,1)=x'72'
                              BEGIN UPDATE kv SET rowid=rowid+10000 WHERE k=NEW.k; END""")
        with start(copy, genesis=genesis) as rpc:
            submit(rpc, first)
            assert submit(rpc, second) == parent
            assert rpc("engine_newPayloadWithWitnessV3", child, [], ZERO) == hot


def check_payload_writes(directory, with_witness):
    from contextlib import closing
    import sqlite3
    from prune import proposal, submit

    path = directory / "chain.sqlite"
    with start(directory) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc("eth_sendRawTransaction", RAW)
        block = proposal(rpc, parent, 1, amount=0)
        assert block["transactions"] == [RAW]
        suffix = bytes.fromhex(submit(rpc, block)[2:])
    method = "engine_newPayloadWithWitnessV3" if with_witness else "engine_newPayloadV3"
    request = (method, block, [], ZERO)

    def contents():
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            return dict(db.execute("SELECT k,v FROM kv"))

    good = contents()
    keys = [prefix + suffix for prefix in (b"r", b"h", b"b")]
    assert all(k in good for k in keys) and b"f" + suffix in good
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE changed(k BLOB);
            CREATE TRIGGER observe_insert AFTER INSERT ON kv
              BEGIN INSERT INTO changed VALUES(NEW.k); END;
            CREATE TRIGGER observe_update AFTER UPDATE ON kv
              BEGIN INSERT INTO changed VALUES(NEW.k); END;
        """)
    with start(directory) as rpc:
        expected = rpc(*request)
        assert expected["status"] == "VALID" and expected["latestValidHash"] == block["blockHash"]
        if with_witness:
            assert expected["witness"].startswith("0x")
        assert rpc(*request) == expected
    assert contents() == good
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM changed").fetchone() == (0,)
        db.executescript("DROP TRIGGER observe_insert; DROP TRIGGER observe_update;")
        # A failure on the last row must roll back the entire side-block repair.
        db.executemany("UPDATE kv SET v=x'c0' WHERE k=?", [(k,) for k in keys])
        db.execute(f"""CREATE TRIGGER reject_last BEFORE UPDATE ON kv
            WHEN NEW.k=x'{keys[-1].hex()}' BEGIN SELECT RAISE(ABORT,'blocked repair'); END""")
        db.commit()
    damaged = contents()
    assert damaged != good
    with start(directory) as rpc:
        rpc(*request, error=-32603)
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == parent
    assert contents() == damaged
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TRIGGER reject_last")
        db.execute("DELETE FROM kv WHERE k=?", (keys[0],))
        db.commit()
    with start(directory) as rpc:
        assert rpc(*request) == expected
    assert contents() == good


def check_pending_forkchoice(directory):
    spec = extended_genesis()
    for key in ("shanghaiTime", "cancunTime"):
        del spec["config"][key]
    method = "engine_forkchoiceUpdatedV1"
    submit = "engine_newPayloadV1"
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        def head():
            return rpc("eth_getBlockByNumber", "latest", False)["hash"]

        def attrs(t):
            return dict(timestamp=hex(t), prevRandao=ZERO, suggestedFeeRecipient=TO)

        def child(parent, t):
            job = rpc(method, fc(parent), attrs(t))
            return rpc("engine_getPayloadV1", job["payloadId"])

        def rejected(state, code, message, attributes=None):
            assert rpc(method, state, attributes, error=code) == dict(code=code, message=message)

        origin = head()
        first, sibling = child(origin, 12), child(origin, 13)
        parent, alternate = first["blockHash"], sibling["blockHash"]
        assert rpc(method, fc(parent), None) == dict(payloadId=None, payloadStatus=dict(
            status="SYNCING", latestValidHash=None, validationError=None))
        pending = rpc("eth_syncing")
        assert pending == dict(startingBlock="0x0", currentBlock="0x0", highestBlock="0x0")
        # Bad argument types must not replace the deferred choice. Submitting
        # its payload below still advances the head without another FCU.
        rpc(method, fc(alternate), [], error=-32602)
        rpc(method, fc(origin), False, error=-32602)
        assert rpc("eth_syncing") == pending
        # An invalid checkpoint on a different choice cannot cancel this target.
        for key in ("safeBlockHash", "finalizedBlockHash"):
            bad = dict(fc(origin), **{key: "0x" + "ab" * 32})
            rejected(bad, -38002, "Invalid forkchoice state")
            assert rpc("eth_syncing") == pending and head() == origin
        assert rpc(submit, first)["status"] == "VALID"
        assert head() == parent and rpc("eth_syncing") is False

        # A deferred choice that turns out to be inconsistent must stop.
        off_branch = dict(fc(alternate), safeBlockHash=parent)
        assert rpc(method, off_branch, None)["payloadStatus"]["status"] == "SYNCING"
        assert rpc(submit, sibling)["status"] == "VALID"
        assert head() == parent and rpc("eth_syncing") is False
        rejected(off_branch, -38002, "Invalid forkchoice state")

        second = child(parent, 24)
        assert rpc(method, fc(parent, parent), None)["payloadStatus"]["status"] == "VALID"
        target = fc(second["blockHash"], parent)
        assert rpc(method, target, None)["payloadStatus"]["status"] == "SYNCING"
        assert rpc("eth_syncing") == dict(startingBlock="0x1", currentBlock="0x1", highestBlock="0x1")
        rejected(fc(alternate, origin), -38006, "Too deep reorg")
        # Ignoring a finalized ancestor must not build or replace the newer target.
        stale = rpc(method, fc(origin), attrs(15))
        assert stale["payloadStatus"]["status"] == "VALID" and stale["payloadId"] is None
        assert head() == parent and rpc("eth_syncing")
        assert rpc(submit, second)["status"] == "VALID"
        assert head() == target["headBlockHash"] and rpc("eth_syncing") is False

        # A valid choice supersedes pending sync even if its build attributes fail.
        unknown = fc("0x" + "cd" * 32)
        assert rpc(method, unknown, None)["payloadStatus"]["status"] == "SYNCING"
        assert rpc(method, fc(parent, parent), attrs(12), error=-38003) == dict(
            code=-38003, message="Invalid payload attributes",
            data="Payload attributes timestamp 12 not greater than head block timestamp 12")
        assert head() == parent and rpc("eth_syncing") is False


def check_checkpoints(directory):
    # At startup the database has an internal genesis anchor. The consensus
    # client has yet to name a safe block or a finalized block.
    from contextlib import closing
    import sqlite3

    spec = extended_genesis()
    for fork in ("shanghaiTime", "cancunTime"):
        del spec["config"][fork]

    def repeat(rpc, state, attrs=None):
        first = rpc(method, state, attrs)
        assert first["payloadStatus"] == dict(status="VALID", latestValidHash=state["headBlockHash"],
                                              validationError=None)
        assert (first["payloadId"] is None) == (attrs is None)
        assert rpc(method, state, attrs) == first
        return first

    def labels(rpc, safe, finalized):
        for tag, expected in (("safe", safe), ("finalized", finalized)):
            block = rpc("eth_getBlockByNumber", tag, False)
            header = rpc("eth_getHeaderByNumber", tag)
            if expected is None:
                assert block is None and header is None, tag
            else:
                assert block["hash"] == header["hash"] == expected, tag

    with start(directory, genesis=spec, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        method = "engine_forkchoiceUpdatedV1"
        labels(rpc, None, None)
        invalid = dict(fc(origin), safeBlockHash=origin, finalizedBlockHash="0x" + "aa" * 32)
        rpc(method, invalid, None, error=-38002)
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO)
        choice = repeat(rpc, fc(origin), attrs)
        block = rpc("engine_getPayloadV1", choice["payloadId"])
        assert rpc("engine_newPayloadV1", block)["status"] == "VALID"
        head = block["blockHash"]
        sibling = repeat(rpc, fc(origin), dict(attrs, timestamp="0xd"))
        other = rpc("engine_getPayloadV1", sibling["payloadId"])
        assert rpc("engine_newPayloadV1", other)["status"] == "VALID"
        alternate = other["blockHash"]
        assert alternate != head
        repeat(rpc, fc(head))
        labels(rpc, None, None)
        repeat(rpc, dict(fc(head), safeBlockHash=origin))
        labels(rpc, origin, None)

    # Failing the final label write must roll back the earlier head, height
    # and safe writes together, both immediately and after reopening.
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db:
        db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON kv
                      WHEN NEW.k=CAST('finalized' AS BLOB)
                      BEGIN SELECT RAISE(ABORT, 'checkpoint failure'); END""")
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        rpc(method, fc(alternate, alternate), None, error=-32603)
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == head
        assert rpc("eth_getBlockByNumber", "0x1", False)["hash"] == head
        labels(rpc, origin, None)
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db:
        db.execute("DROP TRIGGER interrupt")
        # An automatic rollback should leave the original diagnostic intact.
        db.execute("""CREATE TRIGGER auto_abort BEFORE INSERT ON kv
                      WHEN NEW.k=CAST('finalized' AS BLOB)
                      BEGIN SELECT RAISE(ROLLBACK, 'aborted by checkpoint trigger'); END""")
    with tempfile.TemporaryFile(mode="w+") as log:
        with start(directory, genesis=spec, keep_alive=True, stderr=log) as rpc:
            rpc(method, fc(alternate, alternate), None, error=-32603)
            assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == head
            labels(rpc, origin, None)
        log.seek(0)
        assert "aborted by checkpoint trigger" in log.read()
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db:
        db.execute("DROP TRIGGER auto_abort")
        # Fail only the sibling's final label. The same connection must
        # then accept a fresh set of bindings, including explicit genesis.
        db.execute(f"""CREATE TRIGGER reject_sibling BEFORE INSERT ON kv
                       WHEN NEW.k=CAST('finalized' AS BLOB) AND NEW.v=x'{alternate[2:]}'
                       BEGIN SELECT RAISE(ABORT, 'sibling checkpoint'); END""")
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        labels(rpc, origin, None)
        rpc(method, fc(alternate, alternate), None, error=-32603)
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == head
        labels(rpc, origin, None)
        repeat(rpc, fc(head, origin))
        labels(rpc, origin, origin)
        repeat(rpc, dict(fc(head, origin), safeBlockHash=head))
        labels(rpc, head, origin)
        rpc(method, dict(fc(head, origin), safeBlockHash=alternate), None, error=-38002)
        repeat(rpc, dict(fc(alternate, origin), safeBlockHash=alternate))
        labels(rpc, alternate, origin)
        repeat(rpc, dict(fc(head, origin), safeBlockHash=head))
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db:
        db.execute("DROP TRIGGER reject_sibling")
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        labels(rpc, head, origin)
        repeat(rpc, fc(head, head))
        rpc(method, fc(alternate, origin), None, error=-38006)
        labels(rpc, head, head)

    # Retrying a durable choice after restart should not require a new write.
    with closing(sqlite3.connect(directory / "chain.sqlite")) as db:
        db.execute("""CREATE TRIGGER detect_retry BEFORE INSERT ON kv
                      WHEN NEW.k=CAST('latest' AS BLOB)
                      BEGIN SELECT RAISE(ABORT, 'redundant publication'); END""")
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        repeat(rpc, fc(head, head))
        # A stale finalized ancestor still names the requested hash and
        # ignores valid build attributes, even after restart.
        assert rpc(method, fc(origin), attrs) == dict(payloadId=None, payloadStatus=dict(
            status="VALID", latestValidHash=origin, validationError=None))
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == head
        rpc(method, fc(alternate, origin), None, error=-38006)
        labels(rpc, head, head)


def stateless_result(block):
    return dict(status="VALID", stateRoot=block["stateRoot"], receiptsRoot=block["receiptsRoot"],
                validationError=None)


def stateless_invalid(result):
    assert result["validationError"] and result == dict(
        status="INVALID", stateRoot=ZERO, receiptsRoot=ZERO,
        validationError=result["validationError"]), result


def witnessed_proposal(rpc, parent, attrs, version, getter):
    method = f"engine_forkchoiceUpdatedWithWitnessV{version}"
    job = rpc(method, parent, attrs)
    pid = job["payloadId"]
    assert pid and job["payloadStatus"]["status"] == "VALID"
    assert rpc(method, parent, attrs) == job
    result = rpc(f"engine_getPayloadV{getter}", pid)
    block = result["executionPayload"]
    blank = dict(block, stateRoot=ZERO, receiptsRoot=ZERO)
    args = [blank]
    if version >= 3:
        args.extend([[], attrs["parentBeaconBlockRoot"]])
    if getter >= 4:
        args.append(result["executionRequests"])
    args.append(result["witness"])
    replay = 1 if version == 1 else {2: 2, 3: 3, 4: 4, 5: 4, 6: 5}[getter]
    assert rpc(f"engine_executeStatelessPayloadV{replay}", *args) == stateless_result(block)
    return pid, result


def check_witness_refresh(directory):
    method = "engine_forkchoiceUpdatedWithWitnessV3"
    with start(directory, genesis=extended_genesis(), keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        parent = fc(origin)
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        assert rpc(method, parent, None)["payloadId"] is None
        rpc(method, parent, dict(attrs, prevRandao="0x"), error=-38003)
        ordinary = rpc("engine_forkchoiceUpdatedV3", parent, attrs)["payloadId"]
        job = rpc(method, parent, attrs)
        assert ordinary != job["payloadId"]
        plain = rpc("engine_getPayloadV3", ordinary)
        assert "witness" not in plain and plain["executionPayload"]["transactions"] == []
        # A late contract call changes both roots and needs the log contract's
        # code. The refreshed envelope and its witness must be published together.
        raw = LOG_CALLS[1][1]
        rpc("eth_sendRawTransaction", raw)
        time.sleep(0.8)
        pid, packed = witnessed_proposal(rpc, parent, attrs, 3, 3)
        assert pid == job["payloadId"]
        block = packed["executionPayload"]
        assert block["transactions"] == [raw]
        assert rpc("eth_getBlockByHash", block["blockHash"], False) is None
        assert rpc("engine_getPayloadV3", ordinary) == plain
        assert rpc("engine_getPayloadV3", pid) == packed
        submitted = rpc("engine_newPayloadWithWitnessV3", block, [], ZERO)
        assert submitted["status"] == "VALID" and submitted["witness"] == packed["witness"]


def check_stateless_bogota(directory):
    from bogota_tracing import install
    from frame import signed
    from inclusion import attrs, build, genesis

    # Geth's extension still uses V5 after the Bogota fork. Inclusion-list
    # evaluation remains exclusive to the normal V6 submission path.
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(
            directory, genesis=genesis(), keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, origin, attrs(1, []))["hash"]
        wire, digest = signed(0)
        assert rpc("eth_sendRawTransaction", wire) == digest
        proposal = build(rpc, head, attrs(2, []))
        block = proposal["executionPayload"]
        assert block["transactions"] == [wire]
        # A V5 object fails the V4 shape check before the fork check. A
        # matching V5 build includes the signed frame exactly once.
        listed = attrs(2, [wire])
        rpc("engine_forkchoiceUpdatedV4", fc(head), listed, error=-38003)
        assert build(rpc, head, listed)["executionPayload"] == block
        legacy = attrs(2, [])
        rpc("engine_forkchoiceUpdatedWithWitnessV4", fc(head), legacy, error=-38003)
        del legacy["inclusionListTransactions"]
        rpc("engine_forkchoiceUpdatedV4", fc(head), legacy, error=-38005)
        _, witnessed = witnessed_proposal(rpc, fc(head), legacy, 4, 6)
        assert witnessed["executionPayload"] == block
        rest = ([], ZERO, proposal["executionRequests"])
        rpc("engine_newPayloadV5", block, *rest, error=-38005)
        submitted = rpc("engine_newPayloadWithWitnessV6", block, *rest, [])
        assert submitted["status"] == "VALID" and submitted["inclusionListSatisfied"]
        witness = submitted["witness"]
        blank = dict(block, stateRoot=ZERO, receiptsRoot=ZERO)
        method = "engine_executeStatelessPayloadV5"
        assert rpc(method, blank, *rest, witness) == stateless_result(block)
        for changes in (dict(blockAccessList="0xc0"), dict(gasUsed="0x0")):
            stateless_invalid(rpc(method, dict(blank, **changes), *rest, witness))
        stateless_invalid(rpc(method, blank, [], ZERO, ["0x0101"], witness))
        rpc(method, blank, [], ZERO, ["0x0102", "0x0103"], witness, error=-32602)
        rpc("engine_executeStatelessPayloadV4", blank, *rest, witness, error=-32602)
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == head
        assert rpc("txpool_status")["pending"] == "0x1"


def check_later_envelopes(rpc, early):
    # Ethrex checks common fields and execution requests before the fork,
    # then the presence and RLP of the BAL. An inclusion is opaque DATA.
    for version in (4, 5, 6):
        block = dict(early)
        if version >= 5:
            block.update(slotNumber="0x1", blockAccessList="0xc0")
        tail = [[]] if version == 6 else []
        prefixes = ["newPayload", "newPayloadWithWitness"]
        if version < 6:
            prefixes.append("executeStatelessPayload")
        for prefix in prefixes:
            method = f"engine_{prefix}V{version}"
            witness = ["0xc0"] if prefix == "executeStatelessPayload" else []

            def check(body, code, requests=None, suffix=tail):
                rpc(method, body, [], ZERO, [] if requests is None else requests,
                    *suffix, *witness, error=code)

            check(block, -38005)
            # An RPC argument cannot also appear inside ExecutionPayload.
            # Null fields are absent, even on an unsupported fork.
            check(dict(block, executionRequests=[]), -32602)
            check(dict(block, executionRequests=None), -38005)
            for key in block:
                expected = -38005 if key == "blockAccessList" else -32602
                check({k: value for k, value in block.items() if k != key}, expected)
                check(dict(block, **{key: None}), expected)
            for malformed in ("02", "0x0x02", "0x0x", "0xgg", "0x0", "0xacb", 1):
                check(dict(block, transactions=[malformed]), -32602)
            for changes in (dict(transactions=["0x02"]), dict(transactions=["0x"]),
                            dict(gasLimit=hex(2**63)), dict(baseFeePerGas=hex(2**255)),
                            dict(blockHash=ZERO)):
                check(dict(block, **changes), -38005)
            for reqs in (["0x00"], ["0x"], ["0x0102", "0x0103"],
                         ["0x0203", "0x0102"], ["0011"], [32]):
                check(block, -32602, requests=reqs)
            if version >= 5:
                for malformed in (False, "0x1", "0xgg"):
                    check(dict(block, blockAccessList=malformed), -32602)
                check(dict(block, blockAccessList="0x01"), -38005)
                # The deferred BAL presence check must not leave room for
                # a different field to replace it before the fork check.
                renamed = dict(block)
                renamed["accessList"] = renamed.pop("blockAccessList")
                check(renamed, -32602)
            if version == 6:
                for items in ([True], None, ["0x0"], ["0g"], {}, ["0x0x"]):
                    check(block, -32602, suffix=[items])
                check(block, -38005, suffix=[["0x", "0x01", "0x9999"]])


def payload_with_transaction(rpc, block, header, raw):
    from ancestor import change
    from peer_packets import data, encode, group

    # One leaf keyed by RLP(0) = 0x80, prefixed by the even leaf flag.
    # Replace the transactions root before hashing the header, so a bad
    # transaction cannot pass this regression via a stale block hash.
    value = raw if len(raw) == 1 and raw[0] < 128 else encode(raw)
    leaf = group(encode(b"\x20\x80"), value)
    root = rpc("web3_sha3", "0x" + leaf.hex())
    updated, _ = change(rpc, (block, data(header)), 4, "transactionsRoot", root)
    del updated["transactionsRoot"]
    return dict(updated, transactions=["0x" + raw.hex()])


def check_engine_transitions(directory):
    # V2 accepts either pre- or post-Shanghai payloads depending on timestamp.
    # In V3 structural errors must take precedence over unsupported forks.
    spec = extended_genesis()
    spec["config"].update(shanghaiTime=24, cancunTime=36)
    fcu2, fcu3 = "engine_forkchoiceUpdatedV2", "engine_forkchoiceUpdatedV3"
    get2, get3 = "engine_getPayloadV2", "engine_getPayloadV3"
    new2, new3 = "engine_newPayloadV2", "engine_newPayloadV3"
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO)
        rpc(fcu2, fc(origin), dict(attrs, withdrawals=[]), error=-38003)
        rpc("eth_sendRawTransaction", RAW)
        pid = rpc(fcu2, fc(origin), attrs)["payloadId"]
        assert rpc("engine_forkchoiceUpdatedV1", fc(origin), attrs)["payloadId"] == pid
        paris = rpc("engine_getPayloadV1", pid)
        assert "withdrawals" not in paris and paris["transactions"] == [RAW]
        wid, proposal = witnessed_proposal(rpc, fc(origin), attrs, 1, 2)
        assert wid != pid and rpc("engine_getPayloadV1", wid) == paris
        assert rpc("engine_forkchoiceUpdatedWithWitnessV2", fc(origin), attrs)["payloadId"] == wid
        assert proposal["executionPayload"] == paris
        assert rpc(get2, pid) == dict(executionPayload=paris,
                                      blockValue=hex((2_000_000_000 - 875_000_000) * 21000))
        rpc("engine_newPayloadV1", dict(paris, blockHash="0xzz"), error=-32602)
        # The same pre-Shanghai envelope gets a different hash-mismatch
        # status depending on the requested method. Even the known parent
        # hash must be checked, and a missing parent cannot defer this check.
        new1 = "engine_newPayloadV1"
        bad_hash = dict(status="INVALID_BLOCK_HASH", latestValidHash=None,
                        validationError="payload hash mismatch")
        invalid = dict(bad_hash, status="INVALID")
        for bad in (dict(paris, blockHash=origin), dict(paris, parentHash=ZERO)):
            assert rpc(new1, bad) == bad_hash
            assert rpc(new2, bad) == invalid
            assert rpc("engine_newPayloadWithWitnessV1", bad) == invalid
        assert rpc(new1, dict(paris, transactions=["0x"])) == dict(invalid, validationError="empty tx")
        assert rpc("debug_getBadBlocks") == []
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == origin
        error = rpc(new2, dict(paris, withdrawals=[]), error=-32602)
        assert error["message"] == "Invalid withdrawals"
        assert rpc(new2, dict(paris, withdrawals=None))["status"] == "VALID"
        witness = rpc("engine_newPayloadWithWitnessV1", paris)["witness"]
        template = dict(paris, stateRoot=ZERO, receiptsRoot=ZERO)
        for v in (1, 2):
            method = f"engine_executeStatelessPayloadV{v}"
            assert rpc(method, template, witness) == stateless_result(paris)
        # A valid payload is already stored under this hash. A template
        # with omitted commitments must neither reuse nor poison that entry.
        assert rpc(new1, template) == bad_hash
        assert rpc(new2, template) == invalid
        assert rpc(new1, paris) == dict(status="VALID", latestValidHash=paris["blockHash"],
                                        validationError=None)
        parent = fc(paris["blockHash"])
        attrs["timestamp"] = "0x18"
        for malformed in (attrs, dict(attrs, withdrawals=None)):
            error = rpc(fcu2, parent, malformed, error=-38003)
            assert error["data"] == "Withdrawals must not be null after Shanghai hardfork"
        attrs["withdrawals"] = []
        rpc(fcu3, parent, attrs, error=-38003)
        rpc(fcu3, parent, dict(attrs, parentBeaconBlockRoot=ZERO), error=-38005)
        # A well-formed V3 request outside Cancun's window is unsupported
        # even if it also fails the parent-relative timestamp check.
        stale = dict(attrs, parentBeaconBlockRoot=ZERO, timestamp=paris["timestamp"])
        rpc(fcu3, parent, stale, error=-38005)
        rpc(fcu3, parent, dict(stale, slotNumber="0x1"), error=-38003)
        rpc(fcu3, parent, dict(attrs, parentBeaconBlockRoot=ZERO[2:]), error=-38003)
        rpc(fcu3, parent, dict(attrs, parentBeaconBlockRoot=ZERO, withdrawals=[None]), error=-38003)
        rpc("engine_forkchoiceUpdatedV4", parent, dict(attrs, parentBeaconBlockRoot=ZERO), error=-38003)
        rpc(fcu2, parent, dict(attrs, parentBeaconBlockRoot=ZERO), error=-38003)
        pid = rpc(fcu2, parent, attrs)["payloadId"]
        shanghai = rpc(get2, pid)["executionPayload"]
        wid, proposal = witnessed_proposal(rpc, parent, attrs, 2, 2)
        assert pid != wid and proposal["executionPayload"] == shanghai
        assert rpc(get3, pid, error=-38005)["data"] == "CANCUN configured to start at timestamp: 36"
        error = rpc(new2, dict(shanghai, withdrawals=None, stateRoot=ZERO), error=-32602)
        assert error["message"] == "Invalid withdrawals"
        rpc(new2, dict(shanghai, gasUsed="0x00"), error=-32602)
        assert rpc(new2, shanghai)["status"] == "VALID"
        early = dict(shanghai, blobGasUsed="0x0", excessBlobGas="0x0")
        check_later_envelopes(rpc, early)
        rpc(new3, early, [], ZERO, error=-38005)
        rpc("engine_executeStatelessPayloadV3", early, [], ZERO, witness, error=-38005)
        rpc("engine_executeStatelessPayloadV3", early, [], ZERO[2:], witness, error=-32602)
        rpc("engine_executeStatelessPayloadV3", early, [], ZERO, None, error=-32602)
        # V3 checks the entire envelope even if the timestamp is pre-Cancun.
        # Well-encoded but unusable values belong to block validation instead.
        for key in early:
            rpc(new3, dict(early, **{key: None}), [], ZERO, error=-32602)
        for key, invalid in (("stateRoot", ZERO[2:]), ("gasUsed", "0x00"),
                             ("blockNumber", 2), ("withdrawals", [None]),
                             ("transactions", ["0xzz"]), ("baseFeePerGas", hex(2**256))):
            rpc(new3, dict(early, **{key: invalid}), [], ZERO, error=-32602)
        for changes in (dict(baseFeePerGas=hex(2**255)), dict(transactions=["0xff"]),
                        dict(gasLimit=hex(2**63)), dict(blockHash=ZERO)):
            rpc(new3, dict(early, **changes), [], ZERO, error=-38005)
        rpc(new3, early, None, ZERO, error=-32602)
        rpc(new3, early, [], None, error=-32602)
        rpc(new3, early, [], ZERO[2:], error=-32602)
        rpc(new3, early, [ZERO[2:]], ZERO, error=-32602)

        parent = fc(shanghai["blockHash"])
        attrs["timestamp"] = "0x24"
        rpc(fcu2, parent, attrs, error=-38005)
        attrs["parentBeaconBlockRoot"] = ZERO
        rpc(fcu2, parent, attrs, error=-38003)
        pid = rpc(fcu3, parent, attrs)["payloadId"]
        assert rpc(get2, pid, error=-38005)["data"] == (
            "block timestamp 36 is after the first unsupported milestone: CANCUN at timestamp 36")
        cancun = rpc(get3, pid)["executionPayload"]
        rpc(new2, cancun, error=-38005)
        # V1 rejects newer fields independently of timestamp. V2 instead
        # reaches the Cancun fork gate with a well-encoded V3 payload.
        for method, tail in ((new1, ()), ("engine_newPayloadWithWitnessV1", ()),
                             ("engine_executeStatelessPayloadV1", (witness,))):
            rpc(method, cancun, *tail, error=-32602)
            for timestamp in (paris["timestamp"], shanghai["timestamp"], cancun["timestamp"]):
                sample = dict(paris, timestamp=timestamp)
                for key in ("withdrawals", "blobGasUsed", "excessBlobGas"):
                    rpc(method, dict(sample, **{key: cancun[key]}), *tail, error=-32602)
            absent = dict(paris, timestamp=cancun["timestamp"], withdrawals=None,
                          blobGasUsed=None, excessBlobGas=None)
            rpc(method, absent, *tail, error=-38005)
        # V1/V2 parse one payload before reporting an unsupported fork.
        # A valid wire quantity can exceed this backend's execution range.
        for method, old in ((new1, paris), (new2, shanghai)):
            late = dict(old, timestamp=cancun["timestamp"])
            rpc(method, late, error=-38005)
            rpc(method, dict(late, baseFeePerGas=hex(2**255), gasLimit=hex(2**63)), error=-38005)
            rpc(method, late, None, error=-32602)
            for changes in (dict(blockHash=ZERO[2:]), dict(gasUsed="0x00"),
                            dict(transactions=["0xzz"]), dict(baseFeePerGas=hex(2**256))):
                rpc(method, dict(late, **changes), error=-32602)
            missing = dict(late)
            del missing["stateRoot"]
            rpc(method, missing, error=-32602)
        for changes in (dict(withdrawals=[None]), dict(blobGasUsed=0), dict(excessBlobGas="0x00")):
            rpc(new2, dict(cancun, **changes), error=-32602)
        rpc("engine_newPayloadWithWitnessV2", dict(cancun, withdrawals=False), error=-32602)
        rpc(new3, dict(cancun, receiptsRoot=ZERO[2:]), [], ZERO, error=-32602)
        rpc(new3, cancun, ["0x01"], ZERO, error=-32602)
        rpc(new3, cancun, [], None, error=-32602)
        # Every required field and the block hash are already valid. Reject
        # extra non-null fields, including false, empty arrays and empty DATA.
        for extra in (dict(parentBeaconBlockRoot=ZERO), dict(expectedBlobVersionedHashes=[]),
                      dict(shouldOverrideBuilder=False), dict(unrecognized="0x", other=None)):
            rpc(new3, dict(cancun, **extra), [], ZERO, error=-32602)
        assert rpc("eth_getBlockByHash", cancun["blockHash"], False) is None
        assert rpc(new3, dict(cancun, parentBeaconBlockRoot=None, other=None), [], ZERO) == dict(
            status="VALID", latestValidHash=cancun["blockHash"], validationError=None)
        rpc(new3, dict(cancun, parentBeaconBlockRoot=ZERO), [], ZERO, error=-32602)
        assert rpc(new3, cancun, [], ZERO)["status"] == "VALID"
        header = rpc("debug_getRawHeader", cancun["blockHash"])
        paris_header = rpc("debug_getRawHeader", paris["blockHash"])
        assert payload_with_transaction(rpc, paris, paris_header, bytes.fromhex(RAW[2:])) == paris

    # An unknown parent must not defer the versioned hash check. A corrected
    # submission can be queued and completed as soon as the ancestors arrive.
    with tempfile.TemporaryDirectory() as folder, \
            start(Path(folder), genesis=spec, keep_alive=True) as rpc:
        head = fc(cancun["blockHash"])
        # Nonempty malformed legacy and typed envelopes cannot wait for
        # parent state. Even the blob hash list can be well formed while
        # the remainder of its signed transaction is missing.
        from peer_packets import group
        for raw in (b"\xc0", b"\x02", b"\x03" + group(b"\x80" * 10, group())):
            malformed = payload_with_transaction(rpc, cancun, header, raw)
            for method in (new3, "engine_newPayloadWithWitnessV3"):
                assert rpc(method, malformed, [], ZERO) == dict(
                    status="INVALID", latestValidHash=None, validationError="invalid transaction encoding")
        assert rpc("debug_getBadBlocks") == []
        rpc(fcu3, dict(head, safeBlockHash="0x01"), None, error=-32602)
        bad = rpc(new3, cancun, [ZERO], ZERO)
        assert bad["status"] == "INVALID" and bad["latestValidHash"] is None
        assert rpc(new3, cancun, [], ZERO)["status"] == "SYNCING"
        assert rpc(fcu3, head, None)["payloadStatus"]["status"] == "SYNCING"
        # A well-formed but invalid zero head must not supersede the
        # deferred Cancun choice when its ancestors subsequently arrive.
        assert rpc(fcu3, fc(ZERO), None)["payloadStatus"]["status"] == "INVALID"
        assert rpc(new2, shanghai)["status"] == "SYNCING"
        assert rpc(new2, paris)["status"] == "VALID"
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == cancun["blockHash"]


def amsterdam_genesis():
    spec = extended_genesis()
    spec["config"].update(pragueTime=0, osakaTime=0, bpo1Time=0, bpo2Time=0, amsterdamTime=0)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002", "0x0000bbddc7ce488642fb579f8b00f3a590007251",
                    "0x0000bff46984e3725691fa540a8c7589300d8282", "0x000064d678505ad48f8ccb093bc65613800e8282"):
        spec["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    return spec


def choice_request(method, state, attrs):
    # Place params before method so duplicate detection cannot depend on key order.
    return ('{"jsonrpc":"2.0","id":7,"params":[' + state + ',' + attrs +
            '],"method":"' + method + '"}')


def check_attribute_versions(directory):
    from inclusion import attrs, genesis

    spec = genesis()
    spec["config"].update(shanghaiTime=24, cancunTime=36, pragueTime=48, osakaTime=60,
                          bpo1Time=60, bpo2Time=60, amsterdamTime=72, bogotaTime=84)
    introduced = dict(withdrawals=2, parentBeaconBlockRoot=3, slotNumber=4,
                      targetGasLimit=4, inclusionListTransactions=5)
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(
            directory, genesis=spec, keep_alive=True) as rpc:
        state = fc(rpc("eth_getBlockByNumber", "latest", False)["hash"])
        # The zero sentinel is allowed for safe and finalized, never for head.
        # Wire errors precede the verdict; attribute contents are only checked
        # after a successful fork choice.
        for family, last in (("forkchoiceUpdated", 5), ("forkchoiceUpdatedWithWitness", 4)):
            for version in range(1, last + 1):
                method = f"engine_{family}V{version}"
                invalid = dict(status="INVALID", latestValidHash=None,
                               validationError="Head hash value is invalid.")
                if version == 5:
                    invalid["inclusionListSatisfied"] = None
                for args in ((), (None,), ({"timestamp": "bad"},)):
                    assert rpc(method, fc(ZERO), *args) == dict(payloadStatus=invalid, payloadId=None)
                for field in state:
                    rpc(method, dict(fc(ZERO), **{field: "0x00"}), None, error=-32602)
                rpc(method, fc(ZERO), False, error=-32602)
                if version >= 4:
                    rpc(method, fc(ZERO), None, "0x01", error=-32602)
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == state["headBlockHash"]
        assert rpc("eth_syncing") is False
        # V2 accepts V1 before Shanghai. Cancun through Osaka share V3.
        for slot, version in enumerate((1, 2, 3, 3, 3, 4, 5), 1):
            fields = attrs(slot, [])
            future = {k: fields.pop(k) for k, v in introduced.items() if v > version}
            for method_version in ((1, 2) if slot == 1 else (version,)):
                method = f"engine_forkchoiceUpdatedV{method_version}"
                for bad in (False, 0, "0x", [], list(fields.values())):
                    rpc(method, state, bad, error=-32602)
                # A duplicate field inside a valid attributes object is
                # rejected after processing the head, across FCU versions.
                repeated = json.dumps(fields).replace('{', '{"timestamp":"0x1",', 1)
                response = rpc.post(choice_request(method, json.dumps(state), repeated))
                assert response["error"]["code"] == -38003, response
                pid = rpc(method, state, fields)["payloadId"]
                nulls = dict(fields, **dict.fromkeys(future))
                assert pid and rpc(method, state, nulls)["payloadId"] == pid
                for key, value in future.items():
                    rpc(method, state, dict(fields, **{key: value}), error=-38003)


def check_last_timestamp(directory, version):
    from inclusion import attrs, genesis

    # An absent milestone must never activate. An explicitly configured
    # milestone at the maximum uint64 must activate at exactly that time.
    last = 2**64 - 1
    spec = genesis()
    cfg = spec["config"]
    if version < 5:
        del cfg["bogotaTime"]
    if version == 3:
        del cfg["amsterdamTime"]
    else:
        cfg["amsterdamTime" if version == 4 else "bogotaTime"] = last
    if version == 5:
        # Neither absent prerequisite may be treated as an activation
        # simultaneous with Bogota, even at the last possible timestamp.
        for missing in ("amsterdamTime", "bpo2Time"):
            invalid = dict(spec, config={k: v for k, v in cfg.items() if k != missing})
            path = directory / "missing-fork.json"
            path.write_text(json.dumps(invalid))
            run = subprocess.run([sys.argv[1], "serve", "--genesis", str(path),
                                  "--data", str(directory / missing), "--port", "0"],
                                 timeout=5, capture_output=True, text=True,
                                 env=dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"))
            assert run.returncode != 0 and "bad Bogota fork order" in run.stderr, run
    limits = dict(timestamp=hex(last), slotNumber=hex(last))
    bogota = dict(attrs(1, []), **limits)
    amsterdam = {k: v for k, v in bogota.items() if k != "inclusionListTransactions"}
    osaka = {k: v for k, v in amsterdam.items() if k not in ("slotNumber", "targetGasLimit")}
    fields = {3: osaka, 4: amsterdam, 5: bogota}
    method = f"engine_forkchoiceUpdatedV{version}"
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(
            directory, genesis=spec, keep_alive=True) as rpc:
        state = fc(rpc("eth_getBlockByNumber", "latest", False)["hash"])
        for v, a in fields.items():
            if v != version:
                rpc(f"engine_forkchoiceUpdatedV{v}", state, a, error=-38005)
        if version > 3:
            rpc(method, state, dict(fields[version], timestamp=hex(last - 1)), error=-38005)
        rpc(method, state, dict(fields[version], timestamp=hex(last + 1)), error=-38003)
        pid = rpc(method, state, fields[version])["payloadId"]
        rpc("engine_getPayloadV6" if version == 3 else "engine_getPayloadV5", pid, error=-38005)
        built = rpc("engine_getPayloadV5" if version == 3 else "engine_getPayloadV6", pid)
        block = built["executionPayload"]
        assert block["timestamp"] == hex(last)
        assert block.get("slotNumber") == (None if version == 3 else hex(last))
        requests = built["executionRequests"]
        if version == 4:
            rpc("engine_newPayloadV6", block, [], ZERO, requests, [], error=-38005)
        else:
            wire = dict(block, slotNumber=hex(last), blockAccessList="0xc0") if version == 3 else block
            rpc("engine_newPayloadV5", wire, [], ZERO, requests, error=-38005)
        tail = [[]] if version == 5 else []
        result = rpc(f"engine_newPayloadV{version + 1}", block, [], ZERO, requests, *tail)
        assert result["status"] == "VALID" and result["latestValidHash"] == block["blockHash"]
        assert rpc(method, fc(block["blockHash"]), None)["payloadStatus"] == result
        assert rpc("eth_getBlockByNumber", "latest", False)["timestamp"] == hex(last)


def check_forkchoice_envelope(directory):
    spec = amsterdam_genesis()
    method = "engine_forkchoiceUpdatedV4"
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        w = dict(index="0x0", validatorIndex="0x1", address=TO, amount="0x2")
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[w], slotNumber="0x1",
                     targetGasLimit=spec["gasLimit"])
        job = rpc(method, fc(origin), attrs)
        built = rpc("engine_getPayloadV6", job["payloadId"])
        block = built["executionPayload"]
        witness_method = "engine_forkchoiceUpdatedWithWitnessV4"
        rpc(witness_method, fc(origin), attrs, "0xff", error=-32602)
        wid, proposal = witnessed_proposal(rpc, fc(origin), attrs, 4, 6)
        assert rpc(witness_method, fc(origin), attrs, "0x" + "ff" * 16)["payloadId"] == wid
        assert wid != job["payloadId"] and proposal["executionPayload"] == block
        assert rpc("engine_newPayloadV5", block, [], ZERO, built["executionRequests"])["status"] == "VALID"
        head = block["blockHash"]

        def latest():
            return rpc("eth_getBlockByNumber", "latest", False)["hash"]

        # An invalid parameter type cannot apply a fork choice or start sync.
        # Malformed fields inside an object are examined only after a valid
        # update and cannot roll it back.
        for update in (method, witness_method):
            rpc(update, fc("0x" + "ab" * 32), False, None, error=-32602)
            rpc(update, fc(head, head), [], None, error=-32602)
            assert latest() == origin and rpc("eth_syncing") is False
            for tag in ("safe", "finalized"):
                assert rpc("eth_getBlockByNumber", tag, False) is None
        for key in fc(head):
            bad = fc(head)
            bad[key] = bad[key][2:]
            rpc(method, bad, None, error=-32602)
            assert latest() == origin
        future = dict(attrs, timestamp="0x18", slotNumber="0x2")
        # Distinguish an ambiguous choice from a duplicate nested inside
        # the attributes. The former must win when both occur in a request.
        state = json.dumps(fc(head))
        ambiguous = state.replace('{', r'{"h\u0065adBlockHash":"' + origin + '",', 1)
        repeated = json.dumps(future).replace('"withdrawals": [{', '"withdrawals": [{"amount":"0x9",')
        for update in (method, witness_method):
            first = choice_request(update, ambiguous, "null")
            both = choice_request(update, ambiguous, repeated)
            replies = rpc.post("[" + first + "," + both + "]")
            assert [r["error"]["code"] for r in replies] == [-32602, -32602], replies
            assert latest() == origin

        unknown = json.dumps(fc("0x" + "ab" * 32))
        skip = choice_request(method, unknown, repeated)
        apply = choice_request(witness_method, state, repeated)
        current = '{"jsonrpc":"2.0","id":8,"method":"eth_blockNumber","params":[]}'
        clean = choice_request(method, state, "null")
        replies = rpc.post("[" + ",".join([skip, apply, current, clean]) + "]")
        assert replies[0]["result"]["payloadStatus"]["status"] == "SYNCING", replies
        assert replies[1]["error"]["code"] == -38003, replies
        assert replies[2]["result"] == block["blockNumber"], replies
        assert replies[3]["result"]["payloadStatus"]["status"] == "VALID", replies
        assert latest() == head
        rpc(method, fc(origin), None)
        assert latest() == origin
        bad = dict(future, prevRandao=ZERO[2:])
        assert rpc(method, fc("0x" + "ab" * 32), bad)["payloadStatus"]["status"] == "SYNCING"
        assert latest() == origin
        rpc(method, fc(head), dict(future, inclusionListTransactions=[]), error=-38003)
        assert latest() == head
        rpc(method, fc(head), bad, error=-38003)
        rpc(method, fc(head), attrs, error=-38003)  # Stale timestamp within Amsterdam.
        assert latest() == head
        pid = rpc(method, fc(head), future)["payloadId"]
        for key, value in (("timestamp", "0x018"), ("timestamp", 24),
                           ("suggestedFeeRecipient", TO[2:]), ("parentBeaconBlockRoot", ZERO[2:]),
                           ("slotNumber", "0x02"), ("targetGasLimit", "30000000"),
                           ("withdrawals", [None]), ("withdrawals", [dict(w, index="0x00")]),
                           ("withdrawals", [dict(w, validatorIndex=1)]),
                           ("withdrawals", [dict(w, amount="0x02")]),
                           ("withdrawals", [dict(w, address=TO[2:])])):
            rpc(method, fc(head), dict(future, **{key: value}), error=-38003)
        assert rpc(method, fc(head), future)["payloadId"] == pid

        for v in (1, 2):
            by_hash = f"engine_getPayloadBodiesByHashV{v}"
            by_range = f"engine_getPayloadBodiesByRangeV{v}"
            rpc(by_hash, [head, head[2:]], error=-32602)
            for start_at, count in (("0x01", "0x1"), ("1", "0x1"), ("0x1", 1), ("0x1", "0x01")):
                rpc(by_range, start_at, count, error=-32602)
            assert rpc(by_hash, [head]) == rpc(by_range, "0x1", "0x1")
            # Repeated Amsterdam bodies must retain the same access list in V2.
            expected, = rpc(by_hash, [head])
            assert rpc(by_hash, [head, ZERO] * 33) == [expected, None] * 33


def check_repeated_fields(rpc, block, rest):
    # Build the wire request directly. A Python dict would drop duplicate keys.
    def body(row, method="engine_newPayloadV5", trailer=rest):
        return ('{"jsonrpc":"2.0","id":7,"method":"' + method + '","params":[' +
                row + ',' + json.dumps(trailer)[1:] + '}')

    def rejected(text):
        answer = rpc.post(text)
        assert answer["id"] == 7 and answer.get("error", {}).get("code") == -32602, answer

    base = json.dumps(block)
    for timestamp in (block["timestamp"], "0x0"):
        raw = json.dumps(dict(block, timestamp=timestamp))
        for key, value in block.items():
            rejected(body('{' + json.dumps(key) + ':' + json.dumps(value) + ',' + raw[1:]))
        # Escaped JSON member names denote the same key after decoding.
        rejected(body(r'{"transac\u0074ions":["02"],' + raw[1:]))
        rejected(body(raw[:-1] + ',"transactions":["0x0x"]}'))
    both = '{"timestamp":"0x0",' + base[1:]
    rejected(body(both, "engine_newPayloadWithWitnessV5"))
    rejected(body(both, "engine_executeStatelessPayloadV5", (*rest, "0xc0")))
    rejected(body(both, "engine_newPayloadV6", (*rest, [])))
    repeated = body(base.replace('"withdrawals": [{', '"withdrawals": [{"amount":"0x2",'))
    rejected(repeated)
    # A malformed item must leave its neighbours, IDs and ordering intact.
    get = '{"jsonrpc":"2.0","id":8,"method":"eth_blockNumber","params":[]}'
    batch = rpc.post("[" + ",".join([get, repeated, get, body(both)]) + "]")
    assert [x["id"] for x in batch] == [8, 7, 8, 7]
    assert batch[0]["result"] == batch[2]["result"] == "0x0"
    assert batch[1]["error"]["code"] == batch[3]["error"]["code"] == -32602
    last = rpc.post("[" + ",".join([get] * 31 + [repeated]) + "]")
    assert len(last) == 32 and all(item.get("result") == "0x0" for item in last[:31])
    assert last[-1]["error"]["code"] == -32602
    assert rpc.post("[" + ",".join([get] * 32 + [repeated]) + "]")["error"]["code"] == -32600
    assert rpc.post(body(both)[:-1])["error"]["code"] == -32700
    assert rpc("eth_getBlockByHash", block["blockHash"], False) is None
    assert rpc("debug_getBadBlocks") == []


def check_payload_envelope(directory):
    spec = amsterdam_genesis()
    spec["config"]["amsterdamTime"] = 12
    method = "engine_newPayloadV5"
    with start(directory, genesis=spec, keep_alive=True) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        w = dict(index="0x0", validatorIndex="0x1", address=TO, amount="0x1")
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[w], slotNumber="0x1",
                     targetGasLimit=spec["gasLimit"])
        job = rpc("engine_forkchoiceUpdatedV4", fc(head), attrs)
        built = rpc("engine_getPayloadV6", job["payloadId"])
        block = built["executionPayload"]
        rest = ([], ZERO, built["executionRequests"])

        check_repeated_fields(rpc, block, rest)
        # JSON type, width and encoding failures occur before block verification.
        for key, value in (("blockHash", "0xzz"), ("blockHash", "0x" + "zz" * 32),
                           ("parentHash", head[2:]), ("stateRoot", None), ("feeRecipient", ZERO),
                           ("logsBloom", "0x00"), ("extraData", "0x1"), ("prevRandao", 0),
                           ("blockNumber", 1), ("gasLimit", "0x00"), ("gasUsed", "123"),
                           ("timestamp", "0x0c"), ("baseFeePerGas", hex(2**256)),
                           ("blobGasUsed", hex(2**64)), ("excessBlobGas", "0xg"),
                           ("slotNumber", "0x"), ("blockAccessList", "0xgg"),
                           ("transactions", {}), ("transactions", ["0xzz"]),
                           ("withdrawals", [dict(w, address=ZERO)]),
                           ("withdrawals", [dict(w, amount="0x01")])):
            rpc(method, dict(block, **{key: value}), *rest, error=-32602)
        for key in ("blockHash", "slotNumber", "blockAccessList"):
            missing = dict(block)
            del missing[key]
            rpc(method, missing, *rest, error=-32602)
        rpc("engine_newPayloadWithWitnessV5", dict(block, blockHash="0xzz"), *rest, error=-32602)
        rpc(method, block, *rest, "0x", error=-32602)
        rpc(method, block, [ZERO[2:]], ZERO, [], error=-32602)
        rpc(method, block, [], ZERO[2:], [], error=-32602)
        rpc(method, block, [], ZERO, ["0001"], error=-32602)
        rpc(method, block, [], ZERO, ["0x0102", "0x0103"], error=-32602)
        rpc("engine_newPayloadV4", block, *rest, error=-32602)

        # A quantity may fit the wire format but exceed the execution
        # backend's range. Malformed parameters still take precedence.
        for key, large in (("blockNumber", 2**63), ("gasLimit", 2**63),
                           ("gasUsed", 2**63), ("baseFeePerGas", 2**255)):
            wide = dict(block, **{key: hex(large)})
            bad = rpc(method, wide, *rest)
            assert bad["status"] == "INVALID" and bad["latestValidHash"] is None, bad
            for name in (method, "engine_newPayloadWithWitnessV5", "engine_executeStatelessPayloadV5"):
                tail = ["0xc0"] if name == "engine_executeStatelessPayloadV5" else []
                rpc(name, dict(wide, blockAccessList="0x1"), *rest, *tail, error=-32602)
                rpc(name, wide, [], ZERO, ["0x00"], *tail, error=-32602)
                rpc(name, wide, [ZERO[2:]], ZERO, [], *tail, error=-32602)
        rpc(method, dict(block, blockNumber=hex(2**63), gasUsed="0x00"), *rest, error=-32602)
        assert rpc("debug_getBadBlocks") == []

        # Correctly encoded bytes can still describe an invalid transaction,
        # access list, commitment or block. None may poison the valid submission.
        for changes in (dict(blockHash=ZERO), dict(transactions=["0xff"]),
                        dict(blockAccessList="0x"), dict(stateRoot=ZERO),
                        dict(baseFeePerGas=hex(2**128)), dict(extraData="0x" + "00" * 33)):
            bad = rpc(method, dict(block, **changes), *rest)
            assert bad["status"] == "INVALID" and bad["latestValidHash"] is None, bad
        assert rpc(method, block, *rest)["status"] == "VALID"
        rpc(method, dict(block, blockHash="0xzz"), *rest, error=-32602)
        assert rpc(method, block, *rest)["status"] == "VALID"


def check_deferred_access_lists(directory, version):
    from blobs import data, encode, group
    from inclusion import attrs, genesis

    spec = genesis()
    if version == 5:
        del spec["config"]["bogotaTime"]
    sender, replica = directory / "sender", directory / "replica"
    sender.mkdir()
    replica.mkdir()
    submit = f"engine_newPayloadV{version}"
    choose = f"engine_forkchoiceUpdatedV{version - 1}"
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), \
            start(sender, genesis=spec, keep_alive=True) as src, \
            start(replica, genesis=spec, keep_alive=True) as rpc:
        head = src("eth_getBlockByNumber", "latest", False)["hash"]
        blocks = []
        for slot in (1, 2):
            a = attrs(slot, [])
            if version == 5:
                del a["inclusionListTransactions"]
            if slot == 2:
                a["withdrawals"] = [dict(index="0x1", validatorIndex="0x2", address=TO, amount="0x3")]
            pid = src(choose, fc(head), a)["payloadId"]
            envelope = src("engine_getPayloadV6", pid)
            child = envelope["executionPayload"]
            rest = [[], ZERO, envelope["executionRequests"]]
            if version == 6:
                rest.append([RAW])
            if slot == 2:
                # Strict fields extend to WithdrawalV1, even while the
                # receiver is missing the parent of this payload.
                withdrawal, = child["withdrawals"]
                extra = dict(child, withdrawals=[dict(withdrawal, recipient=TO)])
                rpc(submit, extra, *rest, error=-32602)
                rpc(submit, dict(child, inclusionListTransactions=[]), *rest, error=-32602)
                nullable = dict(child, withdrawals=[dict(withdrawal, recipient=None)])
                assert src(submit, nullable, *rest)["status"] == "VALID"
            assert src(submit, child, *rest)["status"] == "VALID"
            head = child["blockHash"]
            blocks.append([child, *rest])

        # Bind each malformed byte string to its own real header. A stale
        # hash would fail the commitment check before reaching BAL decoding.
        header = src("debug_getRawHeader", head)
        # Distinguish a malformed committed transaction from malformed
        # inclusion-list bytes, which must remain tolerable under EIP-7805.
        # The type-6 prefix is well formed but the required frame list is empty.
        raw = b"\x02"
        if version == 6:
            raw = b"\x06" + group(b"\x01", group(), b"\x80", encode(data(TO)), group(), group(), group())
        malformed = payload_with_transaction(rpc, child, header, raw)
        for method in (submit, f"engine_newPayloadWithWitnessV{version}"):
            bad = rpc(method, malformed, *rest)
            assert bad["status"] == "INVALID" and bad["latestValidHash"] is None, bad
            assert ("frame" if version == 6 else "transaction") in bad["validationError"]
            assert "witness" not in bad
            if version == 6:
                assert bad["inclusionListSatisfied"] is None
                assert rpc(method, child, *rest[:-1], ["0x02"])["status"] == "SYNCING"
        digest = src("web3_sha3", child["blockAccessList"])[2:]
        assert header.count(digest) == 1 and child["blockAccessList"] != "0xc0"

        def with_list(raw):
            value = "0x" + raw.hex()
            changed = header.replace(digest, rpc("web3_sha3", value)[2:])
            return dict(child, blockHash=rpc("web3_sha3", changed), blockAccessList=value)

        empty, address = group(), encode(data(TO))
        storage = group(group(b"\x02", group(group(b"\x01", b"\x03"))))
        overlap = group(address, storage, group(b"\x01\x02\x03"), empty, empty, empty)
        bad_nonce = group(address, empty, empty, empty, group(group(b"\x01", b"\x00")), empty)
        no_values = group(address, group(group(b"\x01", empty)), empty, empty, empty, empty)
        invalid = [with_list(raw) for raw in (b"", b"\x80", empty * 2, group(empty),
                                              group(overlap), group(bad_nonce), group(no_values))]
        for known in (False, True):
            if known:
                assert rpc(submit, *blocks[0])["status"] == "VALID"
                status = rpc(choose, fc(head), None)["payloadStatus"]
                assert status["status"] == "VALID" and status["latestValidHash"] == head
                if version == 6:
                    assert status["inclusionListSatisfied"] is False
            for block in invalid:
                for method in (submit, f"engine_newPayloadWithWitnessV{version}"):
                    bad = rpc(method, block, *rest)
                    assert bad["status"] == "INVALID" and bad["latestValidHash"] is None, bad
                    assert "block access list" in bad["validationError"] and "witness" not in bad
                    if version == 6:
                        assert bad["inclusionListSatisfied"] is None
            assert rpc("debug_getBadBlocks") == []
            assert rpc(submit, child, *rest)["status"] == ("VALID" if known else "SYNCING")

        # A well-encoded but wrong list is a block validity failure.
        disjoint = group(address, storage, group(b"\x01\x03"), empty, empty, empty)
        wrong = with_list(group(disjoint))
        mismatch = rpc(submit, wrong, *rest)
        assert mismatch["status"] == "INVALID" and mismatch["latestValidHash"] == child["parentHash"]
        # The cached rejection cannot replace validation of the independent
        # blob hash list, even for an empty payload on Bogota.
        for method in (submit, f"engine_newPayloadWithWitnessV{version}"):
            bad = rpc(method, wrong, [ZERO], *rest[1:])
            assert bad["status"] == "INVALID" and bad["latestValidHash"] is None, bad
            assert "witness" not in bad
            if version == 6:
                assert bad["inclusionListSatisfied"] is None
        assert rpc(submit, wrong, *rest)["latestValidHash"] == child["parentHash"]
        assert len(rpc("debug_getBadBlocks")) == 1


def check_testing_envelopes(directory):
    from blobs import data
    from frame import rlp
    from inclusion import attrs, genesis

    invalid = "Invalid transaction params (missing or incorrect): Failed to decode transaction: "
    unsigned = "0x" + rlp([0, 2_000_000_000, 21000, data(TO), 0, b"", 27, 0, 0]).hex()
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(
            directory, genesis=genesis(), extra=["--testing"], keep_alive=True) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        for timestamp in ("0x1", "0xc"):  # Amsterdam and Bogota
            full = dict(attrs(1, []), timestamp=timestamp)
            del full["inclusionListTransactions"]
            missing = dict(full)
            del missing["slotNumber"], missing["targetGasLimit"]
            for method, prefix in (("testing_buildBlockV1", [head]), ("testing_commitBlockV1", [])):
                # Besu decodes the list before consulting optional builder fields.
                for raw in ("0x", "0xc1", "0x02c2", "0xc080"):
                    err = rpc(method, *prefix, missing, [RAW, raw], error=-32602)
                    assert err["message"] == invalid + "Invalid RLP in raw transaction hex"
                err = rpc(method, *prefix, missing, ["0xzz"], error=-32602)
                assert err["message"] == invalid + "Invalid raw transaction hex"
                # Valid envelopes still need a slot and a valid signature.
                rpc(method, *prefix, missing, [RAW], error=-32602)
                rpc(method, *prefix, full, [unsigned], error=-32000)
            block = rpc("testing_buildBlockV1", head, full, [RAW])["executionPayload"]
            assert block["transactions"] == [RAW]
            assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == head
        assert rpc("testing_commitBlockV1", full, [RAW]) == block["blockHash"]


def check_builder_limit(directory):
    initial = 30_000_000
    step = initial // 1024 - 1
    for target, expected in ((None, initial), (60_000_000, initial + step),
                             (5000, initial - step), (initial + 1, initial + 1),
                             (initial - 1, initial - 1)):
        extra = ["--builder-gas-limit", str(target)] if target else []
        work = directory / str(target)
        work.mkdir()
        with start(work, extra=extra, keep_alive=True) as rpc:
            head = rpc("eth_getBlockByNumber", "latest", False)
            assert int(head["gasLimit"], 16) == initial
            attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[])
            job = rpc("engine_forkchoiceUpdatedV3", fc(head["hash"]), attrs)
            block = rpc("engine_getPayloadV3", job["payloadId"])["executionPayload"]
            assert int(block["gasLimit"], 16) == expected
            assert block["baseFeePerGas"] == hex(875_000_000)
            assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
            parent = block["blockHash"]
            attrs["timestamp"] = "0x18"
            job = rpc("engine_forkchoiceUpdatedV3", fc(parent), attrs)
            child = rpc("engine_getPayloadV3", job["payloadId"])["executionPayload"]
            delta = expected // 1024 - 1
            limit = min(expected + delta, max(expected - delta, target or initial))
            assert int(child["gasLimit"], 16) == limit
            assert rpc("engine_newPayloadV3", child, [], ZERO)["status"] == "VALID"

    chain = directory / "empty.rlp"
    chain.touch()
    base = [sys.argv[1], "rpc-fixtures", Path(__file__).with_name("genesis.json"), chain]
    for value in ("", "0", "4999", "+5000", "5000x", "0x1388", "-1", str(2**63), str(2**64)):
        bad = subprocess.run([*base, "--builder-gas-limit", value], text=True,
                             input="", capture_output=True, timeout=5)
        assert bad.returncode and "--builder-gas-limit" in bad.stderr, bad
    repeat = subprocess.run([*base, "--builder-gas-limit", "5000", "--builder-gas-limit", "6000"],
                            text=True, input="", capture_output=True, timeout=5)
    assert repeat.returncode and "duplicate" in repeat.stderr


def check_concurrent_proposals(directory):
    fcu = "engine_forkchoiceUpdatedV3"
    with start(directory, genesis=extended_genesis()) as rpc, ThreadPoolExecutor(4) as workers:
        origin = rpc("eth_getBlockByNumber", "earliest", False)["hash"]

        def build(slot, parent=origin):
            attrs = dict(timestamp=hex(12 * slot), prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[])
            return rpc(fcu, fc(parent), attrs)["payloadId"]

        def get(pid):
            return rpc("engine_getPayloadV3", pid)["executionPayload"]

        unknown = "0x0102030405060708"
        for version in range(1, 7):
            method = f"engine_getPayloadV{version}"
            rpc(method, unknown, error=-38001)
            for args in [(), (None,), (1,), (unknown, None), (unknown[2:],), (unknown[:-2],),
                         (unknown + "00",), ("0x" + "gg" * 8,), ("0X" + unknown[2:],)]:
                rpc(method, *args, error=-32602)

        ids = list(workers.map(build, range(1, 6)))
        assert len(set(ids)) == len(ids)

        # Last-key-wins parsing would freeze ids[1] before the late offer.
        # The valid sibling must still freeze ids[0] independently.
        def request(i, method, args):
            return json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=args))

        ambiguous = [
            ("engine_getPayloadV3", [ids[1]]),
            ("engine_getPayloadBodiesByHashV2", [[origin]]),
            ("engine_getPayloadBodiesByRangeV1", ["0x1", "0x1"]),
            ("engine_getBlobsV1", [[ZERO]]),
            ("engine_hasBlobs", [[ZERO]]),
            ("engine_getInclusionListV1", []),
            ("engine_exchangeCapabilities", [[]]),
        ]
        batch = [request(i, method, args).replace('"params":', r'"p\u0061rams":[], "params":')
                 for i, (method, args) in enumerate(ambiguous)]
        batch.append(request(len(batch), "engine_getPayloadV3", [ids[0]]))
        replies = rpc.post("[" + ",".join(batch) + "]")
        assert [r["id"] for r in replies] == list(range(len(batch))), replies
        for reply in replies[:-1]:
            assert "result" not in reply and reply["error"]["code"] == -32602, reply["id"]
        first = get(ids[0])
        assert first == replies[-1]["result"]["executionPayload"]
        assert first["transactions"] == []
        assert get("0x" + ids[0][2:].upper()) == first
        rpc("eth_sendRawTransaction", RAW)
        time.sleep(0.8)  # Each active build gets a chance to pick up the late offer.
        # A retry keeps both frozen and still updating builds, even after pool changes.
        assert list(workers.map(build, range(1, 6))) == ids
        rows = list(workers.map(get, ids[:4] * 3))
        assert rows[:4] == rows[4:8] == rows[8:]
        assert rows[0] == first
        for i, row in enumerate(rows[1:4], start=2):
            assert row["transactions"] == [RAW] and row["timestamp"] == hex(12 * i)

        # The last active proposal still points at genesis. A pool change
        # after switching head must not publish another update on that parent.
        assert rpc("engine_newPayloadV3", first, [], ZERO)["status"] == "VALID"
        head = first["blockHash"]
        rpc(fcu, fc(head), None)
        marker = LOG_CALLS[1][1]
        rpc("eth_sendRawTransaction", marker)
        child = build(6, head)
        assert get(child)["transactions"] == [RAW, marker]
        time.sleep(0.2)
        assert get(ids[4])["transactions"] == [RAW]
        assert list(workers.map(get, ids[:4])) == rows[:4]
        # Eight newer builds retire all the previous IDs, including served ones.
        for slot in range(7, 15):
            build(slot, head)
        for pid in ids + [child]:
            rpc("engine_getPayloadV3", pid, error=-38001)
        retried = build(6, head)
        assert retried != child
        rpc("engine_getPayloadV3", child, error=-38001)
        # Each independent attribute participates in the build identity.
        base = dict(timestamp=hex(12 * 6), prevRandao=ZERO, suggestedFeeRecipient=TO,
                    parentBeaconBlockRoot=ZERO, withdrawals=[])
        changes = [dict(prevRandao=head), dict(suggestedFeeRecipient=SENDER),
                   dict(parentBeaconBlockRoot=head),
                   dict(withdrawals=[dict(index="0x0", validatorIndex="0x1", address=TO, amount="0x2")])]
        variants = [rpc(fcu, fc(head), dict(base, **row))["payloadId"] for row in changes]
        assert len(set([retried, *variants])) == 5
        for pid, row in zip(variants, changes):
            encoded = get(pid)
            assert encoded["parentHash"] == head
            # V3 supplies the parent beacon root separately on import.
            root = row.get("parentBeaconBlockRoot", ZERO)
            assert rpc("engine_newPayloadV3", encoded, [], root)["status"] == "VALID"
            assert encoded["feeRecipient"] == row.get("suggestedFeeRecipient", TO)
            assert encoded["prevRandao"] == row.get("prevRandao", ZERO)
            assert encoded["withdrawals"] == row.get("withdrawals", [])
        assert rpc(fcu, fc(head), base)["payloadId"] == retried


def check_engine_x(directory):
    with start(directory) as rpc:
        header = rpc("eth_getBlockByNumber", "earliest", False)
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        rpc("eth_sendRawTransaction", RAW)
        choice = rpc("engine_forkchoiceUpdatedV3", fc(header["hash"]), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        choice = rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), dict(attrs, timestamp="0x18"))
        child = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert rpc("engine_newPayloadV3", child, [], ZERO)["status"] == "VALID"

        from ancestor import change
        from blobs import data
        # A sibling with a genuine header hash but a wrong state root.
        # Its child is a sync announcement only, never a valid continuation.
        def alter(payload, index, key, value):
            raw = data(rpc("debug_getRawHeader", payload["blockHash"]))
            return change(rpc, (payload, raw), index, key, value)[0]

        bad = alter(block, 3, "stateRoot", ZERO)
        bad_child = alter(child, 0, "parentHash", bad["blockHash"])
    root = directory / "fixtures"
    (root / "pre_alloc").mkdir(parents=True)
    group = "0x0000000000000001"
    pre = json.loads(Path(__file__).with_name("genesis.json").read_text())["alloc"]
    genesis = dict(network="Cancun", groupHash=group, chainId="0x7a69", pre=pre, genesis=header)
    source = root / "pre_alloc" / (group + ".json")
    source.write_text(json.dumps(genesis))
    config = dict(chainid="0x7a69", blobSchedule={"Cancun": dict(target=3, max=6, baseFeeUpdateFraction=3338477)})
    # Both graphs must retain access to unchanged preallocation nodes even
    # when only one branch created the recipient and advanced the nonce.
    contract = "0x" + "09" * 20
    case = dict(network="Cancun", config=config, preHash=group, lastblockhash=block["blockHash"],
                engineNewPayloads=[dict(newPayloadVersion="3", params=[block, [], ZERO])],
                postStateDiff={SENDER: {"nonce": "0x1"}, contract: pre[contract]})
    unchanged = dict(case, lastblockhash=header["hash"], engineNewPayloads=[],
                     postStateDiff={SENDER: {"nonce": "0x0"}, TO: None, contract: pre[contract]})
    (root / "second.json").write_text(json.dumps({"unchanged": unchanged}))

    # An API-level parameter error and an INVALID payload both reject the
    # block. The RPC path must distinguish them and check the exact code.
    def check_rpc(data, code, message):
        single = directory / "basic.json"
        single.write_text(json.dumps({"engine": data}))
        proc = subprocess.run([sys.argv[1], "fixtures", "--engine-rpc", single],
                              capture_output=True, text=True, timeout=10)
        assert proc.returncode == code and message in proc.stdout + proc.stderr, proc

    malformed = dict(newPayloadVersion="3", params=[dict(block, gasUsed="0x00"), [], ZERO],
                     validationError="BlockException.INCORRECT_BLOCK_FORMAT", errorCode="-32602")
    invalid = dict(newPayloadVersion="3", params=[dict(block, blockHash=ZERO), [], ZERO],
                   validationError="BlockException.INVALID_BLOCK_HASH")
    sample = dict(network="Cancun", config=config, pre=pre, genesisBlockHeader=header,
                  engineNewPayloads=[malformed, invalid, *case["engineNewPayloads"]],
                  lastblockhash=block["blockHash"], postStateHash=block["stateRoot"])
    check_rpc(sample, 0, "1 passed, 0 failed, 0 skipped")
    malformed["errorCode"] = "-38005"
    check_rpc(sample, 1, "expected -38005")
    del malformed["errorCode"]
    check_rpc(sample, 1, "expected INVALID")
    malformed["errorCode"] = "-32602"
    invalid["errorCode"] = "-32602"
    check_rpc(sample, 1, "expected -32602")
    del invalid["errorCode"]
    check_rpc(dict(sample, postStateHash=ZERO), 1, "post-state root")
    check_rpc(dict(sample, lastblockhash=ZERO), 1, "last accepted payload hash")

    def announcement(payload):
        return dict(newPayloadVersion="3", forkchoiceUpdatedVersion="3", params=[payload, [], ZERO])

    def sync(targets, code, message, ancestor=bad, error="INVALID_STATE_ROOT"):
        branch = dict(announcement(ancestor), validationError=f"BlockException.{error}")
        graph = dict(case, engineNewPayloads=[branch, *case["engineNewPayloads"]], syncPayloads=targets)
        (root / "first.json").write_text(json.dumps({"siblings": graph}))
        proc = subprocess.run([sys.argv[1], "fixtures", "--engine-sync", "--jobs", "2", root],
                              capture_output=True, text=True, timeout=10)
        assert proc.returncode == code and message in proc.stdout + proc.stderr, proc

    for order in ((bad_child, child), (child, bad_child)):
        sync([announcement(x) for x in order], 0, "1 valid, 1 invalid, 0 unavailable, 1 RPC-only graphs")
    # The strict Engine pass rejects the mismatched hash. A peer cannot
    # reconstruct the committed ancestor, so the tip must remain SYNCING.
    sync([announcement(bad_child)], 0, "0 valid, 0 invalid, 1 unavailable, 1 RPC-only graphs",
         dict(block, blockHash=bad["blockHash"]), "INVALID_BLOCK_HASH")
    sync([announcement(bad_child)], 1, "payload hash mismatch",
         dict(block, blockHash=bad["blockHash"]))
    sync([announcement(dict(child, parentHash=ZERO))], 1, "missing peer ancestor")
    sync([announcement(dict(child, blockHash=ZERO))], 1, "sync target must wait for parent")
    sync([announcement(block)], 1, "invalid sync target")
    sync({}, 1, "expected sync target array")

    def run(code, message):
        (root / "first.json").write_text(json.dumps({"transfer": case}))
        for args in ([], ["--engine-rpc"], ["--engine-sync"]):
            proc = subprocess.run([sys.argv[1], "fixtures", "--jobs", "2", *args, root],
                                  capture_output=True, text=True, timeout=10)
            assert proc.returncode == code and message in proc.stdout + proc.stderr, proc

    run(0, "2 passed, 0 failed, 0 skipped")
    case["postStateDiff"][contract] = {"storage": {"0x0": "0x2b"}}
    run(1, "post-state storage")
    case["postStateDiff"][contract] = pre[contract]
    case["postStateDiff"][SENDER]["nonce"] = "0x2"
    run(1, "post-state nonce")
    case["preHash"] = "0x0000000000000002"
    run(1, "pre_alloc")
    genesis["genesis"]["stateRoot"] = ZERO
    source.write_text(json.dumps(genesis))
    run(2, "allocation root")


def check_sync_timeouts(directory):
    default, maximum = "--rpc-txsync-default-ms", "--rpc-txsync-max-ms"
    command = [sys.argv[1], "serve", "--genesis", str(Path(__file__).with_name("genesis.json")),
               "--data", str(directory), "--port", "0"]
    for options in ((default, "0"), (maximum, "-1"), (maximum, "4294967296"),
                    (default, "20ms"), (default, "1", default, "2"),
                    (maximum, "10", default, "11")):
        result = subprocess.run([*command, *options], capture_output=True, text=True, timeout=5)
        assert result.returncode and "transaction sync timeout" in result.stderr, result
        assert not (directory / "jwt.hex").exists()

    # Draft EIP-7966 uses the configured default even for an above-cap request.
    # The multi-second case catches clamping without relying on millisecond precision.
    cases = [((), 150, 35), ((0,), 150, 35), (("1",), 150, 35),
             ((150,), 150, 150), ((9500,), 8000, 35)]
    for i, (params, cap, minimum) in enumerate(cases):
        with start(directory / str(i), extra=(maximum, str(cap), default, "35")) as rpc:
            before = time.monotonic()
            tx = rpc("eth_sendRawTransactionSync", RAW, *params, error=4)["data"]
            elapsed = time.monotonic() - before
            assert elapsed >= minimum / 1000, (params, elapsed)
            if params == (9500,):
                assert elapsed < 5, elapsed
            assert rpc("eth_getRawTransactionByHash", tx) == RAW


def check_sync_receipt(directory):
    # Signed by the development account with Geth for chain 31337.
    one = (
        "0xf8680184773594008252089400000000000000000000000000000000000000428301e2408082f4f5a0ca3404501e56"
        "d9379500af12338a8eb6a5c53a27983a3be531d43225927a063ba075015467ed9c7009afce96e6374d19a0112fe649ed"
        "e4ccc0a535a5bd4c5c12f6")
    two = (
        "0xf8680284773594008252089400000000000000000000000000000000000000428301e2408082f4f6a01cc49ee28830"
        "fa4f3c1675959b00848851f629404b77781e394208f8abee5f5ca029fd6571608ff88533d76ac5caf21e7a1faa98b066"
        "aeb25930b5bfe42472132a")
    method = "eth_sendRawTransactionSync"
    with start(directory) as rpc, ThreadPoolExecutor(max_workers=1) as pool:
        first = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        # The signed bytes would be admissible if the RPC decoder silently
        # accepted fixture-style hex. Neither method may enqueue them.
        for submit in ("eth_sendRawTransaction", method):
            for malformed in (RAW[2:], "0x" + RAW[3:], RAW[:-1] + "g", None):
                rpc(submit, malformed, error=-32602)
            assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x0"}
        assert rpc(method, one, 50, error=6)["data"] == "0x0"
        assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x0"}
        waiting = pool.submit(rpc, method, RAW, 5000)
        end = time.monotonic() + 3
        while rpc("txpool_status")["pending"] != "0x1":
            assert time.monotonic() < end
            time.sleep(0.01)
        # Saturating the wait slot must leave forkchoice available.
        rpc(method, one, 50, error=-32005)
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(first), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        assert not waiting.done()
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        receipt = waiting.result(timeout=3)
        assert receipt == rpc("eth_getTransactionReceipt", receipt["transactionHash"])
        assert receipt["blockHash"] == block["blockHash"]
        assert rpc(method, two, 50, error=6)["data"] == "0x1"
        assert rpc("txpool_status")["queued"] == "0x0"
        for raw in (one, two):
            tx = rpc(method, raw, 20, error=4)["data"]
            assert rpc("eth_getRawTransactionByHash", tx) == raw
        assert rpc("txpool_status") == {"pending": "0x2", "queued": "0x0"}


def check(directory):
    with start(directory) as rpc:
        rpc("eth_chainId", age=120)
        rpc("eth_chainId", forged=True)
        assert rpc("eth_chainId") == "0x7a69"
        client = dict(code="TT", name="test", version="0", commit="0x00000000")
        version, = rpc("engine_getClientVersionV1", client)
        assert version["code"] == "EC" and version["name"] == "eth-c++"
        assert version["commit"].startswith("0x") and len(bytes.fromhex(version["commit"][2:])) == 4
        if "ETHCPP_TEST_COMMIT" in os.environ:
            assert version["commit"] == os.environ["ETHCPP_TEST_COMMIT"], version
        assert version["version"] in rpc("web3_clientVersion")
        method = "engine_getClientVersionV1"
        # The code registry is open. Match the Engine DATA width even for
        # clients whose code is not yet reserved.
        for code in ("LH", "lh", "qZ"):
            other = dict(client, code=code, commit="0xABcd1234", extra=True)
            assert rpc(method, other) == [version]
        for key in client:
            rpc(method, {k: v for k, v in client.items() if k != key}, error=-32602)
            for value in (None, 1, [], {}):
                rpc(method, dict(client, **{key: value}), error=-32602)
        for code in ("", "L", "LHX", "L1", "L ", "\u00e9", "0x"):
            rpc(method, dict(client, code=code), error=-32602)
        for commit in ("abcd1234", "0x", "0xabcd12", "0xabcd123", "0xabcd12345",
                       "0xabcd123456", "0Xabcd1234", "0x0xabcd12", "0xabcd12zz"):
            rpc(method, dict(client, commit=commit), error=-32602)
        body = json.dumps(dict(jsonrpc="2.0", method=method, params=[client], id=1))
        bad = body.replace('"code":', r'"co\u0064e":null,"code":')
        replies = rpc.post("[" + bad + "," + body + "]")
        assert replies[0]["error"]["code"] == -32602 and replies[1]["result"] == [version]
        exchange = "engine_exchangeCapabilities"
        capabilities = rpc(exchange, [])
        assert "engine_getClientVersionV1" in capabilities and exchange not in capabilities
        assert rpc(exchange, ["engine_unknownV42"]) == capabilities
        assert {name for name in capabilities if name.startswith("engine_executeStateless")} == {
            f"engine_executeStatelessPayloadV{i}" for i in range(1, 6)}
        rpc("engine_executeStatelessPayloadV6", error=-32601)
        assert {name for name in capabilities if name.startswith("engine_forkchoiceUpdatedWithWitness")} == {
            f"engine_forkchoiceUpdatedWithWitnessV{i}" for i in range(1, 5)}
        rpc("engine_forkchoiceUpdatedWithWitnessV5", error=-32601)
        for args in [(), (None,), ("engine_newPayloadV1",), ([], []), (["engine_newPayloadV1", 1],)]:
            rpc(exchange, *args, error=-32602)
        reader = "0x" + "09" * 20
        reject = "0x" + "0a" * 20
        assert rpc("eth_call", {"to": reader}, "latest") == "0x" + "00" * 31 + "2a"
        gas = rpc("eth_estimateGas", {"to": reader})
        assert int(gas, 16) > 21000
        assert rpc("eth_call", {"to": reader, "gas": gas}) == "0x" + "00" * 31 + "2a"
        rpc("eth_call", {"to": reader, "gas": hex(int(gas, 16) - 1)}, error=-32000)
        rpc("eth_call", {"to": reject}, error=3)
        assert rpc("eth_getStorageAt", reject, "0x0", "latest") == ZERO
        proof = rpc("eth_getProof", reader, [ZERO, "0x" + "00" * 31 + "01"], "latest")
        assert proof["address"] == reader and proof["accountProof"]
        assert [row["value"] for row in proof["storageProof"]] == ["0x2a", "0x0"]
        assert all(row["proof"] for row in proof["storageProof"])
        if len(sys.argv) == 3:
            # Geth verifies membership and non-membership against the block's state root.
            empty = rpc("eth_getProof", TO, ["0x0"], "latest")
            root = rpc("eth_getBlockByNumber", "latest", False)["stateRoot"]

            def verify():
                bundle = json.dumps(dict(stateRoot=root, proofs=[proof, empty]))
                return subprocess.run([sys.argv[2]], input=bundle, capture_output=True, text=True, timeout=10)

            verified = verify()
            assert verified.returncode == 0, verified.stderr
            proof["storageProof"][0]["value"] = "0x2b"
            assert verify().returncode == 1
        assert rpc("eth_estimateGas", {"from": SENDER, "to": TO, "value": "0x1"}) == "0x5208"
        genesis = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        assert rpc("engine_forkchoiceUpdatedV3", fc("0x" + "aa" * 32), None)["payloadStatus"]["status"] == "SYNCING"
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient="0x" + "11" * 20,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])

        def build():
            choice = rpc("engine_forkchoiceUpdatedV3", fc(genesis), attrs)
            proposal = rpc("engine_getPayloadV3", choice["payloadId"])
            block = proposal["executionPayload"]
            assert rpc("engine_newPayloadV3", dict(block, stateRoot=ZERO), [], ZERO)["status"] == "INVALID"
            assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
            assert rpc("engine_newPayloadV3", block, [ZERO], ZERO)["status"] == "INVALID"
            return block

        original = attrs.copy()
        attrs.update(timestamp="0xd", withdrawals=[dict(index="0x0", validatorIndex="0x1", address=TO, amount="0x2")])
        b = build()
        assert b["transactions"] == []
        second = b["blockHash"]
        attrs = original
        tx = rpc("eth_sendRawTransaction", RAW)
        assert rpc("eth_getTransactionByHash", tx)["blockHash"] is None
        assert rpc("eth_getRawTransactionByHash", tx) == RAW
        a = build()
        assert a["transactions"] == [RAW] and a["gasUsed"] == "0x5208", a
        assert rpc("eth_blockNumber") == "0x0"
        first = a["blockHash"]
        assert rpc("engine_forkchoiceUpdatedV3", fc(first), None)["payloadStatus"]["status"] == "VALID"
        body = {"transactions": [RAW], "withdrawals": []}
        assert rpc("engine_getPayloadBodiesByHashV1", [ZERO, first]) == [None, body]
        assert rpc("engine_getPayloadBodiesByRangeV2", "0x1", "0x2") == [dict(body, blockAccessList=None)]
        rpc("engine_getPayloadBodiesByRangeV1", "0x0", "0x1", error=-32602)
        # Hive's parallel body queries include both endpoints of a 32-block
        # interval. Preserve order and nulls under overlapping range reads.
        def bodies(i):
            if i % 2:
                assert rpc("engine_getPayloadBodiesByHashV1", [first] * 32 + [ZERO]) == [body] * 32 + [None]
            else:
                assert rpc("engine_getPayloadBodiesByRangeV1", "0x1", "0x20") == [body]

        with ThreadPoolExecutor(max_workers=8) as workers:
            list(workers.map(bodies, range(32)))
        assert rpc("engine_getPayloadBodiesByHashV2", [ZERO] * 64) == [None] * 64
        # Ethrex and eth-rattle both accept 1024 bodies. Crossing the old
        # 64-entry boundary must not lose duplicates, nulls or the tip cutoff.
        for version in (1, 2):
            hashes = f"engine_getPayloadBodiesByHashV{version}"
            span = f"engine_getPayloadBodiesByRangeV{version}"
            expected = body if version == 1 else dict(body, blockAccessList=None)
            for count in (65, 1024):
                ids = [first if i % 3 == 0 else ZERO for i in range(count)]
                assert rpc(hashes, ids) == [expected if h == first else None for h in ids]
                assert rpc(span, "0x1", hex(count)) == [expected]
                assert rpc(span, "0xffffffffffffffff", hex(count)) == []
            rpc(hashes, [first] * 1023 + [first[2:]], error=-32602)
            rpc(hashes, [ZERO] * 1025, error=-38004)
            rpc(span, "0x1", "0x401", error=-38004)
        assert rpc("eth_getBlockByHash", first, False)["transactions"] == [tx]
        # Export state from SQLite and re-execute without the database. The
        # two-file run also checks that an incomplete witness cannot leak state.
        witness = rpc("debug_executionWitness", first)
        raw = rpc("debug_getRawBlock", first)
        good = Path(directory) / "complete.json"
        bad = Path(directory) / "incomplete.json"
        good.write_text(json.dumps(dict(block=raw, witness=witness)))
        bad.write_text(json.dumps(dict(block=raw, witness=dict(witness, state=[]))))
        cmd = [sys.argv[1], "replay", "--genesis", str(Path(__file__).with_name("genesis.json")), "--jobs", "2"]
        replay = subprocess.run(cmd + [str(bad), str(good)], capture_output=True, text=True, timeout=15)
        assert replay.returncode == 1 and first in replay.stdout and "1 passed, 0 invalid, 1 unchecked" in replay.stderr, replay
        # Reuse the same parser across plain and compressed inputs. Neither
        # duplicate nodes nor a preceding good file may fill missing state.
        repeated = Path(directory) / "repeated.json.gz"
        duplicate = dict(witness, state=witness["state"] * 2, codes=witness["codes"] * 2)
        repeated.write_bytes(gzip.compress(json.dumps(dict(block=raw, witness=duplicate)).encode()))
        # Exercise both sides of the direct hex decoder's size threshold.
        # A second state field outside witness must not supply missing nodes.
        compact = json.dumps(dict(block=raw, witness=duplicate), separators=(",", ":"))
        missing = dict(witness, state=[])
        decoy = json.dumps(dict(block=raw, state=witness["state"], witness=missing),
                           separators=(",", ":"))
        assert '"state":["' in compact
        for index, (text, valid) in enumerate((
            (compact, True),
            (compact.replace('"state":', '"st\\u0061te":', 1), True),
            (compact.replace('"state":[', '"state":["0\\u007800",', 1), True),
            (compact.replace('"state":[', '"state":["0x00",,', 1), False),
            (compact.replace('"state":[', '"state":["0xzz",', 1), False),
            (compact.replace('"state":[', '"state":[true,', 1), False),
            (compact + "x", False),
            (decoy, False),
        )):
            candidate = Path(directory) / "large.json"
            candidate.write_text(text.ljust(1 << 20))
            result = subprocess.run(cmd[:-1] + ["1", str(candidate), str(good)],
                                    capture_output=True, text=True, timeout=15)
            assert result.returncode == (0 if valid else 1), (index, result)
            assert result.stdout.count(first) == 1 + int(valid), (index, result)
        for length in ((1 << 20) - 1, (1 << 20) + 1):
            candidate.write_text(compact.ljust(length))
            result = subprocess.run(cmd[:-1] + ["1", str(candidate)], capture_output=True,
                                    text=True, timeout=15)
            assert result.returncode == 0 and first in result.stdout, result
        # Grow the reader buffer, then reuse it for the shorter prefix.
        # A stale trailing byte must neither spoil the prefix nor survive
        # a compressed input or a failed open. Cover prefetch and batch too.
        prefix = Path(directory) / "prefix.json"
        prefix.write_text(compact.ljust(1 << 20))
        candidate.write_bytes(prefix.read_bytes() + b"x")
        absent = Path(directory) / "absent.json"
        for flags in (["--jobs", "1"], ["--jobs", "2"], ["--batch", "--jobs", "2"]):
            paths = [good, prefix, candidate, prefix, repeated, absent, prefix]
            result = subprocess.run(cmd[:-2] + flags + list(map(str, paths)),
                                    capture_output=True, text=True, timeout=15)
            assert result.returncode == 1 and result.stdout.count(first) == 5, result
            assert "5 passed, 0 invalid, 2 unchecked" in result.stderr, result
            for path in (candidate, absent):
                assert f"{path} unchecked:" in result.stderr, result
            files = [str(path) for path in (good, repeated, bad, good)]
            result = subprocess.run(cmd[:-2] + flags + files, capture_output=True, text=True, timeout=15)
            assert result.returncode == 1 and result.stdout.count(first) == 3, result
            assert "3 passed, 0 invalid, 1 unchecked" in result.stderr, result
        receipt = rpc("eth_getTransactionReceipt", tx)
        assert receipt["status"] == "0x1" and receipt["gasUsed"] == "0x5208" and receipt["from"] == SENDER
        assert receipt["transactionHash"] == tx and receipt["blockHash"] == first
        assert rpc("eth_getBlockReceipts", "latest") == [receipt]
        history = rpc("eth_feeHistory", "0x5", "latest", [0, 25.5, 100])
        assert history["oldestBlock"] == "0x0"
        assert history["baseFeePerGas"] == [hex(10**9), hex(875000000), rpc("eth_baseFee")]
        assert history["gasUsedRatio"] == [0, 21000 / 30000000]
        assert history["baseFeePerBlobGas"] == ["0x1", "0x1", rpc("eth_blobBaseFee")]
        assert history["blobGasUsedRatio"] == [0, 0]
        assert history["reward"] == [["0x0"] * 3, [hex(1125000000)] * 3]
        assert rpc("eth_maxPriorityFeePerGas") == hex(1125000000)
        assert int(rpc("eth_gasPrice"), 16) == int(rpc("eth_baseFee"), 16) + 1125000000
        assert "reward" not in rpc("eth_feeHistory", "0x1", "latest", [])
        for bad in ([101], [-1], [50, 49], ["1"], [0, 0]):
            rpc("eth_feeHistory", "0x1", "latest", bad, error=-32602)
        assert rpc("eth_getBlockByNumber", "latest", True)["transactions"] == [rpc("eth_getTransactionByHash", tx)]
        assert rpc("eth_getLogs", {"fromBlock": "earliest"}) == []
        assert rpc("eth_getBalance", TO, "latest") == hex(123456)
        assert rpc("eth_getBalance", TO, {"blockNumber": "0x1"}) == hex(123456)
        rpc("eth_getBalance", TO, {"blockNumber": "0x1", "blockHash": first}, error=-32602)
        assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x1"
        assert rpc("eth_getBalance", TO, "earliest") == "0x0"
        rpc("engine_forkchoiceUpdatedV3", fc(second, first), None, error=-38002)
        rpc("engine_forkchoiceUpdatedV3", fc(second, second), None)
        rpc("engine_forkchoiceUpdatedV3", fc(first), None, error=-38006)
        stale = rpc("engine_forkchoiceUpdatedV3", fc(genesis), attrs)
        assert stale["payloadStatus"]["status"] == "VALID" and stale["payloadId"] is None
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == second
        assert rpc("eth_getTransactionReceipt", tx) is None
        assert rpc("eth_getTransactionByHash", tx)["blockHash"] is None
        assert rpc("eth_getBalance", TO, "finalized") == hex(2_000_000_000)
    with start(directory) as rpc:
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == second
        assert rpc("eth_getBalance", TO, {"blockHash": first}) == hex(123456)
        assert rpc("eth_getBalance", TO, "latest") == hex(2_000_000_000)
        assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x0"


def check_logs(folder, writer=None, reader=None):
    with start(folder, writer, extended_genesis(), keep_alive=True) as rpc:
        genesis = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        ids = [rpc("eth_sendRawTransaction", raw) for _, raw in LOG_CALLS]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient="0x" + "11" * 20,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(genesis), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert block["transactions"] == [raw for _, raw in LOG_CALLS]
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        block_hash = block["blockHash"]
        rpc("engine_forkchoiceUpdatedV3", fc(block_hash), None)
    with start(folder, reader, extended_genesis(), keep_alive=True) as rpc:
        receipts = rpc("eth_getBlockReceipts", "latest")
        assert len(receipts) == 2
        full = rpc("eth_getBlockByHash", block_hash, True)
        assert [tx["from"] for tx in full["transactions"]] == [addr for addr, _ in LOG_CALLS]
        for i, tid in enumerate(ids):
            assert rpc("eth_getTransactionReceipt", tid) == receipts[i]
            assert rpc("eth_getTransactionByHash", tid) == full["transactions"][i]
            assert receipts[i]["from"] == LOG_CALLS[i][0]
            assert rpc("eth_getRawTransactionByHash", tid) == LOG_CALLS[i][1]
            for mode, arg in (("Hash", block_hash), ("Number", "latest")):
                assert rpc("eth_getBlockTransactionCountBy" + mode, arg) == "0x2"
                suffix = "ByBlock" + mode + "AndIndex"
                assert rpc("eth_getTransaction" + suffix, arg, hex(i)) == full["transactions"][i]
                assert rpc("eth_getRawTransaction" + suffix, arg, hex(i)) == LOG_CALLS[i][1]
                assert rpc("eth_getTransaction" + suffix, arg, "0x2") is None
        # Jump backwards and forwards in the same receipt list. Cumulative
        # gas and log indices belong to the entire prefix before each item.
        for i in (1, 0, 1, 1, 0):
            assert rpc("eth_getTransactionReceipt", ids[i]) == receipts[i]
        assert rpc("eth_getBlockTransactionCountByHash", ZERO) is None
        assert rpc("eth_getRawTransactionByHash", ZERO) is None
        assert [int(r["gasUsed"], 16) for r in receipts] == [22517, 22517]
        events = rpc("eth_getLogs", {"address": LOG_CONTRACT, "fromBlock": "earliest"})
        assert events == receipts[0]["logs"] + receipts[1]["logs"]
        assert [row["logIndex"] for row in events] == ["0x0", "0x1", "0x2", "0x3"]
        second = "0x" + "00" * 12 + LOG_CALLS[1][0][2:]
        two = "0x" + "00" * 31 + "02"
        assert rpc("eth_getLogs", {"blockHash": block_hash, "topics": [second]}) == [events[2]]
        assert rpc("eth_getLogs", {"topics": [[ZERO, two]], "address": [TO, LOG_CONTRACT]}) == events[1::2]
        assert rpc("eth_getLogs", {"topics": [None]}) == events
        assert rpc("eth_getLogs", {"topics": [second, two]}) == []
        assert rpc("eth_getLogs", {"topics": [ZERO]}) == []
        assert rpc("eth_getLogs", {"address": TO}) == []
        rpc("eth_getLogs", {"topics": ["0x12"]}, error=-32602)
        assert rpc("eth_call", {"to": HASH_CONTRACT, "input": ZERO}, "latest") == genesis


def check_stateless_history(rpc, block):
    from blobs import data, encode, group

    # Deliberately replay against a node which also has all of this state
    # locally. Removing any required witness component must still fail.
    method = "engine_executeStatelessPayloadV3"
    witness = rpc("debug_executionWitnessByBlockHash", block["blockHash"])
    headers = [data(h) for h in witness["headers"]]
    assert len(headers) == 3 and witness["codes"] and witness["state"]

    def packet(h=headers, codes=witness["codes"], state=witness["state"]):
        def strings(items):
            return group(*(encode(data(x)) for x in items))
        return "0x" + group(group(*h), strings(codes), strings(state), group()).hex()

    before = rpc("debug_getBadBlocks")
    blank = dict(block, stateRoot=ZERO, receiptsRoot=ZERO)
    complete = packet()
    for bad in (packet(h=[]), packet(h=headers[1:]), packet(h=headers[::2]),
                packet(h=headers[:-1]), packet(h=headers + headers), packet(h=headers * 86),
                packet(codes=[]),
                packet(state=[]), complete + "00", "0xc0", "0x", "0xc4c0c0c080"):
        stateless_invalid(rpc(method, blank, [], ZERO, bad))
    for changes in (dict(gasUsed="0x0"), dict(parentHash=ZERO), dict(transactions=["0xff"]),
                    dict(logsBloom="0x" + "ff" * 256)):
        stateless_invalid(rpc(method, dict(blank, **changes), [], ZERO, complete))
    stateless_invalid(rpc(method, blank, [ZERO], ZERO, complete))
    for rest in ((), (None,), ("0x1",), (complete, complete)):
        rpc(method, blank, [], ZERO, *rest, error=-32602)
    rpc(method, dict(blank, stateRoot="0x1234"), [], ZERO, complete, error=-32602)
    for valid in (complete, packet(h=headers[::-1])):
        assert rpc(method, blank, [], ZERO, valid) == stateless_result(block)
    assert rpc("debug_getBadBlocks") == before


def check_history(folder):
    with start(folder, genesis=extended_genesis(), keep_alive=True) as rpc:
        payloads = {}
        genesis = rpc("eth_getBlockByNumber", "earliest", False)["hash"]

        def extend(parent, timestamp):
            attrs = dict(timestamp=hex(timestamp), prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[])
            choice = rpc("engine_forkchoiceUpdatedV3", fc(parent), attrs)
            block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
            assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
            payloads[block["blockHash"]] = block
            return block["blockHash"]

        branches = []
        for offset in (0, 1):
            chain = [genesis]
            for i in range(1, 4):
                chain.append(extend(chain[-1], 12 * i + offset))
            branches.append(chain)
        assert branches[0][1] != branches[1][1]
        tx = rpc("eth_sendRawTransaction", HASH_CALL)
        for branch in branches:
            branch.append(extend(branch[-1], 48))
            rpc("engine_forkchoiceUpdatedV3", fc(branch[-1]), None)
            receipt = rpc("eth_getTransactionReceipt", tx)
            assert receipt["blockHash"] == branch[-1] and receipt["status"] == "0x1"
            # Ethrex's range follows the chosen tip. The transaction in
            # block 4 reads BLOCKHASH(1), before the parent of block 3.
            method = "debug_executionWitness"
            assert rpc(method, "0x4", "latest") == rpc(method, "0x4")
            witness = rpc(method, "0x3", "latest")
            assert witness["headers"] == [rpc("debug_getRawHeader", h) for h in branch[1:4]]
            assert not witness["keys"] and witness["codes"] and witness["state"]
            for key in ("codes", "state"):
                assert witness[key] == sorted(set(witness[key]))
            assert rpc(method, "0x3", "0x4") == witness
            entire = rpc(method, "0x1", "latest")
            assert entire["headers"] == [rpc("debug_getRawHeader", h) for h in branch[:4]]
            assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == branch[-1]
        # Check the inclusive cap before looking up an absent end block,
        # matching Ethrex's witness_ranges_over_the_limit_are_rejected_before_reading_blocks.
        err = rpc(method, "0x0", "0x20", error=-32602)
        assert err["message"] == "query exceeds max block range 32"
        rpc(method, "0x0", "0x1f", error=-32603)
        for args in [(), ("0x1", "0x2", "0x3"), ("0x3", "0x2"), ("0x0", "latest"),
                     ("0x1", None), ("0x01", "latest"), (genesis, "latest"), ("0x1", genesis),
                     ("0x1", {"blockNumber": "0x3"})]:
            rpc(method, *args, error=-32602)
        rpc("debug_executionWitnessByBlockHash", genesis, genesis, error=-32602)
        # The first branch is now noncanonical. Parent walks must follow its own hashes.
        for branch in branches:
            call = {"to": HASH_CONTRACT, "input": f"0x{1:064x}"}
            assert rpc("eth_call", call, {"blockHash": branch[-1]}) == branch[1]
            plain = rpc("debug_executionWitness", branch[3])
            assert [h["hash"] for h in plain["headers"]] == [branch[2]]
            witness = rpc("debug_executionWitness", branch[-1])
            assert [h["hash"] for h in witness["headers"]] == branch[1:4]
            check_stateless_history(rpc, payloads[branch[-1]])
            raw = rpc("debug_getRawBlock", branch[-1])
            path = folder / "history.json"
            path.write_text(json.dumps(dict(block=raw, witness=witness)))
            cmd = [sys.argv[1], "replay", "--genesis", str(folder / "test-genesis.json"), str(path)]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            assert result.returncode == 0 and branch[-1] in result.stdout, result
            del witness["headers"][0]
            path.write_text(json.dumps(dict(block=raw, witness=witness)))
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            assert result.returncode == 1 and "1 unchecked" in result.stderr, result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check_database_pages(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_wal_sync(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_receipt_fork(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_request_contracts(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_transition_configuration(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_terminal_genesis(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_checkpoints(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_pending_forkchoice(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_verified_reads(Path(folder))
    for with_witness in (False, True):
        with tempfile.TemporaryDirectory() as folder:
            check_payload_writes(Path(folder), with_witness)
    with tempfile.TemporaryDirectory() as folder:
        check_engine_transitions(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_stateless_bogota(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_witness_refresh(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_attribute_versions(Path(folder))
    for version in (3, 4, 5):
        with tempfile.TemporaryDirectory() as folder:
            check_last_timestamp(Path(folder), version)
    with tempfile.TemporaryDirectory() as folder:
        check_forkchoice_envelope(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_payload_envelope(Path(folder))
    for version in (5, 6):
        with tempfile.TemporaryDirectory() as folder:
            check_deferred_access_lists(Path(folder), version)
    with tempfile.TemporaryDirectory() as folder:
        check_builder_limit(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_testing_envelopes(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_concurrent_proposals(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_logs(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_sync_receipt(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_sync_timeouts(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_engine_x(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_history(Path(folder))
