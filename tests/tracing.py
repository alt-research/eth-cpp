"""In-process chain fixtures for native tracing and eth_simulateV1."""
import json
import os
from unittest.mock import patch
from pathlib import Path
import tempfile

from engine import (HASH_CONTRACT, LOG_CALLS, LOG_CONTRACT, SENDER, ZERO, amsterdam_genesis,
                    extended_genesis, fc, start)
from simulation_limits import check_simulation_limits, check_simulation_options


CONTRACT = "0x" + "c1" * 20
REVERT = "0x" + "c2" * 20
EMPTY = "0x" + "c3" * 20
DEST = "0x" + "d1" * 20
IDENTITY = "0x" + "00" * 19 + "04"
ETH = "0x" + "ee" * 20
PREIMAGE = "keccak256PreimageTracer"


def subcall(address, value, opcode="f1"):
    # Empty input and output, explicit gas, discard success.
    return "5f5f5f5f60%02x73%s611234%s50" % (value, address[2:], opcode)


def check_traces(rpc):
    def trace(code, tracer="callTracer", **config):
        opts = dict(tracer=tracer, tracerConfig=config,
                    stateOverrides={CONTRACT: {"code": "0x" + code}})
        return rpc("debug_traceCall", {"from": SENDER, "to": CONTRACT}, "latest", opts)

    # No host call is made when the balance check fails inside the VM.
    failed = trace(subcall(DEST, 3))["calls"][0]
    assert failed["error"] == "insufficient balance for transfer"
    assert failed["gas"] == hex(0x1234 + 2300) and failed["gasUsed"] == "0x0"
    assert failed["to"] == DEST and failed["value"] == "0x3"

    code = subcall(IDENTITY, 0) + subcall(IDENTITY, 0, "f2")
    assert len(trace(code)["calls"]) == 2
    assert "calls" not in trace(code, includePrecompiles=False)
    assert "calls" not in trace(code, onlyTopCall=True)
    flat = trace(code, "flatCallTracer", onlyTopCall=True)
    assert len(flat) == 2 and flat[0]["subtraces"] == 1
    assert flat[1]["action"]["callType"] == "callcode" and flat[1]["traceAddress"] == [0]

    tx = {"from": SENDER, "to": CONTRACT, "gas": hex(21000 + 2200)}
    opts = dict(tracer="callTracer", stateOverrides={CONTRACT: {"code": "0x5f5f55"}})
    sentry = rpc("debug_traceCall", tx, "latest", opts)
    assert sentry["error"] == "out of gas: not enough gas for reentrancy sentry"
    opts.update(tracer="flatCallTracer", tracerConfig={"convertParityErrors": True})
    assert rpc("debug_traceCall", tx, "latest", opts)[0]["error"] == "Out of gas"

    payment = {"from": SENDER, "to": EMPTY, "value": "0x7"}
    opts = dict(tracer="prestateTracer", tracerConfig={"diffMode": True})
    diff = rpc("debug_traceCall", payment, "latest", opts)
    assert EMPTY not in diff["pre"] and diff["post"][EMPTY] == {"balance": "0x7"}
    opts["tracerConfig"]["includeEmpty"] = True
    rpc("debug_traceCall", payment, "latest", opts, error=-32602)


def check_keccak(rpc):
    tx = {"from": SENDER, "to": CONTRACT}

    def trace(code, child="00", error=None, **options):
        overrides = {CONTRACT: {"code": "0x" + code}, DEST: {"code": "0x" + child}}
        return rpc("debug_traceCall", tx, "latest",
                   {"tracer": PREIMAGE, "stateOverrides": overrides, **options}, error=error)

    # Geth's keccak256_preimage_test.go exercises this input, duplicate
    # digests, insufficient stack, and reads extending into unallocated memory.
    hello = "68656c6c6f20776f726c64"
    write = "6a" + hello + "5f52"  # MSTORE right-aligns the eleven bytes.
    read = "600b60152050"
    expected = {"0x47173285a8d7341e5e972fc677286384f802f8ef42a5ec5f03bbfa254cb01fad": "0x" + hello}
    assert trace(write + read * 2) == expected
    padded = "0x" + hello + "0000"
    assert trace(write + "600d601520") == {rpc("web3_sha3", padded): padded}
    assert trace("5f20") == {} and trace("621000015f20") == {}
    assert trace("00") == {}

    # The child's revert discards state changes, but the VM observed both inputs.
    code = "5f5f2050" + subcall(DEST, 0)
    child = write + read + "5f5ffd"
    expected["0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"] = "0x"
    assert trace(code, child) == expected
    mixed = trace(code, child, tracer="muxTracer", tracerConfig={PREIMAGE: None, "callTracer": {}})
    assert mixed[PREIMAGE] == expected and mixed["callTracer"]["calls"][0]["error"] == "execution reverted"
    trace(code, tracerConfig={"limit": 1}, error=-32602)
    trace(code, tracer="muxTracer", tracerConfig={PREIMAGE: {"withLog": True}}, error=-32602)
    assert trace("5b5f56", timeout="1ns", error=-32000)["message"] == "execution timeout"


def check_parity_overrides(rpc, *, opcodes=True):
    # Reth trace.rs trace_call_many_{defaults_to_latest,applies_overrides,
    # created_account_ignores_seeded_storage}, exercised through JSON-RPC.
    def word(n):
        return f"0x{n:064x}"

    number, counter, moved = (f"0x{n:040x}" for n in (0x42, 0x43, 0x44))
    head = rpc("eth_getBlockByNumber", "latest", False)
    height = int(head["number"], 16)
    numbers = [[{"to": number}, []]] * 2
    reader = {number: {"code": "0x4360005260206000f3"}}
    for tag, expected in ((None, height), ("latest", height), ("pending", height + 1)):
        pair = rpc("trace_callMany", numbers, tag, reader)
        assert [x["output"] for x in pair] == [word(expected)] * 2
    pair = rpc("trace_callMany", numbers, "latest", reader, {"number": "0x1234"})
    assert [x["output"] for x in pair] == [word(0x1234)] * 2
    assert rpc("trace_callMany", numbers) == rpc("trace_callMany", numbers, "latest")

    # Erigon rpc/jsonrpc/trace_adhoc_test.go TestTraceCallOverrideForms.
    # Exercise both methods against the same NUMBER reader and creation code.
    env = {"number": "0x3e7"}
    returning = {number: {"code": "0x602a60005260206000f3"}}
    read = {"to": number}
    creation = {"input": reader[number]["code"]}
    # Ethrex TraceCallRequest::parse uses each positional override only
    # when the matching nested option is absent or null.
    tracer = dict(tracer="callTracer")
    for options, state, block, expected in (
            (tracer, reader, env, 999),
            (dict(tracer, stateOverrides=returning), reader, env, 42),
            (dict(tracer, blockOverrides=env), reader, {"number": "0x1"}, 999),
            (dict(tracer, stateOverrides=None, blockOverrides=None), reader, env, 999),
            (dict(tracer, blockOverrides={}), reader, env, height),
            (dict(tracer, stateOverrides=reader, blockOverrides=env), [], [], 999)):
        result = rpc("debug_traceCall", read, None, options, state, block)
        assert result["output"] == word(expected)
    assert rpc("debug_traceCall", read, "latest", tracer, reader)["output"] == word(height)
    assert rpc("debug_traceCall", read, None, None, reader, env) == rpc(
        "debug_traceCall", read, "latest", dict(stateOverrides=reader, blockOverrides=env))
    for extra in (([],), (None, []), (reader, env, None)):
        rpc("debug_traceCall", read, "latest", tracer, *extra, error=-32602)
    assert rpc("eth_getCode", number, "latest") == "0x"
    for tx, config, positional, expected in (
            (read, returning, None, 42),
            (read, {number[2:]: returning[number]}, None, 42),
            (read, {"stateOverrides": returning}, None, 42),
            (read, {"StateOverrides": returning}, None, 42),
            (read, reader, env, 999),
            (read, {"stateOverrides": reader}, env, 999),
            (creation, None, env, 999),
            (creation, {"blockOverrides": env}, None, 999),
            (read, {"stateOverrides": reader, "blockOverrides": env}, None, 999),
            (read, {"stateOverrides": reader, "BlockOverrides": None}, env, 999)):
        entry = [tx, ["trace"]]
        one = rpc("trace_call", *entry, "latest", config, positional)
        assert one["output"] == word(expected)
        assert rpc("trace_callMany", [entry], "latest", config, positional) == [one]
    # Erigon TestTraceCallConfigAcceptsKnownTracerConfigMember. Keep the
    # ordinary sibling and renumber it when the identity call is omitted.
    nested = {number: {"code": "0x" + subcall(IDENTITY, 0) + subcall(DEST, 0) + "00"},
              DEST: {"code": "0x00"}}
    entry = [dict(read, gas="0x20000"), ["trace"]]
    for config, children in (
            ({"tracerConfig": {"includePrecompiles": True}}, [IDENTITY, DEST]),
            ({"TracerConfig": {"IncludePrecompiles": True}}, [IDENTITY, DEST]),
            ({"tracerConfig": {"includePrecompiles": False}}, [DEST]),
            ({"tracerConfig": {}}, [DEST]), ({"tracerConfig": None}, [DEST]), ({}, [DEST])):
        config["stateOverrides"] = nested
        one = rpc("trace_call", *entry, "latest", config)
        pair = rpc("trace_callMany", [entry, entry], "latest", config)
        for result in [one, *pair]:
            root, *calls = result["trace"]
            assert root["subtraces"] == len(children)
            assert [row["action"]["to"] for row in calls] == children
            assert [row["traceAddress"] for row in calls] == [[i] for i in range(len(children))]
    bad_configs = [
        ({**reader, "stateOverrides": reader}, None),
        ({"stateOverrides": reader, "blockOverrides": env}, env),
        ({"foo": 1}, None), ({"stateOverride": reader}, None),
        ({"blockOverrides": dict(env, foo=1)}, None), (None, dict(env, foo=1)),
        ({"stateOverrides": reader, "StateOverrides": reader}, None),
        ({"blockOverrides": None, "BlockOverrides": env}, None),
        ({"stateOverrides": []}, None), ({"blockOverrides": 1}, None),
        ({"stateOverrides": {number: {"state": {}, "stateDiff": {}}}}, None),
        ({"blockOverrides": {"slotNumber": "0x1"}}, None),
        ({"stateOverrides": reader, "tracerConfig": {"includePrecompile": True}}, None),
        ({"tracerConfig": []}, None),
        ({"tracerConfig": {"includePrecompiles": "true"}}, None),
        ({"tracerConfig": {"includePrecompiles": True, "unknown": False}}, None),
        ({"tracerConfig": {"includePrecompiles": False, "IncludePrecompiles": True}}, None),
        ({"tracerConfig": None, "TracerConfig": {}}, None),
        ({**reader, "tracerConfig": {}}, None),
    ]
    bad_configs.append(({"stateOverrides": {number[2:]: {"code": "0x00"}}}, None))
    for address in ("0xcafe", number[:-1] + "g", number + "00"):
        malformed = {address: {"code": "0x00"}}
        bad_configs.extend([(malformed, None), ({"stateOverrides": malformed}, None)])
    expected_errors = ["mixes account addresses", "block overrides given both",
                       'unknown field "foo"', 'unknown field "stateOverride"',
                       'unknown field "foo" in block override', 'unknown field "foo" in block override']
    for i, (config, positional) in enumerate(bad_configs):
        for method, args in (("trace_call", [read, []]), ("trace_callMany", [numbers])):
            err = rpc(method, *args, "latest", config, positional, error=-32602)
            if i < len(expected_errors):
                assert expected_errors[i] in err["message"], err

    previous = {"to": HASH_CONTRACT, "input": word(height)}
    result = rpc("trace_call", previous, [], None, None, {"number": hex(height + 1)})
    assert result["output"] == head["hash"]

    # Ethrex BlockOverrideSet accepts Geth's Go struct and Alloy/Erigon
    # spellings. Read all seven values in one execution, including a fee
    # wider than 64 bits, on both the ordinary and Bogota fixtures.
    stamp = int(head["timestamp"], 16)
    fee = 2**100 + 42
    opcodes_env = ("43", "42", "45", "41", "44", "48", "4a")
    code = "".join(f"{op}60{i * 32:02x}52" for i, op in enumerate(opcodes_env))
    state = {counter: {"code": "0x" + code + "60e06000f3"}}
    tx = {"from": SENDER, "to": counter, "gasPrice": "0xc", "gas": "0x20000"}
    values = (height + 1, stamp, 8000000, int(DEST, 16), 123, 11, fee)
    expected = "0x" + "".join(f"{value:064x}" for value in values)
    for names in (("Number", "Time", "GasLimit", "FeeRecipient", "PrevRandao", "BaseFeePerGas", "BlobBaseFee"),
                  ("blockNumber", "timestamp", "gasLimit", "coinbase", "random", "baseFee", "blobBaseFeePerGas"),
                  ("BlockNumber", "Timestamp", "GasLimit", "Coinbase", "Random", "BaseFee", "BlobBaseFee")):
        env = dict(zip(names, (hex(height + 1), hex(stamp), hex(8000000), DEST, word(123), "0xb", hex(fee))))
        opts = dict(stateOverrides=state, blockOverrides=env)
        assert rpc("eth_call", tx, "latest", state, env) == expected
        assert rpc("debug_traceCall", tx, "latest", dict(opts, tracer="callTracer"))["output"] == expected
        assert rpc("trace_call", tx, [], "latest", opts)["output"] == expected
        pair = rpc("trace_callMany", [[tx, []], [previous, []]], "latest", state, env)
        assert [row["output"] for row in pair] == [expected, head["hash"]]
    for invalid in (dict(Number="0x1", number="0x1"), dict(time="0x0", timestamp="0x1"),
                    dict(baseFee="0x1", BaseFeePerGas="0x2"), dict(Difficulty="0x0"),
                    dict(random="0x12"), dict(BlobBaseFee=hex(1 << 256)),
                    dict(BeaconRoot=ZERO), dict(Withdrawals=[])):
        rpc("eth_call", tx, "latest", state, invalid, error=-32602)
        rpc("trace_callMany", numbers, "latest", reader, invalid, error=-32602)
    assert rpc("eth_getBlockByNumber", "latest", False) == head

    call = {"to": counter}
    flags = ["trace", "stateDiff"] + (["vmTrace"] if opcodes else [])
    code = "0x6000546001018060005560005260206000f3"
    initial = {counter: {"code": code, "stateDiff": {ZERO: word(41)}}}
    batch = [[call, flags]] * 2
    pair = rpc("trace_callMany", batch, "latest", initial)
    assert pair[0] == rpc("trace_call", call, flags, None, initial, None)
    assert rpc("trace_callMany", batch, "latest", {"stateOverrides": initial}) == pair
    assert rpc("trace_call", call, flags, None, {"stateOverrides": initial}) == pair[0]
    for i, result in enumerate(pair, 41):
        assert result["output"] == word(i + 1)
        assert result["trace"][0]["result"]["output"] == result["output"]
        change = result["stateDiff"][counter]
        assert change["code"] == "="
        assert change["storage"][ZERO] == {"*": {"from": word(i), "to": word(i + 1)}}
        if opcodes:
            assert result["vmTrace"]["code"] == code

    # Dispatch and exact blob fee are request-local, including after an error.
    dispatch = {IDENTITY: {"movePrecompileToAddress": moved}}
    echo = {"to": moved, "input": "0x012345"}
    sequence = [[echo, []], [dict(echo, to=IDENTITY), []]]
    pair = rpc("trace_callMany", sequence, None, dispatch)
    assert [x["output"] for x in pair] == [echo["input"], "0x"]
    rpc("trace_callMany", sequence + [[call, ["invalid"]]], None, dispatch, error=-32602)
    assert [x["output"] for x in rpc("trace_callMany", sequence)] == ["0x", echo["input"]]
    price = {counter: {"code": "0x4a60005260206000f3"}}
    for fee in (0, 2**100 + 42):
        pair = rpc("trace_callMany", batch, None, price, {"blobBaseFee": hex(fee)})
        assert [x["output"] for x in pair] == [word(fee)] * 2

    sender = f"0x{17:040x}"
    target = "0x" + rpc("web3_sha3", "0xd694" + sender[2:] + "80")[-40:]
    create = {"from": sender, "input": "0x6a60005460005260206000f3600052600b6015f3",
              "gas": "0x200000"}
    deploy = [[create, ["trace"]], [{"to": target, "from": sender}, ["trace"]]]
    seeded = {sender: {"balance": hex(10**18)}, target: {"stateDiff": {ZERO: word(42)}}}
    first, second = rpc("trace_callMany", deploy, None, seeded)
    assert first["trace"][0]["result"]["address"] == target
    assert second["output"] == ZERO
    # A nonce or existing code still precludes deployment.
    for collision in ({"nonce": "0x1"}, {"code": "0x00"}):
        seeded[target].update(collision)
        assert "error" in rpc("trace_call", create, ["trace"], None, seeded)["trace"][0]
        seeded[target].pop(next(iter(collision)))

    rpc("trace_call", call, flags, "latest", {counter: {"state": {}, "stateDiff": {}}}, error=-32602)
    rpc("trace_call", call, flags, None, None, {"bad": True}, error=-32602)
    rpc("trace_call", call, flags, None, {counter: {"movePrecompileToAddress": moved}}, error=-32000)
    rpc("trace_callMany", batch, None, 1, error=-32602)
    rpc("trace_callMany", batch, None, None, {}, {}, error=-32602)
    assert rpc("eth_getCode", target, "latest") == "0x"
    assert rpc("eth_getCode", counter, "latest") == "0x"
    assert rpc("eth_getStorageAt", counter, ZERO, "latest") == ZERO


def check_parity_calls(folder):
    spec = extended_genesis()
    # Increment a storage slot. Deliberately omit STOP so that the final
    # instruction must be completed from the implicit end-of-code callback.
    spec["alloc"][CONTRACT] = {"balance": "0x0", "code": "0x5f546001015f55"}
    spec["alloc"][REVERT] = {"balance": "0x0", "code": "0x5f5ffd"}
    spec["alloc"][DEST] = {"balance": "0x0", "code": "0x" + subcall(REVERT, 0) + "00"}
    spec["alloc"][EMPTY] = {"balance": "0x0", "code": "0x5f5f5500", "storage": {ZERO: "0x1"}}
    exhausted = "0x" + "da" * 20
    spec["alloc"][exhausted] = {"balance": "0x0", "nonce": "0xffffffffffffffff",
                               "code": "0x5f5f5ff000"}
    with start(folder, genesis=spec, keep_alive=True) as rpc:
        check_parity_overrides(rpc)
        call = {"from": SENDER, "to": CONTRACT}
        flags = ["trace", "stateDiff", "vmTrace"]
        nonce = rpc("eth_getTransactionCount", SENDER, "latest")
        first = rpc("trace_call", call, flags)
        steps = first["vmTrace"]["ops"]
        assert [op["op"] for op in steps] == ["PUSH0", "SLOAD", "PUSH1", "ADD", "PUSH0", "SSTORE"]
        assert steps[-1]["ex"]["store"] == {"key": "0x0", "val": "0x1"}
        assert steps[-1]["cost"] == 20000
        assert "transactionHash" not in first and "blockHash" not in first["trace"][0]
        # Default gas is a ceiling. Bill the first call by gas consumed so
        # that a second default-gas invocation still fits the request budget.
        sequence = rpc("trace_callMany", [[call, flags], [call, flags]], "latest")
        assert sequence[0] == first
        change = sequence[1]["stateDiff"][CONTRACT]["storage"][ZERO]["*"]
        assert change == {"from": f"0x{1:064x}", "to": f"0x{2:064x}"}
        assert sequence[1]["vmTrace"]["ops"][-1]["ex"]["store"]["val"] == "0x2"
        nested = rpc("trace_call", dict(call, to=DEST), flags)
        assert nested["trace"][1]["error"] == "Reverted"
        child = next(op for op in nested["vmTrace"]["ops"] if op["op"] == "CALL")
        assert child["sub"]["code"] == "0x5f5ffd" and child["ex"]["push"] == ["0x0"]
        assert child["sub"]["ops"][-1]["op"] == "REVERT"
        # Refunds reduce the receipt charge but not the VM execution cost.
        clearing = rpc("trace_call", dict(call, to=EMPTY), flags)
        gas = sum(op["cost"] for op in clearing["vmTrace"]["ops"])
        assert gas == 5004 and clearing["trace"][0]["result"]["gasUsed"] == hex(gas)
        rpc("trace_callMany", [[call, flags], [call, ["unknown"]]], error=-32602)
        rpc("trace_call", dict(call, bad=True), flags, error=-32602)
        rpc("trace_rawTransaction", "0x01", ["trace"], error=-32602)
        assert rpc("trace_rawTransaction", LOG_CALLS[0][1], ["trace"])["trace"][0]["action"]["to"] == LOG_CONTRACT
        assert rpc("eth_getTransactionCount", SENDER, "latest") == nonce
        assert rpc("eth_getStorageAt", CONTRACT, ZERO, "latest") == ZERO
        assert rpc("trace_call", call, flags) == first

        # Erigon's vmTrace excludes rejected opcodes. An instruction
        # that actually executed and failed is present with null effects.
        def init_steps(program):
            create = {"from": SENDER, "input": "0x" + program}
            return rpc("trace_call", create, ["vmTrace"])["vmTrace"]["ops"]

        for bad in ("0c", "fe", "01", "e601"):  # undefined, INVALID, underflow, pre-Amsterdam DUPN
            assert [op["op"] for op in init_steps("6001" + bad)] == ["PUSH1"]
        jump = init_steps("60035600")[-1]
        assert jump["op"] == "JUMP" and jump["ex"] is None and jump["cost"] == 8
        assert init_steps("5f5ffd")[-1]["ex"]["push"] == []
        # A host call to empty code gets an empty subtrace. A locally
        # rejected CALL or CREATE has a call frame but no child program.
        assert init_steps("5f5f5f5f5f5f5af100")[-2]["sub"] == {"code": "0x", "ops": []}
        failed = rpc("trace_call", {"from": SENDER, "input": "0x5f5f5f5f60015f5af100"}, flags)
        assert failed["trace"][1]["error"] == "Insufficient balance for transfer"
        assert failed["vmTrace"]["ops"][-2]["sub"] is None
        attempted = rpc("trace_call", dict(call, to=exhausted), flags)
        assert attempted["trace"][1]["error"] == "Nonce overflow"
        assert attempted["trace"][1]["result"] is None
        assert attempted["vmTrace"]["ops"][-2]["sub"] is None
        assert rpc("trace_call", dict(call, to=exhausted), ["trace"])["trace"] == attempted["trace"]
        assert rpc("eth_getTransactionCount", SENDER, "latest") == nonce

    # Reth shares the recording cap across the whole batch. One loop fits
    # at 4 MiB. Two fit on the wire but require too many recorded steps.
    loop = [{"to": CONTRACT, "gas": hex(100000)}, ["vmTrace"]]
    override = {CONTRACT: {"code": "0x5b600056"}}
    with patch.dict(os.environ, ETHCPP_TRACE_BYTES=str(4 << 20)):
        with start(folder, genesis=spec, keep_alive=True) as rpc:
            result = rpc("trace_callMany", [loop], "latest", override)
            assert result[0]["vmTrace"]["ops"]
            assert len(json.dumps(result * 2, separators=(",", ":"))) < 4 << 20
            err = rpc("trace_callMany", [loop, loop], "latest", override, error=-32000)
            assert "response budget" in err["message"]
            assert rpc("trace_callMany", [loop], "latest", override) == result


def check_parity_history(rpc, block, ids):
    # Genesis has no block reward or transaction execution.
    assert rpc("trace_block", "earliest") == []
    assert rpc("trace_filter", {"fromBlock": "latest", "toBlock": "earliest"}) == []
    assert rpc("trace_filter", {"fromBlock": "0x0", "toBlock": "0x0"}) == []
    assert rpc("trace_block", "0x424", error=-32001)["message"] == "block 0x424 not found"
    assert rpc("trace_transaction", ZERO) is None and rpc("trace_get", ZERO, []) is None
    assert rpc("trace_replayTransaction", ZERO, ["trace"]) is None
    rows = rpc("trace_block", "latest")
    assert [row["transactionHash"] for row in rows] == ids
    for index, txid in enumerate(ids):
        assert rows[index]["traceAddress"] == [] and rows[index]["transactionPosition"] == index
        assert rpc("trace_transaction", txid) == [rows[index]]
        assert rpc("trace_get", txid, []) == rows[index]
        assert rpc("trace_get", txid, ["0x2"]) is None
    filt = {"blockHash": block["blockHash"]}
    assert rpc("trace_filter", filt) == rows
    assert rpc("trace_filter", dict(filt, after=1, count=2**63-1)) == rows[1:]
    assert rpc("trace_filter", dict(filt, after=2**63-1)) == []
    assert rpc("trace_filter", dict(filt, count=0)) == []
    addr = dict(filt, fromAddress=[LOG_CALLS[0][0]], toAddress=[DEST])
    assert rpc("trace_filter", addr) == []
    assert rpc("trace_filter", dict(addr, mode="union")) == rows[:1]
    for invalid in (dict(filt, toBlock="latest"), {"mode": "or"}, {"after": -1},
                    {"count": -1}, {"count": True}, {"fromAddress": [ZERO]}):
        rpc("trace_filter", invalid, error=-32602)
    rpc("trace_get", ids[0], [0], error=-32602)
    flags = ["trace", "stateDiff", "vmTrace"]
    replayed = rpc("trace_replayBlockTransactions", "latest", flags)
    assert [row["transactionHash"] for row in replayed] == ids
    assert replayed == [rpc("trace_replayTransaction", txid, flags) for txid in ids]
    for entry, (sender, _) in zip(replayed, LOG_CALLS):
        memory = entry["vmTrace"]["ops"][2]["ex"]["mem"]
        assert memory == {"off": 0, "data": "0x" + sender[2:].rjust(64, "0")}
    assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == block["blockHash"]


def check_keccak_block(folder):
    # Each signed transaction hashes its caller's address as a 32-byte word.
    spec = extended_genesis()
    spec["alloc"][LOG_CONTRACT]["code"] = "0x335f5260205f2000"
    with start(folder, genesis=spec, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=DEST,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        # A competing sibling with no transactions for the reorg check below.
        sibling = rpc("engine_forkchoiceUpdatedV3", fc(parent), dict(attrs, timestamp="0xd"))
        empty = rpc("engine_getPayloadV3", sibling["payloadId"])["executionPayload"]
        assert empty["transactions"] == []
        assert rpc("engine_newPayloadV3", empty, [], ZERO)["status"] == "VALID"
        ids = [rpc("eth_sendRawTransaction", raw) for _, raw in LOG_CALLS]
        choice = rpc("engine_forkchoiceUpdatedV3", fc(parent), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        check_parity_history(rpc, block, ids)
        opts = {"tracer": PREIMAGE}
        rows = rpc("debug_traceBlockByHash", block["blockHash"], opts)
        assert len(rows) == 2 and rows == rpc("debug_traceBlockByNumber", "latest", opts)
        for row, txid, (sender, _) in zip(rows, ids, LOG_CALLS):
            data = "0x" + sender[2:].rjust(64, "0")
            result = {rpc("web3_sha3", data): data}
            assert row == {"txHash": txid, "result": result}
            assert rpc("debug_traceTransaction", txid, opts) == result
        before = rpc("trace_block", "latest")
        rpc("engine_forkchoiceUpdatedV3", fc(empty["blockHash"]), None)
        assert rpc("trace_filter", {"fromBlock": "earliest", "toBlock": "latest"}) == []
        assert rpc("trace_transaction", ids[0]) is None
        assert rpc("trace_filter", {"blockHash": block["blockHash"]}) == before
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)
        assert rpc("trace_transaction", ids[0]) == before[:1]
    # Trigger both first-frame and per-instruction failures in the VM hooks.
    for cap in ("1", "128"):
        with patch.dict(os.environ, ETHCPP_TRACE_BYTES=cap), start(folder, genesis=spec) as rpc:
            err = rpc("trace_replayTransaction", ids[0], ["vmTrace"], error=-32000)
            assert "response budget" in err["message"]
            assert rpc("eth_blockNumber") == "0x1"
    with patch.dict(os.environ, ETHCPP_TRACE_BYTES="128"), start(folder, genesis=spec) as rpc:
        assert "response budget" in rpc("trace_block", "latest", error=-32000)["message"]
        err = rpc("debug_traceTransaction", ids[0], opts, error=-32000)
        assert "response budget" in err["message"]
        oversized = dict(opts, stateOverrides={CONTRACT: {"code": "0x6101005f20"}})
        err = rpc("debug_traceCall", {"to": CONTRACT}, "latest", oversized, error=-32000)
        assert "response budget" in err["message"]
        assert rpc("debug_traceTransaction", ids[0], {"tracer": "noopTracer"}) == {}


def check_mux(rpc, bogota=False):
    # Mix a precompile, an ordinary call, two logs and a failed CREATE.
    # The flat child keeps the full tree while the call child filters it.
    code = "0x" + subcall(IDENTITY, 0) + "5f5fa0" + subcall(DEST, 0) + "5f5fa05f5f6001f050"
    override = {CONTRACT: {"code": code}}
    tx = {"from": SENDER, "to": CONTRACT, "input": "0x01234567abcd"}

    def query(name, config, error=None):
        opts = dict(tracer=name, tracerConfig=config, stateOverrides=override)
        return rpc("debug_traceCall", tx, "latest", opts, error=error)

    children = {"callTracer": {"withLog": True, "includePrecompiles": False},
                "flatCallTracer": {"includePrecompiles": True, "convertParityErrors": True},
                "prestateTracer": {"diffMode": True}, "4byteTracer": {}}
    for top in (False, True):
        children["callTracer"]["onlyTopCall"] = top
        traces = query("muxTracer", children)
        assert traces == {name: query(name, cfg) for name, cfg in children.items()}
        assert traces["4byteTracer"] == {"0x01234567-2": 1}
        assert len(traces["flatCallTracer"]) == 4
        logs = traces["callTracer"]["logs"]
        positions = [row["position"] for row in logs]
        if bogota:
            assert positions == ([0, 0] if top else [1, 2])
        else:
            assert positions == ["0x0", "0x0" if top else "0x1"]
    assert query("muxTracer", {"4byteTracer": None}) == {"4byteTracer": {"0x01234567-2": 1}}
    assert query("muxTracer", {}) == {}
    for bad in ([], {"muxTracer": {}}, {"unknown": {}}, {"callTracer": 42},
                {"prestateTracer": {"diffMode": True, "includeEmpty": True}},
                {"flatCallTracer": {"convertParityErrors": "true"}}):
        query("muxTracer", bad, error=-32602)



def check_budgets(rpc, *, bogota):
    block = rpc("eth_getBlockByNumber", "latest", False)
    tx = {"from": SENDER, "to": CONTRACT}
    target = block["transactions"][-1]
    methods = [("debug_traceCall", tx, "latest"), ("debug_traceTransaction", target),
               ("debug_traceBlockByHash", block["hash"]), ("debug_traceBlockByNumber", "latest")]
    for method, *params in methods:
        # Ethrex trace_config_clamps_timeout_and_rejects_oversized_reexec.
        for count in (1025, 2**32 - 1):
            err = rpc(method, *params, {"reexec": count}, error=-32602)
            assert "reexec exceeds maximum allowed value (1024)" in err["message"], err
        for count in (-1, 1.5, True, "0x1"):
            rpc(method, *params, {"reexec": count}, error=-32602)
        for opts in [dict(timeout=""), dict(timeout="forever"), dict(timeout="5"),
                     dict(timeout="1e3s"), dict(timeout="9223372036854775808ns"),
                     dict(timeout=3), dict(limit=-1), dict(limit=1.25), dict(limit="1"),
                     dict(disableStack=1), dict(tracer="callTracer", limit=2),
                     dict(tracer="callTracer", tracerConfig={"timeout": "1s"}),
                     dict(tracer="opcodeTracer", tracerConfig={"limit": -1}),
                     dict(tracer="opcodeTracer", tracerConfig={"timeout": "1ms"}),
                     dict(tracer="opcodeTracer", limit=3, tracerConfig={"limit": 1}),
                     dict(tracer="muxTracer", tracerConfig={"callTracer": {"limit": 2}})]:
            rpc(method, *params, opts, error=-32602)
        for expired in ("0", "-1.5s", "1ns"):
            msg = rpc(method, *params, {"timeout": expired}, error=-32000)
            assert msg["message"] == "execution timeout", msg
        noop = rpc(method, *params, dict(timeout="+0h1m.25s100µs", tracer="noopTracer"))
        for count in (None, 0, 1024):
            assert rpc(method, *params, dict(tracer="noopTracer", reexec=count)) == noop
        if method.startswith("debug_traceBlock"):
            assert noop == [dict(txHash=h, result={}) for h in block["transactions"]]
        else:
            assert noop == {}
        named = dict(tracer="opcodeTracer", tracerConfig={"limit": 2, "disableStack": True})
        reply = rpc(method, *params, named)
        if method.startswith("debug_traceBlock"):
            reply = reply[-1]["result"]
        # CONTRACT has no code until overridden below.
        if method != "debug_traceCall":
            assert len(reply["structLogs"]) == 2
            assert all(step["stack"] is None for step in reply["structLogs"])
    mux = dict(tracer="muxTracer", tracerConfig={"noopTracer": {}, "callTracer": {}})
    result = rpc("debug_traceTransaction", target, mux)
    assert result["noopTracer"] == {}
    assert result["callTracer"] == rpc("debug_traceTransaction", target, {"tracer": "callTracer"})
    assert rpc("debug_traceCall", tx, "latest", dict(
        tracer="muxTracer", tracerConfig={"noopTracer": {}})) == {"noopTracer": {}}

    # Stopping collection after a prefix must still run the remaining EVM
    # instructions. Keep the same HTTP connection for the next untraced call.
    overrides = {CONTRACT: {"code": "0x602a5f5260205ff3"}}
    opts = dict(timeout="1.5s", stateOverrides=overrides)
    complete = rpc("debug_traceCall", tx, "latest", opts)
    short = rpc("debug_traceCall", tx, "latest", dict(opts, limit=2))
    n = 2 if bogota else 1  # Ethrex counts steps, Geth counts serialized bytes.
    assert short == dict(complete, structLogs=complete["structLogs"][:n])
    assert int(short["returnValue"], 16) == 42
    enabled = rpc("debug_traceCall", tx, "latest", dict(opts, enableMemory=True))
    assert enabled == rpc("debug_traceCall", tx, "latest", dict(opts, disableMemory=False))
    assert complete == rpc("debug_traceCall", tx, "latest", dict(opts, disableMemory=True))
    assert enabled == rpc("debug_traceCall", tx, "latest", dict(
        opts, disableMemory=True, enableMemory=True))
    named = dict(opts, tracer="opcodeTracer", tracerConfig={
        "limit": 2, "disableStack": True, "enableMemory": True, "enableReturnData": True})
    result = rpc("debug_traceCall", tx, "latest", named)
    assert len(result["structLogs"]) == 2 and result["returnValue"] == short["returnValue"]
    for step in result["structLogs"]:
        assert step["memory"] == [] and step["memSize"] == 0
        assert step["returnData"] == "0x" and step["stack"] is None
    if bogota:
        steps = rpc("debug_traceCall", tx, "latest", dict(
            opts, enableMemory=True, enableReturnData=True))["structLogs"]
        assert steps[0]["memSize"] == 0 and steps[0]["memory"] == []
        assert steps[-1]["memSize"] == 32 and steps[-1]["memory"] == [short["returnValue"]]
        assert all(step["returnData"] == "0x" for step in steps)
        for tracer in [dict(limit=1), dict(tracer="opcodeTracer", tracerConfig={"limit": 2}),
                       dict(tracer="noopTracer"), dict(tracer="callTracer"),
                       dict(tracer="prestateTracer"), mux]:
            looping = dict(tracer, timeout="2ms", stateOverrides={CONTRACT: {"code": "0x5b5f56"}})
            error = rpc("debug_traceCall", tx, "latest", looping, error=-32000)
            assert error["message"] == "execution timeout", error
            assert rpc("eth_call", tx, "latest", overrides) == short["returnValue"]
            assert rpc("debug_traceCall", tx, "latest", opts) == complete


def check_response_budget(folder, client, genesis):
    # The existing chain has exactly two transactions. The compact no-op
    # block response is one byte over this limit including its final ']'.
    hashes = ["0x" + "00" * 32] * 2
    rows = [dict(txHash=h, result={}) for h in hashes]
    encoded = json.dumps(rows, separators=(",", ":"))
    with patch.dict(os.environ, ETHCPP_TRACE_BYTES=str(len(encoded) - 1)):
        with start(folder, client, genesis, keep_alive=True) as rpc:
            block = rpc("eth_getBlockByNumber", "latest", False)
            txid = block["transactions"][-1]
            call = {"from": SENDER, "to": CONTRACT, "input": "0x" + "23" * 32}
            for method, args in [("debug_traceTransaction", [txid]),
                                 ("debug_traceCall", [call, "latest"])]:
                assert rpc(method, *args, {"tracer": "noopTracer"}) == {}
                for opts in [dict(tracer="callTracer", tracerConfig={"withLog": True}),
                             dict(tracer="flatCallTracer"),
                             dict(tracer="muxTracer", tracerConfig={"callTracer": {}})]:
                    err = rpc(method, *args, opts, error=-32000)
                    assert "response budget" in err["message"], err
            for key, selector in [("ByHash", block["hash"]), ("ByNumber", "latest"),
                                  ("", rpc("debug_getRawBlock", block["hash"]))]:
                err = rpc("debug_traceBlock" + key, selector, {"tracer": "noopTracer"}, error=-32000)
                assert "response budget" in err["message"], err
            assert rpc("eth_call", call, "latest") == "0x"
    with patch.dict(os.environ, ETHCPP_TRACE_BYTES=str(len(encoded))):
        with start(folder, client, genesis) as rpc:
            expected = [dict(txHash=h, result={}) for h in block["transactions"]]
            assert rpc("debug_traceBlockByNumber", "latest", {"tracer": "noopTracer"}) == expected
            raw = rpc("debug_getRawBlock", "latest")
            assert rpc("debug_traceBlock", raw, {"tracer": "noopTracer"}) == expected


def check_transfers(rpc):
    # One real log, a transfer, a reverted child (including its log), and
    # SELFDESTRUCT to a beneficiary. A second transaction reverts at the root.
    code = "0x5f5fa0" + subcall(DEST, 1) + subcall(REVERT, 2) + "73" + EMPTY[2:] + "ff"
    block = dict(stateOverrides={CONTRACT: {"code": code}}, calls=[
        {"from": SENDER, "to": CONTRACT, "value": "0x7"},
        {"from": SENDER, "to": REVERT, "value": "0x2"},
        {"from": SENDER, "to": DEST, "value": "0x3"},
    ])

    def simulate(**options):
        args = dict(blockStateCalls=[block], returnFullTransactions=True, **options)
        return rpc("eth_simulateV1", args, "latest")[0]

    plain = simulate()
    traced = simulate(traceTransfers=True, returnTrieLog=True)
    for key in ("hash", "receiptsRoot", "stateRoot", "logsBloom", "gasUsed"):
        assert plain[key] == traced[key], key
    assert [log["address"] for log in plain["calls"][0]["logs"]] == [CONTRACT]
    first, reverted, last = traced["calls"]
    assert reverted["status"] == "0x0" and not reverted["logs"]
    logs = first["logs"] + last["logs"]
    assert [log["address"] for log in logs] == [ETH, CONTRACT, ETH, ETH, ETH]
    assert [int(t["data"], 16) for t in logs if t["address"] == ETH] == [7, 1, 6, 3]
    assert [log["logIndex"] for log in logs] == list(map(hex, range(5)))
    assert all(log["blockHash"] == plain["hash"] for log in logs)
    assert logs[-1]["transactionIndex"] == "0x2"
    assert traced["hash"][2:] in traced["trieLog"] and code[2:] in traced["trieLog"]
    assert int(plain["transactions"][0]["gas"], 16) == 600000
    assert int(plain["transactions"][1]["gas"], 16) == 600000 - int(first["gasUsed"], 16)
    assert plain == simulate() and rpc("eth_getCode", CONTRACT, "latest") == "0x"

    # Ethrex callcode_trace_log_names_the_callee, with and without EIP-7702.
    # A reverted CALLCODE loses its event and its LOG0. A DELEGATECALL
    # inherits the outer value but must not produce another transfer.
    delegate = "5f5f5f5f73" + EMPTY[2:] + "611234f450"
    code = "0x" + subcall(REVERT, 2, "f2") + subcall(DEST, 1, "f2") + delegate
    for delegated in (False, True):
        overrides = {CONTRACT: {"code": code}, EMPTY: {"code": "0x00"}}
        if delegated:
            overrides[DEST] = {"code": "0xef0100" + EMPTY[2:]}
        block = dict(stateOverrides=overrides, calls=[
            {"from": SENDER, "to": CONTRACT, "value": "0x3"},
        ])
        plain = simulate()
        traced = simulate(traceTransfers=True)
        assert plain["hash"] == traced["hash"] and not plain["calls"][0]["logs"]
        row = traced["calls"][0]
        assert row["status"] == "0x1"
        outer, inner = row["logs"]
        assert outer["address"] == inner["address"] == ETH
        assert inner["logIndex"] == "0x1" and int(inner["data"], 16) == 1
        assert inner["topics"][1:] == ["0x" + "00" * 12 + a[2:] for a in (CONTRACT, DEST)]


def check_simulation_validation(rpc, *, bogota=False):
    head = rpc("eth_getBlockByNumber", "latest", False)
    nonce = rpc("eth_getTransactionCount", SENDER, "latest")
    sender = {"code": "0x60545f5260205ff3", "nonce": "0x5"}
    # The callee returns EXTCODESIZE(CALLER) and PREVRANDAO. The sender's
    # own code must remain executable in this block and in the next one.
    randao = "0x" + "ab" * 32
    state = {SENDER: sender, LOG_CONTRACT: {"code": "0x333b5f524460205260405ff3"}}
    call = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x20000"}
    own = dict(call, to=SENDER)
    env = dict(prevRandao=randao, baseFeePerGas="0x0")
    first = dict(blockOverrides=env, stateOverrides=state, calls=[call, own])
    second = dict(blockOverrides=env, calls=[own])
    plan = dict(validation=True, returnFullTransactions=True, blockStateCalls=[first, second])
    method = "eth_simulateV1"
    blocks = rpc(method, plan)
    assert blocks == rpc(method, plan, None) == rpc(method, plan, "latest")
    assert blocks[0]["parentHash"] == head["hash"] and blocks[1]["parentHash"] == blocks[0]["hash"]
    assert [tx["nonce"] for b in blocks for tx in b["transactions"]] == ["0x5", "0x6", "0x7"]
    results = [result for b in blocks for result in b["calls"]]
    assert all(result["status"] == "0x1" for result in results)
    assert results[0]["returnData"] == "0x" + f"{8:064x}" + randao[2:]
    assert all(int(result["returnData"], 16) == 0x54 for result in results[1:])

    # GenericCallTransaction is a wire schema in both validation modes.
    # An explicit type byte does not change the inferred envelope.
    recipient = "0x" + "aB" * 20
    access = dict(address=recipient, storageKeys=[ZERO])
    probe = dict(call, to=recipient, input="0x01", accessList=[access])
    encoded = dict(probe, type="0x02", nonce="0x5", data=probe["input"])
    if bogota:
        encoded["nonceKeys"] = []
    malformed = [dict(type="0x100"), dict(type=2), dict(to=recipient[2:]), dict(input="0x1"),
                 {"from": "0x" + "zz" * 20}, dict(to="0x" + "zz" * 20), dict(data="0xAA"),
                 dict(nonce="0x10000000000000000"), dict(gas="0x10000000000000000"),
                 dict(value=hex(1 << 256)), dict(blobVersionedHashes=["0x01" + "AB" * 31]),
                 dict(accessList=[dict(access, extra=True)]),
                 dict(accessList=[dict(access, storageKeys=[ZERO[2:]])])]
    for field in ("gas", "nonce", "chainId", "value", "gasPrice", "maxFeePerGas",
                  "maxPriorityFeePerGas", "maxFeePerBlobGas"):
        malformed.extend({field: v} for v in (None, 1, "1", "0x01", "0xA"))
    for strict in (False, True):
        params = dict(plan, validation=strict)
        plain = dict(params, blockStateCalls=[dict(first, calls=[probe])])
        typed = dict(params, blockStateCalls=[dict(first, calls=[encoded])])
        assert rpc(method, plain) == rpc(method, typed)
        for change in malformed:
            bad = dict(second, calls=[dict(own, **change)])
            rpc(method, dict(params, blockStateCalls=[first, bad]), error=-32602)
        # A blob transaction requires a recipient in both modes. The
        # zero address is a recipient, unlike an omitted or null field.
        blob = {"from": SENDER, "gas": "0x20000", "input": "0x00", "maxFeePerBlobGas": "0x2",
                "blobVersionedHashes": ["0x01" + "00" * 31]}
        valid = dict(blob, to="0x" + "00" * 20)
        row = dict(first, calls=[valid])
        [included] = rpc(method, dict(params, blockStateCalls=[row]))
        assert included["transactions"][0]["type"] == "0x3" and included["blobGasUsed"] == "0x20000"
        # This fixture runs on Prague and Bogota. Prague can include seven
        # blobs in one transaction, while Osaka and later allow at most six.
        for count in (6, 7):
            many = dict(valid, blobVersionedHashes=valid["blobVersionedHashes"] * count)
            request = dict(params, blockStateCalls=[dict(first, calls=[many])])
            if bogota and count == 7:
                rpc(method, request, error=-32602)
            else:
                [included] = rpc(method, request)
                assert included["blobGasUsed"] == hex(count * 131072)
        for version in ("00", "02", "ff"):
            invalid = dict(valid, blobVersionedHashes=["0x" + version + "00" * 31],
                           maxFeePerBlobGas=hex(1 << 64))
            rpc(method, dict(params, blockStateCalls=[dict(first, calls=[invalid])]), error=-32602)
        auth = dict(address=CONTRACT, authority=EMPTY, chainId="0x0", nonce="0x0")
        for conflict in (blob, dict(blob, to=None), dict(valid, authorizationList=[]),
                         dict(valid, authorizationList=[auth])):
            bad = dict(first, calls=[conflict])
            rpc(method, dict(params, blockStateCalls=[bad]), error=-32602)
        # A set-code call must have a recipient and at least one
        # authorization. A zero address remains a valid destination.
        delegation = {"from": SENDER, "gas": "0x50000", "authorizationList": [auth]}
        zero = dict(delegation, to=valid["to"])
        for invalid in (delegation, dict(delegation, to=None), dict(zero, authorizationList=[])):
            bad = dict(first, calls=[invalid])
            rpc(method, dict(params, blockStateCalls=[bad]), error=-32602)
        [block] = rpc(method, dict(params, blockStateCalls=[dict(first, calls=[zero])]))
        assert block["calls"][0]["status"] == "0x1" and block["transactions"][0]["type"] == "0x4"
        # Reject malformed fields in a later block before the earlier
        # block can fail its intrinsic gas check.
        early = dict(first, calls=[dict(call, gas="0x1")])
        late = dict(second, calls=[dict(own, nonce="0x07")])
        rpc(method, dict(params, blockStateCalls=[early, late]), error=-32602)

    # Strict simulation still checks the evolving state, funds and fork limits.
    for bad_nonce, code in [("0x6", -38010), ("0x8", -38011)]:
        bad = dict(second, calls=[dict(own, nonce=bad_nonce)])
        rpc(method, dict(plan, blockStateCalls=[first, bad]), error=code)
    for values, code in [({"balance": "0x0"}, -38014), ({"nonce": "0xffffffffffffffff"}, -32603)]:
        bad = dict(first, calls=[dict(call, value="0x1")], stateOverrides={SENDER: dict(sender, **values)})
        rpc(method, dict(plan, blockStateCalls=[bad]), error=code)
    limit = 0x20000 if bogota else 0xc000
    creation = {"from": SENDER, "gas": "0x1000000", "input": "0x" + "00" * (limit + 1)}
    rpc(method, dict(plan, blockStateCalls=[dict(first, calls=[creation])]), error=-38025)
    rpc(method, plan, "latest", {}, error=-32602)
    assert rpc("eth_getTransactionCount", SENDER, "latest") == nonce
    assert rpc("eth_getCode", SENDER, "latest") == "0x"


def check_delegation(rpc):
    auth = {"address": CONTRACT, "nonce": "0x0", "chainId": "0x0", "authority": EMPTY}
    code = "0x602a5f5260205ff3"

    def simulate(entry, **options):
        tx = {"from": SENDER, "to": EMPTY, "authorizationList": [entry]}
        row = dict(stateOverrides={CONTRACT: {"code": code}}, calls=[tx])
        return rpc("eth_simulateV1", dict(blockStateCalls=[row]), "latest", **options)

    result = simulate(auth)
    assert int(result[0]["calls"][0]["returnData"], 16) == 42
    simulate(dict(auth, r="0x1"), error=-32602)
    assert simulate(dict(auth, nonce="0x1"))[0]["calls"][0]["returnData"] == "0x"
    # An explicit simulation authority never applies to a later signed
    # envelope, a normal eth_call, or canonical state.
    invalid = dict(auth, r="0x0", s="0x0", v="0x0")
    del invalid["authority"]
    assert simulate(invalid)[0]["calls"][0]["returnData"] == "0x"
    simulate(dict(invalid, yParity="0x1"), error=-32602)
    tx = {"from": SENDER, "to": EMPTY, "authorizationList": [auth]}
    rpc("eth_call", tx, "latest", error=-32602)
    assert rpc("eth_getCode", EMPTY, "latest") == "0x"


def check_call_execution_gas(rpc, amsterdam):
    # Ethrex eth_call_spends_its_whole_gas_limit_on_execution_after_amsterdam.
    # Return GAS at entry, or revert if less than 20M is available.
    state = {CONTRACT: {"code": "0x5a6301312d0081106011575f5260205ff35b5f5ffd"}}
    tx = dict(to=CONTRACT, gas=hex(25_000_000))
    args = (tx, "latest", state)
    # Geth TestTraceCallExecutionGasCapAmsterdam uses the same GAS probe.
    def trace(call, **options):
        return rpc("debug_traceCall", call, "latest", dict(stateOverrides=state, **options))

    result = trace(tx)
    if amsterdam:
        output = rpc("eth_call", *args)
        assert 20_000_000 <= int(output, 16) < 25_000_000
        assert not result["failed"] and result["returnValue"] == output
        assert trace(tx, tracer="callTracer")["output"] == output
        # The RPC cap and the overridden block limit still apply.
        assert rpc("eth_call", dict(tx, gas=hex(30_000_000)), "latest", state) == output
        assert trace(dict(tx, gas=hex(30_000_000)))["returnValue"] == output
        rpc("eth_call", *args, dict(gasLimit=hex(19_000_000)), error=3)
        assert trace(tx, blockOverrides=dict(gasLimit=hex(19_000_000)))["failed"]
        assert trace(dict(tx, gas=hex(19_000_000)))["failed"]
    else:
        rpc("eth_call", *args, error=3)
        assert result["failed"]
    rpc("eth_estimateGas", *args, error=3)
    assert rpc("eth_createAccessList", *args)["error"] == "execution reverted"


def check_authorization_refund(rpc, *, amsterdam=False):
    # The offline Geth tuple authorizes the funded second genesis account.
    from wallet import AUTH

    authority = LOG_CALLS[1][0]
    base = {"from": SENDER, "to": CONTRACT, "gas": "0x50000"}
    signed = dict(base, authorizationList=[AUTH])
    stop = {CONTRACT: {"code": "0x00"}}

    def trace(tx, state=stop, **options):
        result = rpc("debug_traceCall", tx, "latest", dict(stateOverrides=state, **options))
        assert not result["failed"]
        return result

    result = trace(signed)
    first, = result["structLogs"]
    assert first["op"] == "STOP"
    if amsterdam:
        # EIP-2780 replaces the refund with state-dependent charges.
        assert "refund" not in first
        return

    # StructLog includes the whole counter before the first instruction.
    # The final bill credits at most 1/5 of 21,000 + 25,000.
    assert first["refund"] == 12500 and result["gas"] == 36800
    assert trace(signed, tracer="opcodeTracer")["structLogs"][0]["refund"] == 12500
    # An accepted tuple still earns its credit when it writes identical code.
    same = {**stop, authority: {"code": "0xef0100" + AUTH["address"][2:]}}
    assert trace(signed, same) == result
    repeated = trace(dict(base, authorizationList=[AUTH, AUTH]))
    assert repeated["structLogs"][0]["refund"] == 12500 and repeated["gas"] == 58500
    skipped = trace(signed, {**stop, authority: {"nonce": "0x1"}})
    assert "refund" not in skipped["structLogs"][0] and skipped["gas"] == 46000

    # A child inherits the transaction credit once. Its own SSTORE refund
    # stays with the caller only when the child commits.
    parent = "0x5f5f5f5f5f73" + DEST[2:] + "5af15000"
    for end, retained in (("00", 17300), ("5f5ffd", 12500)):
        child = dict(code="0x5f5f55" + end, state={ZERO: "0x" + "01" * 32})
        rows = trace(signed, {CONTRACT: dict(code=parent), DEST: child})["structLogs"]
        nested = [row for row in rows if row["depth"] == 2]
        assert rows[0]["refund"] == nested[0]["refund"] == nested[2]["refund"] == 12500
        assert nested[2]["op"] == "SSTORE" and nested[-1]["refund"] == 17300
        assert rows[-1]["depth"] == 1 and rows[-1]["refund"] == retained

    # A root REVERT cannot undo the earlier authorization.
    revert = dict(stateOverrides={CONTRACT: {"code": "0x5f5ffd"}})
    failed = rpc("debug_traceCall", signed, "latest", revert)
    assert failed["failed"] and failed["gas"] == 36804
    assert [s["refund"] for s in failed["structLogs"]] == [12500] * 3

    # Abort at the opcode tracer's 64-step memory cap after authorization.
    opts = dict(tracer="opcodeTracer", enableMemory=True, stateOverrides={CONTRACT: {"code": "0x5b5f56"}})
    err = rpc("debug_traceCall", signed, "latest", opts, error=-32000)
    assert err["message"] == "trace exceeds step budget", err
    assert "refund" not in trace(base)["structLogs"][0]
    assert trace(signed) == result


def check_storage_range(folder):
    from frame import rlp
    from peer_packets import data

    spec = extended_genesis()
    # Each signed call increments slot zero. It starts at 127 to cross the
    # one-byte RLP boundary and make the transaction position observable.
    # LOG0 covers literal bytes on either side of 0x80. LOG1 exercises
    # the short/long RLP length boundaries in the same signed receipt.
    code = "5f546001015f55" + "607f5f5360015fa0" + "60805f5360015fa0"
    code += "".join(f"3361{width:04x}5fa1" for width in (0, 55, 56, 255, 256))
    spec["alloc"][LOG_CONTRACT].update(code="0x" + code,
                                      storage={"0x0": "0x7f", "0x1": "0x1234", "0x2": "0xff"})
    method = "debug_storageRangeAt"
    with start(folder, genesis=spec, keep_alive=True) as rpc:
        genesis = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        rpc(method, genesis, 0, LOG_CONTRACT, "0x", 1, error=-32000)
        account, info = "debug_accountAt", "debug_accountInfoAt"
        for query in (account, info):
            rpc(query, genesis, 0, LOG_CONTRACT, error=-32602)
            rpc(query, ZERO, 0, LOG_CONTRACT, error=-32001)
        for _, raw in LOG_CALLS:
            rpc("eth_sendRawTransaction", raw)
        withdrawal = dict(index="0x0", validatorIndex="0x1", address=EMPTY, amount="0x1")
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=DEST,
                     parentBeaconBlockRoot=ZERO, withdrawals=[withdrawal])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(genesis), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert block["transactions"] == [raw for _, raw in LOG_CALLS]
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        head = block["blockHash"]

        def word(n):
            return "0x%064x" % n

        receipts = rpc("eth_getBlockReceipts", head)
        encoded = []
        for receipt, (sender, _) in zip(receipts, LOG_CALLS):
            address = data(LOG_CONTRACT)
            logs = [[address, [], b"\x7f"], [address, [], b"\x80"]]
            logs += [[address, [data(sender).rjust(32, b"\0")], (b"\x80" + bytes(n))[:n]]
                     for n in (0, 55, 56, 255, 256)]
            raw = rlp([1, int(receipt["cumulativeGasUsed"], 16), data(receipt["logsBloom"]), logs])
            encoded.append("0x" + raw.hex())
        assert len(encoded) == 2 and rpc("debug_getRawReceipts", head) == encoded
        keys = [rpc("web3_sha3", word(i)) for i in range(3)]
        ordered = sorted(keys)
        for index in (0, 1):
            rows = {k: dict(key=None, value=word(v))
                    for k, v in zip(keys, (127 + index, 0x1234, 255))}
            assert rpc(method, head, index, LOG_CONTRACT, "0x", 3) == dict(storage=rows, nextKey=None)
            cursor = "0x"
            for i, k in enumerate(ordered):
                reply = rpc(method, head, index, LOG_CONTRACT, cursor, 1)
                assert reply["storage"] == {k: rows[k]}
                cursor = reply["nextKey"]
                assert cursor == (ordered[i + 1] if i < 2 else None)
            assert rpc(method, head, index, LOG_CONTRACT, ordered[1][:6], 0) == dict(
                storage={}, nextKey=ordered[1])
        assert rpc(method, head, 1, EMPTY, "0x", 1) == dict(storage=None, nextKey=None)
        assert rpc(method, head, 1, LOG_CONTRACT, "0x" + "ff" * 32, 1) == dict(storage={}, nextKey=None)
        selector = dict(blockHash=head, requireCanonical=True)
        rpc(method, selector, 0, LOG_CONTRACT, "0x", 1, error=-32000)
        for query in (account, info):
            rpc(query, selector, 0, LOG_CONTRACT, error=-32000)
            rpc(query, head, "0x2", LOG_CONTRACT, error=-32602)
            rpc(query, head, -1, LOG_CONTRACT, error=-32602)
        # Each call modifies the same slot. The first intermediate root
        # differs both from genesis and from the second transaction's root.
        initial = rpc("eth_getAccount", LOG_CONTRACT, genesis)
        first = rpc(account, head, "0x0", LOG_CONTRACT)
        last = rpc(account, head, 1, LOG_CONTRACT)
        assert len({a["storageRoot"] for a in (initial, first, last)}) == 3
        assert first == dict(initial, storageRoot=first["storageRoot"])
        assert rpc(info, head, 0, LOG_CONTRACT) == rpc("eth_getAccountInfo", LOG_CONTRACT, genesis)
        later = LOG_CALLS[1][0]
        assert rpc(info, head, 0, later) == rpc("eth_getAccountInfo", later, genesis)
        assert rpc(info, head, 1, later)["nonce"] == "0x1"
        # Even the final transaction precedes withdrawals.
        assert rpc(account, head, 1, EMPTY) is None
        assert rpc(info, head, 1, EMPTY) == dict(nonce="0x0", balance="0x0", code="0x")
        rpc("engine_forkchoiceUpdatedV3", fc(head), None)
        assert rpc("eth_getBalance", EMPTY, "latest") == hex(10**9)
        assert rpc(account, selector, 1, LOG_CONTRACT) == last == rpc(
            "eth_getAccount", LOG_CONTRACT, "latest")
        assert rpc(info, "0x1", "0x1", later) == rpc("eth_getAccountInfo", later, "latest")
        assert rpc(method, selector, 1, LOG_CONTRACT, "0x", 1024) == rpc(
            method, "0x1", 1, LOG_CONTRACT, "0x", 3)
        for index, key, count in ((0, "0x0", 1), (0, word(0) + "00", 1), (0, "0x", 1025),
                                  (0, "0x", -1), (-1, "0x", 2), ("0x0", "0x", 1)):
            rpc(method, "latest", index, LOG_CONTRACT, key, count, error=-32602)
        rpc(method, "latest", 2, LOG_CONTRACT, "0x", 1, error=-32000)
        assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, "earliest") == word(127)
        assert rpc("eth_getStorageAt", LOG_CONTRACT, ZERO, "latest") == word(129)


def check_prefix(folder):
    with start(folder, genesis=extended_genesis(), keep_alive=True) as rpc:
        genesis = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        args = {"from": SENDER, "to": CONTRACT}
        rpc("debug_traceCall", args, "earliest", {"txIndex": "0x0"}, error=-32000)
        for _, raw in LOG_CALLS:
            rpc("eth_sendRawTransaction", raw)
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=DEST,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = rpc("engine_forkchoiceUpdatedV3", fc(genesis), attrs)
        block = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert block["transactions"] == [raw for _, raw in LOG_CALLS]
        assert rpc("engine_newPayloadV3", block, [], ZERO)["status"] == "VALID"
        rpc("engine_forkchoiceUpdatedV3", fc(block["blockHash"]), None)

        # Each of the two transactions pays gas from a different sender.
        # Index 0 sees neither debit, index 1 sees exactly the first.
        for i, (sender, _) in enumerate(LOG_CALLS):
            code = "0x73" + sender[2:] + "315f5260205ff3"
            overrides = {CONTRACT: {"code": code}}
            for index in (0, 1):
                opts = dict(tracer="callTracer", txIndex=hex(index), stateOverrides=overrides)
                row = rpc("debug_traceCall", args, "latest", opts)
                expected = rpc("eth_getBalance", sender, "latest" if i < index else "earliest")
                assert int(row["output"], 16) == int(expected, 16)
            opts["stateOverrides"][sender] = {"balance": "0x123456"}
            assert int(rpc("debug_traceCall", args, "latest", opts)["output"], 16) == 0x123456
        rpc("debug_traceCall", args, "latest", {"txIndex": "0x2"}, error=-32000)
        opts = dict(tracer="callTracer", blockOverrides={"number": "0x2"})
        args = {"to": HASH_CONTRACT, "input": "0x" + "00" * 31 + "01"}
        assert rpc("debug_traceCall", args, "latest", opts)["output"] == block["blockHash"]
        logs = rpc("eth_getLogs", {"blockHash": block["blockHash"]})
        assert len(logs) == 4 and all(row["blockTimestamp"] == "0xc" for row in logs)
        children = {"callTracer": {"withLog": True}, "flatCallTracer": {},
                    "prestateTracer": {"diffMode": True}, "4byteTracer": {}}
        opts = dict(tracer="muxTracer", tracerConfig=children)
        rows = rpc("debug_traceBlockByHash", block["blockHash"], opts)
        assert rows == rpc("debug_traceBlockByNumber", "latest", opts)
        assert len(rows) == 2
        for i, row in enumerate(rows):
            tx = row["txHash"]
            assert row["result"] == rpc("debug_traceTransaction", tx, opts)
            for child, config in children.items():
                solo = dict(tracer=child, tracerConfig=config)
                assert row["result"][child] == rpc("debug_traceTransaction", tx, solo)
            assert row["result"]["flatCallTracer"][0]["transactionPosition"] == i
            assert row["result"]["callTracer"]["logs"][0]["index"] == hex(i * 2)

        check_budgets(rpc, bogota=False)

    check_response_budget(folder, None, extended_genesis())
    os.environ["ETHCPP_LEGACY_LOGS"] = "1"
    with start(folder, genesis=extended_genesis()) as rpc:
        old = rpc("eth_getLogs", {"blockHash": block["blockHash"]})
        legacy = rpc("eth_getBlockReceipts", block["blockHash"])
        assert [log for row in legacy for log in row["logs"]] == old
        timed = rpc("erigon_getBlockReceiptsByBlockHash", block["blockHash"])
        assert [log for row in timed for log in row["logs"]] == logs
        for row in logs:
            del row["blockTimestamp"]
        assert old == logs


if __name__ == "__main__":
    os.environ.pop("ETHCPP_LEGACY_LOGS", None)
    os.environ["ETHCPP_RPC_GAS_CAP"] = "600000"
    genesis = extended_genesis()
    genesis["config"]["pragueTime"] = 0
    # Empty request queues for the local Prague chain.
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                    "0x0000bbddc7ce488642fb579f8b00f3a590007251"):
        genesis["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    genesis["alloc"].update({EMPTY: {"balance": "0x0"},
                             REVERT: {"balance": "0x0", "code": "0x5f5fa05f5ffd"}})
    with tempfile.TemporaryDirectory() as folder, start(Path(folder), genesis=genesis, keep_alive=True) as rpc:
        check_traces(rpc)
        check_keccak(rpc)
        check_mux(rpc)
        check_transfers(rpc)
        check_simulation_limits(rpc)
        check_simulation_options(rpc)
        check_simulation_validation(rpc)
        check_delegation(rpc)
        check_authorization_refund(rpc)
    for amsterdam in (False, True):
        spec = amsterdam_genesis()
        if not amsterdam:
            del spec["config"]["amsterdamTime"]
        with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP="25000000"), tempfile.TemporaryDirectory() as folder, \
                start(Path(folder), genesis=spec, keep_alive=True) as rpc:
            check_call_execution_gas(rpc, amsterdam)
            check_authorization_refund(rpc, amsterdam=amsterdam)
    with tempfile.TemporaryDirectory() as folder:
        check_parity_calls(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_keccak_block(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_prefix(Path(folder))
    with tempfile.TemporaryDirectory() as folder:
        check_storage_range(Path(folder))
