"""Bounded reorg recovery below a high Snap/2 pivot using a real local RLPx peer."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time

from ancestor import change
from engine import LOG_CALLS, TO, ZERO, extended_genesis, fc, start
from peers import data, encode, group, integer
from snap import MODES

HEIGHT = 8513  # The 256-block recovery window starts just above the genesis replay limit.
PIVOT = HEIGHT - 64
BASE = PIVOT - 32
CHOICE = "engine_forkchoiceUpdatedV4"
PAYLOAD = "engine_newPayloadV5"


def attributes(spec, number, amount):
    withdrawal = dict(index=hex(number), validatorIndex="0x1", address=TO, amount=hex(amount))
    return dict(timestamp=hex(number * 12), prevRandao=ZERO, suggestedFeeRecipient=TO,
                parentBeaconBlockRoot=ZERO, withdrawals=[withdrawal], slotNumber=hex(number),
                targetGasLimit=spec["gasLimit"])


def chain_fixture(root, client):
    spec = extended_genesis()
    spec["config"].update(pragueTime=0, osakaTime=0, bpo1Time=0, bpo2Time=0, amsterdamTime=0)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002", "0x0000bbddc7ce488642fb579f8b00f3a590007251",
                    "0x0000bff46984e3725691fa540a8c7589300d8282", "0x000064d678505ad48f8ccb093bc65613800e8282"):
        spec["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    genesis, empty, chain = root / "genesis.json", root / "empty.rlp", root / "chain.rlp"
    genesis.write_text(json.dumps(spec))
    empty.touch()
    # Build once over stdio. Change state in every block and include a signed
    # transaction with logs in the first batch subject to crash recovery.
    messages = []
    for n in range(1, HEIGHT + 1):
        txs = [LOG_CALLS[0][1]] if n == BASE + 1 else []
        messages.append(json.dumps(dict(jsonrpc="2.0", id=n, method="testing_commitBlockV1",
                                        params=[attributes(spec, n, n), txs])))
        messages.append(json.dumps(dict(jsonrpc="2.0", id=n, method="debug_getRawBlock",
                                        params=["latest"])))
    replies = subprocess.check_output([client, "rpc-fixtures", genesis, empty], text=True, timeout=120,
                                      input="\n".join(messages) + "\n").splitlines()
    assert len(replies) == len(messages)
    hashes = {}
    with chain.open("wb") as out:
        for n in range(1, HEIGHT + 1):
            committed = json.loads(replies[2 * n - 2])
            assert "result" in committed, committed
            hashes[n] = committed["result"]
            out.write(data(json.loads(replies[2 * n - 1])["result"]))
    return spec, chain, hashes


def at(rpc, tag):
    return rpc("eth_getBlockByNumber", tag, False)["hash"]


def wait(rpc, timeout=30):
    deadline = time.monotonic() + timeout
    while rpc("eth_syncing") is not False:
        assert time.monotonic() < deadline, rpc("eth_syncing")
        time.sleep(0.04)


def bounds(rpc, floor):
    cap = rpc("eth_capabilities")
    assert cap["state"]["oldestBlock"] == hex(floor), cap
    assert cap["receipts"]["oldestBlock"] == hex(floor + 1), cap
    assert cap["blocks"]["oldestBlock"] == "0x0", cap


def status(rpc, head, finalized):
    return rpc(CHOICE, fc(head, finalized), None)["payloadStatus"]["status"]


def clone(folder, source):
    # Copy just the installed database. No downloaded block or proof cache
    # survives this restart.
    folder.mkdir()
    with closing(sqlite3.connect(source / "chain.sqlite")) as reader, \
            closing(sqlite3.connect(folder / "chain.sqlite")) as writer:
        reader.backup(writer)
    return folder


def assert_clean(folder):
    with closing(sqlite3.connect(folder / "chain.sqlite")) as db:
        assert not db.execute("SELECT k FROM kv WHERE k IN (?, ?) OR (k>=x'58' AND k<x'59')",
                              (b"snap-replay", b"snap-base")).fetchone()


def rolled_pivot(root, client, helper, spec, source, hashes, options):
    # Interrupt a real download after all proofs, then advance by 225
    # blocks. The downloader applies 257 BALs and retains only the last 256.
    folder, peers, wrapper = root / "rolling", root / "rolling-peers", root / "proxy"
    folder.mkdir()
    wrapper.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from snap import proxy
proxy(Path({str(root)!r}), {str(helper)!r})
""")
    wrapper.chmod(0o700)
    enode = source("admin_nodeInfo")["enode"]
    peers.write_text(f"{enode}?discport={30000 + MODES.index('clean')}\n")
    first = hashes[HEIGHT - 225]
    assert status(source, first, ZERO) == "VALID"
    (root / "interrupt").touch()
    setup = ["--sync", "snap", "--peers", peers, "--transport", wrapper, "--connections", "1"]
    with start(folder, client, spec, setup) as target:
        assert status(target, first, ZERO) == "SYNCING"
        deadline = time.monotonic() + 30
        while not (root / "waiting").exists():
            assert time.monotonic() < deadline, "did not reach the staged body download"
            time.sleep(0.04)
        assert target("eth_blockNumber") == "0x0"
    (root / "interrupt").unlink()
    assert status(source, hashes[HEIGHT], ZERO) == "VALID"
    base = PIVOT - 256
    with start(folder, client, spec, options, keep_alive=True) as target:
        assert status(target, hashes[HEIGHT], ZERO) == "SYNCING"
        wait(target, 90)
        bounds(target, PIVOT)
        target("debug_getRawBlockAccessList", hex(base), error=4444)
        bal = "debug_getRawBlockAccessList"
        assert target(bal, hex(base + 1)) == source(bal, hex(base + 1))
    # Block 8192 was proven and its state still exists on disk. It falls
    # outside the published BAL window, so even a known header cannot use it.
    root_hash = data(source("eth_getBlockByNumber", hex(base - 1), False)["stateRoot"])
    with closing(sqlite3.connect(folder / "chain.sqlite")) as db:
        assert db.execute("SELECT 1 FROM kv WHERE k=?", (b"s" + root_hash,)).fetchone()
    with start(folder, client, spec, options, keep_alive=True) as target:
        target(CHOICE, fc(hashes[base - 1]), None, error=-38006)
        assert status(target, hashes[base], ZERO) == "SYNCING"
        wait(target)
        bounds(target, base)
        assert at(target, "latest") == hashes[base]
        assert target("eth_getProof", TO, [], "latest") == source("eth_getProof", TO, [], hex(base))
        target(CHOICE, fc(hashes[base - 1]), None, error=-38006)
        assert status(target, hashes[HEIGHT], ZERO) == "VALID"
        assert target("eth_getBlockReceipts", hex(BASE + 1)) == source("eth_getBlockReceipts", hex(BASE + 1))
    print(f"Snap/2 rolled 257 BALs, recovered {base + 1}..{PIVOT}, refused {base - 1}")


def exercise(root, client, helper):
    spec, chain, hashes = chain_fixture(root, client)
    maker, replica, peers = root / "source", root / "replica", root / "peers"
    maker.mkdir()
    replica.mkdir()
    flags = ["--p2p-port", "0", "--transport", helper, "--testing", "--fixture-chain", chain]
    options = ["--sync", "snap", "--peers", peers, "--transport", helper]
    original, base, common = (hashes[n] for n in (HEIGHT, BASE, BASE + 8))
    with start(maker, client, spec, flags) as source:
        assert at(source, "latest") == original
        peers.write_text(source("admin_nodeInfo")["enode"] + "\n")
        with start(replica, client, spec, options, keep_alive=True) as target:
            assert status(target, original, ZERO) == "SYNCING"
            wait(target, 90)
            assert at(target, "latest") == original
            bounds(target, PIVOT)
            target(CHOICE, fc(hashes[BASE - 1]), None, error=-38006)
            assert at(target, "latest") == original
            assert target("eth_getBlockReceipts", hex(BASE + 1)) is None
            target("eth_getBalance", TO, hex(BASE), error=-32000)
        # Abort the last batch after it publishes its rows and deletes the old
        # floor, but before it can publish the new floor or commit.
        rewind = clone(root / "rewind", replica)
        db_file = rewind / "chain.sqlite"
        with closing(sqlite3.connect(db_file)) as db, db:
            db.execute("""CREATE TRIGGER fail_publish BEFORE INSERT ON kv
                          WHEN new.k=CAST('snapshot' AS BLOB)
                          BEGIN SELECT RAISE(ABORT,'forced boundary failure'); END""")
        log, capture = rewind / "errors", rewind / "capture"
        capture.write_text(f'#!/bin/sh\nexec {shlex.quote(str(client))} "$@" 2>{shlex.quote(str(log))}\n')
        capture.chmod(0o700)
        with start(rewind, capture, spec, options) as target:
            assert status(target, original, base) == "VALID"
            assert status(target, common, base) == "SYNCING"
            deadline = time.monotonic() + 30
            while "forced boundary failure" not in log.read_text():
                assert time.monotonic() < deadline, log.read_text()[-1200:]
                time.sleep(0.04)
            progress = target("eth_syncing")
            assert progress["startingBlock"] == hex(BASE) and progress["currentBlock"] == hex(PIVOT - 8)
            assert at(target, "latest") == original and at(target, "finalized") == base
            bounds(target, PIVOT)
            target("eth_getBalance", TO, hex(BASE + 1), error=-32000)
            assert target("eth_getBlockReceipts", hex(BASE + 1)) is None
            assert status(target, original, base) == "VALID"
        first = b"r" + data(hashes[BASE + 1])
        with closing(sqlite3.connect(db_file)) as db, db:
            assert db.execute("SELECT v FROM kv WHERE k=?", (b"snap-replay",)).fetchone() == (
                data(hashes[PIVOT - 8]),)
            assert db.execute("SELECT v FROM kv WHERE k=?", (b"X" + first,)).fetchone()
            assert not db.execute("SELECT v FROM kv WHERE k=?", (first,)).fetchone()
            db.execute("DROP TRIGGER fail_publish")
            # A successful restart must reuse the first 24 verified blocks.
            row = (b"X" + first).hex()
            db.execute(f"""CREATE TRIGGER no_repeat BEFORE INSERT ON kv WHEN new.k=x'{row}'
                           BEGIN SELECT RAISE(ABORT,'recomputed committed batch'); END""")
        abandoned = clone(root / "abandoned", rewind)
        with start(abandoned, client, spec, [*options, "--retain-states", "2"]) as target:
            assert status(target, original, hashes[HEIGHT - 4]) == "VALID"
            assert target("admin_prune")["oldestBlock"] == hex(HEIGHT - 4)
        assert_clean(abandoned)
        with start(rewind, client, spec, options, keep_alive=True) as target:
            bounds(target, PIVOT)
            assert at(target, "latest") == original and at(target, "finalized") == base
            assert status(target, common, base) == "SYNCING"
            wait(target)
            bounds(target, BASE)
            assert at(target, "latest") == common and at(target, "finalized") == base
        assert_clean(rewind)
        with start(rewind, client, spec, keep_alive=True) as target:
            bounds(target, BASE)
            assert at(target, "latest") == common and at(target, "finalized") == base
            target("eth_getBalance", TO, hex(BASE - 1), error=-32000)
            assert target("eth_getBlockReceipts", hex(BASE)) is None
            for n in (BASE, BASE + 1, BASE + 8):
                assert target("eth_getProof", TO, [], hex(n)) == source("eth_getProof", TO, [], hex(n))
            receipt, = source("eth_getBlockReceipts", hex(BASE + 1))
            assert receipt["logs"] and target("eth_getTransactionReceipt", receipt["transactionHash"]) == receipt
            for n in range(BASE + 1, PIVOT + 1):
                assert target("debug_getRawReceipts", hashes[n]) == source("debug_getRawReceipts", hashes[n])

        # A root object on its own is not a verified Snap/2 replay base.
        # Also fail closed if the local record or retained root is damaged.
        root_hash = data(source("eth_getBlockByNumber", hex(BASE), False)["stateRoot"])

        def record(n, parent, pivot):
            return group(integer(n), encode(data(parent)), encode(data(pivot)))

        expected = record(BASE, base, hashes[PIVOT])
        for i, marker in enumerate((None, b"\xff", record(BASE + 1, base, hashes[PIVOT]),
                                    record(BASE, base, original), record(BASE, common, hashes[PIVOT]),
                                    expected)):
            broken = clone(root / f"broken-{i}", replica)
            with closing(sqlite3.connect(broken / "chain.sqlite")) as db, db:
                assert db.execute("SELECT v FROM kv WHERE k=?", (b"snap-base",)).fetchone() == (expected,)
                if marker is None:
                    db.execute("DELETE FROM kv WHERE k=?", (b"snap-base",))
                else:
                    db.execute("UPDATE kv SET v=? WHERE k=?", (marker, b"snap-base"))
                if marker == expected:
                    assert db.execute("UPDATE kv SET v=x'01' WHERE k=?", (b"s" + root_hash,)).rowcount == 1
            with start(broken, client, spec, options, keep_alive=True) as target:
                target(CHOICE, fc(common), None, error=-38006)
                assert at(target, "latest") == original and target("eth_syncing") is False
                bounds(target, PIVOT)

        rolled_pivot(root, client, helper, spec, source, hashes, options)

        def fork(parent, number):
            attrs = attributes(spec, number, 0xab)
            payload_id = source(CHOICE, fc(parent), attrs)["payloadId"]
            proposal = source("engine_getPayloadV6", payload_id)
            args = [proposal["executionPayload"], [], ZERO, proposal["executionRequests"]]
            assert source(PAYLOAD, *args)["status"] == "VALID"
            return args[0]["blockHash"], args

        alternate, args = fork(base, BASE + 1)
        tip, tip_args = fork(alternate, BASE + 2)
        assert status(source, tip, ZERO) == "VALID"
        # The CL already supplied both blocks above the retained base. Check
        # checkpoint order before a rollback, then recover with a queued safe
        # block. Neither submitted body should need to come from the peer.
        queued = clone(root / "queued", replica)
        with start(queued, client, spec, options, keep_alive=True) as target:
            assert status(target, original, base) == "VALID"
            for block in (tip_args, args):
                assert target(PAYLOAD, *block)["status"] == "SYNCING"
            wrong = dict(fc(tip, alternate), safeBlockHash=base)
            assert target(CHOICE, wrong, None)["payloadStatus"]["status"] == "SYNCING"
            wait(target)
            target(CHOICE, wrong, None, error=-38002)
            bounds(target, PIVOT)
            assert at(target, "latest") == original and at(target, "finalized") == base
            updated = dict(fc(tip, base), safeBlockHash=alternate)
            assert target(CHOICE, updated, None)["payloadStatus"]["status"] == "SYNCING"
            wait(target)
            assert [at(target, name) for name in ("latest", "safe", "finalized")] == [tip, alternate, base]
            bounds(target, BASE)
            assert target("eth_getProof", TO, [], "latest") == source("eth_getProof", TO, [], "latest")
            for block in (tip, alternate):
                assert not (queued / "blocks" / (block + ".rlp")).exists()

        guarded = clone(root / "guarded", replica)
        with start(guarded, client, spec, options, keep_alive=True) as target:
            final = hashes[BASE + 3]
            assert status(target, original, final) == "VALID"
            assert target(PAYLOAD, *args)["status"] == "SYNCING"
            for head, checkpoint, code in ((alternate, ZERO, -38006), (common, base, -38002)):
                assert status(target, head, checkpoint) == "SYNCING"
                wait(target)
                target(CHOICE, fc(head, checkpoint), None, error=code)
                assert at(target, "latest") == original and at(target, "finalized") == final
                assert not target("debug_getBadBlocks")
                bounds(target, PIVOT)

        # Recovery cannot validate a sibling's forged execution result.
        invalid = clone(root / "invalid", replica)
        raw = data(source("debug_getRawHeader", alternate))
        wrong, _ = change(source, (args[0], raw), 3, "stateRoot", ZERO)
        with start(invalid, client, spec, options, keep_alive=True) as target:
            assert status(target, original, base) == "VALID"
            assert target(PAYLOAD, wrong, *args[1:])["status"] == "SYNCING"
            assert status(target, wrong["blockHash"], base) == "SYNCING"
            wait(target)
            result = target(CHOICE, fc(wrong["blockHash"], base), None)["payloadStatus"]
            assert result["status"] == "INVALID" and result["latestValidHash"] == base
            assert at(target, "latest") == original and at(target, "finalized") == base
            bounds(target, BASE)

        # The final replica only sees the two-block fork's head hash. Its
        # junction is exactly the oldest recoverable state.
        with start(replica, client, spec, options, keep_alive=True) as target:
            assert status(target, original, base) == "VALID"
            updated = dict(fc(tip, base), safeBlockHash=alternate)
            assert target(CHOICE, updated, None)["payloadStatus"]["status"] == "SYNCING"
            wait(target)
            assert [at(target, name) for name in ("latest", "safe", "finalized")] == [tip, alternate, base]
            bounds(target, BASE)
            assert target("eth_getProof", TO, [], "latest") == source("eth_getProof", TO, [], "latest")
            assert target("eth_getBlockByHash", original, False)["number"] == hex(HEIGHT)
        print(f"Snap/2 pivot {PIVOT} recovered {BASE + 1}..{PIVOT}, restart, finality and peer fork passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("helper", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        exercise(Path(folder), args.client.resolve(), args.helper.resolve())
