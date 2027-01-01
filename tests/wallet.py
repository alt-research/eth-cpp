"""Offline development signer tests. Only public dev keys 1 and 2 are used."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from engine import LOG_CALLS, RAW, SENDER, TO, ZERO, extended_genesis, fc, start

# Key 1 is public and matches the funded sender in tests/genesis.json.
PREFIX = "eth-cpp-dev-wallet-v1:"
DEV_FILE = PREFIX + format(1, "064x") + "\n"
# Geth 3c308e7c515e72f6494fba4326a60fa1e440f7c5. Generated offline with
# accounts.TextHash + crypto.Sign, and types.SignTx with NewPragueSigner(31337).
MESSAGES = {
    "0x": "0x0ac02a3eb3039b7a3ebb6a35f1e0dd31a4ed51781205a2c193354752a25edad5"
          "0593868baf38c519b78bdc61a23c3f55e058c29f8b83d79ae48cc47d931afaed1b",
    "0x68656c6c6f20776f726c64":
        "0xb2f2fc7c6a8cba85f3467fbd736a26661b81912ce0734edc6dbdc5fa08f1fc93"
        "4b5844407e3c35ed0f2735b4ccb5660b3452f3738be82fa4ace9873220c43e151c",
    "0x0001ff01": "0xa00cfdfc4d842158ab0b2f1574718f6c668de1991d242eeea0f167657e666446"
                  "334e4371e33cbcb53bebd6a53c5332a3b7e8d9bd5b0418901ad416f6e8e2d2ae1c",
}
# Delegation authorization signed with public development key 2 via types.SignSetCode.
AUTH = dict(chainId="0x7a69", address=TO, nonce="0x0", yParity="0x0",
            r="0xc171436ad84d7c0c4b67e3676063dfff0845197ef425fa78f10c11d9d26bdfd0",
            s="0x45fcbc66ac86c848874085c4a7df18d0f6194387f1646cf4e1ef781e5f36e7ce")
LEGACY = {"from": SENDER, "to": TO, "value": "0x1e240", "nonce": "0x0",
          "gasPrice": "0x77359400", "gas": "0x5208"}
DYNAMIC = {"from": SENDER, "to": TO, "value": "0x1e240", "gas": "0xc350",
           "maxPriorityFeePerGas": "0x1", "maxFeePerGas": "0x77359400"}
VECTORS = [
    (LEGACY, 0, "0x6b3eb959149269df5f7bf5b5fdcc58ecde7b493038ed65daa4821909c4596574"),
    (dict(LEGACY, nonce="0x1", gas="0xc350", accessList=[dict(address=TO, storageKeys=[ZERO])]),
     1, "0x0a20dabf9b2358f45e16876cad185c7b1ef54576348a467f62b7e4a005cd2811"),
    (dict(DYNAMIC, nonce="0x2", data="0xabcd"),
     2, "0x81f26658fd7aa6f11891b0f58d564a91b3ae24185f3c65bdf24b8ec3f779dff3"),
    (dict(DYNAMIC, nonce="0x3", maxFeePerBlobGas="0x2a", blobVersionedHashes=["0x01" + "00" * 31]),
     3, "0x4c70533096c95b6006de3fb73d07d42435966e2b851b94b8050672ddee834221"),
    (dict(DYNAMIC, nonce="0x3", gas="0x186a0", authorizationList=[AUTH]),
     4, "0x0fcbfc2009da0a0e96891e941e9599d16c51c32a6d20f831e17c6a2a2f09a578"),
    (dict(DYNAMIC, nonce="0x4", value="0x0", gas="0x186a0", to=None, input="0x60006000f3"),
     2, "0x6081239949b6a98a4ea1763596001df9e47c2e0f061879c595854eea95e864ad"),
]


def bad_files(directory):
    path = directory / "dev.wallet"
    genesis = Path(__file__).with_name("genesis.json")

    def rejected():
        cmd = [sys.argv[1], "serve", "--genesis", genesis, "--data", directory / "invalid",
               "--port", "0", "--wallet-key", path]
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=5)
        assert result.returncode != 0 and "wallet" in result.stderr and "listening" not in result.stdout
        assert PREFIX not in result.stderr and format(1, "064x") not in result.stderr

    rejected()
    assert not path.exists()
    for text in (DEV_FILE, "0x" + format(1, "064x"), DEV_FILE + "x",
                 PREFIX + "g" * 64, PREFIX + "0" * 64, PREFIX + "f" * 64):
        path.write_text(text)
        path.chmod(0o644 if text == DEV_FILE else 0o600)
        rejected()
    path.write_text(DEV_FILE)
    real = directory / "real-file"
    path.rename(real)
    path.symlink_to(real)
    rejected()
    path.unlink()
    os.link(real, path)
    rejected()
    real.unlink()
    assert path.read_text() == DEV_FILE
    path.chmod(0o400)
    return path


def public_api(port):
    calls = [("eth_accounts", []), ("eth_sign", [SENDER, "0x"]),
             ("eth_signTransaction", [LEGACY]), ("eth_sendTransaction", [LEGACY])]
    batch = [dict(jsonrpc="2.0", id=i, method=m, params=p) for i, (m, p) in enumerate(calls)]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/", body=json.dumps(batch), headers={"Content-Type": "application/json"})
    response = conn.getresponse()
    rows = json.loads(response.read())
    conn.close()
    assert response.status == 200 and len(rows) == 4
    assert rows[0]["result"] == []
    assert [row["error"]["code"] for row in rows[1:]] == [-32601] * 3


def invalid_requests(rpc):
    rpc("eth_sign", TO, "0x", error=-32000)
    rpc("eth_sign", SENDER, "0x", forged=True)
    for args in ([SENDER], [SENDER, "0x0"], [SENDER, "abcd"], [SENDER, "0xgg"], [SENDER, None]):
        rpc("eth_sign", *args, error=-32602)
    for field in ("nonce", "gas", "gasPrice"):
        rpc("eth_signTransaction", {k: v for k, v in LEGACY.items() if k != field}, error=-32602)
    for name in ("eth_signTransaction", "eth_sendTransaction"):
        rpc(name, dict(LEGACY, **{"from": TO}), error=-32000)
        for invalid in [
            dict(LEGACY, chainId="0x1"), dict(LEGACY, type="0x6"), dict(LEGACY, type="0x2"),
            dict(LEGACY, gas="21000"), dict(LEGACY, gasPrice="0x01"), dict(LEGACY, v="0x1"),
            dict(LEGACY, nonce="0xffffffffffffffff"), dict(LEGACY, data="0x00", input="0xab"),
            dict(LEGACY, accessList=[dict(address=TO, storageKeys=[], extra=True)]),
            dict(DYNAMIC, nonce="0x0", blobs=[]), dict(DYNAMIC, nonce="0x0", frames=[]),
            dict(DYNAMIC, nonce="0x0", authorizationList=[dict(AUTH, yParity="0x2")]),
            dict(DYNAMIC, nonce="0x0", authorizationList=[dict(AUTH, chainId="0x1")]),
            dict(DYNAMIC, nonce="0x0", authorizationList=[dict(AUTH, s="0x0")]),
            dict(DYNAMIC, nonce="0x0", authorizationList=[dict(AUTH, authority=SENDER)]),
        ]:
            rpc(name, invalid, error=-32602)
    assert rpc("eth_getTransactionCount", SENDER, "pending") == "0x0"


def transactions(rpc):
    # Cross RLP length boundaries. The wallet signs using the transaction
    # encoder and independently recovers the sender from the wire bytes.
    for fields in (LEGACY, DYNAMIC):
        for size in (55, 56, 255, 256, 65535, 65536, 262144):
            data = "0x" + "42" * size
            signed = rpc("eth_signTransaction", dict(fields, nonce="0x0", gas="0xf42400", data=data))
            assert signed["tx"]["from"] == SENDER and signed["tx"]["input"] == data
    expected = []
    for tx, kind, digest in VECTORS:
        signed = rpc("eth_signTransaction", tx)
        assert signed == rpc("eth_signTransaction", dict(tx, type=hex(kind), chainId="0x7a69"))
        info = signed["tx"]
        assert info["hash"] == rpc("web3_sha3", signed["raw"]) == digest, signed
        assert info["from"] == SENDER and info["chainId"] == "0x7a69" and info["type"] == hex(kind)
        if kind == 0:
            assert signed["raw"] == RAW
        else:
            assert info["yParity"] == info["v"] and signed["raw"].startswith(f"0x{kind:02x}")
        assert rpc("eth_getTransactionByHash", digest) is None
        if kind == 3:
            rpc("eth_sendTransaction", tx, error=-32602)
            continue
        expected.append(signed["raw"])
        assert rpc("eth_sendTransaction", tx) == digest
        assert rpc("eth_getRawTransactionByHash", digest) == signed["raw"]
    head = rpc("eth_getBlockByNumber", "latest", False)
    attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                 parentBeaconBlockRoot=ZERO, withdrawals=[])
    choice = rpc("engine_forkchoiceUpdatedV3", fc(head["hash"]), attrs)
    built = rpc("engine_getPayloadV4", choice["payloadId"])
    block = built["executionPayload"]
    assert block["transactions"] == expected, block
    status = rpc("engine_newPayloadV4", block, [], ZERO, built["executionRequests"])
    assert status["status"] == "VALID", status
    rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
    assert rpc("eth_getCode", LOG_CALLS[1][0], "latest") == "0xef0100" + TO[2:]
    assert rpc("debug_getRawTransactions", block["blockHash"]) == expected
    # The authorization consumed a nonce without a transaction from the authority.
    assert rpc("eth_getTransactionCount", LOG_CALLS[1][0], "latest") == "0x1"
    assert rpc("eth_getTransactionBySenderAndNonce", LOG_CALLS[1][0], "0x0") is None
    assert rpc("ots_hasCode", LOG_CALLS[1][0]) is True
    assert rpc("ots_getTransactionBySenderAndNonce", LOG_CALLS[1][0], 0) is None
    for tx, kind, digest in VECTORS:
        if kind != 3:
            assert rpc("eth_getTransactionBySenderAndNonce", SENDER, tx["nonce"]) == rpc(
                "eth_getTransactionByHash", digest)
            assert rpc("ots_getTransactionBySenderAndNonce", SENDER, int(tx["nonce"], 16)) == digest
            receipt = rpc("eth_getTransactionReceipt", digest)
            assert receipt["status"] == "0x1" and receipt["from"] == SENDER
    for nonce in (5, 6):
        sent = rpc("eth_sendTransaction", {"from": SENDER, "to": TO, "value": "0x1"})
        pending = rpc("eth_getTransactionByHash", sent)
        assert pending["nonce"] == hex(nonce) and pending["type"] == "0x2"


def witness_block(rpc, tx):
    parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
    sent = rpc("eth_sendTransaction", tx)
    attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                 parentBeaconBlockRoot=ZERO, withdrawals=[])
    choice = rpc("engine_forkchoiceUpdatedV3", fc(parent), attrs)
    built = rpc("engine_getPayloadV4", choice["payloadId"])
    block = built["executionPayload"]
    status = rpc("engine_newPayloadV4", block, [], ZERO, built["executionRequests"])
    assert status["status"] == "VALID", status
    head = block["blockHash"]
    rpc("engine_forkchoiceUpdatedV3", fc(head), None)
    assert rpc("eth_getTransactionReceipt", sent)["status"] == "0x1"
    return head


def shared_delegation_witness(directory, key, genesis, authorize):
    # eth-rattle omits identical code generated earlier in this transaction.
    # The destination already delegates to TO, independently of AUTH's signer.
    directory.mkdir()
    destination = "0x" + "ab" * 20
    indicator = "0xef0100" + TO[2:]
    target = "0x60005000"
    alloc = dict(genesis["alloc"])
    alloc[destination] = dict(balance="0x1", code=indicator)
    alloc[TO] = dict(balance="0x0", code=target)
    with start(directory, genesis=dict(genesis, alloc=alloc), extra=("--wallet-key", str(key))) as rpc:
        tx = dict(DYNAMIC, to=destination, gas="0x186a0", nonce="0x0")
        if authorize:
            tx["authorizationList"] = [AUTH]
        head = witness_block(rpc, tx)
        assert rpc("eth_getCode", LOG_CALLS[1][0], "latest") == (indicator if authorize else "0x")
        raw = rpc("debug_getRawBlock", head)
        witness = rpc("debug_executionWitness", head)
    check_code_witness(directory, head, raw, witness, indicator, authorize, target)


def shared_create_witness(directory, key, genesis, mode):
    # A factory deposits the exact runtime of a different contract. A
    # reverted constructor returns those bytes too, without depositing them.
    directory.mkdir()
    caller, factory, twin = ("0x" + pair * 20 for pair in ("ab", "bc", "cd"))
    runtime = "0x5f546001015f5500"  # Increment slot 0.
    init = "67" + runtime[2:] + "5f5260086018" + ("fd" if mode == "failed-init" else "f3")

    def call(to):
        return "5f5f5f5f5f73" + to[2:] + "5af1"

    # Store the sixteen-byte constructor at memory [16, 32), deploy,
    # and save its return address. CREATE2 uses a zero salt.
    create = "5f601060105ff5" if mode == "create2" else "601060105ff0"
    deploy = "0x6f" + init + "5f52" + create + "5f55"
    if mode == "rollback":
        deploy += call(twin) + "505f5ffd"
    outer = "0x" + call(factory) + "5f55" + call(twin) + "60015500"
    alloc = dict(genesis["alloc"])
    for addr, code in ((caller, outer), (factory, deploy), (twin, runtime)):
        alloc[addr] = dict(balance="0x0", nonce="0x1", code=code)
    with start(directory, genesis=dict(genesis, alloc=alloc), extra=("--wallet-key", str(key))) as rpc:
        head = witness_block(rpc, dict(DYNAMIC, to=caller, gas="0x493e0", nonce="0x0"))
        if mode == "create2":
            init_hash = rpc("web3_sha3", "0x" + init)
            address_input = "0xff" + factory[2:] + ZERO[2:] + init_hash[2:]
        else:
            address_input = "0xd694" + factory[2:] + "01"
        created = "0x" + rpc("web3_sha3", address_input)[-40:]
        persisted = mode in ("success", "create2")

        def slot(address, n=0):
            return int(rpc("eth_getStorageAt", address, hex(n), "latest"), 16)

        assert slot(caller) == int(mode != "rollback") and slot(caller, 1) == 1
        assert slot(factory) == (int(created, 16) if persisted else 0)
        assert rpc("eth_getCode", created, "latest") == (runtime if persisted else "0x")
        assert rpc("eth_getTransactionCount", factory, "latest") == ("0x1" if mode == "rollback" else "0x2")
        # In rollback the inner increment disappeared. The same code runs
        # again against the original account after the reverted call.
        assert slot(twin) == 1
        raw = rpc("debug_getRawBlock", head)
        witness = rpc("debug_executionWitness", head)
    check_code_witness(directory, head, raw, witness, runtime, mode != "failed-init", deploy)


def check_code_witness(directory, head, raw, witness, shared, generated, required):
    assert shared in witness["codes"] and required in witness["codes"]

    def replay(omit, valid):
        codes = [code for code in witness["codes"] if code != omit]
        path = directory / "witness.json"
        path.write_text(json.dumps(dict(block=raw, witness=dict(witness, codes=codes))))
        result = subprocess.run([sys.argv[1], "replay", "--genesis", directory / "test-genesis.json",
                                 path], capture_output=True, text=True, timeout=15)
        if valid:
            assert result.returncode == 0 and head in result.stdout, result
        else:
            assert result.returncode == 1 and "unchecked: missing node or code" in result.stderr, result

    replay(None, True)
    replay(shared, generated)
    replay(required, False)


def proposal(rpc, parent, slot):
    attrs = dict(timestamp=hex(slot * 12), prevRandao=ZERO, suggestedFeeRecipient=TO,
                 parentBeaconBlockRoot=ZERO, withdrawals=[])
    choice = rpc("engine_forkchoiceUpdatedV3", fc(parent), attrs)
    built = rpc("engine_getPayloadV3", choice["payloadId"])
    assert rpc("engine_newPayloadV3", built["executionPayload"], [], ZERO)["status"] == "VALID"
    return built


def displaced_nonce(data, path):
    with start(data, extra=("--wallet-key", str(path))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        events = rpc("eth_newPendingTransactionFilter")
        first = rpc("eth_sendTransaction", LEGACY)
        block = proposal(rpc, origin, 1)["executionPayload"]

        # The remote block contains the older price. Only its hash will be
        # indexed as mined, but its nonce invalidates our replacement too.
        better = rpc("eth_sendTransaction", dict(LEGACY, gasPrice=hex(3_000_000_000)))
        next_tx = rpc("eth_sendTransaction", dict(LEGACY, nonce="0x1"))
        assert better != first
        head = block["blockHash"]
        rpc("engine_forkchoiceUpdatedV3", fc(head), None)
        assert rpc("txpool_status") == {"pending": "0x1", "queued": "0x0"}
        assert rpc("eth_getTransactionByHash", better) is None
        assert rpc("eth_getTransactionReceipt", first)["blockHash"] == head
        assert rpc("ots_getTransactionBySenderAndNonce", SENDER, 0) == first
        assert rpc("ots_getTransactionBySenderAndNonce", SENDER, 1) is None
        assert rpc("eth_getTransactionBySenderAndNonce", SENDER, "0x0")["blockHash"] == head
        assert rpc("eth_getTransactionCount", SENDER, "pending") == "0x2"
        # A delayed consumer still sees pending transactions subsequently
        # dropped or mined. The head change itself generates no new events.
        assert rpc("eth_getFilterChanges", events) == [first, better, next_tx]

        # A rollback makes the displaced transaction valid again. Its price
        # wins against the detached block's transaction under normal pool rules.
        rpc("engine_forkchoiceUpdatedV3", fc(origin), None)
        pending = rpc("txpool_contentFrom", SENDER)["pending"]
        assert [pending[str(i)]["hash"] for i in range(2)] == [better, next_tx]
        assert rpc("eth_getTransactionBySenderAndNonce", SENDER, "0x0")["hash"] == better
        assert rpc("ots_getTransactionBySenderAndNonce", SENDER, 0) is None
        assert rpc("eth_getFilterChanges", events) == [better]
        assert rpc("eth_getTransactionByHash", first) is None
        rpc("engine_forkchoiceUpdatedV3", fc(head), None)

        # The competing branch consumes the same nonce one block later.
        # Finalizing its empty first block must leave the alternative recoverable.
        with start(data.with_name("alternate")) as alt:
            empty = proposal(alt, origin, 1)["executionPayload"]
            checkpoint = empty["blockHash"]
            alt("engine_forkchoiceUpdatedV3", fc(checkpoint), None)
            assert alt("eth_sendRawTransaction", RAW) == first
            later = proposal(alt, checkpoint, 2)["executionPayload"]
        for block in (empty, later):
            assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        head = later["blockHash"]
        rpc("engine_forkchoiceUpdatedV3", fc(head, checkpoint), None)
        assert rpc("ots_getTransactionBySenderAndNonce", SENDER, 0) == first
        assert rpc("eth_getTransactionBySenderAndNonce", SENDER, "0x0")["blockHash"] == head
        assert rpc("eth_getTransactionByHash", better) is None
        assert rpc("eth_getFilterChanges", events) == []
        rpc("engine_forkchoiceUpdatedV3", fc(checkpoint, checkpoint), None)
        assert rpc("txpool_contentFrom", SENDER)["pending"]["0"]["hash"] == better
        assert rpc("eth_getFilterChanges", events) == [better]
        rpc("engine_forkchoiceUpdatedV3", fc(head), None)
        rpc("engine_forkchoiceUpdatedV3", fc(head, head), None)
    # Check the actual journal before restart can reconcile stale rows.
    with closing(sqlite3.connect((data / "chain.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT id FROM pending_tx").fetchall() == [(bytes.fromhex(next_tx[2:]),)]
    with start(data) as rpc:
        assert rpc("txpool_status") == {"pending": "0x1", "queued": "0x0"}
        assert rpc("eth_getTransactionByHash", better) is None


def stale_journal(data, path):
    # Simulate losing the process after forkchoice persisted the new head
    # but before the pending journal removed the two included transactions.
    with start(data, extra=("--wallet-key", str(path))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        ids = [rpc("eth_sendTransaction", dict(LEGACY, nonce=hex(n))) for n in range(2)]
        raw = [rpc("eth_getRawTransactionByHash", tx) for tx in ids]
        block = proposal(rpc, origin, 1)["executionPayload"]
        assert block["transactions"] == raw
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        live = rpc("eth_sendTransaction", dict(LEGACY, nonce="0x2"))

    def rows(db):
        return db.execute("SELECT seq,id,raw FROM pending_tx ORDER BY seq").fetchall()

    with closing(sqlite3.connect(data / "chain.sqlite")) as db:
        keep = rows(db)
        assert len(keep) == 1 and keep[0][1].hex() == live[2:]
        for tx, wire in zip(ids, raw):
            db.execute("INSERT INTO pending_tx(id,raw) VALUES(?,?)",
                       (bytes.fromhex(tx[2:]), bytes.fromhex(wire[2:])))
        before = rows(db)
        remote = before[1][0]
        db.execute("INSERT INTO pending_remote VALUES(?)", (remote,))
        db.execute(f"""CREATE TRIGGER stale_fault BEFORE DELETE ON pending_tx
                       WHEN OLD.seq={before[2][0]} BEGIN SELECT RAISE(ABORT,'journal failure'); END""")
        db.commit()
    failed = subprocess.run([sys.argv[1], "serve", "--data", data, "--port", "0",
                             "--genesis", Path(__file__).with_name("genesis.json")],
                            capture_output=True, timeout=10, text=True)
    assert failed.returncode and "journal failure" in failed.stderr, failed
    with closing(sqlite3.connect(data / "chain.sqlite")) as db:
        assert rows(db) == before
        assert db.execute("SELECT seq FROM pending_remote").fetchall() == [(remote,)]
        db.execute("DROP TRIGGER stale_fault")
        db.commit()
    with start(data) as rpc:
        assert rpc("txpool_status") == {"pending": "0x1", "queued": "0x0"}
        assert rpc("eth_getTransactionByHash", live)["blockHash"] is None
        for tx in ids:
            assert rpc("eth_getTransactionReceipt", tx)["blockHash"] == block["blockHash"]
    with closing(sqlite3.connect(data / "chain.sqlite")) as db:
        assert rows(db) == keep
        assert db.execute("SELECT seq FROM pending_remote").fetchall() == []


def pending_promotions(data, path):
    with start(data, extra=("--wallet-key", str(path))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        events = rpc("eth_newPendingTransactionFilter", None)
        full = rpc("eth_newPendingTransactionFilter", True)
        rpc("eth_newPendingTransactionFilter", "yes", error=-32602)
        # Replace a future nonce. Only its surviving value may be published.
        queued = dict(DYNAMIC, nonce="0x2", maxPriorityFeePerGas=hex(1_000_000_000))
        old = rpc("eth_sendTransaction", queued)
        newer = dict(queued, maxPriorityFeePerGas=hex(2_000_000_000), maxFeePerGas=hex(3_000_000_000))
        second = rpc("eth_sendTransaction", newer)
        first = rpc("eth_sendTransaction", dict(LEGACY, nonce="0x1"))
        assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x2"}
        assert rpc("eth_getTransactionByHash", old) is None
        assert rpc("eth_getFilterChanges", events) == rpc("eth_getFilterChanges", full) == []
        # Only a block from another node fills the nonce gap at zero.
        with start(data.with_name("sender")) as other:
            mined = other("eth_sendRawTransaction", RAW)
            block = proposal(other, origin, 1)["executionPayload"]
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        assert rpc("eth_getFilterChanges", events) == []
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        assert rpc("eth_getFilterChanges", events) == [first, second]
        rows = rpc("eth_getFilterChanges", full)
        assert rows == [rpc("eth_getTransactionByHash", h) for h in (first, second)]
        assert all(tx["blockTimestamp"] is None for tx in rows)
        # Recreate the journal with two existing pending entries. Neither
        # should be replayed when nonce zero returns to the pool on rollback.
        for fid in (events, full):
            assert rpc("eth_uninstallFilter", fid)
        fresh = rpc("eth_newPendingTransactionFilter")
        assert rpc("eth_getFilterChanges", fresh) == []
        rpc("engine_forkchoiceUpdatedV3", fc(origin), None)
        assert rpc("eth_getFilterChanges", fresh) == [mined]
        assert rpc("txpool_status") == {"pending": "0x3", "queued": "0x0"}
        assert rpc("eth_sendRawTransaction", RAW) == mined
        assert rpc("eth_getFilterChanges", fresh) == []
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        assert rpc("eth_getFilterChanges", fresh) == []


def fee_selection(data, path):
    chain = extended_genesis()
    chain["gasLimit"] = hex(63000)
    data.mkdir()
    with start(data, genesis=chain, extra=("--wallet-key", str(path))) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        caps = [2_000_000_000] * 8
        caps[0] = int(rpc("eth_baseFee"), 16)
        assert caps[0] == 875_000_000
        rpc("eth_sendTransaction", dict(DYNAMIC, nonce="0x0", maxFeePerGas=hex(caps[0] - 1)), error=-32000)
        rpc("eth_sendTransaction", dict(DYNAMIC, nonce="0x0", gas=hex(63001)), error=-32000)
        caps[6] = 1_100_000_000
        tip = 700_000_000
        raws = []
        for nonce, cap in enumerate(caps):
            # The first transfer in a full block reserves the whole block
            # but uses only 21,000 gas, leaving room for two more transfers.
            tx = dict(DYNAMIC, nonce=hex(nonce), gas=hex(21000 if nonce % 3 else 63000),
                      maxFeePerGas=hex(cap), maxPriorityFeePerGas=hex(tip))
            digest = rpc("eth_sendTransaction", tx)
            raws.append(rpc("eth_getRawTransactionByHash", digest))
        marker = LOG_CALLS[1][1]
        for slot, indices in enumerate(((0, 1, 2), (3, 4, 5), (), (6, 7)), start=1):
            if slot == 3:
                rpc("eth_sendRawTransaction", marker)
            built = proposal(rpc, head, slot)
            block = built["executionPayload"]
            base = int(block["baseFeePerGas"], 16)
            if slot == 3:
                # Nonce six is underpriced, seven cannot jump the gap, and
                # an unrelated sender can still pay the new base fee.
                assert base > caps[6] and block["transactions"] == [marker]
                assert int(block["gasUsed"], 16) == 22517
                value = 22517 * (2_000_000_000 - base)
            else:
                assert block["transactions"] == [raws[i] for i in indices]
                assert int(block["gasUsed"], 16) == 21000 * len(indices)
                value = sum(21000 * min(tip, caps[i] - base) for i in indices)
            assert int(built["blockValue"], 16) == value
            head = block["blockHash"]
            rpc("engine_forkchoiceUpdatedV3", fc(head), None)
        assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x0"}


def main(directory):
    path = bad_files(directory)
    with start(directory / "default") as rpc:
        assert rpc("eth_accounts") == []
        for name in ("eth_sign", "eth_signTransaction", "eth_sendTransaction"):
            rpc(name, error=-32601)
    chain = extended_genesis()
    chain["config"].update(pragueTime=0)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                    "0x0000bbddc7ce488642fb579f8b00f3a590007251"):
        chain["alloc"][address] = dict(balance="0x0", code="0x00")
    data = directory / "chain"
    data.mkdir()
    with start(data, genesis=chain, extra=("--wallet-key", str(path), "--rpc-port", "auto")) as rpc:
        # Let the server reserve both ports atomically with respect to other
        # listeners. Closing a probe socket before spawning raced parallel tests.
        line = rpc.process.stdout.readline()
        assert line.startswith("rpc listening 127.0.0.1:"), line
        port = int(line.rsplit(":", 1)[1])
        assert 0 < port <= 65535
        public_api(port)
        assert rpc("eth_accounts") == [SENDER]
        for message, expected in MESSAGES.items():
            assert rpc("eth_sign", SENDER, message) == expected
        invalid_requests(rpc)
        transactions(rpc)
        block = rpc("eth_getBlockByNumber", "latest", False)
    # Emulate an older database without the optional packed sender index.
    with closing(sqlite3.connect(data / "chain.sqlite")) as db:
        key = b"f" + bytes.fromhex(block["hash"][2:])
        assert db.execute("DELETE FROM kv WHERE k=?", (key,)).rowcount == 1
        db.commit()
    with start(data, genesis=chain) as rpc:
        assert rpc("eth_accounts") == []
        rpc("eth_sign", SENDER, "0x", error=-32601)
        assert rpc("eth_getTransactionCount", SENDER, "pending") == "0x7"
        for tx, kind, digest in VECTORS:
            if kind != 3:
                assert rpc("eth_getTransactionBySenderAndNonce", SENDER, tx["nonce"])["hash"] == digest
    assert path.read_text() == DEV_FILE
    shared_delegation_witness(directory / "shared", path, chain, True)
    shared_delegation_witness(directory / "absent", path, chain, False)
    for mode in ("success", "create2", "failed-init", "rollback"):
        shared_create_witness(directory / mode, path, chain, mode)
    displaced_nonce(directory / "reorg", path)
    stale_journal(directory / "journal", path)
    pending_promotions(directory / "promotions", path)
    fee_selection(directory / "fees", path)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        main(Path(folder))
    print("Wallet isolation, Geth vectors, Engine inclusion, reorgs, fee selection and restart passed")
