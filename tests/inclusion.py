"""Bogota Engine version gates and independent EIP-7805 outcomes on a disposable chain."""
from contextlib import closing
import sqlite3
import tempfile
from pathlib import Path
from engine import SENDER, TO, ZERO, HASH_CALL, extended_genesis, fc, start


def genesis(funded=True):
    g = extended_genesis()
    g["config"].update(pragueTime=0, osakaTime=0, bpo1Time=0, bpo2Time=0,
                       amsterdamTime=0, bogotaTime=12)
    # Inert system contracts return empty EIP-7685 queues for this unit chain.
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                    "0x0000bbddc7ce488642fb579f8b00f3a590007251",
                    "0x0000bff46984e3725691fa540a8c7589300d8282",
                    "0x000064d678505ad48f8ccb093bc65613800e8282",
                    "0x8874c93c00294137fc7f76089058d1cdf40a8483",
                    "0xb02e5e352e1abbd14ebb6968110cac90270b8483"):
        g["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    if not funded:
        del g["alloc"][SENDER]
    return g


def attrs(slot, listed):
    return dict(timestamp=hex(12 * slot), slotNumber=hex(slot), prevRandao=ZERO,
                suggestedFeeRecipient=TO, targetGasLimit="0x1c9c380",
                parentBeaconBlockRoot=ZERO, withdrawals=[], inclusionListTransactions=listed)


def build(rpc, head, attributes):
    choice = rpc("engine_forkchoiceUpdatedV5", fc(head), attributes, None)
    assert choice["payloadStatus"]["status"] == "VALID"
    return rpc("engine_getPayloadV6", choice["payloadId"])


def payload(rpc, block, listed):
    return rpc("engine_newPayloadV6", block["executionPayload"], [], ZERO,
               block["executionRequests"], listed)


def check(root):
    with start(root, genesis=genesis(), extra=["--builder-gas-limit", "60000000"]) as rpc:
        first = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        caps = rpc("engine_exchangeCapabilities", [])
        for method in ("newPayloadV6", "forkchoiceUpdatedV5", "getInclusionListV1"):
            assert "engine_" + method in caps
        a = attrs(1, [])
        rpc("engine_forkchoiceUpdatedV5", fc(first), dict(a, timestamp="0x1"), error=-38005)
        rpc("engine_forkchoiceUpdatedV5", fc(first), dict(a, inclusionListTransactions=None),
            error=-38003)
        old = dict(a)
        del old["inclusionListTransactions"]
        rpc("engine_forkchoiceUpdatedV4", fc(first), old, error=-38005)
        rpc("engine_forkchoiceUpdatedV5", fc(first), old, error=-38003)
        # Inputs that produce identical payloads still require distinct build handles.
        def job(**changes):
            return rpc("engine_forkchoiceUpdatedV5", fc(first), dict(a, **changes))["payloadId"]

        def distinct_same_block(ids):
            assert len(set(ids)) == len(ids)
            results = [rpc("engine_getPayloadV6", pid) for pid in ids]
            assert results == [results[0]] * len(ids)

        distinct_same_block([job(targetGasLimit=hex(n)) for n in (1, 2)])
        # The consensus target wins even for zero, below the minimum gas limit.
        for target, expected in ((0, 29_970_705), (29_999_999, 29_999_999), (30_000_000, 30_000_000)):
            chosen = rpc("engine_getPayloadV6", job(targetGasLimit=hex(target)))
            assert int(chosen["executionPayload"]["gasLimit"], 16) == expected
        lists = [[], ["0x06c0"], ["0x06c0"] * 2, ["0x06c0", "0x03c0"], ["0x03c0", "0x06c0"]]
        ids = [job(inclusionListTransactions=items) for items in lists]
        distinct_same_block(ids)
        assert job(inclusionListTransactions=["0x06C0"]) == ids[1]
        assert job(targetGasLimit=a["targetGasLimit"], withdrawals=[]) == ids[0]
        # Custody validation precedes fork choice. A valid update does not
        # change the payload attributes or the Bogota inclusion list.
        rpc("engine_forkchoiceUpdatedV5", fc(first), a, "80" * 16, error=-32602)
        updated = rpc("engine_forkchoiceUpdatedV5", fc(first), a, "0x" + "80" * 16)
        assert updated["payloadId"] == ids[0]
        empty = build(rpc, first, a)
        encoded = empty["executionPayload"]
        rpc("engine_newPayloadV5", encoded, [], ZERO, empty["executionRequests"], error=-38005)
        rpc("engine_newPayloadV6", encoded, [], ZERO, empty["executionRequests"], [123], error=-32602)
        broken = dict(empty, executionPayload=dict(encoded, stateRoot=ZERO))
        reject = payload(rpc, broken, [HASH_CALL])
        assert reject["status"] == "INVALID" and reject["inclusionListSatisfied"] is None
        for items, wanted in [(["0x", "0x06c0", "0x03c0", "0xf8"], True),
                              ([HASH_CALL], False), ([], True)]:
            result = payload(rpc, empty, items)
            assert result["status"] == "VALID" and result["inclusionListSatisfied"] is wanted, result
            choice = rpc("engine_forkchoiceUpdatedV5", fc(encoded["blockHash"]), None)
            assert choice["payloadStatus"]["inclusionListSatisfied"] is wanted
        made = build(rpc, first, attrs(2, [HASH_CALL, HASH_CALL]))
        assert made["executionPayload"]["transactions"] == [HASH_CALL]
        assert payload(rpc, made, [HASH_CALL])["inclusionListSatisfied"]
        # Deliver the child to a fresh node before its parent.
        child = build(rpc, encoded["blockHash"], attrs(3, []))
    with tempfile.TemporaryDirectory() as scratch, start(Path(scratch), genesis=genesis()) as rpc:
        waiting = payload(rpc, child, [HASH_CALL])
        assert waiting["status"] == "SYNCING" and waiting["inclusionListSatisfied"] is None
        assert payload(rpc, empty, [])["status"] == "VALID"
        choice = rpc("engine_forkchoiceUpdatedV5", fc(child["executionPayload"]["blockHash"]), None)
        assert choice["payloadStatus"]["inclusionListSatisfied"] is False, choice


def retry(root):
    # Count writes on this disposable chain to distinguish a fast response
    # from a correct response obtained by running and saving the block again.
    with start(root, genesis=genesis()) as rpc:
        first = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        skipped = build(rpc, first, attrs(1, []))
    with closing(sqlite3.connect(root / "chain.sqlite")) as db:
        db.executescript("""
            CREATE TABLE outcomes(value BLOB);
            CREATE TRIGGER watch_list AFTER INSERT ON kv
            WHEN length(NEW.k)=33 AND substr(NEW.k,1,1)=x'69'
            BEGIN INSERT INTO outcomes VALUES(NEW.v); END;
        """)
    with start(root, genesis=genesis(), keep_alive=True) as rpc:
        block = skipped["executionPayload"]
        requests = skipped["executionRequests"]
        first_result = payload(rpc, skipped, [HASH_CALL])
        assert first_result["inclusionListSatisfied"] is False
        for items in ([HASH_CALL], [HASH_CALL, HASH_CALL, "0x06c0"]):
            assert payload(rpc, skipped, items) == first_result
        wrong = rpc("engine_newPayloadV6", block, [ZERO], ZERO, requests, [HASH_CALL])
        assert wrong["status"] == "INVALID" and wrong["inclusionListSatisfied"] is None
        for bad in (dict(block, stateRoot=ZERO), dict(block, blockAccessList="0x01"),
                    dict(block, transactions=["0x"])):
            assert payload(rpc, dict(skipped, executionPayload=bad), [HASH_CALL])["status"] == "INVALID"
        assert payload(rpc, skipped, [HASH_CALL]) == first_result
        # List changes must update the result even when the hash is unchanged.
        assert payload(rpc, skipped, [])["inclusionListSatisfied"] is True
        assert payload(rpc, skipped, [])["inclusionListSatisfied"] is True
        assert payload(rpc, skipped, [HASH_CALL]) == first_result
        status = rpc("engine_forkchoiceUpdatedV5", fc(block["blockHash"]), None)["payloadStatus"]
        assert status == first_result
        # The retry shortcut cannot generate an execution witness.
        witness = rpc("engine_newPayloadWithWitnessV6", block, [], ZERO, requests, [HASH_CALL])
        assert witness.pop("witness").startswith("0x") and witness == first_result
        assert payload(rpc, skipped, [HASH_CALL]) == first_result
    with closing(sqlite3.connect(root / "chain.sqlite")) as db:
        writes = [int.from_bytes(row[0], "big") for row in db.execute("SELECT value FROM outcomes ORDER BY rowid")]
        assert writes == [0, 1, 0, 0], writes


def restart(root):
    def choose(rpc, head, expected):
        status = rpc("engine_forkchoiceUpdatedV5", fc(head), None)["payloadStatus"]
        assert status["status"] == "VALID" and status["inclusionListSatisfied"] is expected, status

    with start(root, genesis=genesis()) as rpc:
        first = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        # Distinct siblings intentionally have different outcomes at the same height.
        skipped = build(rpc, first, attrs(1, []))
        included = build(rpc, first, attrs(2, [HASH_CALL]))
        left = skipped["executionPayload"]["blockHash"]
        right = included["executionPayload"]["blockHash"]
        assert left != right
        assert payload(rpc, skipped, [HASH_CALL])["inclusionListSatisfied"] is False
        assert payload(rpc, included, [HASH_CALL])["inclusionListSatisfied"] is True
        choose(rpc, right, True)
        child = build(rpc, right, attrs(3, []))
    # Abort only the last write of a new V6 import and a replacement outcome.
    # Neither the new header nor the updated result may become visible.
    with closing(sqlite3.connect(root / "chain.sqlite")) as db:
        db.execute("""CREATE TRIGGER fail_list BEFORE INSERT ON kv
                      WHEN length(NEW.k)=33 AND substr(NEW.k,1,1)=x'69'
                      BEGIN SELECT RAISE(ABORT, 'inclusion failure'); END""")
    with start(root, genesis=genesis()) as rpc:
        for block in (child, skipped):
            rpc("engine_newPayloadV6", block["executionPayload"], [], ZERO,
                block["executionRequests"], [], error=-32603)
        assert rpc("eth_getBlockByHash", child["executionPayload"]["blockHash"], False) is None
        choose(rpc, left, False)
    with closing(sqlite3.connect(root / "chain.sqlite")) as db:
        db.execute("DROP TRIGGER fail_list")
    with start(root, genesis=genesis()) as rpc:
        assert rpc("eth_getBlockByHash", child["executionPayload"]["blockHash"], False) is None
        assert payload(rpc, child, [])["inclusionListSatisfied"] is True
        choose(rpc, left, False)
        choose(rpc, right, True)
        # An invalid envelope for the same hash must not replace the valid result.
        broken = dict(skipped, executionPayload=dict(skipped["executionPayload"], stateRoot=ZERO))
        assert payload(rpc, broken, [])["status"] == "INVALID"
        choose(rpc, left, False)
        assert payload(rpc, skipped, [])["inclusionListSatisfied"] is True
    with start(root, genesis=genesis()) as rpc:
        choose(rpc, left, True)
        choose(rpc, right, True)
        # A valid pre-Bogota parent has no list constraints.
        choose(rpc, first, True)
        unknown = rpc("engine_forkchoiceUpdatedV5", fc("0x" + "f2" * 32), None)
        status = unknown["payloadStatus"]
        assert status["status"] == "SYNCING" and status["inclusionListSatisfied"] is None, status


def withdrawals(root):
    with start(root, genesis=genesis(False)) as rpc:
        first = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        a = attrs(1, [])
        a["withdrawals"] = [dict(address=SENDER, amount="0x3b9aca00", index="0x0", validatorIndex="0x1")]
        block = build(rpc, first, a)
        # A withdrawal cannot fund an omitted transaction in its own block.
        assert payload(rpc, block, [HASH_CALL])["inclusionListSatisfied"] is True
        child = build(rpc, block["executionPayload"]["blockHash"], attrs(2, []))
        assert payload(rpc, child, [HASH_CALL])["inclusionListSatisfied"] is False


if __name__ == "__main__":
    for test in [check, withdrawals, restart, retry]:
        with tempfile.TemporaryDirectory() as path:
            test(Path(path))
