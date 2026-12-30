"""Differential Bogota frame RPC checks for the native and LEVM release builds."""
import argparse
from collections import Counter
from filecmp import cmp
from itertools import product
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from engine import TO, ZERO, start
from inclusion import genesis


SENDER = "0x" + "5e" * 20
VERIFY = dict(mode="0x1", flags="0x3", executionGas="0x90ba", stateGas="0x0", value="0x0", data="0x")
ACTION = dict(VERIFY, mode="0x0", flags="0x0", executionGas="0xc350", target=TO)
TX = {"type": "0x6", "from": SENDER, "frames": [VERIFY, ACTION]}
HASH = "0x01" + "00" * 31
MAX64 = 2**64 - 1
BOOL = (False, True)


def transactions():
    yield TX
    yield {k: v for k, v in TX.items() if k != "type"}
    for field, values in {
        "type": [0, 1, 4, 6, 7, 255], "gas": [0, 1, 99999, 100000, 100001, 2**24, MAX64],
        "maxFee": [0, 1, 100000 * 10**9, 10**18, 2**64, 2**128 - 1, 2**128],
        "maxPriorityFeePerGas": [0, 1, MAX64, 2**64, 2**128],
        "nonce": [0, 1, MAX64], "chainId": [0, 1, 31337], "gasPrice": [0, 1],
        "maxFeePerGas": [0, 1], "maxFeePerBlobGas": [0, 1], "value": [0, 1],
    }.items():
        for value in values:
            yield dict(TX, **{field: hex(value)})
    for field, values in {
        "input": ["0x", "0x00"], "to": [None, TO], "nonceKeys": [[], [ZERO], ["0x1"]],
        "blobVersionedHashes": [[], [ZERO], [HASH], [HASH] * 7], "authorizationList": [[]],
        "accessList": [[], [dict(address=SENDER, storageKeys=[])]],
        "frames": [[], [VERIFY], [ACTION], [VERIFY, VERIFY, ACTION]], "tip": [0, "0x0"],
    }.items():
        for value in values:
            yield dict(TX, **{field: value})
    for field, values in {
        "mode": [0, 1, 2, 3, 4, 127, 256], "flags": [*range(9), 128, 256],
        "executionGas": [0, 1, 2999, 3000, 3001, 5100, 5105, 10**6, 2**24, MAX64],
        "stateGas": [0, 1, 2**24, MAX64], "value": [0, 1, 10**18, 10**18 + 1],
        "target": [None, "0x" + "00" * 20, SENDER, "0x" + "00" * 19 + "04"],
        "data": ["0x", "0x12", "0x1234", "0x" + "99" * 24], "extra": ["0x1"],
    }.items():
        for value in values:
            action = dict(ACTION, **{field: hex(value) if isinstance(value, int) else value})
            yield dict(TX, frames=[VERIFY, action])
    for count in (2, 3, 4, 8, 16, 63, 64):
        yield dict(TX, frames=[VERIFY] + [ACTION] * count)


def simulate(row, strict, **options):
    plan = dict(blockStateCalls=[row], validation=strict, **options)
    return "eth_simulateV1", [plan, "latest"]


def calls():
    for tx in transactions():
        for method in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
            yield method, [tx, "latest"]
        for tracer in ("callTracer", "flatCallTracer", "prestateTracer"):
            yield "debug_traceCall", [tx, "latest", dict(tracer=tracer)]
        yield "trace_call", [tx, ["trace", "stateDiff"], "latest"]
        for strict in BOOL:
            yield simulate(dict(calls=[tx]), strict, returnFullTransactions=True)


def fees():
    # The two frames reserve exactly 100,000 gas. A blob adds 131,072.
    for blob, strict in product(BOOL, repeat=2):
        tx = dict(TX, blobVersionedHashes=[HASH]) if blob else TX
        minimum = 100000 + (131072 if blob else 0)
        prices = (None, 0, 1, minimum - 1, minimum, minimum + 1)
        for fee, nonce, gas in product(prices, (0, 1, 2, MAX64), (None, 50000, 100000)):
            call = dict(tx, nonce=hex(nonce))
            if fee is not None:
                call["maxFee"] = hex(fee)
            if gas is not None:
                call["gas"] = hex(gas)
            yield simulate(dict(calls=[call], stateOverrides={SENDER: dict(nonce="0x1")},
                                blockOverrides=dict(baseFeePerGas="0x1")), strict)
        for gas, fee in product((50000, 100000, 100001), (0, minimum)):
            env = dict(baseFeePerGas="0x1", gasLimit=hex(gas))
            yield simulate(dict(calls=[dict(tx, maxFee=hex(fee))], blockOverrides=env), strict)


def mixed():
    for blob, fee in product(BOOL, (None, 0, 1000000)):
        base = dict(TX, blobVersionedHashes=[HASH]) if blob else TX
        tx = base if fee is None else dict(base, maxFee=hex(fee))
        paid = dict(base, maxFee="0xf4240", maxPriorityFeePerGas="0x2")
        for batch, strict, full in product(([tx, paid], [paid, tx], [tx]), BOOL, BOOL):
            row = dict(calls=batch, blockOverrides=dict(baseFeePerGas="0x1"))
            yield simulate(row, strict, returnFullTransactions=full)


def prestate():
    # Test the entry cost, cold and warm SLOADs, SSTORE and reverting frames.
    programs = ("6005545000", "600554505f5ffd", "600160055500", "600554",
                "600554506006545000", "600554506005545000")
    gas = (2999, 3000, 3001, 3003, 3006, 3080, 3102, 3103, 3104, 5099, 5102, 5103, 5104,
           5105, 5106, 5107, 5108, 5109, 5203, 5207, 5208, 5306, 5307, 5400, 6000, 7000,
           7207, 7208, 7209, 10000, 20000)
    slot = "0x" + "00" * 31 + "05"
    for code, limit, filled in product(programs, gas, BOOL):
        action = dict(ACTION, executionGas=hex(limit), stateGas=hex(97920))
        tx = dict(TX, frames=[VERIFY, action])
        values = {slot: "0x" + "11" * 32} if filled else {}
        state = {TO: dict(code="0x" + code, state=values)}
        yield "debug_traceCall", [tx, "latest", dict(tracer="prestateTracer", stateOverrides=state)]


def blob_traces():
    for count, fee in product((0, 1, 2, 6, 7), (None, 0, 1, 10**7, 10**18)):
        tx = dict(TX, blobVersionedHashes=["0x01" + "23" * 31] * count)
        if fee is not None:
            tx["maxFee"] = hex(fee)
        for price, vm in product((None, 0, 1, 2, 2**64, 2**256 - 1), BOOL):
            env = dict(baseFeePerGas="0x1")
            if price is not None:
                env["blobBaseFee"] = hex(price)
            flags = ["trace", "stateDiff"] + (["vmTrace"] if vm else [])
            yield "trace_call", [tx, flags, "latest", {}, env]
            for budget in (0, 10**18):
                batch = [[tx, flags], [dict(tx, maxFee=hex(budget)), flags]]
                yield "trace_callMany", [batch, "latest", {}, env]


def check(native, levm, cases, count):
    spec = genesis()
    spec["config"]["bogotaTime"] = 0
    spec["alloc"][SENDER] = dict(balance=hex(10**18), code="0x600360006000aa")
    # LOG0 exposes log ordering across multiple simulated calls.
    spec["alloc"][TO] = dict(code="0x5f5fa000" if cases is mixed else "0x6005545000")
    totals = Counter()
    with TemporaryDirectory() as a, TemporaryDirectory() as b, patch.dict(os.environ):
        os.environ["ETHCPP_NATIVE_BOGOTA"] = "1"
        with start(Path(a), native, spec, keep_alive=True) as left:
            del os.environ["ETHCPP_NATIVE_BOGOTA"]
            with start(Path(b), levm, spec, keep_alive=True) as right:
                for i, (method, params) in enumerate(cases(), 1):
                    body = json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params))
                    x, y = left.post(body), right.post(body)
                    for response in (x, y):
                        assert response["id"] == i and response["jsonrpc"] == "2.0", response
                        assert ("result" in response) != ("error" in response), response
                    if "error" in x and "error" in y:
                        # The two VMs have different wording for validation failures.
                        code = x["error"]["code"]
                        assert code == y["error"]["code"], (body, x, y)
                        assert code in {-32602, -32000, -38010, -38011, -38012, -38015, 3}, (body, x)
                        totals[code] += 1
                    else:
                        assert json.dumps(x, sort_keys=True) == json.dumps(y, sort_keys=True), (body, x, y)
                        totals["success"] += 1
                    if cases is prestate:
                        assert "result" in x, (body, x)
                    if method == "eth_estimateGas" and params[0] == TX:
                        assert x.get("result") == hex(100000), (body, x)
                    if cases is mixed:
                        plan = params[0]
                        batch = plan["blockStateCalls"][0]["calls"]
                        if plan["validation"] and any(not int(tx.get("maxFee", "0x0"), 16) for tx in batch):
                            assert x["error"]["code"] == -38012, (body, x)
                        else:
                            block, = x["result"]
                            assert len(block["calls"]) == len(batch)
                            for index, call in enumerate(block["calls"]):
                                log, = call["logs"]
                                assert call["status"] == "0x1" and log["logIndex"] == hex(index)
                                assert log["blockHash"] == block["hash"]
                for rpc in (left, right):
                    assert rpc("eth_blockNumber") == "0x0"
                    assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x0"
    assert sum(totals.values()) == count and totals["success"], totals
    print(f"{cases.__name__} matched on {count} requests, {totals['success']} successful")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native", type=Path)
    parser.add_argument("levm", type=Path)
    args = parser.parse_args()
    assert not cmp(args.native, args.levm, shallow=False), "supply two different builds"
    for cases, count in ((calls, 1017), (fees, 312), (mixed, 72), (prestate, 372), (blob_traces, 900)):
        check(args.native.resolve(), args.levm.resolve(), cases, count)
