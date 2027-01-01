"""State retention, branch safety, interruption and durable recovery."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from engine import ZERO, TO, fc, start


AUTO = ["--retain-states", "3", "--prune-interval", "3"]


def head(rpc, block, finalized=ZERO):
    result = rpc("engine_forkchoiceUpdatedV3", fc(block, finalized), None)
    assert result["payloadStatus"]["status"] == "VALID", result


def proposal(rpc, parent, n, amount=1):
    withdrawals = [dict(index=hex(n), validatorIndex="0x1", address=TO, amount=hex(amount))]
    attrs = dict(timestamp=hex(12 * n), prevRandao=ZERO, suggestedFeeRecipient=TO,
                 parentBeaconBlockRoot=ZERO, withdrawals=withdrawals if amount else [])
    choice = rpc("engine_forkchoiceUpdatedV3", fc(parent), attrs)
    return rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]


def submit(rpc, block):
    result = rpc("engine_newPayloadV3", block, [], ZERO)
    assert result["status"] == "VALID", result
    return block["blockHash"]


def grow(rpc, ids, height):
    while len(ids) <= height:
        ids.append(submit(rpc, proposal(rpc, ids[-1], len(ids))))


def wait(rpc, **expected):
    deadline = time.monotonic() + 5
    while True:
        status = rpc("admin_pruneStatus")
        if all(status[k] == v for k, v in expected.items()):
            return status
        assert time.monotonic() < deadline, (expected, status)
        time.sleep(0.002)


def state_calls():
    tx = {"to": "0x" + "09" * 20}
    return [("eth_call", tx), ("eth_estimateGas", tx), ("eth_createAccessList", tx),
            ("eth_simulateV1", {"blockStateCalls": [{"calls": [tx]}]})]


def check_manual(root):
    contract = "0x" + "09" * 20
    with start(root) as rpc:
        assert rpc("admin_prune") == "Disabled"
        assert rpc("admin_pruneStatus")["mode"] == "archive"
    with start(root, extra=["--retain-states", "2"]) as rpc:
        ids = [rpc("eth_getBlockByNumber", "latest", False)["hash"]]
        grow(rpc, ids, 8)
        head(rpc, ids[-1], ids[5])
        find = "debug_getAccessibleState"
        assert rpc(find, "0x0", "latest") == 0
        assert rpc(find, "0x6", "0x4") == 6
        for tag in ("earliest", "safe", "finalized", "pending", "latest"):
            assert rpc(find, tag, "0x0") == 8
        for bad in (None, 0, -1, "0x00", "0x8000000000000000", ids[1], {"blockNumber": "0x3"}):
            rpc(find, bad, "latest", error=-32602)
        rpc(find, "latest", error=-32602)
        rpc(find, "latest", "pending", error=-32000)
        assert rpc(find, "0x9", "0x0", error=-32000)["message"] == "missing header 9"
        # Every block withdraws to the same address. A merged witness must
        # include the initial trie root and exclude roots produced in replay.
        witness = rpc("debug_executionWitness", "0x6", "latest")
        roots = [rpc("eth_getBlockByHash", h, False)["stateRoot"] for h in ids[5:]]
        assert len(set(roots)) == len(roots)
        nodes = {rpc("web3_sha3", node) for node in witness["state"]}
        assert nodes.intersection(roots) == {roots[0]}
        assert witness["headers"] == [rpc("debug_getRawHeader", h) for h in ids[5:8]]
        assert rpc("admin_pruneStatus")["mode"] == "manual"
        result = rpc("admin_prune")
        assert result["oldestBlock"] == "0x5" and int(result["removed"], 16) > 0, result
        assert rpc(find, "0x0", "0x6") == 5
        assert rpc(find, "0x5", "0x4") == 5
        for bounds in (("0x0", "0x5"), ("0x4", "0x0")):
            assert rpc(find, *bounds, error=-32000)["message"] == "no state found"
        assert rpc("admin_prune")["removed"] == "0x0"
        head(rpc, ids[-1], ids[-1])
        assert rpc("admin_prune")["oldestBlock"] == "0x7"
    with start(root, keep_alive=True) as rpc:
        assert rpc("eth_getBlockByNumber", "0x1", False)["hash"] == ids[1]
        assert rpc("eth_getBlockReceipts", "0x1") == []
        assert rpc("eth_capabilities")["state"]["oldestBlock"] == "0x7"
        assert rpc(find, "0x0", "latest") == 7
        assert rpc(find, "latest", "0x0") == 8
        rpc("debug_executionWitness", "0x7", "0x8", error=4444)
        assert rpc("debug_executionWitness", "0x8", "latest") == rpc("debug_executionWitness", "0x8")
        rpc("eth_getBalance", TO, "0x6", error=-32000)
        for method in ("eth_getAccount", "eth_getAccountInfo"):
            rpc(method, TO, "0x6", error=-32000)
        # A known block below the retained state floor has a distinct EIP-1186 error.
        for tag in ("earliest", "0x6", ids[6], {"blockNumber": "0x6"},
                    {"blockHash": ids[6], "requireCanonical": True}):
            assert rpc("eth_getProof", TO, [], tag, error=4444) == dict(
                code=4444, message="Pruned history unavailable")
            for method, arg in state_calls():
                assert rpc(method, arg, tag, error=-32000)["message"] == "historical state unavailable"
        for method, arg in state_calls():
            boundary = {"blockHash": ids[7], "requireCanonical": True}
            assert rpc(method, arg, boundary) == rpc(method, arg, "0x7")
        rpc("eth_getProof", TO, ["0xzz"], "0x6", error=-32602)
        rpc("eth_getProof", TO, [], ZERO, error=-32001)
        rpc("eth_getMultiProof", [[TO, []]], "0x6", error=-32000)
        assert rpc("eth_getMultiProof", [[TO, []]], "0x7") == [rpc("eth_getProof", TO, [], "0x7")]
        assert rpc("eth_getBalance", TO, "0x7") == hex(7 * 10**9)
        assert rpc("eth_getBalance", TO, "latest") == hex(8 * 10**9)
        assert int(rpc("eth_getStorageAt", contract, "0x0", "0x7"), 16) == 42
        assert rpc("eth_getCode", contract, "latest") == "0x60005460005260206000f3"
        code_hash = rpc("eth_getAccount", contract, "latest")["codeHash"]
        rpc("ots_hasCode", contract, "0x6", error=-32000)
        assert rpc("ots_hasCode", contract, "0x7") is True
        rpc("debug_codeByHash", code_hash, "0x6", error=-32000)
        assert rpc("debug_codeByHash", code_hash, "0x7") == rpc("eth_getCode", contract, "0x7")


def check_layouts(root):
    # Opening an old store must leave its layout intact. Compare every row
    # after pruning, including the retained history and state boundary.
    rows = []
    for name in ("new", "legacy"):
        data = root / name
        data.mkdir()
        path = data / "chain.sqlite"
        if name == "legacy":
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE kv(k BLOB PRIMARY KEY, v BLOB NOT NULL) WITHOUT ROWID")
        check_manual(data)
        with closing(sqlite3.connect(path)) as db:
            schema, = db.execute("SELECT sql FROM sqlite_master WHERE name='kv'").fetchone()
            assert ("WITHOUT ROWID" in schema.upper()) == (name == "legacy"), schema
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            rows.append(db.execute("SELECT k,v FROM kv ORDER BY k").fetchall())
    assert rows[0] == rows[1]


def check_automatic(root):
    with start(root, extra=AUTO) as rpc:
        ids = [rpc("eth_getBlockByNumber", "latest", False)["hash"]]
        grow(rpc, ids, 8)
        side6 = submit(rpc, proposal(rpc, ids[5], 6, amount=3))
        side7 = submit(rpc, proposal(rpc, side6, 7))
        head(rpc, ids[8], ids[2])
        status = rpc("admin_pruneStatus")
        assert status["mode"] == "automatic" and status["interval"] == status["retainStates"] == "0x3"
        assert status["oldestBlock"] == "0x0" and status["targetBlock"] == "0x2"
        head(rpc, ids[8], ids[3])
        status = wait(rpc, oldestBlock="0x3", runs="0x1")
        assert int(status["removed"], 16) > 0 and status["lastError"] is None
        # Reorg while the ancestor is still retained, then return to the original branch.
        head(rpc, side7, ids[5])
        assert rpc("eth_getBalance", TO, "latest") == hex(9 * 10**9)
        assert rpc("admin_pruneStatus")["oldestBlock"] == "0x3"
        head(rpc, ids[8], ids[8])
        wait(rpc, oldestBlock="0x6", runs="0x2")
        rpc("eth_getBalance", TO, "0x5", error=-32000)
        assert rpc("eth_getBalance", TO, {"blockHash": side7}) == hex(9 * 10**9)
        assert rpc("eth_getBalance", TO, "0x6") == hex(6 * 10**9)
        assert rpc("eth_getBlockReceipts", "0x1") == []
        grow(rpc, ids, 9)
        head(rpc, ids[9], ids[9])
        # Manual maintenance can still prune before the next automatic interval.
        assert rpc("admin_prune")["oldestBlock"] == "0x7"
        # Side block 6 shares the retained root of canonical block 8. A
        # readable trie must not bypass the declared retention boundary.
        assert rpc("eth_getBlockByHash", side6, False)["stateRoot"] == rpc(
            "eth_getBlockByHash", ids[8], False)["stateRoot"]
        for method, arg in state_calls():
            side = {"blockHash": side6, "requireCanonical": False}
            assert rpc(method, arg, side, error=-32000)["message"] == "historical state unavailable"
            strict = dict(side, requireCanonical=True)
            assert rpc(method, arg, strict, error=-32000)["message"] == "noncanonical block"
            rpc(method, arg, dict(side, requireCanonical=1), error=-32602)
    with start(root) as rpc:
        grow(rpc, ids, 14)
        head(rpc, ids[14], ids[14])
        assert rpc("admin_pruneStatus")["mode"] == "archive"
        assert rpc("eth_getBalance", TO, "0x7") == hex(7 * 10**9)
    # No forkchoice request on restart. The durable boundary is the checkpoint.
    with start(root, extra=AUTO) as rpc:
        wait(rpc, oldestBlock="0xc", runs="0x1")
        rpc("eth_getBalance", TO, "0xb", error=-32000)
        assert rpc("eth_getBalance", TO, "0xc") == hex(12 * 10**9)


def check_rollback(root):
    with start(root) as rpc:
        ids = [rpc("eth_getBlockByNumber", "latest", False)["hash"]]
        grow(rpc, ids, 6)
        head(rpc, ids[6], ids[6])
        assert rpc("eth_getBalance", TO, "0x1") == hex(10**9)
    # This disposable database refuses the boundary write *after* deletions.
    # The objects and old floor must survive together.
    with sqlite3.connect(root / "chain.sqlite") as db:
        db.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON kv
                      WHEN NEW.k=CAST('pruned' AS BLOB)
                      BEGIN SELECT RAISE(ABORT, 'simulated boundary failure'); END""")
        before = db.execute("SELECT count(*) FROM kv").fetchone()
    db.close()
    with start(root, extra=AUTO) as rpc:
        status = wait(rpc, failures="0x1", running=False)
        assert "simulated boundary failure" in status["lastError"], status
        assert status["oldestBlock"] == status["runs"] == "0x0"
        assert rpc("eth_getBalance", TO, "0x1") == hex(10**9)
        assert rpc("eth_getBalance", TO, "latest") == hex(6 * 10**9)
    with sqlite3.connect(root / "chain.sqlite") as db:
        assert db.execute("SELECT count(*) FROM kv").fetchone() == before
        db.execute("DROP TRIGGER simulate_failure")
    db.close()
    with start(root, extra=AUTO) as rpc:
        wait(rpc, oldestBlock="0x4", runs="0x1", failures="0x0")
        rpc("eth_getBalance", TO, "0x1", error=-32000)


def check_handoff(root):
    # Enough trie nodes to span multiple marking batches. A side-branch tip will
    # reuse the account trie from block 1, which would otherwise be discarded.
    genesis = json.loads(Path(__file__).with_name("genesis.json").read_text())
    genesis["alloc"].update({f"0x{i:040x}": {"balance": hex(i)} for i in range(10000, 20000)})
    # Reuse the serial connection throughout the 2 ms status polls.
    flags = ["--retain-states", "2", "--prune-interval", "3"]
    with start(root, genesis=genesis, extra=flags, keep_alive=True) as rpc:
        ids = [rpc("eth_getBlockByNumber", "latest", False)["hash"]]
        grow(rpc, ids, 4)
        side = ids[0]
        for n in range(1, 4):
            side = submit(rpc, proposal(rpc, side, n, amount=0))
        pending = proposal(rpc, side, 4)
        first_root = rpc("eth_getBlockByHash", ids[1], False)["stateRoot"]
        assert pending["stateRoot"] == first_root
        head(rpc, ids[4], ids[3])
        wait(rpc, running=True)
        rpc("admin_prune", error=-32000)
        # An unknown forkchoice target pauses maintenance and leaves every old
        # state intact. Clearing the target triggers another eligible attempt.
        result = rpc("engine_forkchoiceUpdatedV3", fc("0x" + "ff" * 32), None)
        assert result["payloadStatus"]["status"] == "SYNCING"
        wait(rpc, syncing=True, running=False, oldestBlock="0x0")
        assert rpc("eth_getBalance", TO, "0x1") == hex(10**9)
        rpc("admin_prune", error=-32000)
        head(rpc, ids[4], ids[3])
        wait(rpc, running=True)
        side_tip = submit(rpc, pending)
        wait(rpc, oldestBlock="0x3", runs="0x1", failures="0x0")
        rpc("eth_getBalance", TO, "0x1", error=-32000)
        assert rpc("eth_getBalance", TO, {"blockHash": side_tip}) == hex(10**9)
        assert rpc("eth_getBalance", TO, "latest") == hex(4 * 10**9)
        grow(rpc, ids, 7)
        head(rpc, ids[7], ids[6])
        wait(rpc, running=True, oldestBlock="0x3")
        # Leave the process while its next mark is in progress.
    with start(root, genesis=genesis) as rpc:
        assert rpc("admin_pruneStatus")["oldestBlock"] == "0x3"
        assert rpc("eth_getBalance", TO, "0x3") == hex(3 * 10**9)
    with start(root, genesis=genesis, extra=flags, keep_alive=True) as rpc:
        wait(rpc, oldestBlock="0x6", runs="0x1", failures="0x0")
        assert rpc("eth_getBalance", TO, "0x6") == hex(6 * 10**9)
        assert rpc("eth_getBalance", TO, "latest") == hex(7 * 10**9)


def check_accessible_state(root):
    method = "debug_getAccessibleState"
    with start(root) as rpc:
        ids = [rpc("eth_getBlockByNumber", "latest", False)["hash"]]
        grow(rpc, ids, 4)
        head(rpc, ids[4])
        key = b"s" + bytes.fromhex(rpc("eth_getBlockByNumber", "0x2", False)["stateRoot"][2:])
    # A missing root can be skipped. A damaged row must surface an error.
    with closing(sqlite3.connect(root / "chain.sqlite")) as db:
        assert db.execute("DELETE FROM kv WHERE k=?", (key,)).rowcount == 1
        db.commit()
    with start(root) as rpc:
        assert rpc(method, "0x2", "0x4") == 3
        assert rpc(method, "0x2", "0x0") == 1
        rpc(method, "0x2", "0x3", error=-32000)
    with closing(sqlite3.connect(root / "chain.sqlite")) as db:
        db.execute("INSERT INTO kv(k,v) VALUES(?,?)", (key, b"bad root"))
        db.commit()
    with start(root) as rpc:
        rpc(method, "0x2", "0x4", error=-32603)


def check_cli(root):
    cmd = [sys.argv[1], "serve", "--data", root, "--genesis", Path(__file__).with_name("genesis.json"),
           "--port", "0"]
    for flags in (["--prune-interval", "1"], AUTO[:-1] + ["0"], AUTO[:-1] + ["-1"],
                  AUTO[:-1] + ["12x"], AUTO + ["--prune-interval", "1"]):
        result = subprocess.run(cmd + flags, capture_output=True, timeout=5)
        assert result.returncode != 0 and not (root / "chain.sqlite").exists(), flags


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        parent = Path(tmp)
        for case in (check_cli, check_layouts, check_accessible_state, check_automatic, check_rollback,
                     check_handoff):
            data = parent / case.__name__
            data.mkdir()
            case(data)
            print(f"{case.__name__} passed")
