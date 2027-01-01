"""Trace and simulate Engine-imported Bogota blocks on either execution backend."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from unittest.mock import patch

from bogota_preimages import check_preimages
from engine import HASH_CONTRACT, LOG_CALLS, LOG_CONTRACT, SENDER, TO, ZERO, fc, start
from inclusion import attrs, build, genesis, payload
from tracing import PREIMAGE, check_budgets, check_mux, check_response_budget, check_simulation_validation


def install(rpc, parent, attributes):
    block = build(rpc, parent, attributes)
    status = payload(rpc, block, attributes["inclusionListTransactions"])
    assert status["status"] == "VALID" and status["inclusionListSatisfied"], status
    head = block["executionPayload"]["blockHash"]
    assert rpc("engine_forkchoiceUpdatedV5", fc(head), None)["payloadStatus"]["status"] == "VALID"
    return rpc("eth_getBlockByHash", head, False)


def test_deploy_over_storage(client):
    """EELS clears storage at CREATE entry and restores it on rollback."""
    from wallet import DEV_FILE

    code = "60005460005260206000f3"
    # Copy slot zero to slot one before depositing the storage reader.
    # Slot two is written back to its old value. Slot three is untouched.
    init = "60005460015560096002556a" + code + "600052600b6015f3"
    fail = "600960005560006000fd"
    factory, salted, outer = ("0x" + f"{n:02x}" * 20 for n in (0xb1, 0xb2, 0xb3))
    cases = [(None, init), (None, fail), (factory, init), (factory, fail),
             (salted, init), (salted, fail), (outer, init)]
    committed = {0, 2, 4}
    spec = genesis()
    for addr, op, end in ((factory, "365f5ff0", "00"), (salted, "60ff365f5ff5", "00"),
                          (outer, "365f5ff0", "5f5ffd")):
        spec["alloc"][addr] = dict(code="0x365f5f37" + op + end, nonce="0x1", balance="0x0")

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        signer, chain = root / "signer", root / "chain"
        signer.mkdir()
        chain.mkdir()
        key = root / "dev.wallet"
        key.write_text(DEV_FILE)
        key.chmod(0o400)
        with start(signer, client, extra=("--wallet-key", str(key))) as rpc:
            def digest(data):
                return rpc("web3_sha3", "0x" + data)[2:]

            def create(addr, nonce):
                return "0x" + digest("d694" + addr[2:] + (f"{nonce:02x}" if nonce else "80"))[-40:]

            def create2(data):
                return "0x" + digest("ff" + salted[2:] + f"{255:064x}" + digest(data))[-40:]

            targets = [create(SENDER, 0), create(SENDER, 1), create(factory, 1), create(factory, 2),
                       create2(init), create2(fail), create(outer, 1)]
            raws = []
            for i, (dest, data) in enumerate(cases):
                tx = {"from": SENDER, "to": dest, "nonce": hex(i), "gas": "0x180000",
                      "gasPrice": "0x77359400", "input": "0x" + data, "value": "0x0"}
                raws.append(rpc("eth_signTransaction", tx)["raw"])

        seeded = (42, 77, 9, 33)
        for target in targets:
            spec["alloc"][target] = {"balance": "0x7",
                                     "storage": {hex(i): hex(n) for i, n in enumerate(seeded)}}
        with start(chain, client, spec, keep_alive=True) as rpc:
            parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            head = install(rpc, parent, attrs(1, raws))
            assert len(head["transactions"]) == len(cases)
            receipts = rpc("eth_getBlockReceipts", "latest")
            assert [r["status"] for r in receipts] == ["0x0" if i in (1, 6) else "0x1"
                                                       for i in range(len(cases))]
        # Reopen the database to check actual persisted state and replay.
        with start(chain, client, spec, keep_alive=True) as rpc:
            assert rpc("eth_getBlockByNumber", "latest", False) == head
            changes = rpc("reth_getBalanceChangesInBlock", head["hash"])
            assert changes[SENDER] == rpc("eth_getBalance", SENDER, "latest")
            assert all(target not in changes for target in targets)
            # Prefix replay must see the cleared slots of the first CREATE
            # and the original storage of the second, reverted CREATE.
            keys = [rpc("web3_sha3", f"0x{j:064x}") for j in range(4)]
            for index, target, values in ((0, targets[0], seeded), (1, targets[0], (0, 0, 9, 0)),
                                          (2, targets[1], seeded)):
                rows = {k: dict(key=None, value=f"0x{n:064x}") for k, n in zip(keys, values) if n}
                page = rpc("debug_storageRangeAt", head["hash"], index, target, "0x", 4)
                assert page == dict(storage=rows, nextKey=None), (index, page)
            # Each target is touched once. The inclusive replay must expose
            # deployed code on success and the original storage on revert.
            for index, target in enumerate(targets[:2]):
                for debug, eth in (("debug_accountAt", "eth_getAccount"),
                                   ("debug_accountInfoAt", "eth_getAccountInfo")):
                    assert rpc(debug, head["hash"], index, target) == rpc(eth, target, "latest")
            for i, target in enumerate(targets):
                success = i in committed
                assert rpc("eth_getBalance", target, "latest") == "0x7"
                assert rpc("eth_getCode", target, "latest") == ("0x" + code if success else "0x"), i
                expected = (0, 0, 9, 0) if success else seeded
                slots = tuple(int(rpc("eth_getStorageAt", target, hex(j), "latest"), 16)
                              for j in range(4))
                assert slots == expected, (i, slots, expected)
            rows = rpc("trace_replayBlockTransactions", "latest", ["trace"])
            assert [r["transactionHash"] for r in rows] == head["transactions"]
            # BAL compares the writes with the state at transaction entry.
            # Clearing slot one is a write. Restoring slot two is a read.
            bal = {row["address"]: row for row in rpc("eth_getBlockAccessList", "latest")}
            for i, target in enumerate(targets):
                row = bal[target]
                reads = (0, 2) if i in committed else (0, 1, 2) if i == 6 else (0,)
                assert [int(key, 16) for key in row["storageReads"]] == list(reads)
                writes = [{"key": f"0x{1:064x}", "changes": [{"index": hex(i + 1), "value": ZERO}]}]
                assert row["storageChanges"] == (writes if i in committed else [])
            assert head["hash"] == "0x3ab8cd7eaf17a7cad052ccb160a5ac3b6a4e97150dfb2e857cbc8376359d50c9"


def test_calls(rpc, backend):
    parent = rpc("eth_getBlockByNumber", "latest", False)
    block = install(rpc, parent["hash"], attrs(1, [raw for _, raw in LOG_CALLS]))
    from tracing import check_parity_overrides
    check_parity_overrides(rpc, opcodes=backend is not None)
    txs = block["transactions"]
    assert len(txs) == 2
    with_logs = dict(tracer="callTracer", tracerConfig={"withLog": True})
    diff = dict(tracer="prestateTracer", tracerConfig={"diffMode": True})
    children = {"callTracer": with_logs["tracerConfig"], "flatCallTracer": {},
                "prestateTracer": diff["tracerConfig"], "4byteTracer": {}}
    mux = dict(tracer="muxTracer", tracerConfig=children)
    for options in [with_logs, {}, diff, {"tracer": "flatCallTracer"}, {"tracer": "4byteTracer"}, mux]:
        full = rpc("debug_traceBlockByHash", block["hash"], options)
        assert rpc("debug_traceBlockByNumber", "latest", options) == full
        for i, tx in enumerate(txs):
            trace = rpc("debug_traceTransaction", tx, options)
            assert full[i] == {"txHash": tx, "result": trace}, (full[i], trace)
            if options == mux:
                for name, config in children.items():
                    solo = dict(tracer=name, tracerConfig=config)
                    assert trace[name] == rpc("debug_traceTransaction", tx, solo)
            if options == with_logs:
                assert [log["index"] for log in trace["logs"]] == [2 * i, 2 * i + 1]
                assert trace["gasUsed"] == rpc("eth_getTransactionReceipt", tx)["gasUsed"]
                assert "regularGasUsed" in trace and "stateGasUsed" in trace
            if not options:
                assert [row["op"] for row in trace["structLogs"]].count("LOG1") == 2
                assert trace["gas"] == int(rpc("eth_getTransactionReceipt", tx)["gasUsed"], 16)

    call = {"from": SENDER, "to": LOG_CONTRACT, "input": "0x01234567ffee"}
    opts = {"stateOverrides": {LOG_CONTRACT: {"code": "0x602a5f5260205ff3"}}}
    def check(**options):
        return rpc("debug_traceCall", call, "latest", dict(opts, **options))

    if backend:
        for options in [dict(tracer=PREIMAGE),
                        dict(tracer="muxTracer", tracerConfig={PREIMAGE: {}, "noopTracer": {}})]:
            want = {} if options["tracer"] == PREIMAGE else {PREIMAGE: {}, "noopTracer": {}}
            assert rpc("debug_traceCall", call, "latest", options) == want
            assert rpc("debug_traceTransaction", txs[0], options) == want
            rows = [dict(txHash=tx, result=want) for tx in txs]
            assert rpc("debug_traceBlockByNumber", "latest", options) == rows
            assert rpc("debug_traceBlockByHash", block["hash"], options) == rows

    assert check(tracer="4byteTracer") == {"0x01234567-2": 1}
    assert check(**mux) == {k: check(tracer=k, tracerConfig=v) for k, v in children.items()}
    assert check(tracer="callTracer")["output"] == "0x" + "00" * 31 + "2a"
    steps = check(limit=2, disableStack=True)["structLogs"]
    assert len(steps) == 2 and all("stack" not in row for row in steps), steps
    assert check(enableMemory=True)["structLogs"][-1]["memory"]
    assert check(tracer="callTracer", blockOverrides={"gasLimit": "0x10000"})["gas"] == "0x10000"
    costly = dict(enableMemory=True, stateOverrides={LOG_CONTRACT: dict(code="0x" + "5f50" * 40)})
    rpc("debug_traceCall", call, "latest", costly, error=-32000)
    limited = rpc("debug_traceCall", call, "latest", dict(costly, limit=32))
    assert len(limited["structLogs"]) == 32
    before = check(txIndex="0x1", **diff)
    assert before["post"][SENDER]["nonce"] == 1
    assert check(**diff)["post"][SENDER]["nonce"] == 2
    assert check(tracer="prestateTracer", tracerConfig={"disableCode": True})[LOG_CONTRACT].get("code") is None
    rpc("debug_traceCall", call, "latest", dict(txIndex="0x2"), error=-32000)
    rpc("debug_traceCall", call, "latest", dict(tracer="unknown"), error=-32000)
    # An unrelated valid precompile override must leave ordinary code alone.
    plain = rpc("debug_traceCall", call, "latest", {})
    assert plain == rpc("debug_traceCall", call, "latest",
                        dict(stateOverrides={"0x" + "00" * 19 + "04": {"code": "0x00"}}))
    assert rpc("eth_getBlockByNumber", "latest", False) == block
    assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x1"


def test_time_overrides(rpc):
    # Genesis is Amsterdam. The two-transaction block and pending candidate
    # are Bogota. VOUCH is undefined in Amsterdam, even at the same address.
    head = rpc("eth_getBlockByNumber", "latest", False)
    call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x20000"}
    state = {LOG_CONTRACT: {"code": "0x60015fa5425f524a60205260405ff3"}}
    fee = (1 << 192) + 42
    for stamp, tag in ((12, "earliest"), (11, "latest"), (11, "pending")):
        env = dict(time=hex(stamp), blobBaseFee=hex(fee))
        opts = dict(blockOverrides=env, stateOverrides=state)
        steps = rpc("debug_traceCall", call, tag, opts)
        tree = rpc("debug_traceCall", call, tag, dict(opts, tracer="callTracer"))
        # Compare execution to a synthetic block on the original parent.
        plan = dict(blockStateCalls=[dict(calls=[call], **opts)])
        result, = rpc("eth_simulateV1", plan, "earliest")[0]["calls"]
        assert steps["gas"] == int(tree["gasUsed"], 16) == int(result["gasUsed"], 16)
        assert steps["returnValue"] == result["returnData"]
        if stamp == 12:
            gas = rpc("eth_estimateGas", call, tag, state, env)
            assert int(gas, 16) == steps["gas"]
            output = rpc("eth_call", dict(call, gas=gas), tag, state, env)
            assert not steps["failed"] and result["status"] == "0x1"
            assert tree["output"] == output == steps["returnValue"] == f"0x{stamp:064x}{fee:064x}"
            assert steps["structLogs"][2]["op"] == "VOUCH"
            rpc("eth_call", dict(call, gas=hex(int(gas, 16) - 1)), tag, state, env, error=-32000)
        else:
            # An EVM failure returns a trace instead of an RPC error.
            assert steps["failed"] and result["status"] == "0x0" and "invalid opcode" in tree["error"]
            for method in ("eth_call", "eth_estimateGas"):
                err = rpc(method, call, tag, state, env, error=-32000)
                assert err["message"] == result["error"]["message"] == "undefined instruction"
        # A moved precompile needs the target VM's dispatch map.
        identity = "0x" + "00" * 19 + "04"
        moved = {identity: dict(movePrecompileToAddress=TO)}
        data = dict(to=TO, input="0x123456")
        gas = rpc("eth_estimateGas", data, tag, moved, env)
        assert rpc("eth_call", dict(data, gas=gas), tag, moved, env) == data["input"]
        moved_trace = rpc("debug_traceCall", data, tag, dict(opts, stateOverrides=moved))
        assert moved_trace["returnValue"] == data["input"]
    assert rpc("eth_call", data, "latest") == "0x"
    assert rpc("eth_getBlockByNumber", "latest", False) == head
    assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, "latest") == ZERO

    # Frame fields must follow the call's fork in both directions.
    sender = "0x" + "5e" * 20
    verify = dict(mode="0x1", flags="0x3", executionGas="0x90ba", stateGas="0x0", value="0x0", data="0x")
    action = dict(verify, mode="0x0", flags="0x0", executionGas="0xc350", target=TO)
    frame = {"type": "0x6", "from": sender, "frames": [verify, action]}
    state = {sender: dict(balance=hex(10**18), code="0x600360006000aa"), TO: dict(code="0x6005545000")}
    flags = ["trace", "stateDiff", "vmTrace"]
    for tag, env in (("earliest", {"timestamp": "0xc"}), ("latest", {"time": "0xb"})):
        opts = dict(stateOverrides=state, blockOverrides=env)
        if tag == "earliest":
            assert rpc("eth_call", frame, tag, state, env) == "0x"
            assert rpc("eth_estimateGas", frame, tag, state, env) == hex(100000)
            # The RPC allowance exceeds either block gas pool. The LEVM
            # capacity precheck must report the same invalid envelope as
            # a call with an explicit allowance below the block limit.
            for gas in ({}, {"gas": hex(100000)}):
                bad = dict(frame, blobVersionedHashes=[ZERO], **gas)
                for method in ("eth_call", "eth_estimateGas"):
                    rpc(method, bad, tag, state, env, error=-32000)
                rpc("eth_createAccessList", bad, "latest", state, error=-32000)
                rpc("debug_traceCall", bad, tag, opts, error=-32000)
            trace = rpc("debug_traceCall", frame, tag, opts)
            assert not trace["failed"] and "APPROVE" in [s["op"] for s in trace["structLogs"]]
            one = rpc("trace_call", frame, flags, tag, state, env)
            assert one["vmTrace"]["ops"][0]["sub"]["ops"][-1]["op"] == "APPROVE"
            assert rpc("trace_callMany", [[frame, flags]], tag, state, env) == [one]
        else:
            for method in ("eth_call", "eth_estimateGas"):
                rpc(method, frame, tag, state, env, error=-32602)
            rpc("debug_traceCall", frame, tag, opts, error=-32602)
            rpc("trace_call", frame, flags, tag, state, env, error=-32602)
            rpc("trace_callMany", [[frame, flags]], tag, state, env, error=-32602)


def test_parity_time_overrides(rpc):
    def word(n):
        return f"0x{n:064x}"

    # Increment the shared slot and return its value with TIMESTAMP,
    # BLOBBASEFEE, BASEFEE and NUMBER. VOUCH distinguishes Amsterdam from Bogota.
    code = "0x5f54600101805f555f52426020524a604052486060524360805260a05ff3"
    identity = "0x" + "00" * 19 + "04"
    recipient = "0x" + "dd" * 20
    state = {LOG_CONTRACT: dict(code=code, stateDiff={ZERO: word(41)}),
             HASH_CONTRACT: dict(code="0x60015fa5425f5260205ff3"),
             identity: dict(movePrecompileToAddress=TO)}
    call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x20000", "gasPrice": "0xc"}
    echo = dict(call, to=TO, input="0x123456")
    flags = ["trace", "stateDiff", "vmTrace"]
    calls = [call, dict(call, to=HASH_CONTRACT), echo, dict(echo, to=identity), call]
    batch = [[tx, flags] for tx in calls]
    fee = (1 << 192) + 42
    for tag, stamp in (("earliest", 12), ("latest", 11), ("pending", 11)):
        nonce = rpc("eth_getTransactionCount", SENDER, tag)
        env = dict(time=hex(stamp), blobBaseFee=hex(fee), baseFeePerGas="0xb",
                   number="0x1234", feeRecipient=recipient)
        one = rpc("trace_call", call, flags, tag, state, env)
        first, vouch, moved, source, last = rpc("trace_callMany", batch, tag, state, env)
        wrapped = dict(stateOverrides=state, blockOverrides=env)
        assert rpc("trace_call", call, flags, tag, wrapped) == one
        assert rpc("trace_callMany", batch, tag, wrapped) == [first, vouch, moved, source, last]
        assert first == one
        assert first["stateDiff"][SENDER]["nonce"]["*"]["from"] == nonce
        # One wei tip per gas. The sender also pays the overridden base fee.
        tip = int(first["stateDiff"][recipient]["balance"]["+"], 16)
        paid = first["stateDiff"][SENDER]["balance"]["*"]
        assert int(paid["from"], 16) - int(paid["to"], 16) == 12 * tip
        for i, row in enumerate((first, last), 41):
            assert row["output"] == word(i + 1) + f"{stamp:064x}{fee:064x}{11:064x}{0x1234:064x}"
            assert row["vmTrace"]["code"] == code
            assert row["stateDiff"][LOG_CONTRACT]["storage"][ZERO] == {
                "*": {"from": word(i), "to": word(i + 1)}}
        assert moved["output"] == echo["input"] and source["output"] == "0x"
        if stamp == 12:
            assert vouch["output"] == word(stamp) and vouch["vmTrace"]["ops"][2]["op"] == "VOUCH"
        else:
            assert vouch["output"] == "0x" and vouch["trace"][0]["error"] == "Bad instruction"
        # An invalid later call aborts the request and leaves no moves or writes.
        rpc("trace_callMany", batch + [[dict(call, gasPrice="0x1"), flags]], tag, state, env, error=-32000)
        rpc("trace_call", call, flags, tag, {**state, TO: dict(code="0x00")}, env, error=-32000)
        rpc("trace_rawTransaction", LOG_CALLS[0][1], flags, tag, state, env, error=-32602)
        assert rpc("trace_call", echo, [], tag, None, env)["output"] == "0x"
        assert rpc("eth_getTransactionCount", SENDER, tag) == nonce
        assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, tag) == ZERO


def test_override_bounds(client):
    for key in ("amsterdamTime", "bpo2Time"):
        for selected, target in ((0, 12), (12, 11)):
            spec = genesis()
            spec["timestamp"] = hex(selected)
            spec["config"][key] = 12
            with tempfile.TemporaryDirectory() as d, start(Path(d), client, spec, keep_alive=True) as rpc:
                call, env = dict(to=TO), dict(time=hex(target))
                batch = [[call, []]]
                for method, args in (("eth_call", [call]), ("eth_estimateGas", [call]),
                                     ("trace_call", [call, []]), ("trace_callMany", [batch])):
                    err = rpc(method, *args, "latest", None, env, error=-32000)
                    assert err["message"] == "block override crosses fork activation"
                    if method.startswith("trace_"):
                        assert rpc(method, *args, "latest", dict(blockOverrides=env), error=-32000) == err
                err = rpc("debug_traceCall", call, "latest", dict(blockOverrides=env), error=-32000)
                assert err["message"] == "block override crosses fork activation"


def test_override_prefix(client):
    # Two signed transactions execute VOUCH and record TIMESTAMP in slot 0.
    # It stays 1 if VOUCH is unavailable, and becomes 12 on Bogota.
    for activation, target, stored in ((12, 11, 12), (24, 24, 1)):
        spec = genesis()
        spec["config"]["bogotaTime"] = activation
        spec["alloc"][LOG_CONTRACT].update(code="0x60015fa5425f5500", storage={"0x0": "0x1"})
        with tempfile.TemporaryDirectory() as tmp, start(Path(tmp), client, spec, keep_alive=True) as rpc:
            parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            if activation == 12:
                head = install(rpc, parent, attrs(1, [raw for _, raw in LOG_CALLS]))
            else:
                for _, raw in LOG_CALLS:
                    rpc("eth_sendRawTransaction", raw)
                a = attrs(1, [])
                del a["inclusionListTransactions"]
                choice = rpc("engine_forkchoiceUpdatedV4", fc(parent), a)
                block = rpc("engine_getPayloadV6", choice["payloadId"])
                status = rpc("engine_newPayloadV5", block["executionPayload"], [], ZERO,
                             block["executionRequests"])
                assert status["status"] == "VALID"
                child = block["executionPayload"]["blockHash"]
                assert rpc("engine_forkchoiceUpdatedV4", fc(child), None)["payloadStatus"]["status"] == "VALID"
                head = rpc("eth_getBlockByNumber", "latest", False)
            assert len(head["transactions"]) == 2
            # Only the new call sees the override. Read the prefix state,
            # overridden timestamp and the real hash of the selected block.
            env = dict(time=hex(target), number="0x2")
            state = {LOG_CONTRACT: dict(code="0x5f545f524260205260014060405260605ff3")}
            for index, slot in ((0, 1), (1, stored)):
                opts = dict(txIndex=hex(index), blockOverrides=env, stateOverrides=state)
                trace = rpc("debug_traceCall", dict(to=LOG_CONTRACT), "latest", opts)
                assert trace["returnValue"] == f"0x{slot:064x}{target:064x}" + head["hash"][2:]
            # Parity calls always begin at the selected post-state.
            batch = [[dict(to=LOG_CONTRACT), []]] * 2
            pair = rpc("trace_callMany", batch, "latest", state, env)
            expected = f"0x{stored:064x}{target:064x}" + head["hash"][2:]
            assert [row["output"] for row in pair] == [expected, expected]
            assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, "latest") == f"0x{stored:064x}"
            assert rpc("eth_getBlockByNumber", "latest", False) == head


def test_revert_reasons(rpc):
    # The contract reverts with all its calldata. Include Geth's TestUnpackRevert
    # examples and the "no" used by eth-rattle's engine integration test.
    echo = {"code": "0x365f5f37365ffd"}
    overrides = {LOG_CONTRACT: echo}
    error = "08c379a0" + f"{32:064x}"

    def string(data):
        return error + f"{len(data):064x}" + data.hex().ljust(64, "0")

    def panic(code):
        return "4e487b71" + f"{code:064x}"

    big = (1 << 255) + 0x11
    request = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x400000"}
    cases = [(string(b"no"), "no"), (string(b"revert reason"), "revert reason"),
             (string("déjà vu".encode()), "déjà vu"), (string(b""), ""),
             (panic(0), "generic panic"), (panic(0x11), "arithmetic underflow or overflow"),
             (panic(0xff), "unknown panic code: 0xff"), (panic(big), f"unknown panic code: {big:#x}"),
             ("08c379a1", None), ("4e487b71" + "00" * 31, None),
             ("08c379a0" + "ff" * 32 + "00" * 32, None), (error + "ff" * 32, None),
             (string(b"\xff"), None), (string(b"a" * 4096), "a" * 4096),
             (string(b"a\0b"), None), (string(b"a" * 4097), None)]
    for payload, reason in cases:
        call = dict(request, input="0x" + payload)
        message = "execution reverted" + (": " + reason if reason is not None else "")
        expected = {"code": 3, "message": message, "data": call["input"]}
        for method in ("eth_call", "eth_estimateGas"):
            assert rpc(method, call, "latest", overrides, error=3) == expected, (method, reason)
        plan = dict(blockStateCalls=[dict(calls=[call], stateOverrides=overrides)])
        result = rpc("eth_simulateV1", plan, "latest")[0]["calls"][0]
        assert result["status"] == "0x0" and result["error"] == expected, reason
        trace = rpc("debug_traceCall", call, "latest", dict(tracer="callTracer", stateOverrides=overrides))
        assert trace["error"] == "execution reverted" and trace["output"] == call["input"]
        if reason:
            assert trace["revertReason"] == reason
        else:
            assert "revertReason" not in trace

    # A successful parent catches the child's panic. Only the child gets a reason.
    parent = "0x365f5f375f5f365f5f73" + HASH_CONTRACT[2:] + "5af15000"
    state = {LOG_CONTRACT: {"code": parent}, HASH_CONTRACT: echo}
    call = dict(request, input="0x" + panic(0x12))
    config = {"callTracer": {"includePrecompiles": False}, "4byteTracer": {}}
    opts = dict(tracer="muxTracer", tracerConfig=config, stateOverrides=state)
    tree = rpc("debug_traceCall", call, "latest", opts)["callTracer"]
    assert "error" not in tree and "revertReason" not in tree
    assert tree["calls"][0]["revertReason"] == "division or modulo by zero"


def test_opcode_faults(rpc):
    # execution-apis opcode-tracer.yaml, StructLog gasCost/error/refund/storage.
    def word(n):
        return f"0x{n:064x}"

    def trace(code, child="00", **options):
        state = {
            LOG_CONTRACT: dict(code="0x" + code, state={ZERO: word(17), word(2): word(34)}),
            HASH_CONTRACT: dict(code="0x" + child, state={word(1): word(51)}),
        }
        call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x80000"}
        return rpc("debug_traceCall", call, "latest", dict(options, stateOverrides=state))

    # Read slot zero, call the child with empty input/output, read slot two.
    def nested(op, child, gas=0x8000, **options):
        code = "5f54505f5f5f5f73" + HASH_CONTRACT[2:] + f"61{gas:04x}" + op + "5060025400"
        result = trace(code, child, **options)
        assert not result["failed"]
        return result["structLogs"]

    # STATICCALL reads a different contract. Its write-protected SSTORE
    # fails without contributing a slot to either account's snapshot.
    rows = nested("fa", "60015450602a60035500", disableStack=True)
    assert all("stack" not in s for s in rows)
    assert [s["storage"] for s in rows if "storage" in s] == [
        {ZERO: word(17)}, {word(1): word(51)}, {ZERO: word(17), word(2): word(34)}]
    fault, = [s for s in rows if "error" in s]
    assert fault["op"] == "SSTORE" and fault["depth"] == 2 and fault["error"]
    assert fault["gasCost"] == 0 and "storage" not in fault

    # DELEGATECALL shares the parent's storage. A stipend-sized grant
    # rejects the write, whereas a successful write changes later snapshots.
    for gas, value in ((2300, 17), (0x8000, 42)):
        rows = nested("f4", "602a5f5500", gas)
        load, store, after = [s for s in rows if s["op"] in ("SLOAD", "SSTORE")]
        assert load["storage"] == {ZERO: word(17)}
        assert after["storage"] == {ZERO: word(value), word(2): word(34)}
        if gas == 2300:
            assert store["error"] and store["gasCost"] == 0 and "storage" not in store
        else:
            assert store["storage"] == {ZERO: word(42)} and "error" not in store
        hidden = nested("f4", "602a5f5500", gas, disableStorage=True)
        assert hidden == [{k: v for k, v in s.items() if k != "storage"} for s in rows]

    # The refund from clearing an existing slot appears on the following step.
    *_, clear, stop = trace("5f5f5500")["structLogs"]
    assert "refund" not in clear and stop["refund"] > 0

    # The child inherits the parent's clear of slot zero, then clears slot
    # two in the same contract. Only a successful child keeps both refunds.
    delegate = "5f5f5f5f73" + HASH_CONTRACT[2:] + "5af45000"
    refund = stop["refund"]
    for halt, retained in (("00", 2), ("5f5ffd", 1), ("fe", 1)):
        result = trace("5f5f55" + delegate, "5f600255" + halt)
        assert not result["failed"]
        rows = result["structLogs"]
        child = [s for s in rows if s["depth"] == 2]
        assert child[0]["refund"] == child[2]["refund"] == refund
        assert child[2]["op"] == "SSTORE" and child[-1]["refund"] == 2 * refund
        assert rows[-1]["op"] == "STOP" and rows[-1]["refund"] == retained * refund

    # REVERT expands memory by one word, then rolls back. Only an actual
    # memory-expansion failure should label the instruction as exceptional.
    reverted = trace("60015ffd")
    assert reverted["failed"] and reverted["returnValue"] == "0x00"
    for rows in (reverted["structLogs"], nested("fa", "60015ffd")):
        step, = [s for s in rows if s["op"] == "REVERT"]
        assert step["gasCost"] == 3 and all("error" not in s for s in rows)
    fault, = [s for s in nested("fa", "63ffffffff5ffd") if "error" in s]
    assert fault["op"] == "REVERT" and fault["error"] and fault["gasCost"] == 0

    # With no state-gas reservoir, a new slot spills its entire allocation
    # into execution gas. Crediting it on rollback must not negate REVERT's
    # own memory cost. Check both the top-level and caught child rollback.
    allocate = "600160015560015ffd"
    direct, caught = trace(allocate), trace(delegate, allocate)
    assert direct["failed"] and direct["returnValue"] == "0x00"
    assert not caught["failed"] and caught["structLogs"][-1]["op"] == "STOP"
    for result, depth in ((direct, 1), (caught, 2)):
        steps = [s for s in result["structLogs"] if s["depth"] == depth]
        assert steps[2]["op"] == "SSTORE" and steps[2]["gas"] - steps[3]["gas"] == 12100 + 64 * 1530
        assert steps[-1]["op"] == "REVERT" and steps[-1]["gasCost"] == 3
        assert all("error" not in s for s in steps)


def test_step_limits(client):
    # Every signed transaction exceeds both capture limits. Reaching an
    # explicit prefix must not prevent the second transaction from executing.
    chain = genesis()
    chain["alloc"][LOG_CONTRACT]["code"] = "0x" + "5f50" * 2050 + "00"
    with tempfile.TemporaryDirectory() as tmp, start(Path(tmp), client, chain, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)
        block = install(rpc, parent["hash"], attrs(1, [raw for _, raw in LOG_CALLS]))
        txs = block["transactions"]
        assert len(txs) == 2
        queries = [("debug_traceTransaction", txs[1]), ("debug_traceBlockByNumber", "latest"),
                   ("debug_traceBlockByHash", block["hash"])]
        for method, key in queries:
            for opts in [{}, {"limit": 4097}, {"enableMemory": True},
                         {"enableReturnData": True, "limit": 65}]:
                error = rpc(method, key, opts, error=-32000)
                assert "step budget" in error["message"], error
            reply = rpc(method, key, {"enableMemory": True, "limit": 64})
            rows = reply if method != "debug_traceTransaction" else [dict(txHash=key, result=reply)]
            assert [x["txHash"] for x in rows] == ([txs[1]] if method == "debug_traceTransaction" else txs)
            for row in rows:
                assert len(row["result"]["structLogs"]) == 64
                receipt = rpc("eth_getTransactionReceipt", row["txHash"])
                assert int(receipt["gasUsed"], 16) == row["result"]["gas"]
        full = rpc("debug_traceTransaction", txs[0], {"limit": 4096})
        assert len(full["structLogs"]) == 4096 and not full["failed"]
        assert rpc("eth_getBlockByNumber", "latest", False) == block


def test_simulated_timestamp_bounds(rpc):
    maximum = (1 << 64) - 1
    reader = {LOG_CONTRACT: dict(code="0x425f5260205ff3")}

    def block(stamp=None, number=None):
        env = {}
        if stamp is not None:
            env["time"] = hex(stamp)
        if number is not None:
            env["number"] = hex(number)
        return dict(blockOverrides=env, calls=[dict(to=LOG_CONTRACT)])

    def simulate(start, last, error=None):
        first = dict(block(start), stateOverrides=reader)
        plan = dict(blockStateCalls=[first, last], returnFullTransactions=True)
        return rpc("eth_simulateV1", plan, "earliest", error=error)

    # A caller can specify a smaller final step than the automatic 12s.
    for gap, last in ((12, block()), (1, block(maximum)), (13, block(maximum, 3))):
        blocks = simulate(maximum - gap, last)
        times = [maximum - 13, maximum - 1, maximum] if gap == 13 else [maximum - gap, maximum]
        assert [int(b["timestamp"], 16) for b in blocks] == times
        assert blocks[-1]["parentHash"] == blocks[-2]["hash"]
        assert blocks[-1]["transactions"][0]["blockTimestamp"] == hex(maximum)
        assert blocks[-1]["calls"][0]["returnData"] == f"0x{maximum:064x}"

    # Check both automatic and inserted timestamps before arithmetic.
    simulate(maximum - 11, block(), error=-38021)
    simulate(maximum - 11, block(maximum, 3), error=-38021)
    simulate(maximum - 23, block(maximum, 4), error=-38021)
    simulate(maximum, block(maximum), error=-38021)
    simulate(maximum - 1, block(1), error=-38021)
    simulate(maximum - 1, block(maximum + 1), error=-32602)


def test_simulated_slots(client):
    from blobs import data
    from frame import rlp

    # Empty gap blocks let us check the exact header hash and encoded size.
    fields = ("parentHash sha3Uncles miner stateRoot transactionsRoot receiptsRoot logsBloom "
              "difficulty number gasLimit gasUsed timestamp extraData mixHash nonce baseFeePerGas "
              "withdrawalsRoot blobGasUsed excessBlobGas parentBeaconBlockRoot requestsHash "
              "blockAccessListHash").split()
    numbers = {"difficulty", "number", "gasLimit", "gasUsed", "timestamp", "baseFeePerGas",
               "blobGasUsed", "excessBlobGas"}
    for amsterdam, bogota, slot in ((12, 12, None), (12, 25, None), (0, 25, 0), (0, 25, 127)):
        spec = genesis()
        spec["config"].update(amsterdamTime=amsterdam, bogotaTime=bogota)
        if slot is not None:
            spec["slotNumber"] = hex(slot)
        # VOUCH, then return SLOTNUM, BLOCKHASH(2) and TIMESTAMP.
        spec["alloc"][LOG_CONTRACT]["code"] = "0x60015fa54b5f526002406020524260405260605ff3"
        call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x10000", "gasPrice": hex(2 * 10**9)}
        row = dict(blockOverrides=dict(number="0x3", time="0x19"), calls=[call])
        with tempfile.TemporaryDirectory() as d, start(Path(d), client, spec, keep_alive=True) as rpc:
            head = rpc("eth_getBlockByNumber", "latest", False)
            for strict in (False, True):
                plan = dict(blockStateCalls=[row], validation=strict)
                first, second, third = rpc("eth_simulateV1", plan, "latest")
                parent = head
                for i, block in enumerate((first, second, third), 1):
                    assert block["parentHash"] == parent["hash"]
                    parent = block
                    header = [int(block[k], 16) if k in numbers else data(block[k]) for k in fields]
                    if slot is None:
                        assert "slotNumber" not in block
                    else:
                        assert block["slotNumber"] == hex(slot + i)
                        header.append(slot + i)
                    assert block["hash"] == rpc("web3_sha3", "0x" + rlp(header).hex())
                    if i < 3:
                        assert int(block["size"], 16) == len(rlp([header, [], [], []]))
                value = 0 if slot is None else slot + 3
                result, = third["calls"]
                assert result["status"] == "0x1"
                assert result["returnData"] == f"0x{value:064x}" + second["hash"][2:] + f"{25:064x}"
            assert rpc("eth_getBlockByNumber", "latest", False) == head


def test_rattle_queue_activation(client, rattle):
    # The two upstream schedules deploy different registration queues.
    # Compare one simulation crossing activation with four Engine imports.
    for name in ("genesis.json", "genesis-1.json"):
        path = rattle / "bin/client/tests" / name
        spec = json.loads(path.read_bytes())
        timestamp = int(spec["timestamp"], 16)
        activation = spec["config"]["bogotaTime"]
        assert timestamp + 24 < activation <= timestamp + 36
        with tempfile.TemporaryDirectory() as root, start(Path(root), client, path, keep_alive=True) as rpc:
            rows = [dict(blockOverrides=dict(feeRecipient=TO)) for _ in range(4)]
            plan = dict(blockStateCalls=rows, validation=True)
            simulated = rpc("eth_simulateV1", plan, "earliest")
            assert len(simulated) == 4 and rpc("eth_blockNumber") == "0x0"
            parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            for slot, expected in enumerate(simulated, 1):
                when = timestamp + 12 * slot
                attributes = attrs(slot, [])
                attributes.update(timestamp=hex(when), targetGasLimit=spec["gasLimit"])
                if when < activation:
                    del attributes["inclusionListTransactions"]
                    choice = rpc("engine_forkchoiceUpdatedV4", fc(parent), attributes)
                    assert choice["payloadStatus"]["status"] == "VALID", choice
                    proposal = rpc("engine_getPayloadV6", choice["payloadId"])
                    block = proposal["executionPayload"]
                    status = rpc("engine_newPayloadV5", block, [], ZERO, proposal["executionRequests"])
                    assert status["status"] == "VALID", status
                    actual = rpc("eth_getBlockByHash", block["blockHash"], False)
                else:
                    actual = install(rpc, parent, attributes)
                for key in ("stateRoot", "blockAccessListHash", "requestsHash", "hash"):
                    assert expected[key] == actual[key], (name, slot, key, expected[key], actual[key])
                parent = actual["hash"]


def test_simulated_request_queues(client):
    # EIP-8483 moved both contracts between the two Hegota devnets.
    # Explicit version 0 must win even with both deployments present.
    old = ("0x0000a087e18201adfab5f03b33cb571f7e158344",
           "0x00001d225e8c1148b8f9c412a514727f9808ee20")
    current = ("0x8874c93c00294137fc7f76089058d1cdf40a8483",
               "0xb02e5e352e1abbd14ebb6968110cac90270b8483")
    for version in (None, 0, 1):
        spec = genesis()
        if version is not None:
            spec["config"]["hegotaDevnet"] = version
        for marker, address in enumerate(old + current, 1):
            if version is None and address in current:
                del spec["alloc"][address]
                continue
            # Store and return a distinct marker. The wrong queue changes
            # the requests commitment, state root and block access list.
            code = f"0x60{marker:02x}5f5560{marker:02x}5f5260205ff3"
            spec["alloc"][address] = dict(balance="0x0", code=code)
        offset = 2 if version == 1 else 0
        requests = [bytes([kind]) + (offset + i).to_bytes(32, "big")
                    for i, kind in enumerate((5, 6), 1)]
        digest = hashlib.sha256(b"".join(hashlib.sha256(r).digest() for r in requests))
        with tempfile.TemporaryDirectory() as root, start(Path(root), client, spec) as rpc:
            parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            row = dict(blockOverrides=dict(feeRecipient=TO))
            bad = dict(calls=[dict(to=TO, chainId="0x1")])
            rpc("eth_simulateV1", dict(blockStateCalls=[bad]), "latest", error=-32000)
            plan = dict(blockStateCalls=[row], validation=True)
            simulated, = rpc("eth_simulateV1", plan, "latest")
            assert simulated["requestsHash"] == "0x" + digest.hexdigest(), version
            assert rpc("eth_blockNumber") == "0x0"
            actual = install(rpc, parent, attrs(1, []))
            for key in ("requestsHash", "stateRoot", "blockAccessListHash", "hash"):
                assert simulated[key] == actual[key], (version, key, simulated[key], actual[key])


def test_simulation(rpc):
    from simulation_limits import check_simulation_options
    check_simulation_options(rpc)
    # Re-execute the two signed log transactions as calls at the fork
    # boundary. Their unsigned envelopes have different transaction hashes.
    actual = rpc("eth_getBlockByNumber", "latest", True)
    calls = [{k: tx[k] for k in ("from", "to", "gas", "gasPrice", "nonce", "input")}
             for tx in actual["transactions"]]
    spec = dict(calls=calls, blockOverrides={"feeRecipient": TO})
    opts = dict(blockStateCalls=[spec], validation=True, returnFullTransactions=True)
    replay = rpc("eth_simulateV1", opts, "earliest")[0]
    for field in ("stateRoot", "receiptsRoot", "requestsHash", "blockAccessListHash",
                  "gasUsed", "logsBloom"):
        assert replay[field] == actual[field], (field, replay[field], actual[field])
    assert [tx["type"] for tx in replay["transactions"]] == ["0x0", "0x0"]
    logs = [log for result in replay["calls"] for log in result["logs"]]
    assert [log["logIndex"] for log in logs] == ["0x0", "0x1", "0x2", "0x3"]

    # Increment and return slot zero twice. The second call sees the first
    # block's write, and BLOCKHASH sees its computed header. A reverted call
    # in between still consumes a nonce but contributes no write.
    counter = "0x60015f54015f555f545f5260205ff3"
    call = {"from": SENDER, "to": LOG_CONTRACT}
    first = dict(calls=[call, dict(call, to="0x" + "0a" * 20)],
                 stateOverrides={LOG_CONTRACT: {"code": counter}})
    second = dict(calls=[call, dict(call, to=HASH_CONTRACT, input="0x" + "00" * 31 + "02")])
    options = dict(blockStateCalls=[first, second], returnFullTransactions=True, returnTrieLog=True)
    one, two = rpc("eth_simulateV1", options, "latest")
    assert int(one["calls"][0]["returnData"], 16) == 1
    assert one["calls"][1]["error"]["code"] == 3 and not one["calls"][1]["logs"]
    assert int(two["calls"][0]["returnData"], 16) == 2
    assert two["calls"][1]["returnData"] == one["hash"] == two["parentHash"]
    assert int(two["transactions"][0]["nonce"], 16) == 3
    assert one["hash"][2:] in one["trieLog"]
    assert rpc("eth_getBlockByNumber", "latest", True) == actual
    assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x1"
    assert rpc("eth_getStorageAt", LOG_CONTRACT, "0x0", "latest") == ZERO
    stored = dict(call, to="0x" + "09" * 20)
    access = rpc("eth_createAccessList", stored, "latest")
    assert dict(address=stored["to"], storageKeys=[ZERO]) in access["accessList"]
    assert int(access["gasUsed"], 16) > 0

    def invalid(call, error, strict=False):
        opts = dict(blockStateCalls=[dict(calls=[call])], validation=strict)
        rpc("eth_simulateV1", opts, "latest", error=error)

    invalid(dict(call, gas="0x1"), -38013)
    invalid(dict(call, gas="0xffffffff"), -38015)
    invalid(dict(call, chainId="0x7a68"), -32000)
    invalid(call, -38012, True)
    invalid(dict(call, authorizationList=[dict(authority=SENDER)]), -32602)


def test_estimates(rpc):
    # Genesis is Amsterdam. The imported block is Bogota.
    for tag in ("0x0", "latest"):
        def quote(call, state):
            gas = rpc("eth_estimateGas", call, tag, state)
            assert rpc("eth_call", dict(call, gas=gas), tag, state) == "0x"
            return int(gas, 16)

        call = {"from": SENDER, "to": TO}
        transfer = dict(call, value="0x1")
        assert quote(dict(transfer, to=SENDER), {}) == 12000
        assert quote(call, {}) == 15000
        assert quote(transfer, {TO: {"balance": "0x1"}}) == 21000
        fresh = "0x" + "d3" * 20
        assert quote(dict(transfer, to=fresh), {}) > 21000  # New account state gas.
        rpc("eth_estimateGas", dict(call, gas=hex(14999)), tag, error=-32000)

        # The recipient only has code in the overlay. Its second SLOAD
        # depends on GAS, so the high trial's cost is insufficient.
        branch = {TO: {"code": "0x5f545061b0005a10600c57005b60015400"}}
        gas = quote(dict(call, gas="0x10000"), branch)
        rpc("eth_call", dict(call, gas=hex(gas - 1)), tag, branch, error=-32000)
        assert gas > 15000

        # Reserve the maximum blob price before the execution budget.
        # Replay a variation of Ethrex's 0.01 ETH funded calldata case.
        price, blob_price = 10**9, 45 * 10**9
        hashes = ["0x01" + "00" * 30 + f"{i:02x}" for i in range(1, 4)]
        blob = dict(call, maxFeePerGas=hex(price), maxPriorityFeePerGas="0x0",
                    maxFeePerBlobGas=hex(blob_price), blobVersionedHashes=hashes[:1])
        data = dict(blob, to=SENDER, value="0x1", input="0x0102030405060708")
        assert quote(data, {SENDER: {"balance": hex(10**16)}}) == 12000 + 8 * 64

        # The ceiling includes value. Even one wei less cannot pay for
        # this transfer. Access-list generation sees the same funded state.
        blob.update(value="0x1", blobVersionedHashes=hashes)
        needed = 1 + 21000 * price + 3 * 131072 * blob_price
        state = {SENDER: {"balance": hex(needed)}, TO: {"balance": "0x1"}}
        assert quote(blob, state) == 21000
        result = rpc("eth_createAccessList", dict(blob, gas=hex(21000)), tag, state)
        assert result == {"gasUsed": hex(21000), "accessList": []}
        state[SENDER]["balance"] = hex(needed - 1)
        rpc("eth_estimateGas", blob, tag, state, error=-32000)
        # A fee product wider than uint256 cannot be paid from any balance.
        state[SENDER]["balance"] = hex(2**256 - 1)
        rpc("eth_estimateGas", dict(blob, maxFeePerBlobGas=hex(2**255)), tag, state, error=-32000)


def test_access_list(rpc):
    call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x10000"}
    one = "0x" + "00" * 31 + "01"
    original = rpc("eth_getStorageAt", LOG_CONTRACT, "0x0", "latest")

    def entry(address, *slots):
        return dict(address=address, storageKeys=list(slots))

    def check(state, expected, request=call):
        result = rpc("eth_createAccessList", request, "latest", state)
        assert result["accessList"] == expected and "error" not in result, result
        # Replaying with the *returned* list must neither expand it nor change
        # the gas. Compare against a separately executed top-level call.
        warmed = dict(request, accessList=expected)
        assert rpc("eth_createAccessList", warmed, "latest", state) == result
        trace = rpc("debug_traceCall", warmed, "latest", dict(stateOverrides=state, tracer="callTracer"))
        assert "error" not in trace and trace["gasUsed"] == result["gasUsed"], (result, trace)
        return trace

    # BALANCE reads an account without accessing its storage.
    target = HASH_CONTRACT[2:]
    check({LOG_CONTRACT: {"code": "0x73" + target + "3100"}}, [entry(HASH_CONTRACT)])

    # The fee transfer alone does not name the beneficiary. An explicit
    # BALANCE(COINBASE) does, despite EIP-3651 warming it before execution.
    stop = {LOG_CONTRACT: {"code": "0x00"}}
    check(stop, [])
    check({LOG_CONTRACT: {"code": "0x413100"}}, [entry(TO)])
    check(stop, [entry(TO)], dict(call, accessList=[entry(TO)]))

    # The precompile exclusion follows the actual dispatch table. Moving
    # identity clears it at 4 and installs it at 0x43 for this request only.
    identity, moved, cold = (f"0x{x:040x}" for x in (4, 0x43, 0xdd))
    code = {LOG_CONTRACT: {"code": "0x6004315060433100"}}
    check({**code, identity: dict(movePrecompileToAddress=moved)}, [entry(identity)])
    check(code, [entry(moved)])
    check({**code, identity: {"code": "0x00"}}, [entry(identity), entry(moved)])

    # Just enough gas for the canonical list. Regular calls still charge
    # duplicate entries as required by EIP-2930.
    for prior, expected in [([entry(identity), entry(SENDER), entry(LOG_CONTRACT)], []),
                            ([entry(cold)] * 2, [entry(cold)]),
                            ([entry(LOG_CONTRACT, one, one)], [entry(LOG_CONTRACT, one)])]:
        exact = check(stop, expected, dict(call, accessList=expected))["gasUsed"]
        request = dict(call, accessList=prior, gas=exact)
        check(stop, expected, request)
        rpc("eth_call", request, "latest", stop, error=-32000)

    # 1,000 gas cannot pay a cold read. The first failed instruction must
    # contribute its operands so the child can finish on the warmed pass.
    capped = "0x" + "5f" * 5 + "73" + target + "6103e8f15000"
    def child(code, expected, parent=capped):
        state = {LOG_CONTRACT: {"code": parent}, HASH_CONTRACT: {"code": "0x" + code}}
        return check(state, expected)["calls"][0]

    accounts = [entry(cold), entry(HASH_CONTRACT)]
    ops = ["60dd31", "60dd3b", "60dd3f", "5f5f5f60dd3c"]
    ops += ["5f" * n + "60dd5a" + op for n, op in [(5, "f1"), (5, "f2"), (4, "f4"), (4, "fa")]]
    for op in ops:
        assert "error" not in child(op + "00", accounts), op
    assert "error" not in child("60015400", [entry(HASH_CONTRACT, one)])
    # DELEGATECALL uses the caller's storage. An SSTORE below the stipend
    # and an unaffordable SENDALL still expose their attempted operands.
    delegate = "0x" + "5f" * 4 + "73" + target + "6103e8f45000"
    assert "error" not in child("60015400", [entry(HASH_CONTRACT), entry(LOG_CONTRACT, one)], delegate)
    assert "error" in child("5f60015500", [entry(HASH_CONTRACT, one)])
    assert "error" in child("60ddff", accounts)

    # A child reads two slots then reverts. Retain both, including the cold
    # slot, and preserve caller-supplied entries while removing duplicates.
    parent = "0x5f5f5f5f5f73" + target + "5af15000"
    state = {LOG_CONTRACT: {"code": parent}, HASH_CONTRACT: {"code": "0x5f5450600154505f5ffd"}}
    prior = [entry(TO, ZERO), entry(HASH_CONTRACT, ZERO), entry(TO, ZERO)]
    trace = check(state, [entry(TO, ZERO), entry(HASH_CONTRACT, ZERO, one)], dict(call, accessList=prior))
    assert trace["calls"][0]["error"] == "execution reverted"

    # With no list the gas after SLOAD(0) is above 0xb000. Charging intrinsic
    # gas for the new access list opens a second branch that reads slot one.
    state = {LOG_CONTRACT: {"code": "0x5f545061b0005a10600c57005b60015400"}}
    for initial, count in [([], 1), ([entry(LOG_CONTRACT, ZERO)], 2)]:
        steps = rpc("debug_traceCall", dict(call, accessList=initial), "latest", {"stateOverrides": state})
        assert sum(step["op"] == "SLOAD" for step in steps["structLogs"]) == count
    check(state, [entry(LOG_CONTRACT, ZERO, one)])

    # Clearing storage earns a refund. gasUsed is what the caller spent.
    check({LOG_CONTRACT: {"code": "0x5f5f5500", "stateDiff": {ZERO: one}}}, [entry(LOG_CONTRACT, ZERO)])
    # SLOAD(GAS()) reaches a distinct key on each pass. Bound the search.
    moving = {LOG_CONTRACT: {"code": "0x5a5400"}}
    err = rpc("eth_createAccessList", dict(call, gas="0x100000"), "latest", moving, error=-32000)
    assert "did not stabilize" in err["message"]
    check(stop, [])  # The next request must see no previous tracer or keys.
    assert rpc("eth_getStorageAt", LOG_CONTRACT, "0x0", "latest") == original


def test_wide_call_prices(rpc):
    # GASPRICE, the sender's balance after prepayment, and BASEFEE.
    code = "0x3a5f5233316020524860405260605ff3"
    gas = 0x50000
    tx = {"from": SENDER, "to": LOG_CONTRACT, "gas": hex(gas)}
    head = rpc("eth_getBlockByNumber", "latest", False)
    base = int(head["baseFeePerGas"], 16)
    # Even a 64-bit tip can exceed 64 bits when added to the base fee.
    for cap, tip in [((1 << 64) - base, (1 << 64) - base), ((1 << 64) - 1, (1 << 64) - 1),
                     (1 << 64, 1),
                     ((1 << 200) + 79, (1 << 96) + 3)]:
        call = dict(tx, maxFeePerGas=hex(cap), maxPriorityFeePerGas=hex(tip))
        price = min(cap, base + tip)
        balance = gas * cap
        state = {LOG_CONTRACT: dict(code=code), SENDER: dict(balance=hex(balance))}
        expected = "0x" + f"{price:064x}{balance - gas * price:064x}{base:064x}"
        assert rpc("eth_call", call, "latest", state) == expected
        estimate = rpc("eth_estimateGas", call, "latest", state)
        assert rpc("eth_call", dict(call, gas=estimate), "latest", state).startswith("0x" + f"{price:064x}")
        opts = dict(stateOverrides=state)
        steps = rpc("debug_traceCall", call, "latest", opts)
        assert steps["returnValue"] == expected and steps["gas"] == int(estimate, 16)
        tree = rpc("debug_traceCall", call, "latest", dict(opts, tracer="callTracer"))
        assert tree["output"] == expected
        flags = ["trace", "stateDiff", "vmTrace"]
        item = rpc("trace_call", call, flags, "latest", state)
        assert item["output"] == expected
        paid = item["stateDiff"][SENDER]["balance"]["*"]
        assert int(paid["from"], 16) - int(paid["to"], 16) == price * int(estimate, 16)
        # Balance validation uses the cap, even when execution pays less.
        state[SENDER]["balance"] = hex(balance - 1)
        rpc("eth_call", call, "latest", state, error=-32000)
        rpc("debug_traceCall", call, "latest", opts, error=-32000)
        state[SENDER]["balance"] = hex(int(estimate, 16) * cap - 1)
        rpc("eth_estimateGas", call, "latest", state, error=-32000)
    for bad, error in [(dict(maxPriorityFeePerGas="0x1"), -32000),
                       (dict(maxFeePerGas=hex(1 << 256)), -32602),
                       (dict(gasPrice="0x1", maxFeePerGas=hex(1 << 128)), -32602)]:
        rpc("debug_traceCall", dict(tx, **bad), "latest", {}, error=error)
    rpc("eth_createAccessList", dict(tx, gasPrice=hex(1 << 256),
                                     blobVersionedHashes=["0x01" + "00" * 31]), "latest", error=-32602)
    assert rpc("eth_getBlockByNumber", "latest", False) == head


def test_access_list_fees(rpc):
    # Geth api_test.go TestCreateAccessListFeeDefaults and
    # TestCreateAccessListBlobFeeDefault. A fee opcode selects the SLOAD
    # key so an incorrect default is visible even if gasUsed agrees.
    call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x10000"}
    blob = dict(call, blobVersionedHashes=["0x01" + "00" * 31])
    premium = int(rpc("eth_maxPriorityFeePerGas"), 16)
    for tag in ("earliest", "latest"):
        head = rpc("eth_getBlockByNumber", tag, False)
        base = int(head["baseFeePerGas"], 16)
        assert head["excessBlobGas"] == "0x0"
        method = "eth_createAccessList"
        unfunded = {"from": "0x" + "ce" * 20, "to": TO}
        assert rpc(method, unfunded, tag) == dict(accessList=[], gasUsed=hex(15000))
        rpc(method, dict(unfunded, value="0x1"), tag, error=-32000)

        def check(request, expected, opcode, key, balance=None):
            state = {LOG_CONTRACT: dict(code="0x" + opcode + "545000")}
            if balance is not None:
                state[SENDER] = dict(balance=hex(balance))
            result = rpc(method, request, tag, state)
            assert result == rpc(method, expected, tag, state)
            assert result["accessList"] == [dict(address=LOG_CONTRACT, storageKeys=[f"0x{key:064x}"])]
            assert "error" not in result
            if balance is not None:
                state[SENDER]["balance"] = hex(balance - 1)
                rpc(method, request, tag, state, error=-32000)

        priority = dict(call, maxPriorityFeePerGas="0x1")
        check(priority, dict(priority, maxFeePerGas=hex(2 * base + 1)), "3a", base + 1)
        # Repeated access-list trials must retain the entire fee pair.
        wide = (1 << 128) + 3
        partial = dict(call, maxPriorityFeePerGas=hex(wide))
        check(partial, dict(partial, maxFeePerGas=hex(2 * base + wide)), "3a", base + wide,
              (2 * base + wide) * int(call["gas"], 16))
        priced = dict(blob, maxFeePerGas=hex(2 * base + premium))
        full = dict(priced, maxPriorityFeePerGas=hex(premium), maxFeePerBlobGas="0x2")
        check(priced, full, "3a", base + premium)
        check(priced, full, "4a", 1)
        partial = dict(blob, maxPriorityFeePerGas="0x1")
        costs = (2 * base + 1) * int(call["gas"], 16) + 2 * 131072
        check(partial, dict(partial, maxFeePerGas=hex(2 * base + 1), maxFeePerBlobGas="0x2"),
              "4a", 1, costs)

        for invalid in (dict(blob, maxFeePerBlobGas="0x0"), dict(call, gasPrice="0x0"),
                        dict(call, maxPriorityFeePerGas="0x0", maxFeePerGas="0x0"),
                        dict(blob, gasPrice=hex(base)), dict(call, maxPriorityFeePerGas="0x" + "ff" * 32)):
            rpc(method, invalid, tag, error=-32000)
        # Other simulation methods retain their relaxed zero-cap behavior.
        relaxed = dict(full, maxFeePerBlobGas="0x0")
        code = {LOG_CONTRACT: dict(code="0x4a5f5260205ff3")}
        assert rpc("eth_call", relaxed, tag, code) == ZERO


def test_simulated_gas_split(rpc):
    # A plain transfer uses 15,000 execution gas and no state gas on
    # Amsterdam and Bogota. Exercise both sides of the EIP-8037 cap.
    first = {"from": SENDER, "to": TO, "gas": "0x10000", "maxFeePerGas": "0x2",
             "maxPriorityFeePerGas": "0x1"}
    second = {k: v for k, v in first.items() if k != "gas"}
    cap = 1 << 24
    for stamp in (11, 12):
        for execution in (cap - 1, cap, cap + 1):
            limit = execution + 15000
            env = dict(time=hex(stamp), gasLimit=hex(limit), baseFeePerGas="0x1")
            for strict in (False, True):
                def simulate(tx, error=None):
                    block = dict(blockOverrides=env, calls=[first, tx])
                    plan = dict(blockStateCalls=[block], validation=strict, returnFullTransactions=True)
                    return rpc("eth_simulateV1", plan, "earliest", error=error)

                allowed = limit if strict and execution >= cap else execution
                result, = simulate(second)
                assert result["transactions"][1]["gas"] == hex(allowed)
                assert result["gasUsed"] == hex(30000)
                assert simulate(dict(second, gas=hex(allowed))) == [result]
                simulate(dict(second, gas=hex(allowed + 1)), error=-38015)


def test_simulated_prices(rpc):
    # BASEFEE and GASPRICE are different even when the transaction is free.
    state = {LOG_CONTRACT: {"code": "0x485f523a60205260405ff3"}}
    env = dict(baseFeePerGas="0x7")
    free = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x20000"}
    paid = dict(free, maxFeePerGas="0x11", maxPriorityFeePerGas="0x2")

    def run(calls, strict=False, **opts):
        row = dict(blockOverrides=env, stateOverrides=state, calls=calls)
        return rpc("eth_simulateV1", dict(blockStateCalls=[row], validation=strict), **opts)

    block, = run([free, paid, dict(free, gasPrice="0x0")])
    assert block["baseFeePerGas"] == "0x7"
    assert [c["returnData"] for c in block["calls"]] == [
        "0x" + f"{7:064x}{price:064x}" for price in (0, 9, 0)]
    run([free], strict=True, error=-38012)
    for strict in (False, True):
        for args in [dict(gasPrice="0x1"), dict(maxFeePerGas="0x1")]:
            run([dict(free, **args)], strict, error=-38012)
    # When the fee cap is too low, Geth checks it before intrinsic
    # gas and affordability. Cover both fee styles and a blob call.
    for change, code in [(dict(gas="0x1"), -38013), (dict(value=hex(1 << 200)), -38014),
                         (dict(blobVersionedHashes=["0x01" + "00" * 31],
                               maxFeePerBlobGas=hex(1 << 64)), -38014)]:
        bad = dict(free, **change)
        run([bad], strict=True, error=-38012)
        run([bad], error=code)
        for strict in (False, True):
            run([dict(bad, maxFeePerGas="0x6")], strict, error=-38012)
            run([dict(bad, gasPrice="0x6")], strict, error=-38012)
            run([dict(bad, maxFeePerGas="0x7")], strict, error=code)
    # The free direct call still uses eth_call's own zero-fee context.
    assert rpc("eth_call", free, "latest", state, env) == "0x" + "00" * 64


def test_relaxed_gas_limits(client):
    from blobs import data
    from frame import rlp
    from wallet import DEV_FILE, DYNAMIC

    cap, budget, limit = 1 << 24, 20_000_000, 30_000_000
    spec = genesis()
    spec["config"].update(amsterdamTime=20, bogotaTime=30)
    # GAS reports the execution allowance after the intrinsic cost and GAS itself.
    spec["alloc"][LOG_CONTRACT]["code"] = "0x5a5f5260205ff3"
    tx = {"from": SENDER, "to": LOG_CONTRACT, "maxFeePerGas": "0x2", "maxPriorityFeePerGas": "0x1"}
    with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP=str(budget)), tempfile.TemporaryDirectory() as d:
        key = Path(d) / "dev.wallet"
        key.write_text(DEV_FILE)
        key.chmod(0o400)
        with start(Path(d), client, spec, extra=("--wallet-key", str(key)), keep_alive=True) as rpc:
            def simulate(stamp, calls, *, strict=False, state=None, error=None):
                env = dict(time=hex(stamp), gasLimit=hex(limit), baseFeePerGas="0x1")
                row = dict(blockOverrides=env, stateOverrides=state or {}, calls=calls)
                plan = dict(blockStateCalls=[row], validation=strict, returnFullTransactions=True)
                return rpc("eth_simulateV1", plan, "earliest", error=error)

            for stamp in (10, 20, 30):
                intrinsic = 21000 if stamp == 10 else 15000
                pair, = simulate(stamp, [tx, tx])
                for i, allowed in enumerate((budget, budget - intrinsic - 15)):
                    assert int(pair["transactions"][i]["gas"], 16) == allowed
                    assert int(pair["calls"][i]["returnData"], 16) == allowed - intrinsic - 2
                    assert int(pair["calls"][i]["gasUsed"], 16) == intrinsic + 15
                strict, = simulate(stamp, [tx], strict=True)
                assert int(strict["calls"][0]["returnData"], 16) == cap - intrinsic - 2
                assert int(strict["transactions"][0]["gas"], 16) == (cap if stamp == 10 else budget)
                simulate(stamp, [dict(tx, gas=hex(limit + 1))], error=-38015)
                simulate(stamp, [tx], state={SENDER: dict(balance=hex(2 * budget - 1))}, error=-38014)
                simulate(stamp, [dict(tx, chainId="0x1")], error=-32000)
                simulate(stamp, [dict(tx, input="0x01", data="0x02")], error=-32602)
                # Geth, Ethrex and eth-rattle classify a tip above its
                # fee cap as invalid parameters, including in relaxed calls.
                for validate in (False, True):
                    for tip, maximum in (("0x3", "0x2"), ("0x1", None),
                                         ("0x10000000000000000", "0xffffffffffffffff")):
                        invalid = dict(tx, maxPriorityFeePerGas=tip)
                        if maximum is None:
                            del invalid["maxFeePerGas"]
                        else:
                            invalid["maxFeePerGas"] = maximum
                        simulate(stamp, [invalid], strict=validate, error=-32602)
                    equal = dict(tx, maxPriorityFeePerGas=tx["maxFeePerGas"])
                    [block] = simulate(stamp, [equal], strict=validate)
                    assert block["calls"][0]["status"] == "0x1"
            over = dict(tx, gas=hex(cap + 1))
            block, = simulate(10, [over])
            assert block["transactions"][0]["gas"] == over["gas"]
            simulate(10, [over], strict=True, error=-32602)
            # Only Osaka has an independent per-transaction cap. For
            # oversized calls on later forks the block runs out of gas.
            for stamp, code in ((10, -32602), (20, -38015), (30, -38015)):
                simulate(stamp, [dict(tx, gas=hex(limit + 1))], strict=True, error=code)

            # Deplete the shared RPC budget below 2^24. This must not
            # hide an oversized strict Osaka envelope on the second call.
            spend = dict(tx, to=TO, input="0x" + "01" * 100_000)
            rejection = simulate(10, [spend, over], strict=True, error=-32602)
            assert "GAS_LIMIT_EXCEEDS_MAXIMUM" in rejection["message"]
            for stamp, strict in ((10, False), (20, True), (30, True)):
                block, = simulate(stamp, [spend, over], strict=strict)
                left = budget - int(block["calls"][0]["gasUsed"], 16)
                assert left < cap and block["transactions"][1]["gas"] == hex(left)

            raw = rlp([0, 2, cap + 1, data(TO), 0, b"", 27, 0, 0])
            rpc("trace_rawTransaction", "0x" + raw.hex(), [], "earliest", error=-32602)

            # A real development signature at the Osaka limit is valid.
            # One gas over still fails both signed replay and pool admission.
            signed = dict(DYNAMIC, nonce="0x0", gas=hex(cap))
            valid = rpc("eth_signTransaction", signed)["raw"]
            assert rpc("trace_rawTransaction", valid, ["trace"], "earliest")["output"] == "0x"
            invalid = rpc("eth_signTransaction", dict(signed, gas=hex(cap + 1)))["raw"]
            rejection = rpc("trace_rawTransaction", invalid, [], "earliest", error=-32000)
            assert "GAS_LIMIT_EXCEEDS_MAXIMUM" in rejection["message"]
            assert rpc("eth_sendRawTransaction", invalid, error=-32000) == rejection
            assert rpc("eth_getTransactionCount", SENDER, "pending") == "0x0"

            # EIP-7976 sets a 64 gas per byte floor. Relaxed execution can
            # pay the exact floor above 2^24, but never one gas less.
            floor = 15000 + 64 * (1 << 18)
            large = dict(tx, to=TO, gas=hex(floor), input="0x" + "01" * (1 << 18))
            # EIP-7981 prices each occurrence of a storage key. The byte
            # floor here fits below 2^24 while the intrinsic charge exceeds it.
            count = 4400
            byte_floor = 15000 + 64 * (20 + 32 * count)
            intrinsic = byte_floor + 2900 + 2000 * count
            assert byte_floor < cap < intrinsic < budget
            keys = [dict(address=TO, storageKeys=[ZERO] * count)]
            listed = dict(tx, to=TO, gas=hex(intrinsic), accessList=keys)
            for stamp in (20, 30):
                for item, charge in ((large, floor), (listed, intrinsic)):
                    block, = simulate(stamp, [item])
                    call, = block["calls"]
                    assert call["status"] == "0x1"
                    assert call["gasUsed"] == call["maxUsedGas"] == block["gasUsed"] == hex(charge)
                    simulate(stamp, [dict(item, gas=hex(charge - 1))], error=-38013)
                    simulate(stamp, [item], strict=True, error=-38013)


def test_simulation_refund(client):
    # Clearing a nonzero slot costs 27,104 gas before refund, 21,684 after.
    # Only the latter leaves enough of the RPC cap for the second call.
    cap = 40960
    clear = {"from": SENDER, "to": LOG_CONTRACT, "gas": hex(40000)}
    transfer = {"from": SENDER, "to": TO}
    state = {LOG_CONTRACT: dict(code="0x5f5f5500", stateDiff={ZERO: "0x" + f"{1:064x}"})}
    env = dict(baseFeePerGas="0x0")
    with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP=str(cap)), tempfile.TemporaryDirectory() as tmp:
        with start(Path(tmp), client, genesis(), keep_alive=True) as rpc:
            head = rpc("eth_getBlockByNumber", "latest", False)
            install(rpc, head["hash"], attrs(1, []))
            # Two 15,000-gas transfers fit the shared Parity budget in
            # either direction. A third must fail even without vmTrace.
            for tag, stamp in (("earliest", 12), ("latest", 11)):
                block = dict(time=hex(stamp))
                pair = [[transfer, ["trace", "vmTrace"]]] * 2
                assert len(rpc("trace_callMany", pair, tag, None, block)) == 2
                rpc("trace_callMany", pair + [[transfer, []]], tag, None, block, error=-32000)
            # The first pass has >0x5000 gas after SLOAD. Charging the new
            # list under the same RPC cap takes the revert on the next run.
            capped = dict(clear, gas="0x200000")
            code = {LOG_CONTRACT: dict(code="0x5f54506150005a10600c57005b5f5ffd")}
            access = rpc("eth_createAccessList", capped, "latest", code)
            assert access["error"] == "execution reverted", access
            assert access["accessList"] == [dict(address=LOG_CONTRACT, storageKeys=[ZERO])]
            warmed = dict(capped, accessList=access["accessList"])
            trace = rpc("debug_traceCall", warmed, "latest", dict(stateOverrides=code))
            assert trace["failed"] and trace["gas"] == int(access["gasUsed"], 16)
            for strict in (False, True):
                for across in (False, True):
                    rows = [dict(stateOverrides=state, blockOverrides=env, calls=[clear])]
                    if across:
                        rows.append(dict(blockOverrides=env, calls=[transfer]))
                    else:
                        rows[0]["calls"].append(transfer)
                    plan = dict(blockStateCalls=rows, validation=strict, returnFullTransactions=True)
                    blocks = rpc("eth_simulateV1", plan)
                    first, second = [c for block in blocks for c in block["calls"]]
                    assert first["status"] == second["status"] == "0x1"
                    assert int(first["gasUsed"], 16) == 21684 and int(first["maxUsedGas"], 16) == 27104
                    assert int(second["gasUsed"], 16) == 15000
                    assert int(blocks[-1]["transactions"][-1]["gas"], 16) == cap - 21684
                    assert sum(int(b["gasUsed"], 16) for b in blocks) == 27104 + 15000

                # Refunds cannot squeeze the same two calls into a 40,000 gas block.
                row = dict(stateOverrides=state, blockOverrides=dict(env, gasLimit=hex(40000)),
                           calls=[clear, dict(transfer, gas=hex(15000))])
                rpc("eth_simulateV1", dict(blockStateCalls=[row], validation=strict), error=-38015)


def test_simulated_calldata_floor(rpc):
    # A zero-filled initcode stops immediately and earns no gas refund.
    # The shorter case pays for execution plus state. In the longer one
    # the calldata floor also exceeds that total. Both use a separate
    # regular-gas floor for the block's two gas dimensions.
    access = dict(address="0x" + "9b" * 20, storageKeys=["0x" + "34" * 32])
    creation = {"from": SENDER, "gas": "0x70000", "accessList": [access],
                "maxFeePerGas": "0x9", "maxPriorityFeePerGas": "0x1"}
    for stamp in (11, 12):  # Amsterdam and Bogota
        env = dict(time=hex(stamp), baseFeePerGas="0x7")
        for size, spent, block_gas in [(1023, "0x35b50", "0x2cd30"), (4096, "0x46ac0", "0x46ac0")]:
            row = dict(blockOverrides=env, calls=[dict(creation, input="0x" + "00" * size)])
            for strict in (False, True):
                plan = dict(blockStateCalls=[row], validation=strict)
                block, = rpc("eth_simulateV1", plan, "earliest")
                call, = block["calls"]
                assert call["status"] == "0x1" and block["gasUsed"] == block_gas
                assert call["gasUsed"] == call["maxUsedGas"] == spent


def test_simulated_wide_fees(rpc):
    from blobs import data
    from frame import rlp

    # Observe the execution price, upfront debit and the previous call's tip.
    code = "0x3a5f523331602052413160405260605ff3"
    gas, base, rich = 0x50000, 7, (1 << 256) - 1
    env = dict(time="0xc", baseFeePerGas=hex(base), feeRecipient=TO, blobBaseFee="0x1")
    tx = {"from": SENDER, "to": LOG_CONTRACT, "gas": hex(gas)}
    cap, tip = (1 << 200) + 3, (1 << 96) + 1
    dynamic = dict(tx, maxFeePerGas=hex(cap), maxPriorityFeePerGas=hex(tip))
    blob_hash = "0x01" + "12" * 31
    blob = dict(tx, gasPrice=hex(cap), blobVersionedHashes=[blob_hash], maxFeePerBlobGas="0x2")
    auth = dict(address=TO, nonce="0x0", chainId="0x0", authority="0x" + "c3" * 20)
    delegation = dict(tx, gasPrice=hex(cap), authorizationList=[auth])
    narrow = dict(tx, maxFeePerGas="0x9", maxPriorityFeePerGas="0x1")

    def run(calls, strict, *, balance=rich, full=True, error=None):
        state = {LOG_CONTRACT: dict(code=code), SENDER: dict(balance=hex(balance)), TO: dict(balance="0x0")}
        row = dict(blockOverrides=env, stateOverrides=state, calls=calls)
        plan = dict(blockStateCalls=[row], returnFullTransactions=full, validation=strict)
        return rpc("eth_simulateV1", plan, "earliest", error=error)

    for strict in (False, True):
        calls = [dynamic, blob, delegation, narrow]
        block, = run(calls, strict)
        compact, = run(calls, strict, full=False)
        txs = block["transactions"]
        assert dict(block, transactions=[t["hash"] for t in txs]) == compact
        balance, reward = rich, 0
        for i, (kind, maximum, priority, extra) in enumerate([
                (2, cap, tip, []), (3, cap, cap, [2, [data(blob_hash)]]),
                (4, cap, cap, [[[0, data(TO), 0, 0, 1, 1]]]), (2, 9, 1, [])]):
            raw = bytes([kind]) + rlp([31337, i, priority, maximum, gas, data(LOG_CONTRACT),
                                      0, b"", [], *extra, 0, 0, 0])
            assert txs[i]["hash"] == rpc("web3_sha3", "0x" + raw.hex())
            assert txs[i]["maxFeePerGas"] == hex(maximum)
            assert txs[i]["maxPriorityFeePerGas"] == hex(priority)
            price = min(maximum, base + priority)
            assert txs[i]["gasPrice"] == hex(price)
            result = block["calls"][i]
            if kind == 3:
                balance -= 131072  # one blob at a base fee of 1
            upfront = gas * price
            assert result["status"] == "0x1"
            assert result["returnData"] == "0x" + f"{price:064x}{balance - upfront:064x}{reward:064x}"
            used = int(result["gasUsed"], 16)
            balance -= used * price
            reward += used * (price - base)

        # Affordability uses the cap, even when GASPRICE is much smaller.
        for maximum in ((1 << 64) - 1, 1 << 64, rich // gas):
            paid = dict(tx, maxFeePerGas=hex(maximum), maxPriorityFeePerGas="0x1")
            [funded] = run([paid], strict, balance=gas * maximum)
            assert funded["transactions"][0]["maxFeePerGas"] == hex(maximum)
            run([paid], strict, balance=gas * maximum - 1, error=-38014)
        run([dict(dynamic, maxFeePerGas=hex(rich))], strict, error=-38014)
        run([dict(tx, gasPrice=hex(rich))], strict, error=-38014)
        run([dict(dynamic, maxFeePerGas=hex(rich + 1))], strict, error=-32602)


def test_typed_gas_price(rpc):
    # The first call carries a blob hash. The second delegates to the same
    # code. Both return GASPRICE and the fee recipient's current balance.
    authority = "0x" + "c3" * 20
    probe = {LOG_CONTRACT: {"code": "0x3a5f52413160205260405ff3"}, TO: {"balance": "0x0"}}
    env = dict(baseFeePerGas="0x2", feeRecipient=TO)
    call = {"from": SENDER, "gas": "0x50000"}
    blob = dict(call, to=LOG_CONTRACT, blobVersionedHashes=["0x01" + "00" * 31], maxFeePerBlobGas="0x2")
    auth = dict(address=LOG_CONTRACT, nonce="0x0", chainId="0x0", authority=authority)
    delegate = dict(call, to=authority, authorizationList=[auth])

    def run(fees, strict, **opts):
        calls = [dict(tx, **fees) for tx in (blob, delegate)]
        row = dict(calls=calls, stateOverrides=probe, blockOverrides=env)
        plan = dict(blockStateCalls=[row], returnFullTransactions=True, validation=strict)
        return rpc("eth_simulateV1", plan, "latest", **opts)

    for strict in (False, True):
        fixed = run(dict(gasPrice="0x7"), strict)
        assert fixed == run(dict(maxFeePerGas="0x7", maxPriorityFeePerGas="0x7"), strict)
        block, = fixed
        assert [tx["type"] for tx in block["transactions"]] == ["0x3", "0x4"]
        first, second = block["calls"]
        assert first["status"] == second["status"] == "0x1"
        assert first["returnData"] == "0x" + f"{7:064x}{0:064x}"
        tip = (7 - 2) * int(first["gasUsed"], 16)
        assert second["returnData"] == "0x" + f"{7:064x}{tip:064x}"
        run(dict(gasPrice="0x7", maxFeePerGas="0x7"), strict, error=-32602)

        # An explicit empty blob list must not be downgraded to a type-2 call.
        for fields in [dict(blobVersionedHashes=[]), dict(maxFeePerBlobGas="0x2")]:
            bad = dict(call, to=LOG_CONTRACT, **fields)
            row = dict(calls=[bad], blockOverrides={"baseFeePerGas": "0x0"})
            rpc("eth_simulateV1", dict(blockStateCalls=[row], validation=strict), error=-32000)


def test_blob_overrides(rpc):
    head = rpc("eth_getBlockByNumber", "latest", False)
    call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x186a0", "gasPrice": "0x77359400"}
    state = {LOG_CONTRACT: {"code": "0x4a5f5260205ff3"}}  # Return BLOBBASEFEE.
    row = dict(stateOverrides=state, calls=[call])
    ordinary = rpc("eth_call", call, "latest", state)
    assert int(ordinary, 16) == 1 and head["excessBlobGas"] == "0x0"
    baseline = {}
    for strict in (False, True):
        plan = dict(blockStateCalls=[row], validation=strict)
        baseline[strict], = rpc("eth_simulateV1", plan, "latest")
        assert baseline[strict]["calls"][0]["returnData"] == ordinary

    # No EIP-4844 excess value produces zero. Large fees must also survive
    # without rounding to the nearest representable exponential step.
    for fee in (0, 1, 42, (1 << 192) + 123, (1 << 256) - 1):
        env = dict(blobBaseFee=hex(fee))
        word = "0x" + format(fee, "064x")
        gas = rpc("eth_estimateGas", call, "latest", state, env)
        assert rpc("eth_call", dict(call, gas=gas), "latest", state, env) == word
        opts = dict(stateOverrides=state, blockOverrides=env)
        assert rpc("debug_traceCall", call, "latest", opts)["returnValue"] == word
        trace = rpc("debug_traceCall", call, "latest", dict(opts, tracer="callTracer", txIndex="0x1"))
        assert trace["output"] == word
        for strict in (False, True):
            rows = [dict(row, blockOverrides=env), dict(calls=[call])]
            one, two = rpc("eth_simulateV1", dict(blockStateCalls=rows, validation=strict), "latest")
            assert one["calls"][0]["returnData"] == word
            assert two["calls"][0]["returnData"] == ordinary
            # A read-only call changes its return data, leaving the block
            # header, receipts, state and resulting hash identical.
            assert one["hash"] == baseline[strict]["hash"]
            assert one["excessBlobGas"] == two["excessBlobGas"] == "0x0"

    # Apply the fee to transaction validation, including the distinction
    # between an explicitly free call and a zero cap in strict simulation.
    env = dict(blobBaseFee="0x2a")
    priced = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x186a0",
              "maxFeePerGas": "0x77359400", "maxPriorityFeePerGas": "0x0",
              "blobVersionedHashes": ["0x01" + "00" * 31], "maxFeePerBlobGas": "0x2a"}
    assert int(rpc("eth_call", priced, "latest", state, env), 16) == 42
    assert rpc("eth_call", dict(priced, maxFeePerBlobGas="0x0"), "latest", state, env) == ZERO
    underpriced = dict(priced, maxFeePerBlobGas="0x29")
    for method in ("eth_call", "eth_estimateGas"):
        rpc(method, underpriced, "latest", state, env, error=-32000)
    rpc("debug_traceCall", underpriced, "latest", dict(blockOverrides=env), error=-32000)
    for cap in ("0x0", "0x29"):
        item = dict(row, calls=[dict(priced, maxFeePerBlobGas=cap)], blockOverrides=env)
        rpc("eth_simulateV1", dict(blockStateCalls=[item], validation=True), "latest", error=-38012)

    overflow = dict(blobBaseFee=hex(1 << 256))
    rpc("debug_traceCall", call, "latest", dict(blockOverrides=overflow), error=-32602)
    rpc("eth_simulateV1", dict(blockStateCalls=[dict(blockOverrides=overflow)]),
        "latest", error=-32602)
    assert rpc("eth_call", call, "latest", state) == ordinary
    assert rpc("eth_getBlockByNumber", "latest", False) == head


def test_frame_version_gate(client):
    # Both backends support the devnet 1 envelope. Do not evaluate it
    # with devnet 1 rules against a devnet 0 state.
    from frame_compat import SENDER as signer, TX as tx

    for version in (0, 1):
        spec = genesis()
        spec["config"].update(bogotaTime=0, hegotaDevnet=version)
        spec["alloc"][signer] = dict(balance=hex(10**18), code="0x600360006000aa")
        spec["alloc"][TO] = dict(balance="0x0", code="0x00")
        for addr in ("0x0000a087e18201adfab5f03b33cb571f7e158344",
                     "0x00001d225e8c1148b8f9c412a514727f9808ee20"):
            spec["alloc"][addr] = dict(balance="0x0", code="0x00")
        with tempfile.TemporaryDirectory() as root, start(Path(root), client, spec) as rpc:
            plan = dict(blockStateCalls=[dict(calls=[tx])])
            for method, args in (
                ("eth_call", [tx]), ("eth_estimateGas", [tx]), ("eth_createAccessList", [tx]),
                ("debug_traceCall", [tx, "latest", dict(tracer="callTracer")]),
                ("trace_call", [tx, ["trace"]]), ("eth_simulateV1", [plan]),
            ):
                if version == 0:
                    error = rpc(method, *args, error=-32000)
                    assert error["message"] == "frames require Hegota devnet 1"
                else:
                    result = rpc(method, *args)
                    if method == "eth_estimateGas":
                        assert result == hex(100000)
            assert rpc("eth_call", dict(to=TO)) == "0x"
            assert rpc("eth_getTransactionCount", signer, "latest") == "0x0"


def test_legacy_simulation(rpc):
    from blobs import data
    from frame import rlp

    legacy = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x10000",
              "gasPrice": "0x2", "input": "0x1234"}
    dynamic = {"from": SENDER, "to": TO, "gas": "0x10000",
               "maxFeePerGas": "0x2", "maxPriorityFeePerGas": "0x1"}
    for stamp, v in ((11, 0), (12, 27)):
        for strict in (False, True):
            # Keep legacy indices nonconsecutive. Relaxed calls preserve an
            # explicit envelope nonce even when execution uses the state nonce.
            nonce = 2 if strict else 42
            calls = [legacy, dynamic, dict(legacy, nonce=hex(nonce)), dict(legacy, accessList=[])]
            env = dict(time=hex(stamp), baseFeePerGas="0x1")
            plan = dict(blockStateCalls=[dict(calls=calls, blockOverrides=env)], validation=strict)
            compact, = rpc("eth_simulateV1", plan, "earliest")
            full, = rpc("eth_simulateV1", dict(plan, returnFullTransactions=True), "earliest")
            txs = full["transactions"]
            assert [tx["type"] for tx in txs] == ["0x0", "0x2", "0x0", "0x1"]
            assert dict(full, transactions=[tx["hash"] for tx in txs]) == compact
            for i, n in ((0, 0), (2, nonce)):
                tx = txs[i]
                raw = rlp([n, 2, 65536, data(LOG_CONTRACT), 0, data("0x1234"), v, 0, 0])
                assert tx["hash"] == rpc("web3_sha3", "0x" + raw.hex())
                assert tx["nonce"] == hex(n) and tx["from"] == SENDER and tx["gasPrice"] == "0x2"
                assert tx["blockHash"] == full["hash"] and tx["transactionIndex"] == hex(i)
                assert tx["v"] == hex(v) and tx["r"] == tx["s"] == "0x0"
                assert full["calls"][i]["logs"][0]["transactionHash"] == tx["hash"]
                rpc("trace_rawTransaction", "0x" + raw.hex(), [], "earliest", error=-32602)


def test_precompile_dispatch(rpc):
    identity = "0x" + "00" * 19 + "04"
    sha256 = "0x" + "00" * 19 + "02"
    destination = "0x" + "ef" * 20
    data = "0x112233"

    def request(*addresses):
        return [{"from": SENDER, "to": addr, "input": data} for addr in addresses]

    def outputs(block):
        assert all(entry["status"] == "0x1" for entry in block["calls"])
        return [entry["returnData"] for entry in block["calls"]]

    def move(address):
        return {"movePrecompileToAddress": address}

    # Copy input to memory and STATICCALL the relocated precompile. Return
    # RETURNDATASIZE bytes so an empty account can't echo the stale input.
    forward = "0x365f5f3760035f60035f73" + destination[2:] + "5afa503d5ff3"
    overrides = {identity: move(destination), LOG_CONTRACT: {"code": forward}}
    calls = request(identity, destination, LOG_CONTRACT)
    first = dict(calls=calls, stateOverrides=overrides)
    simulated = rpc("eth_simulateV1", dict(blockStateCalls=[first, dict(calls=calls)]), "latest")
    assert outputs(simulated[0]) == ["0x", data, data]
    # The forwarder's simulated code persists in the overlay. The move
    # affected dispatch only in the first block.
    assert outputs(simulated[1]) == [data, "0x", "0x"]

    # The old address can execute replacement bytecode while the original
    # implementation takes over another precompile's address.
    replacement = dict(move(sha256), code="0x602a5f5260205ff3")
    one = dict(calls=request(identity, sha256), stateOverrides={identity: replacement})
    block, = rpc("eth_simulateV1", dict(blockStateCalls=[one]), "latest")
    assert outputs(block) == ["0x" + "00" * 31 + "2a", data]
    assert rpc("eth_call", request(identity)[0], "latest") == data
    assert rpc("eth_call", request(destination)[0], "latest") == "0x"

    source, moved, nested = calls
    assert rpc("eth_call", source, "latest", {identity: {"balance": "0x1"}}) == "0x"
    # Later sources win in address order when two moves target the same
    # destination. Moving to an already active precompile replaces it.
    collision = {identity: move(destination), sha256: move(destination)}
    assert rpc("eth_call", moved, "latest", collision) == data
    assert rpc("eth_call", request(sha256)[0], "latest", {identity: replacement}) == data
    for call, expected in zip(calls, ["0x", data, data]):
        gas = rpc("eth_estimateGas", call, "latest", overrides)
        assert rpc("eth_call", dict(call, gas=gas), "latest", overrides) == expected
        opts = dict(stateOverrides=overrides, tracer="callTracer")
        trace = rpc("debug_traceCall", call, "latest", opts)
        assert trace.get("output", "0x") == expected, trace
    assert trace["calls"][0]["to"] == destination
    assert trace["calls"][0]["output"] == data
    cfg = {"callTracer": {}, "prestateTracer": {}, "flatCallTracer": {}, "4byteTracer": {}}
    mux = rpc("debug_traceCall", nested, "latest",
              dict(opts, tracer="muxTracer", tracerConfig=cfg, txIndex="0x0"))
    assert mux["callTracer"]["output"] == data
    for name in cfg:
        assert mux[name] == rpc("debug_traceCall", nested, "latest",
                                dict(opts, tracer=name, txIndex="0x0"))

    # Storage is a visible access even though the source address starts warm.
    value = "0x" + "00" * 31 + "2a"
    state = {identity: dict(move(destination), code="0x5f545f5260205ff3", state={ZERO: value})}
    gas = rpc("eth_estimateGas", source, "latest", state)
    assert rpc("eth_call", dict(source, gas=gas), "latest", state) == value
    access = rpc("eth_createAccessList", source, "latest", state)
    assert access["accessList"] == [dict(address=identity, storageKeys=[ZERO])], access
    trace = rpc("debug_traceCall", source, "latest", dict(stateOverrides=state))
    assert trace["returnValue"] == value and any(step["op"] == "SLOAD" for step in trace["structLogs"])
    # Delegation executes the replacement code with the caller's storage.
    delegated = {**state, LOG_CONTRACT: dict(code="0xef0100" + identity[2:], state={ZERO: value})}
    assert rpc("eth_call", nested, "latest", delegated) == value
    assert rpc("eth_getCode", identity, "latest") == "0x"
    assert rpc("eth_getStorageAt", identity, "0x0", "latest") == ZERO

    # Return NUMBER, TIMESTAMP, BASEFEE, COINBASE, PREVRANDAO and GASLIMIT
    # from replacement code. Both sets of overrides survive all gas trials.
    priced = dict(source, gasPrice="0xc")
    code = "0x435f52426020524860405241606052446080524560a05260c05ff3"
    state = {identity: {"code": code}}
    env = dict(number="0x2", time="0x123", baseFeePerGas="0xb", feeRecipient=TO,
               prevRandao="0x" + "f1" * 32, gasLimit="0x12345")
    packed = "0x" + "".join(v[2:].rjust(64, "0") for v in env.values())
    gas = rpc("eth_estimateGas", priced, "latest", state, env)
    assert rpc("eth_call", dict(priced, gas=gas), "latest", state, env) == packed
    opts = dict(stateOverrides=state, blockOverrides=env, tracer="callTracer")
    assert rpc("debug_traceCall", priced, "latest", opts)["output"] == packed

    # A non-precompile source, self move, or overridden destination is
    # invalid, even when the destination has a different hex spelling.
    for invalid in [{destination: move(identity)}, {identity: move(identity)},
                    {identity: move(destination), "0x" + "EF" * 20: {"balance": "0x1"}}]:
        row = dict(calls=calls, stateOverrides=invalid)
        rpc("eth_simulateV1", dict(blockStateCalls=[row]), "latest", error=-32000)
        for name in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
            rpc(name, source, "latest", invalid, error=-32000)
        rpc("debug_traceCall", source, "latest", dict(stateOverrides=invalid), error=-32000)
    # Catch both successful-request leakage and failed-request leakage on
    # the same keep-alive connection.
    invalid = {identity: move(destination), LOG_CONTRACT: {"unknown": "0x1"}}
    rpc("eth_call", source, "latest", invalid, error=-32602)
    assert rpc("eth_call", source, "latest") == data
    assert rpc("eth_call", moved, "latest") == "0x"


def test_vm_gas(binary):
    # Erigon TestOeTracerStateGasRemaining and TestOeTracerStateGasAfterCall
    # exercise EIP-8037 depletion, spill and repayment on the VM interface.
    # Signed transactions retain the reservoir, unlike simulated calls.
    from wallet import DEV_FILE, LEGACY
    slot, refill, revert, caller, vouch = ("0x" + x * 20 for x in ("b1", "b2", "b3", "b4", "b5"))
    spec = genesis()
    for target, program in [(slot, "6001600055"), (refill, "60016000556000600055"),
                            (revert, "60016000555f5ffd"), (vouch, "60015fa500"),
                            (caller, "5f5f5f5f5f73" + slot[2:] + "5af15000")]:
        spec["alloc"][target] = {"balance": "0x0", "code": "0x" + program}
    with tempfile.TemporaryDirectory() as root:
        root = Path(root)
        key = root / "dev.wallet"
        key.write_text(DEV_FILE)
        key.chmod(0o400)
        with start(root, binary, spec, extra=("--wallet-key", str(key)), keep_alive=True) as rpc:
            head = rpc("eth_getBlockByNumber", "latest", False)
            install(rpc, head["hash"], attrs(1, []))
            cap, allocation = 2**24, 64 * 1530

            def steps(target, gas):
                tx = dict(LEGACY, to=target, value="0x0", gas=hex(gas))
                raw = rpc("eth_signTransaction", tx)["raw"]
                return rpc("trace_rawTransaction", raw, ["vmTrace"])["vmTrace"]["ops"]

            for budget in (0, allocation // 2, 2 * allocation):
                gas = cap + budget
                ops = steps(slot, gas)
                assert [s["op"] for s in ops] == ["PUSH1", "PUSH1", "SSTORE"]
                write = ops[2]
                assert (write["cost"], write["stateGasCost"]) == (12100, allocation)
                assert write["ex"]["store"] == {"key": "0x0", "val": "0x1"}
                assert write["ex"]["used"] == ops[1]["ex"]["used"] - 12100 - max(0, allocation - budget)
                remaining = max(0, budget - allocation)
                assert write["ex"].get("stateUsed") == (remaining or None)
                clear = steps(refill, gas)[-1]
                assert (clear["cost"], clear["stateGasCost"]) == (100, -allocation)
                assert clear["ex"].get("stateUsed") == (budget or None)
                assert clear["ex"]["used"] == ops[1]["ex"]["used"] - 12100 - 6 - 100
                # A child's state cost must appear once, on its SSTORE.
                call = steps(caller, gas)[-3]
                assert call["op"] == "CALL" and "stateGasCost" not in call
                assert call["ex"].get("stateUsed") == (remaining or None)
                assert call["sub"]["ops"][-1]["stateGasCost"] == allocation
                # The REVERT step is observed before the frame is rolled back.
                end = steps(revert, gas)[-1]
                assert end["op"] == "REVERT" and end["cost"] == 0 and "stateGasCost" not in end
                assert end["ex"].get("stateUsed") == (remaining or None)
                assert end["ex"]["used"] == write["ex"]["used"] - 4

            failed = steps(slot, 34000)[-1]
            assert failed["op"] == "SSTORE" and failed["ex"] is None
            assert (failed["cost"], failed["stateGasCost"]) == (12100, allocation)
            special = steps(vouch, 50000)[2]
            assert (special["op"], special["cost"]) == ("VOUCH", 100)
            assert rpc("eth_getStorageAt", slot, ZERO, "latest") == ZERO
            assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x0"


def test_parity(binary, backend):
    history = "0x0000f90827f1c53a10cb7a02335b175320002935"
    counter = "0x" + "c1" * 20
    reverter = "0x" + "c2" * 20
    spec = genesis()
    # A block-start system call increments slot zero. A read with no data
    # returns its value, making missing or repeated system calls observable.
    spec["alloc"][history] = {"balance": "0x0",
                              "code": "0x3615600d575f546001015f55005b5f545f5260205ff3"}
    spec["alloc"][LOG_CONTRACT]["code"] = "0x60205f5f5f73" + history[2:] + "5afa5060205ff3"
    spec["alloc"][counter] = {"balance": "0x0", "code": "0x5f54600101805f555f5260205ff3"}
    spec["alloc"][reverter] = {"balance": "0x0", "code": "0x60015f555f5ffd"}
    flags = ["trace", "stateDiff"]
    raws = [raw for _, raw in LOG_CALLS]
    word = lambda n: f"0x{n:064x}"
    with tempfile.TemporaryDirectory() as root:
        root = Path(root)
        with start(root, binary, spec, keep_alive=True) as rpc:
            genesis_hash = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            first = install(rpc, genesis_hash, attrs(1, []))
            assert rpc("eth_getStorageAt", history, ZERO, "latest") == word(1)
            raw = rpc("trace_rawTransaction", raws[0], flags)
            assert raw["output"] == word(1)
            assert raw["trace"][1]["action"]["to"] == history
            assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x0"

            fork = attrs(3, [])
            alternate = build(rpc, first["hash"], fork)
            assert payload(rpc, alternate, [])["status"] == "VALID"
            sibling = alternate["executionPayload"]["blockHash"]
            block = install(rpc, first["hash"], attrs(2, raws))
            txs = block["transactions"]
            assert len(txs) == 2
            rows = rpc("trace_block", "latest")
            assert rows == rpc("trace_filter", {"fromBlock": "0x1", "toBlock": "0x2"})
            assert len(rows) == 4 and [r["traceAddress"] for r in rows] == [[], [0], [], [0]]
            assert rpc("trace_filter", {"toAddress": [history]}) == rows[1::2]
            results = rpc("trace_replayBlockTransactions", "latest", flags)
            assert [r["transactionHash"] for r in results] == txs
            assert [r["output"] for r in results] == [word(2), word(2)]
            for i, txid in enumerate(txs):
                expected = rows[2 * i:2 * i + 2]
                debug = rpc("debug_traceTransaction", txid, {"tracer": "flatCallTracer"})
                assert expected == debug == rpc("trace_transaction", txid)
                assert rpc("trace_get", txid, ["0x0"]) == expected[1]
                replay = rpc("trace_replayTransaction", txid, flags)
                assert replay == results[i]
                receipt = rpc("eth_getTransactionReceipt", txid)
                assert expected[0]["result"]["gasUsed"] == receipt["gasUsed"]
                sender = receipt["from"]
                sender_diff = replay["stateDiff"][sender]
                assert sender_diff["nonce"] == {"*": {"from": "0x0", "to": "0x1"}}
                balance = sender_diff["balance"]["*"]
                assert int(balance["from"], 16) - int(balance["to"], 16) == (
                    int(receipt["gasUsed"], 16) * int(receipt["effectiveGasPrice"], 16))
            assert rpc("eth_getStorageAt", history, ZERO, "latest") == word(2)
            rpc("trace_rawTransaction", raws[0], flags, error=-32000)
            tx = {"from": SENDER, "to": counter, "gas": "0x30000"}
            one = rpc("trace_call", tx, flags)
            sequence = rpc("trace_callMany", [[tx, flags], [tx, flags]], "latest")
            assert sequence[0] == one and one["output"] == word(1)
            assert sequence[1]["output"] == word(2)
            assert sequence[1]["stateDiff"][counter]["storage"][ZERO] == {
                "*": {"from": word(1), "to": word(2)}}
            assert sequence[1]["stateDiff"][SENDER]["nonce"] == {
                "*": {"from": "0x2", "to": "0x3"}}
            assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x1"
            assert rpc("eth_getStorageAt", counter, ZERO, "latest") == ZERO
            # The reverted call still consumes its nonce. Its slot edit and
            # value transfer are absent from the next transaction's pre-state.
            reverted, following = rpc("trace_callMany", [
                [dict(tx, to=reverter, value="0x1"), flags], [tx, flags]])
            assert reverted["trace"][0]["error"] == "Reverted"
            assert reverter not in reverted["stateDiff"]
            assert reverted["stateDiff"][SENDER]["balance"] == "="
            assert following["stateDiff"][SENDER]["nonce"]["*"]["from"] == "0x2"
            assert following["output"] == word(1)
            assert rpc("eth_getStorageAt", reverter, ZERO, "latest") == ZERO
            rpc("trace_call", dict(tx, chainId="0x1"), flags, error=-32000)
            if backend:
                types = flags + ["vmTrace"]
                traced = rpc("trace_replayBlockTransactions", "latest", types)
                for i, txid in enumerate(txs):
                    assert traced[i] == rpc("trace_replayTransaction", txid, types)
                    assert dict(traced[i], vmTrace=None) == results[i]
                    step = next(s for s in traced[i]["vmTrace"]["ops"] if s["op"] == "STATICCALL")
                    assert step["sub"]["code"] == spec["alloc"][history]["code"]
                    assert step["ex"]["mem"] == {"off": 0, "data": word(2)}
                batch = rpc("trace_callMany", [[tx, types], [tx, types]])
                assert batch[0] == rpc("trace_call", tx, types)
                assert [dict(row, vmTrace=None) for row in batch] == sequence
                writes = [next(s for s in row["vmTrace"]["ops"] if s["op"] == "SSTORE")
                          for row in batch]
                assert writes[0]["stateGasCost"] == 64 * 1530 and "stateGasCost" not in writes[1]
            assert rpc("trace_call", tx, flags) == one

            rpc("engine_forkchoiceUpdatedV5", fc(sibling), None)
            assert rpc("trace_block", "latest") == [] and rpc("trace_transaction", txs[0]) is None
            if backend:
                assert rpc("trace_replayBlockTransactions", "latest", ["vmTrace"]) == []
            assert rpc("trace_filter", {"blockHash": block["hash"]}) == rows
            assert rpc("trace_rawTransaction", raws[0], flags)["output"] == word(2)
            rpc("engine_forkchoiceUpdatedV5", fc(block["hash"]), None)
            assert rpc("trace_replayBlockTransactions", "latest", flags) == results

        with patch.dict(os.environ, ETHCPP_TRACE_BYTES="128", ETHCPP_RPC_GAS_CAP="40000"):
            with start(root, binary, spec, keep_alive=True) as rpc:
                err = rpc("trace_replayTransaction", txs[0], flags, error=-32000)
                assert "response budget" in err["message"]
                assert "gas budget" in rpc("trace_rawTransaction", raws[0], flags, error=-32000)["message"]
                assert rpc("eth_blockNumber") == "0x2"


def check_flat_frames(rpc, tx_id, call, receipt, rows):
    # Erigon frame_tracing_test.go tracks the synthetic entry point even
    # though the transaction executes no bytecode at that address.
    entry = "0x" + "00" * 19 + "aa"
    frames = call["frames"]
    root, *children = rows
    assert root["traceAddress"] == [] and root["subtraces"] == len(frames) == len(children)
    assert root["action"]["to"] == entry and root["action"]["from"] == call["from"]
    assert root["action"]["gas"] == call["gas"] and root["result"]["gasUsed"] == receipt["gasUsed"]
    assert int(root["action"]["stateGasReservoir"], 16) == sum(int(f["stateGas"], 16) for f in frames)
    paid = receipt["frameReceipts"]
    assert int(root["result"]["stateGasUsed"], 16) == sum(int(f["stateGasUsed"], 16) for f in paid)
    assert rpc("trace_filter", dict(blockHash=receipt["blockHash"], toAddress=[entry])) == [root]
    for i, (frame, child, charge) in enumerate(zip(frames, children, paid)):
        assert rpc("trace_get", tx_id, [hex(i)]) == child
        assert child["traceAddress"] == [i] and child["subtraces"] == 0
        action = child["action"]
        sender = frame["mode"] == "0x2"
        assert action["callType"] == ("call" if sender else "staticcall")
        assert action["from"] == (call["from"] if sender else entry)
        assert action["to"] == (frame.get("target") or call["from"])
        assert action["gas"] == frame["executionGas"] and action["value"] == frame["value"]
        assert action["stateGasReservoir"] == frame["stateGas"]
        data = frame["data"]
        if i == 0:
            # The signed proof uses the all-zero message shorthand. The
            # verifier receives the resolved transaction signing hash.
            assert data[70:134] == "00" * 32
            data = data[:70] + tx_id[2:] + data[134:]
        assert action["input"] == data
        if charge["status"] == "0x2":
            assert child["error"] == "frame skipped" and child["result"] is None
        else:
            assert child["result"]["gasUsed"] == charge["executionGasUsed"]
            assert child["result"]["stateGasUsed"] == charge["stateGasUsed"]

    cfg = dict(convertParityErrors=True)
    flat = rpc("debug_traceTransaction", tx_id, dict(tracer="flatCallTracer", tracerConfig=cfg))
    assert [dict(row, result=row.get("result")) for row in flat] == rows
    opts = dict(tracer="muxTracer", tracerConfig=dict(flatCallTracer=cfg, callTracer=dict(withLog=True)))
    mux = rpc("debug_traceTransaction", tx_id, opts)
    assert mux["flatCallTracer"] == flat
    assert mux["callTracer"] == rpc("debug_traceTransaction", tx_id,
                                     dict(tracer="callTracer", tracerConfig=dict(withLog=True)))
    assert rpc("debug_traceBlockByHash", receipt["blockHash"], opts) == [
        {"txHash": tx_id, "result": mux}]
    simulated = rpc("debug_traceCall", call, receipt["blockNumber"], dict(opts, txIndex="0x0"))
    assert simulated["callTracer"] == mux["callTracer"]
    assert simulated["flatCallTracer"] == [
        dict(row, transactionHash=None, blockHash=None, blockNumber=0) for row in flat]


def check_frame_failures(rpc, sender, verify, action, invalid, revert_data, identity, nested, proxy):
    # The receipt survives an unsuccessful child. Only a REVERT that
    # actually executed has return data. Exhausting the access budget
    # and rejecting value transfer at that same budget are distinct.
    for changes, error, output in [
            (dict(target=invalid), "Bad instruction", None),
            (dict(target=revert_data), "Reverted", "0xdeadbeef"),
            (dict(executionGas=hex(2999)), "Out of gas", None),
            (dict(executionGas=hex(3000), value=hex(10_000_001)), "Reverted", None)]:
        tx = {"type": "0x6", "from": sender, "frames": [verify, dict(action, **changes)]}
        result = rpc("trace_call", tx, ["trace", "vmTrace"])
        root, _, child = result["trace"]
        assert root["error"] == child["error"] == error
        assert int(root["result"]["gasUsed"], 16) > 0
        assert len(result["vmTrace"]["ops"]) == (2 if "target" in changes else 1)
        if output is None:
            assert child["result"] is None
        else:
            assert child["result"]["output"] == output

    # Direct precompile frames keep their original indices. Filtering
    # controls only the precompile nested inside the final frame.
    tx = {"type": "0x6", "from": sender, "frames": [
        verify, dict(action, target=identity), dict(action, target=nested)]}
    rows = rpc("trace_call", tx, ["trace"])["trace"]
    assert [row["traceAddress"] for row in rows] == [[], [0], [1], [2]]
    assert rows[2]["result"]["output"] == action["data"]
    cfg = dict(includePrecompiles=True)
    opts = dict(tracer="flatCallTracer", tracerConfig=cfg)
    shown = rpc("debug_traceCall", tx, "latest", opts)
    assert shown[-1]["traceAddress"] == [2, 0] and shown[-1]["action"]["to"] == identity

    # A nested call writes a slot. The next frame clears it. Both
    # receipts then have zero net state gas despite the earlier charge.
    write = dict(action, target=proxy)
    tx["frames"] = [verify, write, dict(write, data="0x", stateGas="0x0")]
    rows = rpc("trace_call", tx, ["trace"])["trace"]
    assert [r["traceAddress"] for r in rows] == [[], [0], [1], [1, 0], [2], [2, 0]]
    assert rows[2]["result"]["stateGasUsed"] == rows[4]["result"]["stateGasUsed"] == "0x0"
    assert rows[3]["result"]["stateGasUsed"] == hex(97920)
    mux = rpc("debug_traceCall", tx, "latest", dict(
        tracer="muxTracer", tracerConfig=dict(flatCallTracer={}, callTracer={})))
    assert mux["callTracer"] == rpc("debug_traceCall", tx, "latest", dict(tracer="callTracer"))
    assert mux["flatCallTracer"] == rpc("debug_traceCall", tx, "latest", dict(tracer="flatCallTracer"))
    assert "stateGasUsed" not in mux["flatCallTracer"][3]["result"]


def check_signed_rollback(rpc):
    from frame import signed
    raw, tx_id = signed(0)
    flags = ["trace", "vmTrace", "stateDiff"]
    before = rpc("trace_rawTransaction", raw, flags)
    assert rpc("eth_sendRawTransaction", raw) == tx_id
    parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
    block = install(rpc, parent, attrs(2, []))
    assert block["transactions"] == [tx_id]
    receipt = rpc("eth_getTransactionReceipt", tx_id)
    tx = rpc("eth_getTransactionByHash", tx_id)
    call = {k: tx[k] for k in ("from", "type", "gas", "nonce", "frames", "maxFee",
                                "maxPriorityFeePerGas")}
    assert rpc("trace_call", call, flags, "0x1") == before
    replay = rpc("trace_replayTransaction", tx_id, flags)
    assert replay["trace"] == before["trace"] and replay["vmTrace"] == before["vmTrace"]
    assert rpc("trace_replayBlockTransactions", "latest", flags) == [replay]
    rows = rpc("trace_transaction", tx_id)
    assert rows[0]["error"] == rows[4]["error"] == "Reverted"
    assert rows[3]["result"]["stateGasUsed"] == "0x0"
    assert rows[5]["error"] == "frame skipped" and int(rows[6]["result"]["stateGasUsed"], 16)
    check_flat_frames(rpc, tx_id, call, receipt, rows)


def install_mixed_frames(rpc):
    # The first transaction rolls back a batch, then transfers outside it.
    # Its protocol log has a receipt index even though no LOG opcode ran.
    from frame import signed
    first, first_id = signed(0)
    last, last_id = signed(1)
    install(rpc, rpc("eth_getBlockByNumber", "latest", False)["hash"], attrs(1, []))
    attributes = attrs(2, [])
    del attributes["inclusionListTransactions"]
    rpc("testing_commitBlockV1", attributes, [first, LOG_CALLS[1][1], last])
    block = rpc("eth_getBlockByNumber", "latest", False)
    txs = block["transactions"]
    if len(txs) != 3 or txs[0] != first_id or txs[2] != last_id:
        raise ValueError("unexpected mixed frame transactions")
    return block


def test_mixed_frames(binary):
    with tempfile.TemporaryDirectory() as root:
        with start(Path(root), binary, genesis(), extra=["--testing"], keep_alive=True) as rpc:
            block = install_mixed_frames(rpc)
            txs = block["transactions"]
            receipts = [rpc("eth_getTransactionReceipt", tx) for tx in txs]
            assert [len(r["logs"]) for r in receipts] == [1, 2, 0]
            cfg = dict(convertParityErrors=True)
            flat = dict(tracer="flatCallTracer", tracerConfig=cfg)
            calls = dict(withLog=True, onlyTopCall=True)
            mux = dict(tracer="muxTracer", tracerConfig=dict(flatCallTracer=cfg, callTracer=calls))
            traced = rpc("debug_traceBlockByHash", block["hash"], mux)
            assert [r["txHash"] for r in traced] == txs
            rows = [r["result"] for r in traced]
            assert [[r["traceAddress"] for r in item["flatCallTracer"]] for item in rows] == [
                [[], [0], [1], [2], [3], [4], [5]], [[]], [[], [0], [1], [2], [3], [4]]]
            assert [log["index"] for log in rows[1]["callTracer"]["logs"]] == [1, 2]
            assert [r["result"] for r in rpc("debug_traceBlockByNumber", "latest", flat)] == [
                item["flatCallTracer"] for item in rows]
            flags = ["trace", "vmTrace", "stateDiff"]
            replay = rpc("trace_replayBlockTransactions", "latest", flags)
            assert len(replay) == 3
            for i, tx in enumerate(txs):
                assert rpc("debug_traceTransaction", tx, mux) == rows[i]
                assert rpc("debug_traceTransaction", tx, flat) == rows[i]["flatCallTracer"]
                assert rows[i]["callTracer"]["gasUsed"] == receipts[i]["gasUsed"]
                assert rpc("trace_replayTransaction", tx, flags) == replay[i]
                assert rpc("trace_transaction", tx) == [
                    dict(row, result=row.get("result")) for row in rows[i]["flatCallTracer"]]


def check_frame_simulation(rpc, tx):
    def simulate(calls, *, strict=False, full=True, limit=None, error=None):
        overrides = dict(baseFeePerGas="0x1")
        if limit is not None:
            overrides["gasLimit"] = hex(limit)
        row = dict(blockOverrides=overrides, calls=calls)
        plan = dict(blockStateCalls=[row], validation=strict, returnFullTransactions=full)
        return rpc("eth_simulateV1", plan, "latest", error=error)

    # Relaxing a free frame changes its pricing, not the simulated header
    # or another frame's budget. Both response formats use the same block.
    free = dict(tx, maxFee="0x0")
    for first in (free, {k: v for k, v in tx.items() if k != "maxFee"}):
        calls = [first, tx]
        [block] = simulate(calls)
        a, b = block["transactions"]
        assert [a["gasPrice"], b["gasPrice"]] == ["0x0", "0x1"]
        assert block["baseFeePerGas"] == "0x1" and block["blobGasUsed"] == "0x40000"
        assert a["blockHash"] == b["blockHash"] == block["hash"]
        assert [r["status"] for r in block["calls"]] == ["0x1", "0x1"]
        assert simulate(calls, full=False) == [dict(block, transactions=[a["hash"], b["hash"]])]
        simulate(calls, strict=True, error=-38012)
    for strict in (False, True):
        # Reservation before pricing, pricing before nonce. The second
        # transaction sees the nonce change made by the first one.
        underpriced = dict(tx, maxFee="0x1", nonce="0x1")
        simulate([underpriced], strict=strict, limit=50000, error=-38015)
        for field in ("executionGas", "stateGas"):
            huge = dict(tx["frames"][1], **{field: hex(2**64 - 1)})
            reserved = dict(tx, frames=[tx["frames"][0], huge])
            simulate([reserved], strict=strict, error=-38015)
            simulate([dict(reserved, gas=hex(50000))], strict=strict, error=-32602)
        simulate([underpriced], strict=strict, error=-38012)
        simulate([dict(tx, nonce="0x1")], strict=strict, error=-38011)
        simulate([tx, dict(tx, nonce="0x0")], strict=strict, error=-38010)
        simulate([dict(tx, nonce=hex(2**64 - 1))], strict=strict, error=-38011)
        for bad in [dict(gas="0x1"), dict(maxFee=hex(2**128)),
                    dict(maxPriorityFeePerGas=hex(2**128)), dict(frames=[]),
                    dict(nonceKeys=[ZERO]), dict(frames=tx["frames"] * 33),
                    dict(frames=[*tx["frames"], dict(tx["frames"][1], mode="0x3")]),
                    dict(frames=[dict(tx["frames"][0], flags="0x8")]),
                    dict(blobVersionedHashes=tx["blobVersionedHashes"] * 7)]:
            simulate([dict(tx, **bad)], strict=strict, error=-32602)
    assert rpc("eth_getTransactionCount", tx["from"], "latest") == "0x0"


def check_frame_trace_inputs(rpc, tx):
    # A wire-backed free frame disables both base fees for this call.
    free = dict(tx, maxFee="0x0")
    flags = ["trace", "stateDiff"]
    plain = rpc("trace_call", free, flags)
    assert len(plain["trace"]) == 3 and all("error" not in x for x in plain["trace"])
    assert rpc("trace_callMany", [[free, flags]], "latest") == [plain]
    excess = dict(free, blobVersionedHashes=tx["blobVersionedHashes"] * 7)
    for method in ("eth_call", "eth_estimateGas", "eth_createAccessList", "debug_traceCall"):
        rpc(method, excess, "latest", error=-32602)

    # Warming a slot is insufficient to read it. The target consumes
    # 3000 gas at entry, 3 for PUSH1 and 2100 for the cold SLOAD.
    slot, value = "0x" + "00" * 31 + "05", "0x" + "11" * 32
    cold = "0x" + "ab" * 20
    state = {cold: dict(code="0x6005545000", state={slot: value})}
    opts = dict(tracer="prestateTracer", stateOverrides=state)
    verify, action = tx["frames"]
    for gas, expected in ((5102, {}), (5103, {slot: value})):
        call = dict(free, frames=[verify, dict(action, target=cold, executionGas=hex(gas))])
        pre = rpc("debug_traceCall", call, "latest", opts)
        assert pre[cold].get("storage", {}) == expected, pre
    assert rpc("eth_getTransactionCount", tx["from"], "latest") == "0x0"


def check_frame_tips(rpc, tx):
    import hashlib
    from blobs import data
    from frame import rlp

    # EIP-8141 signs the full tip even when the total budget caps GASPRICE.
    sender, maximum = tx["from"], 2**128 - 1
    state = {sender: dict(balance=hex(2**180)), TO: dict(code="0x3a5f5260205ff3")}
    env = dict(baseFeePerGas="0x1")
    frames = [[int(f["mode"], 16), int(f["flags"], 16), data(f.get("target", "0x")),
               [int(f["executionGas"], 16), int(f["stateGas"], 16)],
               int(f["value"], 16), data(f["data"])] for f in tx["frames"]]
    for tip in (2**64 - 1, 2**64, 2**64 + 1, maximum):
        call = {"from": sender, "frames": tx["frames"], "maxFee": hex(maximum),
                "maxPriorityFeePerGas": hex(tip)}
        wire = b"\x06" + rlp([31337, [], 0, data(sender), frames, [maximum, tip], []])
        row = dict(calls=[call], stateOverrides=state, blockOverrides=env)
        for strict in (False, True):
            plan = dict(blockStateCalls=[row], validation=strict, returnFullTransactions=True)
            [block] = rpc("eth_simulateV1", plan)
            [item] = block["transactions"]
            price = min(1 + tip, maximum // int(item["gas"], 16))
            assert item["gasPrice"] == hex(price) and item["maxPriorityFeePerGas"] == hex(tip)
            assert item["hash"] == "0x" + hashlib.shake_256(wire).hexdigest(32)
        assert rpc("eth_call", call, "latest", state, env) == "0x"
        assert rpc("eth_estimateGas", call, "latest", state, env) == item["gas"]
        assert rpc("eth_createAccessList", call, "latest", state)["accessList"] == []
        trace = rpc("debug_traceCall", call, "latest", dict(stateOverrides=state, blockOverrides=env))
        steps = trace["structLogs"]
        index = next(i for i, op in enumerate(steps) if op["op"] == "GASPRICE")
        assert int(steps[index + 1]["stack"][-1], 16) == price


def test_frame_vm(binary):
    # Erigon frame_tracing_test.go's two-frame setup and stack/memory cases.
    sender, target = ("0x" + "00" * 18 + suffix for suffix in ("1000", "2000"))
    verify = dict(mode="0x1", flags="0x3", executionGas=hex(1000), stateGas=hex(1000),
                  value="0x0", data="0x")
    action = dict(verify, mode="0x2", flags="0x0", target=target, executionGas=hex(100000),
                  stateGas=hex(97920), data="0xaabbcc")
    storage, revert, nested, spin = ("0x" + byte * 20 for byte in ("22", "33", "44", "55"))
    identity = "0x" + "00" * 19 + "04"
    invalid, revert_data, proxy, proof_target = ("0x" + byte * 20 for byte in ("66", "77", "88", "99"))
    g = genesis()
    g["alloc"].update({
        invalid: {"balance": "0x0", "code": "0xfe"},
        proof_target: {"balance": "0x0", "code": "0x602a5f5360015ff3"},
        revert_data: {"balance": "0x0", "code": "0x63deadbeef5f526004601cfd"},
        proxy: {"balance": "0x0", "code": "0x60205f5f375f5f60205f5f73" + storage[2:] + "5af100"},
        sender: {"balance": hex(10_000_000), "code": "0x60035f5faa"},
        target: {"balance": "0x0", "code": "0x6009b05f6001b35f5f5fb460016001b16001600460016020b200"},
        storage: {"balance": "0x0", "code": "0x5f355f5500"},
        revert: {"balance": "0x0", "code": "0x5f5ffd"},
        nested: {"balance": "0x0", "code": "0x5f5f5f5f60045afa00"},
        spin: {"balance": "0x0", "code": "0x5b5f56"},
    })
    with tempfile.TemporaryDirectory() as root:
        with start(Path(root), binary, g, keep_alive=True) as rpc:
            install(rpc, rpc("eth_getBlockByNumber", "latest", False)["hash"], attrs(1, []))

            # EIP-8141 carries blob hashes without a top-level recipient.
            # Inferring the frame envelope must work without a type hint.
            blob = "0x01" + "22" * 31
            tx = {"from": sender, "frames": [verify, dict(action, target=TO, data="0x")],
                  "maxFee": hex(1_000_000), "blobVersionedHashes": [blob]}
            row = dict(blockOverrides={"baseFeePerGas": "0x1"}, calls=[tx])
            for strict in (False, True):
                plan = dict(blockStateCalls=[row], validation=strict, returnFullTransactions=True)
                [block] = rpc("eth_simulateV1", plan)
                assert block["calls"][0]["status"] == "0x1" and block["blobGasUsed"] == "0x20000"
                [included] = block["transactions"]
                assert included["type"] == "0x6" and included["blobVersionedHashes"] == [blob]
                # The total frame fee budget covers a nonzero tip even
                # though a frame envelope has no maxFeePerGas field.
                priced = dict(tx, maxPriorityFeePerGas="0x1")
                [paid] = rpc("eth_simulateV1", dict(plan, blockStateCalls=[dict(row, calls=[priced])]))
                assert paid["calls"][0]["status"] == "0x1"

            check_frame_simulation(rpc, tx)
            check_frame_trace_inputs(rpc, tx)
            check_frame_tips(rpc, tx)

            def trace(*actions):
                tx = {"type": "0x6", "from": sender, "frames": [verify, *actions]}
                flags = ["trace", "stateDiff"]
                plain = rpc("trace_call", tx, flags)
                result = rpc("trace_call", tx, flags + ["vmTrace"])
                assert dict(result, vmTrace=None) == plain
                tree = result["vmTrace"]
                assert tree["code"] == "0x"
                for item in tree["ops"]:
                    frame = tx["frames"][item["pc"]]
                    assert item["cost"] == int(frame["executionGas"], 16) + int(frame["stateGas"], 16)
                    assert "op" not in item and item["sub"] is not None
                return tree["ops"]

            first, second = trace(action)
            assert [first["pc"], second["pc"]] == [0, 1]
            assert first["ex"] == dict(push=[], mem=None, store=None, used=2000 - 100 - 7)
            assert first["sub"]["code"] == g["alloc"][sender]["code"]
            approve = first["sub"]["ops"][-1]
            assert approve["op"] == "APPROVE" and approve["sub"] is None
            assert approve["ex"]["used"] == 893 and approve["ex"]["stateUsed"] == 1000
            assert second["sub"]["code"] == g["alloc"][target]["code"]
            effects = {step["op"]: step["ex"] for step in second["sub"]["ops"]}
            assert effects["TXPARAM"]["push"] == ["0x2"]
            assert effects["FRAMEPARAM"]["push"] == ["0x2000"]
            assert effects["HASCLAIM"]["push"] == ["0x0"]
            assert effects["FRAMEDATALOAD"]["push"] == ["0xbbcc" + "00" * 30]
            assert effects["FRAMEDATACOPY"]["mem"] == dict(off=32, data="0xbbcc0000")

            # The earlier frame gets its state gas back at settlement. The
            # SSTORE itself still shows the original charge in both traces.
            write = dict(action, target=storage)
            _, charged = trace(write)
            _, refilled, cleared = trace(write, dict(write, data="0x"))
            assert charged["sub"] == refilled["sub"]
            assert refilled["ex"]["used"] == charged["ex"]["used"] + 97920
            assert charged["sub"]["ops"][-2]["stateGasCost"] == 97920
            clear = cleared["sub"]["ops"][-2]
            assert clear["stateGasCost"] == -97920 and clear["ex"]["stateUsed"] == 97920

            # Atomic rollback restores the charge and skips the next frame.
            # An empty account has no opcode tree. The identity precompile
            # has an empty one, both as a sibling and inside STATICCALL.
            ops = trace(dict(write, flags="0x4"), dict(action, target=revert, flags="0x4"),
                        action, dict(action, target=TO), dict(action, target=identity),
                        dict(action, target=nested))
            assert [step["pc"] for step in ops] == [0, 1, 2, 5, 6]
            assert ops[1] == refilled
            assert ops[2]["sub"]["ops"][-1]["op"] == "REVERT"
            assert ops[3]["sub"] == dict(code="0x", ops=[])
            call = ops[4]["sub"]["ops"][-2]
            assert call["op"] == "STATICCALL" and call["sub"] == ops[3]["sub"]

            # A contract proof runs bytecode but pays its full grant.
            proof = dict(action, mode="0x3", stateGas="0x0", target=nested,
                         data="0x2020" + "11" * 64)
            tx = {"type": "0x6", "from": sender, "frames": [proof, verify]}
            proved, approved = rpc("trace_call", tx, ["vmTrace"])["vmTrace"]["ops"]
            assert proved["pc"] == 0 and proved["ex"]["used"] == 0
            assert proved["sub"]["ops"][-1]["ex"]["used"] > 0
            assert approved == dict(first, pc=1)
            tx["frames"][0] = dict(proof, target=proof_target)
            _, proof_call, _ = rpc("trace_call", tx, ["trace"])["trace"]
            assert proof_call["action"]["callType"] == "staticcall"
            assert proof_call["result"]["gasUsed"] == proof["executionGas"]
            assert proof_call["result"]["output"] == "0x2a"

            # Neither run exceeds 100k instructions on its own.
            loop = dict(action, executionGas=hex(220000), target=spin)
            tx = {"type": "0x6", "from": sender, "frames": [verify, loop, loop]}
            err = rpc("trace_call", tx, ["vmTrace"], error=-32000)
            assert "step budget" in err["message"], err
            assert trace(action) == [first, second]

            # Grow the saved stack across sibling frames and cross a render
            # deadline poll in each. SWAP reports its window bottom first.
            code = "0x" + "60116022905050" * 65 + "00"
            tx = {"type": "0x6", "from": sender, "frames": [verify, action, action]}
            result = rpc("trace_call", tx, ["vmTrace"], "latest", {target: {"code": code}})
            _, left, right = result["vmTrace"]["ops"]
            # The first target access is cold. Its sibling is warm.
            for frame, access in ((left, 3000), (right, 100)):
                assert frame["sub"]["code"] == code
                steps = frame["sub"]["ops"]
                assert len(steps) == 326 and steps[-1]["op"] == "STOP" and steps[-1]["cost"] == 0
                assert steps[0]["ex"]["used"] == 100000 - access - 3
                for i in range(65):
                    group = steps[5 * i:5 * i + 5]
                    assert [step["pc"] for step in group] == [7 * i + pc for pc in (0, 2, 4, 5, 6)]
                    assert [step["ex"]["push"] for step in group] == [
                        ["0x11"], ["0x22"], ["0x22", "0x11"], [], []]

            check_frame_failures(rpc, sender, verify, action, invalid, revert_data, identity,
                                 nested, proxy)
            check_signed_rollback(rpc)


def check_parity_frame(rpc, tx_id, call, raw, receipt, parent, backend, raw_vm):
    flags = ["trace", "stateDiff"]
    prior = rpc("eth_getBlockByNumber", "0x3", False)
    current = rpc("eth_getBlockByHash", parent, False)
    assert rpc("trace_call", call, flags, "0x3") == raw
    assert rpc("trace_callMany", [[call, flags]], "0x3") == [raw]
    replay = rpc("trace_replayTransaction", tx_id, flags)
    assert rpc("trace_replayBlockTransactions", "latest", flags) == [replay]
    assert replay["trace"] == raw["trace"] and replay["output"] == raw["output"]
    if backend:
        types = flags + ["vmTrace"]
        assert dict(raw_vm, vmTrace=None) == raw
        assert rpc("trace_call", call, types, "0x3") == raw_vm
        assert rpc("trace_callMany", [[call, types]], "0x3") == [raw_vm]
        historical = dict(replay, vmTrace=raw_vm["vmTrace"])
        assert rpc("trace_replayTransaction", tx_id, types) == historical
        assert rpc("trace_replayBlockTransactions", "latest", types) == [historical]
        # A native proof and default approval execute no bytecode. The only
        # synthetic operation has the original index of the queue frame.
        assert raw_vm["vmTrace"]["code"] == "0x"
        frame, = raw_vm["vmTrace"]["ops"]
        assert frame["pc"] == 2 and "op" not in frame
        grant, paid = call["frames"][2], receipt["frameReceipts"][2]
        assert frame["cost"] == int(grant["executionGas"], 16) + int(grant["stateGas"], 16)
        assert frame["ex"]["used"] == frame["cost"] - int(paid["gasUsed"], 16)
        assert frame["sub"]["code"] == rpc("eth_getCode", grant["target"], "0x3")
        steps = frame["sub"]["ops"]
        assert steps[-1]["op"] == "STOP" and len(steps) == 87
        assert sum(s["cost"] for s in steps) + 3000 == int(paid["executionGasUsed"], 16)
        assert sum(s.get("stateGasCost", 0) for s in steps) == int(paid["stateGasUsed"], 16)
        assert sum(s["op"] == "SSTORE" for s in steps) == 6
    rows = rpc("trace_transaction", tx_id)
    assert rows == rpc("debug_traceTransaction", tx_id, {"tracer": "flatCallTracer"})
    assert rows == rpc("trace_block", "latest") == rpc("trace_filter", {"blockHash": parent})
    assert rpc("trace_get", tx_id, []) == rows[0]
    if backend:
        check_flat_frames(rpc, tx_id, call, receipt, rows)
    assert rows[0]["action"]["gas"] == call["gas"]
    assert rows[0]["result"]["gasUsed"] == receipt["gasUsed"]
    queue = "0x8874c93c00294137fc7f76089058d1cdf40a8483"
    assert replay["stateDiff"][queue]["storage"]
    assert replay["stateDiff"][queue] == raw["stateDiff"][queue]
    # The trace on the previous head uses that head's base fee. Historical
    # replay uses the imported block's base fee and real fee recipient.
    for item, block in ((raw, prior), (replay, current)):
        sender = item["stateDiff"][call["from"]]
        assert sender["nonce"] == {"*": {"from": "0x0", "to": "0x1"}}
        balance = sender["balance"]["*"]
        paid = int(balance["from"], 16) - int(balance["to"], 16)
        price = int(block["baseFeePerGas"], 16) + int(call["maxPriorityFeePerGas"], 16)
        deposit = int(item["stateDiff"][queue]["balance"]["*"]["to"], 16)
        assert paid == deposit + price * int(receipt["gasUsed"], 16)
    assert rpc("eth_getTransactionCount", call["from"], "latest") == "0x1"


def test_frame(root, binary, source, backend):
    # Read the original signed EIP-8141 frame and devnet-1 genesis directly.
    fixtures = source / "bin/client/tests"
    rust = (fixtures / "engine.rs").read_text()
    def constant(key):
        raw = re.search(r'const ' + key + r': &str = "([^"]+)";', rust)[1]
        return "".join(raw.replace("\\", "").split())

    initial = json.loads((fixtures / "genesis-1.json").read_text())
    with start(root, binary, initial, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        for slot in range(1, 5):
            a = attrs(slot, [])
            a.update(timestamp=hex(int(initial["timestamp"], 16) + 12 * slot),
                     targetGasLimit=initial["gasLimit"])
            if int(a["timestamp"], 16) < initial["config"]["bogotaTime"]:
                del a["inclusionListTransactions"]
                choice = rpc("engine_forkchoiceUpdatedV4", fc(parent), a)
                block = rpc("engine_getPayloadV6", choice["payloadId"])
                status = rpc("engine_newPayloadV5", block["executionPayload"], [], ZERO,
                             block["executionRequests"])
                assert status["status"] == "VALID"
                parent = block["executionPayload"]["blockHash"]
            else:
                if slot == 4:
                    raw_vm = None
                    if backend:
                        raw_vm = rpc("trace_rawTransaction", constant("KEY_REQUEST"),
                                     ["trace", "stateDiff", "vmTrace"])
                    raw_trace = rpc("trace_rawTransaction", constant("KEY_REQUEST"),
                                    ["trace", "stateDiff"])
                    tx_id = rpc("eth_sendRawTransaction", constant("KEY_REQUEST"))
                    assert tx_id == constant("KEY_REQUEST_HASH")
                    sample = rpc("eth_getBlockByNumber", "pending", True)
                    assert sample["parentHash"] == parent and sample["number"] == "0x4"
                    frame, = sample["transactions"]
                    assert frame["hash"] == tx_id and frame["type"] == "0x6"
                    assert frame["blockHash"] == sample["hash"]
                    raw = rpc("eth_getRawTransactionByBlockNumberAndIndex", "pending", "0x0")
                    assert raw == constant("KEY_REQUEST")
                    pending, = rpc("eth_getBlockReceipts", "pending")
                    assert pending["transactionHash"] == tx_id and pending["status"] == "0x1"
                    traced, = rpc("debug_traceBlockByNumber", "pending", {"tracer": "callTracer"})
                    assert traced["txHash"] == tx_id
                    assert traced["result"]["gasUsed"] == pending["gasUsed"]
                    locations = rpc("trace_block", "pending")
                    assert locations and all(row["transactionHash"] == tx_id for row in locations)
                    assert all(row["blockNumber"] == 4 for row in locations)
                    types = ["trace", "stateDiff"] + (["vmTrace"] if backend else [])
                    trial, = rpc("trace_replayBlockTransactions", "pending", types)
                    assert trial["transactionHash"] == tx_id
                    assert rpc("trace_transaction", tx_id) is None
                    queued, = rpc("trace_blockOpcodeGas", "pending")["transactions"]
                    assert queued["transactionHash"] == tx_id
                    assert rpc("trace_transactionOpcodeGas", tx_id) is None
                    fees = rpc("eth_feeHistory", "0x1", "pending", [0, 50, 100])
                    assert fees["oldestBlock"] == "0x4"
                    assert fees["reward"][0] == [fees["reward"][0][0]] * 3
                    assert fees["baseFeePerGas"][0] == sample["baseFeePerGas"]
                    details = rpc("ots_getBlockDetails", "pending")
                    assert details["totalFees"] == hex(
                        int(pending["gasUsed"], 16) * int(pending["effectiveGasPrice"], 16))
                    # Simulating on the sample starts one height beyond the queued frame.
                    plan = {"blockStateCalls": [{"calls": []}]}
                    simulated, = rpc("eth_simulateV1", plan, "pending")
                    assert simulated["number"] == "0x5"
                    assert rpc("eth_getTransactionReceipt", tx_id) is None
                    assert rpc("eth_blockNumber") == "0x3"
                block = install(rpc, parent, a)
                parent = block["hash"]

        assert block["transactions"] == [tx_id]
        receipt = rpc("eth_getTransactionReceipt", tx_id)
        assert receipt["gasUsed"] == pending["gasUsed"]
        assert rpc("trace_transactionOpcodeGas", tx_id) == queued
        assert rpc("trace_blockOpcodeGas", parent) == {
            "blockHash": parent, "blockNumber": 4, "transactions": [queued]}
        assert rpc("eth_feeHistory", "0x1", "latest", [0, 50, 100])["reward"] == fees["reward"]
        tx = rpc("eth_getTransactionByHash", tx_id)
        call = {key: tx[key] for key in
                ["type", "nonce", "from", "gas", "frames", "maxFee", "maxPriorityFeePerGas"]}
        check_parity_frame(rpc, tx_id, call, raw_trace, receipt, parent, backend, raw_vm)
        rpc("trace_rawTransaction", constant("KEY_REQUEST"), ["trace"], error=-32000)
        rpc("trace_call", dict(call, gas="0x5208"), ["trace"], "0x3", error=-32602)
        for opts in [dict(tracer="callTracer", tracerConfig={"withLog": True}), {},
                     dict(tracer="prestateTracer", tracerConfig={"diffMode": True})]:
            trace = rpc("debug_traceTransaction", tx_id, opts)
            assert rpc("debug_traceBlockByHash", parent, opts) == [{"txHash": tx_id, "result": trace}]
            simulated = rpc("debug_traceCall", call, "latest", dict(opts, txIndex="0x0"))
            assert simulated == trace
            if opts.get("tracer") == "callTracer":
                assert trace["gasUsed"] == receipt["gasUsed"] != "0x0"
                assert trace["logs"][0]["address"] == "0x8874c93c00294137fc7f76089058d1cdf40a8483"
            if not opts:
                assert not trace["failed"] and trace["structLogs"]
                assert trace["gas"] == int(receipt["gasUsed"], 16)
                # The queue program issues no nested CALLs or CREATEs, so
                # each struct log contains the instruction's own charge.
                expected = {}
                for step in trace["structLogs"]:
                    name = step["op"]
                    count, gas = expected.get(name, (0, 0))
                    expected[name] = (count + 1, gas + step["gasCost"])
                observed = {r["opcode"]: (r["count"], r["gasUsed"]) for r in queued["opcodeGas"]}
                assert expected == observed and len(observed) == 29
                assert len(trace["structLogs"]) == 87 and sum(gas for _, gas in observed.values()) == 76664
        assert rpc("eth_call", call, "0x3") == "0x"
        assert rpc("eth_estimateGas", call, "0x3") == tx["gas"]
        # A cap higher than the signed budgets leaves the estimate unchanged.
        # An omitted nonce must resolve against the original parent state.
        limit = int(tx["gas"], 16)
        loose = dict(call, gas=hex(2 * limit))
        defaults = {k: v for k, v in call.items() if k not in ("gas", "nonce")}
        for request in (loose, defaults):
            assert rpc("eth_estimateGas", request, "0x3") == tx["gas"]
        rpc("eth_estimateGas", dict(call, gas=hex(limit - 1)), "0x3", error=-32000)
        rpc("eth_estimateGas", dict(call, nonce=hex(int(tx["nonce"], 16) + 1)),
            "0x3", error=-32000)
        access = rpc("eth_createAccessList", call, "0x3")
        slots = [f"0x{i:064x}" for i in (0, 3, 4, 5, 6, 7, 8)]
        request = dict(address="0x8874c93c00294137fc7f76089058d1cdf40a8483", storageKeys=slots)
        assert access == dict(gasUsed=receipt["gasUsed"], accessList=[request]), access

        # Unlike a legacy transaction, this reproduces the signed wire
        # envelope, so every header commitment must agree with the import.
        step = dict(calls=[call], blockOverrides=dict(feeRecipient=TO))
        plan = dict(blockStateCalls=[step], validation=True, returnFullTransactions=True)
        simulated = rpc("eth_simulateV1", plan, "0x3")[0]
        actual = rpc("eth_getBlockByHash", parent, True)
        result, = simulated.pop("calls")
        assert simulated == actual
        assert result["gasUsed"] == receipt["gasUsed"]
        assert result["logs"] == receipt["logs"]
        assert simulated["transactions"][0]["hash"] == tx_id
        assert rpc("eth_simulateV1", dict(plan, returnFullTransactions=False),
                   "0x3")[0]["transactions"] == [tx_id]
        print("Bogota EIP-8141 KEY_REQUEST", tx_id, "gas", receipt["gasUsed"], "block", parent)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    parser.add_argument("--rattle", type=Path)
    parser.add_argument("--backend", choices=("native", "levm"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        with start(Path(root), args.binary, genesis(), keep_alive=True) as rpc:
            test_calls(rpc, args.backend)
            test_time_overrides(rpc)
            test_parity_time_overrides(rpc)
            check_mux(rpc, bogota=True)
            check_budgets(rpc, bogota=True)
            print("Bogota block, transaction, call, overrides and transaction index passed")
            test_revert_reasons(rpc)
            test_opcode_faults(rpc)
            print("Bogota call, estimate, simulation and nested trace revert reasons passed")
            check_simulation_validation(rpc, bogota=True)
            print("Bogota simulation defaults, strict contract senders and validation errors passed")
            test_simulation(rpc)
            test_simulated_timestamp_bounds(rpc)
            print("Bogota fork boundary, access lists and multi-block simulations passed")
            test_estimates(rpc)
            print("Amsterdam and Bogota transfer, branch and blob estimates passed")
            test_access_list(rpc)
            test_access_list_fees(rpc)
            test_wide_call_prices(rpc)
            print("Bogota access-list convergence, fee defaults, reverted reads, refunds and bounds passed")
            test_simulated_gas_split(rpc)
            test_simulated_prices(rpc)
            test_simulated_calldata_floor(rpc)
            test_simulated_wide_fees(rpc)
            test_typed_gas_price(rpc)
            print("Bogota blob and delegation prices, tips and commitments passed")
            test_blob_overrides(rpc)
            print("Bogota full-width blob fee overrides, fee caps and header isolation passed")
            test_legacy_simulation(rpc)
            test_precompile_dispatch(rpc)
            print("Bogota precompile relocation, nested calls and override isolation passed")
        check_response_budget(Path(root), args.binary, genesis())
        test_override_prefix(args.binary)
        test_override_bounds(args.binary)
        print("Amsterdam and Bogota time overrides, frame validation and signed prefix replay passed")
        test_simulated_request_queues(args.binary)
        test_simulated_slots(args.binary)
        print("Simulated Amsterdam and Bogota slot propagation, header hashes and sizes passed")
        test_relaxed_gas_limits(args.binary)
        print("Relaxed Osaka through Bogota gas limits, floor charges and strict controls passed")
        test_simulation_refund(args.binary)
        print("Bogota simulation base fees, refunds and request gas cap passed")
        test_step_limits(args.binary)
        test_frame_version_gate(args.binary)
        print("Bogota trace timeouts, step limits, response sizes and recovery passed")
    check_preimages(args.binary, args.backend, install)
    print("Bogota KECCAK256 input replay, mux, overrides and bounds passed")
    if args.backend:
        test_frame_vm(args.binary)
        test_mixed_frames(args.binary)
        print("Bogota Parity frame opcodes, atomic rollback, refills and step limit passed")
        test_vm_gas(args.binary)
        print("Bogota Parity opcode costs, child calls and state gas spill and refill passed")
    test_deploy_over_storage(args.binary)
    print("Bogota storage resets, reverted creation and block access lists passed")
    test_parity(args.binary, args.backend)
    print("Bogota Parity system calls, gas, storage, sibling reorg and limits passed")
    if args.rattle:
        test_rattle_queue_activation(args.binary, args.rattle)
        print("Both eth-rattle Hegota schedules matched Engine imports across activation")
        with tempfile.TemporaryDirectory() as root:
            test_frame(Path(root), args.binary, args.rattle, args.backend)
