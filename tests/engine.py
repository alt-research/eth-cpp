"""Loopback integration test. Uses an offline transfer signed for the local chain only."""
import base64
from contextlib import contextmanager
import hashlib
import hmac
import http.client
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ZERO = "0x" + "00" * 32
TO = "0x" + "00" * 19 + "42"
SENDER = "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf"
RAW = ("0xf8688084773594008252089400000000000000000000000000000000000000428301e2408082f4f5"
       "a04c3ffd50016f2cbdea4e72203b2b156b8b7a3feae0d2af2bb2467071ee52439e"
       "a05a3a6bf329eec3b046a114cdeb168562b441c180af9408023dcec4d3b2bce2bd")


def enc(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


@contextmanager
def start(directory):
    path = Path(__file__).with_name("genesis.json")
    cmd = [sys.argv[1], "serve", "--genesis", str(path), "--data", str(directory), "--port", "0"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline()
        assert line.startswith("listening"), line
        port = int(line.rsplit(":", 1)[1])
        key = bytes.fromhex((directory / "jwt.hex").read_text()[2:])
        assert (directory / "jwt.hex").stat().st_mode & 0o077 == 0

        def call(method, *params, age=0, forged=False, error=None):
            claims = json.dumps({"iat": int(time.time()) - age}).encode()
            msg = enc(b'{"alg":"HS256","typ":"JWT"}') + b"." + enc(claims)
            tag = hmac.digest(b"wrong" if forged else key, msg, "sha256")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            body = json.dumps(dict(jsonrpc="2.0", id=5, method=method, params=params))
            conn.request("POST", "/", body, {"Authorization": "Bearer " + (msg + b"." + enc(tag)).decode(),
                                           "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            if age or forged:
                assert resp.status == 401
                return
            assert resp.status == 200, data
            reply = json.loads(data)
            assert reply["id"] == 5
            if error is not None:
                assert reply["error"]["code"] == error, reply
                return
            assert "result" in reply, reply
            return reply["result"]

        yield call
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def fc(head, finalized=ZERO):
    return dict(headBlockHash=head, safeBlockHash=finalized, finalizedBlockHash=finalized)


def check(directory):
    with start(directory) as rpc:
        rpc("eth_chainId", age=120)
        rpc("eth_chainId", forged=True)
        assert rpc("eth_chainId") == "0x7a69"
        reader = "0x" + "09" * 20
        reject = "0x" + "0a" * 20
        assert rpc("eth_call", {"to": reader}, "latest") == "0x" + "00" * 31 + "2a"
        gas = rpc("eth_estimateGas", {"to": reader})
        assert int(gas, 16) > 21000
        assert rpc("eth_call", {"to": reader, "gas": gas}) == "0x" + "00" * 31 + "2a"
        rpc("eth_call", {"to": reader, "gas": hex(int(gas, 16) - 1)}, error=-32000)
        rpc("eth_call", {"to": reject}, error=3)
        assert rpc("eth_getStorageAt", reject, "0x0", "latest") == ZERO
        proof = rpc("eth_getProof", reader, ["0x0", "0x1"], "latest")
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
        a = build()
        assert a["transactions"] == [RAW] and a["gasUsed"] == "0x5208", a
        assert rpc("eth_blockNumber") == "0x0"
        first = a["blockHash"]
        assert rpc("engine_forkchoiceUpdatedV3", fc(first), None)["payloadStatus"]["status"] == "VALID"
        body = {"transactions": [RAW], "withdrawals": []}
        assert rpc("engine_getPayloadBodiesByHashV1", [ZERO, first]) == [None, body]
        assert rpc("engine_getPayloadBodiesByRangeV2", "0x1", "0x2") == [dict(body, blockAccessList=None)]
        rpc("engine_getPayloadBodiesByRangeV1", "0x0", "0x1", error=-32602)
        rpc("engine_getPayloadBodiesByHashV1", [ZERO] * 33, error=-38004)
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
        receipt = rpc("eth_getTransactionReceipt", tx)
        assert receipt["status"] == "0x1" and receipt["gasUsed"] == "0x5208" and receipt["from"] == SENDER
        assert receipt["transactionHash"] == tx and receipt["blockHash"] == first
        assert rpc("eth_getBlockReceipts", "latest") == [receipt]
        assert rpc("eth_getBlockByNumber", "latest", True)["transactions"] == [rpc("eth_getTransactionByHash", tx)]
        assert rpc("eth_getLogs", {"fromBlock": "earliest"}) == []
        assert rpc("eth_getBalance", TO, "latest") == hex(123456)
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


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(Path(folder))
