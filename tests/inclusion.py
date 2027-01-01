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


def fork_aliases(root):
    # Ethrex chain_config_accepts_heze_and_bogota_aliases_for_hegota_time.
    # Reopen the same database with each spelling, including the two names
    # that would otherwise be invisible to the *Time fork-ID calculation.
    expected = genesis()["config"]
    reference = None
    for key in ("bogotaTime", "hegotaTime", "hezeTime", "heze_time", "bogota_time"):
        spec = genesis()
        spec["config"][key] = spec["config"].pop("bogotaTime")
        with start(root, genesis=spec, keep_alive=True) as rpc:
            assert rpc("debug_chainConfig") == expected
            config = rpc("eth_config")
            assert config["next"]["activationTime"] == 12
            assert config["current"]["forkId"] != config["next"]["forkId"]
            first = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            rpc("engine_forkchoiceUpdatedV5", fc(first), dict(attrs(1, []), timestamp="0x1"),
                error=-38005)
            proposal = build(rpc, first, attrs(1, []))
            assert payload(rpc, proposal, [])["status"] == "VALID"
            if reference is None:
                reference = config, proposal
            assert (config, proposal) == reference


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


def pruned_retry(root):
    from engine import RAW

    for expected, listed in ((False, [HASH_CALL, RAW]), (True, [])):
        path = root / str(expected)
        path.mkdir()
        with start(path, genesis=genesis(), extra=["--retain-states", "1"]) as rpc:
            first = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            proposal = build(rpc, first, attrs(1, []))
            block = proposal["executionPayload"]
            requests = proposal["executionRequests"]
            choice = fc(block["blockHash"], block["blockHash"])
            valid = payload(rpc, proposal, listed)
            assert valid["status"] == "VALID" and valid["inclusionListSatisfied"] is expected
            assert rpc("engine_forkchoiceUpdatedV5", choice, None)["payloadStatus"] == valid
            assert rpc("admin_prune")["oldestBlock"] == "0x1"
            result = payload(rpc, proposal, listed)
            assert result == valid, (result, valid)
            # Eligibility filtering is stable, but changing the ordered
            # eligible list requires a fresh check against the parent.
            assert payload(rpc, proposal, listed * 2 + ["0x06c0"]) == valid
            syncing = dict(status="SYNCING", latestValidHash=None, validationError=None,
                           inclusionListSatisfied=None)
            changed = [[], list(reversed(listed))] if listed else [[HASH_CALL]]
            for other in changed:
                assert payload(rpc, proposal, other) == syncing
            assert rpc("engine_newPayloadWithWitnessV6", block, [], ZERO, requests, listed) == syncing
            bad = rpc("engine_newPayloadV6", block, [ZERO], ZERO, requests, listed)
            assert bad["status"] == "INVALID" and bad["inclusionListSatisfied"] is None
            assert payload(rpc, proposal, listed) == valid
            assert rpc("engine_forkchoiceUpdatedV5", choice, None)["payloadStatus"] == valid
        with start(path, genesis=genesis()) as rpc:
            # Only FCU's outcome survives restart, not the list commitment.
            assert payload(rpc, proposal, listed) == syncing
            assert rpc("engine_forkchoiceUpdatedV5", choice, None)["payloadStatus"] == valid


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


def queued(root):
    def block_hash(block):
        return block["executionPayload"]["blockHash"]

    # Build real siblings so successful replay also proves which payloads fit.
    with start(root, genesis=genesis(), keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        parent = build(rpc, origin, attrs(1, []))
        assert payload(rpc, parent, [])["status"] == "VALID"
        middle = build(rpc, block_hash(parent), attrs(2, []))
        assert payload(rpc, middle, [])["status"] == "VALID"
        tip = build(rpc, block_hash(middle), attrs(3, []))
        siblings = [build(rpc, block_hash(parent), attrs(i, [])) for i in range(3, 131)]

    # Abort the first unsatisfied outcome, leaving the parent committed and
    # both descendants queued. Allow later replacements, even stale ones.
    recovery = root / "recovery"
    recovery.mkdir()
    with start(recovery, genesis=genesis()) as rpc:
        assert rpc("eth_blockNumber") == "0x0"
    with closing(sqlite3.connect(recovery / "chain.sqlite")) as db:
        db.executescript("""
            CREATE TRIGGER fail_initial BEFORE INSERT ON kv
            WHEN length(NEW.k)=33 AND substr(NEW.k,1,1)=x'69' AND NEW.v=x'00'
              AND NOT EXISTS (SELECT 1 FROM kv WHERE k=NEW.k)
            BEGIN SELECT RAISE(ABORT, 'first unsatisfied import'); END;
        """)
    with start(recovery, genesis=genesis(), keep_alive=True) as rpc:
        for block, listed in ((middle, [HASH_CALL]), (tip, [])):
            status = payload(rpc, block, listed)
            assert status["status"] == "SYNCING" and status["inclusionListSatisfied"] is None
        rpc("engine_newPayloadV6", parent["executionPayload"], [], ZERO,
            parent["executionRequests"], [], error=-32603)
        assert rpc("eth_getBlockByHash", block_hash(parent), False) is not None
        assert rpc("eth_getBlockByHash", block_hash(middle), False) is None
        answer = payload(rpc, middle, [])
        assert answer["status"] == "VALID" and answer["inclusionListSatisfied"] is True
        tip_status = rpc("engine_forkchoiceUpdatedV5", fc(block_hash(tip)), None)["payloadStatus"]
        assert tip_status["status"] == "VALID" and tip_status["inclusionListSatisfied"] is True
        assert rpc("engine_forkchoiceUpdatedV5", fc(block_hash(middle)), None)["payloadStatus"] == answer
    with start(recovery, genesis=genesis()) as rpc:
        assert rpc("engine_forkchoiceUpdatedV5", fc(block_hash(middle)), None)["payloadStatus"] == answer

    # The 129th submission connects the selected chain in either arrival order.
    # A further sibling must not displace the head or its buffered parent.
    for first, second in ((middle, tip), (tip, middle)):
        with tempfile.TemporaryDirectory() as path, start(
                Path(path), genesis=genesis(), keep_alive=True) as rpc:
            def defer(block):
                status = payload(rpc, block, [HASH_CALL] if block is tip else [])
                assert status["status"] == "SYNCING" and status["inclusionListSatisfied"] is None

            defer(first)
            choice = fc(block_hash(tip))
            status = rpc("engine_forkchoiceUpdatedV5", choice, None)["payloadStatus"]
            assert status["status"] == "SYNCING" and status["inclusionListSatisfied"] is None
            for sibling in siblings[:-1]:
                defer(sibling)
            defer(second)
            defer(siblings[-1])
            assert payload(rpc, parent, [])["status"] == "VALID"
            assert rpc("eth_syncing") is False
            assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == block_hash(tip)
            status = rpc("engine_forkchoiceUpdatedV5", choice, None)["payloadStatus"]
            assert status["status"] == "VALID" and status["inclusionListSatisfied"] is False
            for i, block in enumerate(siblings):
                found = rpc("eth_getBlockByHash", block_hash(block), False) is not None
                assert found == (i >= 2), i


def proposal_recovery(root):
    from engine import LOG_CALLS
    from frame import signed
    from wallet import AUTH, DEV_FILE, DYNAMIC, PREFIX

    second, other = LOG_CALLS[1]
    key = root / "dev.wallet"
    key.touch(mode=0o600)
    key.write_text(PREFIX + format(2, "064x") + "\n")
    # Sign nonce one of the second public development account for the
    # EIP-7702 case. Its pooled nonce zero will be consumed by an authorization.
    with start(root, genesis=genesis(), extra=("--wallet-key", key)) as rpc:
        successor = dict(DYNAMIC, nonce="0x1", value="0x0")
        successor["from"] = second
        next_other = rpc("eth_signTransaction", successor)["raw"]
    key.write_text(DEV_FILE)

    for case in ("gas", "funds", "revert", "refund", "frame", "boundary", "authorization"):
        directory = root / case
        directory.mkdir()
        spec = dict(genesis(), gasLimit=hex(100_000))
        if case == "refund":
            spec["alloc"]["0x" + "09" * 20]["code"] = "0x5f5f5500"  # Clear an existing slot.
        if case in ("frame", "authorization"):
            spec["gasLimit"] = hex(1_000_000)
            spec["config"]["bogotaTime"] = 0
        with start(directory, genesis=spec, extra=("--testing", "--wallet-key", key),
                   keep_alive=True) as rpc:
            head = rpc("eth_getBlockByNumber", "latest", False)["hash"]

            def bid(nonce, gas, amount=0, to=second, **extra):
                tx = dict(DYNAMIC, nonce=hex(nonce), gas=hex(gas), value=hex(amount), to=to, **extra)
                return rpc("eth_signTransaction", tx)["raw"]

            if case == "authorization":
                first = bid(0, 500_000, to=TO, authorizationList=[AUTH])
                order = [first, other, next_other]
                expected = [first, next_other]
                listed = [other]
            else:
                if case == "funds":
                    # Both transfers are affordable against the parent alone.
                    first, middle = bid(0, 30_000, 6 * 10**17), bid(1, 30_000, 5 * 10**17)
                elif case == "frame":
                    # The frame uses 183600 state gas. The middle nonce
                    # still fits in regular gas but not the state dimension.
                    first, middle = signed(0)[0], bid(1, 900_000)
                elif case == "refund":
                    # EIP-7778 reserves 27104 pre-refund gas. Using the 21684
                    # from the receipt would incorrectly admit the next nonce.
                    first, middle = bid(0, 30_000, to="0x" + "09" * 20), bid(1, 75_000)
                elif case == "revert":
                    first, middle = bid(0, 25_000, to="0x" + "0a" * 20), bid(1, 90_000)
                else:
                    # The first call uses 15000 gas. At exactly 85000 remaining
                    # the second fits, but the last sender cannot fit after three.
                    first, middle = bid(0, 25_000), bid(1, 85_000 if case == "boundary" else 90_000)
                later = bid(2, 25_000)
                order = [first, middle, later, other]
                expected = order[:3] if case == "boundary" else [first, other]
                listed = [] if case == "boundary" else [middle, later]

            ids = [rpc("eth_sendRawTransaction", raw) for raw in order]
            a = dict(attrs(1, listed), targetGasLimit=spec["gasLimit"])
            made = build(rpc, head, a)
            block = made["executionPayload"]
            assert block["transactions"] == expected, case
            assert rpc("txpool_status") == dict(pending=hex(len(order)), queued="0x0")
            # Exact replay must produce the same BAL, roots, fees and requests.
            # The original explicit list must still be rejected in full.
            del a["inclusionListTransactions"]
            rpc("testing_buildBlockV1", head, a, order, error=-32000)
            assert rpc("testing_buildBlockV1", head, a, expected) == made
            result = payload(rpc, made, listed)
            assert result["status"] == "VALID" and result["inclusionListSatisfied"]
            tip = block["blockHash"]
            assert rpc("engine_forkchoiceUpdatedV5", fc(tip), None)["payloadStatus"]["status"] == "VALID"
            if case == "revert":
                assert rpc("eth_getTransactionReceipt", ids[0])["status"] == "0x0"
            if case == "refund":
                assert int(rpc("eth_getTransactionReceipt", ids[0])["gasUsed"], 16) == 21_684
                assert int(block["gasUsed"], 16) == 27_104 + 16_517
            if case == "gas":
                assert rpc("txpool_status")["pending"] == "0x2"
                retry = build(rpc, tip, attrs(2, []))
                assert retry["executionPayload"]["transactions"] == [middle, later]
                assert payload(rpc, retry, [])["status"] == "VALID"


def proposal_limits(root):
    from engine import LOG_CALLS
    from wallet import DEV_FILE, DYNAMIC

    wallet = root / "dev.wallet"
    wallet.touch(mode=0o600)
    wallet.write_text(DEV_FILE)
    other = LOG_CALLS[1][1]
    for reason in ("gas", "fee", "blob"):
        directory = root / reason
        directory.mkdir()
        spec = dict(genesis(), gasLimit=hex(100_000))
        a = dict(attrs(1, []), targetGasLimit=hex(100_000))
        first = dict(DYNAMIC, nonce="0x0", value="0x0")
        if reason == "gas":
            a["targetGasLimit"] = hex(5000)
            first.update(gas=spec["gasLimit"], maxFeePerGas=hex(875_000_000))
        elif reason == "fee":
            spec["gasUsed"] = hex(75_000)
            first["maxFeePerGas"] = spec["baseFeePerGas"]
        else:
            # BPO2 and EIP-7918 raise the blob fee from 1 to 2 wei.
            spec.update(excessBlobGas=hex(61 * 131072), blobGasUsed=hex(21 * 131072))
            first.update(maxFeePerBlobGas="0x1", blobs=["0x" + "00" * 131072])

        with start(directory, genesis=spec, extra=("--wallet-key", wallet), keep_alive=True) as rpc:
            head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            low = rpc("eth_signTransaction", first)["raw"]
            next_tx = dict(DYNAMIC, nonce="0x1", gas=hex(25_000), value="0x0")
            later = rpc("eth_signTransaction", next_tx)["raw"]
            low_id = rpc("eth_sendRawTransaction", low)
            rpc("eth_sendRawTransaction", later)
            rpc("eth_sendRawTransaction", other)
            listed = [rpc("eth_getRawTransactionByHash", low_id), later]
            # The child cannot include nonce zero. Its successor must not
            # hide a later independent sender or be removed from the pool.
            made = build(rpc, head, dict(a, inclusionListTransactions=listed))
            block = made["executionPayload"]
            assert block["transactions"] == [other], reason
            assert made["blobsBundle"]["blobs"] == []
            assert rpc("txpool_status") == dict(pending="0x3", queued="0x0")
            result = payload(rpc, made, listed)
            assert result["status"] == "VALID" and result["inclusionListSatisfied"]
            if reason == "gas":
                assert int(block["gasLimit"], 16) == 99_904
                # Same parent, gas limit and base fee exactly match both caps.
                retry = build(rpc, head, dict(a, targetGasLimit=spec["gasLimit"]))
                assert retry["executionPayload"]["transactions"] == [low, later, other]
                assert payload(rpc, retry, [])["status"] == "VALID"
            elif reason == "fee":
                assert int(block["baseFeePerGas"], 16) == 1_062_500_000
                head = block["blockHash"]
                assert rpc("engine_forkchoiceUpdatedV5", fc(head), None)["payloadStatus"]["status"] == "VALID"
                assert rpc("txpool_status")["pending"] == "0x2"
                retry = build(rpc, head, attrs(2, []))
                assert retry["executionPayload"]["transactions"] == [low, later]
                assert payload(rpc, retry, [])["status"] == "VALID"
            else:
                assert rpc("eth_blobBaseFee") == "0x2"
                bid = dict(first, maxFeePerGas=hex(4_000_000_000),
                           maxPriorityFeePerGas="0x2", maxFeePerBlobGas="0x2")
                signed = rpc("eth_signTransaction", bid)
                txid = rpc("eth_sendRawTransaction", signed["raw"])
                bare = rpc("eth_getRawTransactionByHash", txid)
                retry = build(rpc, head, a)
                # Replacement moves this sender's second pool slot after the other sender.
                assert retry["executionPayload"]["transactions"] == [bare, other, later]
                assert retry["blobsBundle"]["blobs"] == first["blobs"]
                hashes = signed["tx"]["blobVersionedHashes"]
                status = rpc("engine_newPayloadV6", retry["executionPayload"], hashes,
                             ZERO, retry["executionRequests"], [])
                assert status["status"] == "VALID"


def selection(root):
    from bogota_tracing import install
    from engine import LOG_CALLS
    from frame import signed
    from wallet import DEV_FILE, DYNAMIC, LEGACY

    wallet = root / "dev.wallet"
    wallet.write_text(DEV_FILE)
    wallet.chmod(0o600)
    other = LOG_CALLS[1][1]
    method = "engine_getInclusionListV1"

    def node(name):
        directory = root / name
        directory.mkdir()
        return start(directory, genesis=genesis(), extra=("--wallet-key", wallet), keep_alive=True)

    def activate(rpc):
        return install(rpc, rpc("eth_getBlockByNumber", "latest", False)["hash"], attrs(1, []))["hash"]

    def wire(rpc, template, nonce, size=None):
        tx = dict(template, nonce=hex(nonce), gas="0xf4240")
        raw = rpc("eth_signTransaction", tx)["raw"]
        if size is None:
            return raw
        # Account for the RLP length prefix and the variable signature length.
        padding = size - (len(raw) - 2) // 2
        for _ in range(5):
            raw = rpc("eth_signTransaction", dict(tx, data="0x" + "00" * padding))["raw"]
            delta = size - (len(raw) - 2) // 2
            if not delta:
                return raw
            padding += delta
        raise AssertionError("unable to construct transaction of requested length")

    with node("frames") as rpc:
        head = activate(rpc)
        frame, frame_id = signed(0)
        # Frame transactions in a consensus list have no force, even if
        # their signatures are valid. An ordinary omitted transfer still counts.
        listed = [frame, other, signed(1)[0]]
        block = build(rpc, head, attrs(2, listed))
        assert block["executionPayload"]["transactions"] == [other]
        assert payload(rpc, block, listed)["inclusionListSatisfied"] is True
        empty = build(rpc, head, attrs(2, []))
        assert payload(rpc, empty, listed)["inclusionListSatisfied"] is False
        assert payload(rpc, empty, [frame])["inclusionListSatisfied"] is True
        later = wire(rpc, DYNAMIC, 1)
        later_id = rpc("eth_sendRawTransaction", later)
        assert rpc(method) == []
        other_id = rpc("eth_sendRawTransaction", other)
        assert rpc("eth_sendRawTransaction", frame) == frame_id
        assert rpc("txpool_status") == {"pending": "0x3", "queued": "0x0"}
        assert rpc(method) == [other]
        # Local list policy must leave normal payload assembly intact.
        result = install(rpc, head, attrs(3, []))
        assert result["transactions"] == [frame_id, other_id, later_id]
        assert rpc(method) == []

    with node("limit") as rpc:
        activate(rpc)
        first = wire(rpc, LEGACY, 0, 7960)
        second = wire(rpc, DYNAMIC, 1, 232)
        for raw in (second, first, other):
            rpc("eth_sendRawTransaction", raw)
        assert rpc(method) == [first, second]  # Exactly 8 KiB, across both envelopes.
        higher = dict(DYNAMIC, maxFeePerGas=hex(3_000_000_000), maxPriorityFeePerGas="0x2")
        rpc("eth_sendRawTransaction", wire(rpc, higher, 1, 233))
        rpc("eth_sendRawTransaction", wire(rpc, DYNAMIC, 2))
        # Nonce two fits but depends on a transaction that missed by one byte.
        assert rpc(method) == [first, other]
        assert rpc("txpool_status")["pending"] == "0x4"

    with node("oversize") as rpc:
        activate(rpc)
        first = wire(rpc, LEGACY, 0, 8193)
        later = wire(rpc, DYNAMIC, 1)
        for raw in (first, later, other):
            rpc("eth_sendRawTransaction", raw)
        assert rpc(method) == [other]
        replacement = wire(rpc, dict(LEGACY, gasPrice=hex(3_000_000_000)), 0)
        rpc("eth_sendRawTransaction", replacement)
        assert rpc(method) == [replacement, other, later]


if __name__ == "__main__":
    for test in [proposal_recovery, proposal_limits, selection, fork_aliases, check, withdrawals,
                 restart, retry, pruned_retry, queued]:
        with tempfile.TemporaryDirectory() as path:
            test(Path(path))
