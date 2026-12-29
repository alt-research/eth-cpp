"""In-process chain fixtures for native tracing and eth_simulateV1."""
import os
from pathlib import Path
import tempfile

from engine import HASH_CONTRACT, LOG_CALLS, SENDER, ZERO, extended_genesis, fc, start


CONTRACT = "0x" + "c1" * 20
REVERT = "0x" + "c2" * 20
EMPTY = "0x" + "c3" * 20
DEST = "0x" + "d1" * 20
IDENTITY = "0x" + "00" * 19 + "04"
ETH = "0x" + "ee" * 20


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


def check_prefix(folder):
    with start(folder, genesis=extended_genesis()) as rpc:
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

    os.environ["ETHCPP_LEGACY_LOGS"] = "1"
    with start(folder, genesis=extended_genesis()) as rpc:
        old = rpc("eth_getLogs", {"blockHash": block["blockHash"]})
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
    with tempfile.TemporaryDirectory() as folder, start(Path(folder), genesis=genesis) as rpc:
        check_traces(rpc)
        check_mux(rpc)
        check_transfers(rpc)
        check_delegation(rpc)
    with tempfile.TemporaryDirectory() as folder:
        check_prefix(Path(folder))
