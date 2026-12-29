"""Trace and simulate Engine-imported Bogota blocks on either execution backend."""
import argparse
import json
from pathlib import Path
import re
import tempfile

from engine import HASH_CONTRACT, LOG_CALLS, LOG_CONTRACT, SENDER, TO, ZERO, fc, start
from inclusion import attrs, build, genesis, payload
from tracing import check_budgets, check_mux, check_response_budget


def install(rpc, parent, attributes):
    block = build(rpc, parent, attributes)
    status = payload(rpc, block, attributes["inclusionListTransactions"])
    assert status["status"] == "VALID" and status["inclusionListSatisfied"], status
    head = block["executionPayload"]["blockHash"]
    assert rpc("engine_forkchoiceUpdatedV5", fc(head), None)["payloadStatus"]["status"] == "VALID"
    return rpc("eth_getBlockByHash", head, False)


def test_calls(rpc):
    parent = rpc("eth_getBlockByNumber", "latest", False)
    block = install(rpc, parent["hash"], attrs(1, [raw for _, raw in LOG_CALLS]))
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
    rpc("debug_traceCall", call, "latest", dict(blockOverrides={"blobBaseFee": "0x1"}), error=-32000)
    rpc("debug_traceCall", call, "latest", dict(blockOverrides={"time": "0x1"}), error=-32000)
    rpc("debug_traceCall", call, "latest", dict(tracer="unknown"), error=-32000)
    rpc("debug_traceCall", call, "latest",
        dict(stateOverrides={"0x" + "00" * 19 + "04": {"code": "0x00"}}), error=-32000)
    assert rpc("eth_getBlockByNumber", "latest", False) == block
    assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x1"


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


def test_simulation(rpc):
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
    rpc("eth_simulateV1", dict(blockStateCalls=[dict(blockOverrides=dict(blobBaseFee="0x1"))]),
        "latest", error=-32000)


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

    # A non-precompile source, self move, or overridden destination is
    # invalid, even when the destination has a different hex spelling.
    for invalid in [{destination: move(identity)}, {identity: move(identity)},
                    {identity: move(destination), "0x" + "EF" * 20: {"balance": "0x1"}}]:
        row = dict(calls=calls, stateOverrides=invalid)
        rpc("eth_simulateV1", dict(blockStateCalls=[row]), "latest", error=-32000)


def test_frame(root, binary, source):
    # Read the original signed EIP-8141 frame and devnet-1 genesis directly.
    fixtures = source / "bin/client/tests"
    rust = (fixtures / "engine.rs").read_text()
    def constant(key):
        raw = re.search(r'const ' + key + r': &str = "([^"]+)";', rust)[1]
        return "".join(raw.replace("\\", "").split())

    initial = json.loads((fixtures / "genesis-1.json").read_text())
    with start(root, binary, initial) as rpc:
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
                    tx_id = rpc("eth_sendRawTransaction", constant("KEY_REQUEST"))
                    assert tx_id == constant("KEY_REQUEST_HASH")
                block = install(rpc, parent, a)
                parent = block["hash"]

        assert block["transactions"] == [tx_id]
        receipt = rpc("eth_getTransactionReceipt", tx_id)
        tx = rpc("eth_getTransactionByHash", tx_id)
        call = {key: tx[key] for key in
                ["type", "nonce", "from", "gas", "frames", "maxFee", "maxPriorityFeePerGas"]}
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
        assert rpc("eth_call", call, "0x3") == "0x"
        assert rpc("eth_estimateGas", call, "0x3") == tx["gas"]
        access = rpc("eth_createAccessList", call, "0x3")
        assert any(entry["address"] == "0x8874c93c00294137fc7f76089058d1cdf40a8483"
                   and entry["storageKeys"] for entry in access["accessList"])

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
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        with start(Path(root), args.binary, genesis(), keep_alive=True) as rpc:
            test_calls(rpc)
            check_mux(rpc, bogota=True)
            check_budgets(rpc, bogota=True)
            print("Bogota block, transaction, call, overrides and transaction index passed")
            test_simulation(rpc)
            print("Bogota fork boundary, access lists and multi-block simulations passed")
            test_precompile_dispatch(rpc)
            print("Bogota precompile relocation, nested calls and override isolation passed")
        check_response_budget(Path(root), args.binary, genesis())
        test_step_limits(args.binary)
        print("Bogota trace timeouts, step limits, response sizes and recovery passed")
    if args.rattle:
        with tempfile.TemporaryDirectory() as root:
            test_frame(Path(root), args.binary, args.rattle)
