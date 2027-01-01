"""Reth opcode gas reports for signed Cancun and Bogota transactions."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from bogota_tracing import install
from engine import LOG_CALLS, LOG_CONTRACT, RAW, SENDER, TO, ZERO, extended_genesis, fc, start
from frame import DEST, signed
from inclusion import attrs, build, genesis, payload

BLOCK = "trace_blockOpcodeGas"
TX = "trace_transactionOpcodeGas"
ERROR = "ots_getTransactionError"
TRACE = "ots_traceTransaction"
OPS = "ots_getInternalOperations"
TARGET = "0x" + "00" * 19 + "33"
NESTED = "0x" + "00" * 19 + "44"


def usage(row):
    assert set(row) == {"transactionHash", "opcodeGas"}
    items = {}
    for item in row["opcodeGas"]:
        assert set(item) == {"opcode", "count", "gasUsed"}
        assert item["opcode"] not in items
        assert type(item["count"]) is int and item["count"] > 0
        assert type(item["gasUsed"]) is int and item["gasUsed"] >= 0
        items[item["opcode"]] = (item["count"], item["gasUsed"])
    return items


def check_block(rpc, block, selector):
    report = rpc(BLOCK, selector)
    assert set(report) == {"blockHash", "blockNumber", "transactions"}
    assert report["blockHash"] == block["hash"]
    assert report["blockNumber"] == int(block["number"], 16)
    assert [t["transactionHash"] for t in report["transactions"]] == block["transactions"]
    return report


def cancun(rpc, head):
    settings = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                    parentBeaconBlockRoot=ZERO, withdrawals=[])
    choice = rpc("engine_forkchoiceUpdatedV3", fc(head), settings)
    body = rpc("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
    assert rpc("engine_newPayloadV3", body, [], ZERO)["status"] == "VALID"
    rpc("engine_forkchoiceUpdatedV3", fc(body["blockHash"]), None)
    return rpc("eth_getBlockByHash", body["blockHash"], False)


def caller(op="f1", value=0, grant=1000, target="33"):
    amount = f"60{value:02x}" if op in ("f1", "f2") else ""
    return "5f" * 4 + amount + "60" + target + f"61{grant:04x}" + op + "00"


def execute(client, bogota, code, child=None, balance=10, *, nested=None, raw=LOG_CALLS[0][1],
            expected_error=None, expected_trace=None, operations=None, creation=None, failed_init=None):
    chain = genesis() if bogota else extended_genesis()
    chain["alloc"][LOG_CONTRACT].update(balance=hex(balance), code="0x" + code)
    if child is not None:
        chain["alloc"][TARGET] = dict(balance="0x1", code="0x" + child)
    if nested is not None:
        chain["alloc"][NESTED] = dict(balance="0x1", code="0x" + nested)
    with tempfile.TemporaryDirectory() as tmp, start(Path(tmp), client, chain, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        if bogota:
            parent = install(rpc, parent, attrs(1, []))["hash"]
        tx = rpc("eth_sendRawTransaction", raw)
        block = install(rpc, parent, attrs(2, [])) if bogota else cancun(rpc, parent)
        assert block["transactions"] == [tx]
        if expected_error is not None:
            assert rpc(ERROR, tx) == expected_error
        if expected_trace is not None:
            trace = rpc(TRACE, tx)
            assert trace == expected_trace, trace
        if operations is not None:
            assert rpc(OPS, tx) == operations
        if creation is not None:
            if creation == 2:
                material = "0xd694" + LOG_CONTRACT[2:] + "80"
            else:
                init = rpc("web3_sha3", failed_init or "0x600160010100")
                material = "0xff" + LOG_CONTRACT[2:] + ZERO[2:] + init[2:]
            dest = "0x" + rpc("web3_sha3", material)[-40:]
            actual = rpc(OPS, tx)
            assert actual == [{"type": creation, "from": LOG_CONTRACT, "to": dest, "value": "0x0"}], actual
            if failed_init:
                root, attempt = rpc(TRACE, tx)
                kind = "CREATE" if creation == 2 else "CREATE2"
                assert root["to"] == LOG_CONTRACT
                assert attempt == {"type": kind, "depth": 1, "from": LOG_CONTRACT, "to": dest,
                                   "value": "0x0", "input": failed_init, "output": "0x"}, attempt
                debug = rpc("debug_traceTransaction", tx, dict(tracer="callTracer"))
                frame, = debug["calls"]
                assert frame["type"] == kind and frame["error"] == "execution reverted"
                assert "to" not in frame and rpc(ERROR, tx) == "0x"
        logs = rpc("debug_traceTransaction", tx, dict(disableStack=True, disableStorage=True))
        single = rpc(TX, tx)
        assert check_block(rpc, block, "latest")["transactions"] == [single]
        assert rpc("debug_traceTransaction", tx, dict(disableStack=True, disableStorage=True)) == logs
        return usage(single), logs["structLogs"]


def transaction_error_cases(client, bogota):
    # Reth otterscan.rs transaction_error_returns_only_revert_data.
    data = "63deadbeef5f526004601c"
    for code in (data + "f3", "5f5ffd", "62ffffff51", "fe"):
        execute(client, bogota, code, expected_error="0x")
    execute(client, bogota, caller(grant=65535), data + "fd", expected_error="0x")

    def entry(kind, depth, sender, dest, value="0x0", output="0x"):
        return {"type": kind, "depth": depth, "from": sender, "to": dest,
                "value": value, "input": "0x", "output": output}

    root = entry("CALL", 0, SENDER, LOG_CONTRACT)
    # A revert remains visible even when the parent catches it. The next
    # sibling follows the nested call and starts at the parent's depth + 1.
    first = caller(grant=20000)[:-2] + "50"
    execute(client, bogota, first + caller("fa", target="44"), caller("f4", target="44"),
            nested=data + "fd", operations=[], expected_trace=[
                root, entry("CALL", 1, LOG_CONTRACT, TARGET),
                entry("DELEGATECALL", 2, TARGET, NESTED, None, "0xdeadbeef"),
                entry("STATICCALL", 1, LOG_CONTRACT, NESTED, None, "0xdeadbeef")])
    # Reth and Erigon both cover a self-destruct following a child call.
    execute(client, bogota, first + "6044ff", "00", nested="00", expected_trace=[
        root, entry("CALL", 1, LOG_CONTRACT, TARGET),
        entry("SELFDESTRUCT", 1, LOG_CONTRACT, NESTED, "0xa")],
        operations=[{"type": 1, "from": LOG_CONTRACT, "to": NESTED, "value": "0xa"}])
    # The inner transfer reverts. Entry order still includes both attempts.
    execute(client, bogota, caller(value=3, grant=20000), caller(value=2, target="44"),
            nested="5f5ffd", operations=[
                {"type": 0, "from": LOG_CONTRACT, "to": TARGET, "value": "0x3"},
                {"type": 0, "from": TARGET, "to": NESTED, "value": "0x2"}])

    # The first transaction clears a pre-existing slot. Only the second
    # sees zero and reverts. Replaying from either block boundary alone
    # therefore gives the wrong answer for one of the two transactions.
    chain = genesis() if bogota else extended_genesis()
    code = "0x5f54601157" + data + "fd5b5f5f5500"
    chain["alloc"][LOG_CONTRACT].update(code=code, storage={ZERO: "0x1"})
    with tempfile.TemporaryDirectory() as tmp, start(Path(tmp), client, chain, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        if bogota:
            parent = install(rpc, parent, attrs(1, []))["hash"]
        for args in ((), (None,), (ZERO, {}), (ZERO[2:],), (ZERO[:-2],), (ZERO[:-1] + "g",)):
            rpc(ERROR, *args, error=-32602)
            rpc(TRACE, *args, error=-32602)
            rpc(OPS, *args, error=-32602)
        assert rpc(ERROR, ZERO) is None
        assert rpc(TRACE, ZERO) is None
        assert rpc(OPS, ZERO) == []
        ids = [rpc("eth_sendRawTransaction", raw) for _, raw in LOG_CALLS]
        assert rpc(ERROR, ids[0]) is None
        assert rpc(TRACE, ids[0]) is None
        assert rpc(OPS, ids[0]) == []
        block = install(rpc, parent, attrs(2, [])) if bogota else cancun(rpc, parent)
        first, second = block["transactions"]
        assert rpc("eth_getTransactionReceipt", first)["status"] == "0x1"
        assert rpc("eth_getTransactionReceipt", second)["status"] == "0x0"
        assert rpc(ERROR, second) == "0xdeadbeef"
        assert rpc(TRACE, second)[0]["output"] == "0xdeadbeef"
        assert rpc(ERROR, first) == "0x"
        assert rpc("eth_getBlockByNumber", "latest", False) == block


def inspector_cases(client, bogota):
    # Port evm2-inspectors 1.0.0 tests/it/opcode.rs. Give the child an
    # explicit grant so the same signed envelope can test the OOG boundaries.
    cold, value_fee = (3000, 11300) if bogota else (2600, 9000)
    for child, extra in [("600160010100", 4), ("fe", 1), ("0c", 0)]:
        counts, _ = execute(client, bogota, caller(grant=65535), child)
        assert counts["CALL"] == (1, cold) and sum(n for n, _ in counts.values()) == 9 + extra
        if extra == 4:
            assert counts["ADD"] == (1, 3)
        if extra == 1:
            assert counts["INVALID"] == (1, 0)
    for grant, cost in [(2306, 0), (3000, 2994), (30000, 29994 if bogota else 22100)]:
        counts, _ = execute(client, bogota, caller(grant=grant), "600160005500")
        assert counts["SSTORE"] == (1, cost)
    # The nested cold call has only 640 gas after its seven PUSHes.
    counts, _ = execute(client, bogota, caller(grant=661), "6000" * 5 + "604461fffff100")
    assert counts["CALL"] == (2, cold + 640)

    for op, name in [("f1", "CALL"), ("f2", "CALLCODE")]:
        for value, balance in [(0, 10), (1, 10), (1, 0)]:
            for child in [None, "00", "5f5ffd", "fe"]:
                counts, _ = execute(client, bogota, caller(op, value), child, balance)
                expected = cold + value_fee * value
                if op == "f1" and value and child is None:
                    # The 60k envelope cannot pay Bogota new-account state gas.
                    expected = 44983 if bogota else expected + 25000
                assert counts[name] == (1, expected), (name, value, balance, child, counts)

    # Struct logs retain the grant. Reth's totals exclude all of it, even
    # when the EIP-150 cap binds or the child is an identity precompile.
    for op, name in [("f1", "CALL"), ("f2", "CALLCODE"), ("f4", "DELEGATECALL"), ("fa", "STATICCALL")]:
        for grant in (1000, 65535):
            for target, cost in [("33", cold), ("04", 100)]:
                counts, logs = execute(client, bogota, caller(op, grant=grant, target=target), "600160010100")
                step, = [s for s in logs if s["op"] == name]
                available = step["gas"] - cost
                assert step["gasCost"] == cost + min(grant, available - available // 64)
                assert counts[name] == (1, cost)
    # Repeated three-level calls retain child work and charge warm
    # access on the second pass. A 7702 target adds a second cold access.
    outer = caller(grant=65535)
    inner = caller(grant=65535, target="44")
    counts, _ = execute(client, bogota, outer[:-2] + "50" + outer, inner, nested="600160010100")
    assert counts["CALL"] == (4, 2 * cold + 200) and counts["ADD"] == (2, 6)
    if bogota:
        counts, _ = execute(client, True, outer, "ef0100" + NESTED[2:], nested="600160010100")
        assert counts["CALL"] == (1, 2 * cold) and counts["ADD"] == (1, 3)

    # evm2 charges the dispatch debit even if the handler cannot pop
    # the arguments. Creation and topic charges happen inside handlers.
    for op, name, charge in [("f1", "CALL", 100), ("f0", "CREATE", 0), ("a4", "LOG4", 375)]:
        counts, _ = execute(client, bogota, op)
        assert counts == {name: (1, charge)}, counts

    # The identity precompile's own execution is excluded. Memory expansion
    # for its one-byte input and output belongs to the CALL.
    counts, _ = execute(client, bogota, "60015f60015f5f600461fffff100")
    assert counts["CALL"] == (1, 103)
    counts, _ = execute(client, bogota, "44445f5f2000")
    assert counts["DIFFICULTY"] == (2, 4) and counts["KECCAK256"] == (1, 30)
    if not bogota:
        counts, _ = execute(client, False, "5f5f5ff000")
        assert counts["CREATE"] == (1, 32000) and counts["STOP"] == (1, 0)
        counts, _ = execute(client, False, "00", raw=RAW)
        assert counts == {}  # transfer to a plain account


def state_gas(client):
    # Reuse the offline development signer for a 1.5M gas envelope.
    # LOG_CALLS cannot afford the Bogota account creation charge.
    from wallet import DEV_FILE

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        wallet = root / "dev.wallet"
        wallet.write_text(DEV_FILE)
        wallet.chmod(0o400)
        with start(root, client, extra=("--wallet-key", str(wallet))) as rpc:
            tx = {"from": SENDER, "to": LOG_CONTRACT, "nonce": "0x0", "gas": "0x180000",
                  "gasPrice": "0x77359400", "input": "0x", "value": "0x0"}
            raw = rpc("eth_signTransaction", tx)["raw"]

    for bogota, cost in [(False, 32000), (True, 12000 + 183600)]:
        for salt, op, name, overhead in [("", "f0", "CREATE", 2), ("5f", "f5", "CREATE2", 8)]:
            code = "656001600101005f52" + salt + "6006601a5f" + op + "00"
            counts, _ = execute(client, bogota, code, raw=raw, creation=2 if name == "CREATE" else 3)
            assert counts[name] == (1, cost + overhead)
            assert counts["ADD"] == (1, 3) and counts["STOP"] == (2, 0)
            # Erigon records the prospective recipient at entry even if
            # initcode reverts. Geth's callTracer drops it on failure.
            failed = "625f5ffd5f52" + salt + "6003601d5f" + op + "00"
            counts, _ = execute(client, bogota, failed, raw=raw, creation=2 if name == "CREATE" else 3,
                                failed_init="0x5f5ffd")
            assert counts[name] == (1, (12000 if bogota else cost) + overhead)
            assert counts["REVERT"] == (1, 0)

    # Account creation borrows from execution gas. A failed endowment or
    # reverted constructor gives it back before the parent resumes.
    for balance, spill in [(0, 0), (10, 183600)]:
        counts, _ = execute(client, True, caller(value=1), balance=balance, raw=raw)
        assert counts["CALL"] == (1, 14300 + spill)
    # The identity precompile accepts empty input. BLAKE2F rejects it.
    for target, spill in [("04", 183600), ("09", 0)]:
        counts, _ = execute(client, True, caller(value=1, target=target), raw=raw)
        assert counts["CALL"] == (1, 11400 + spill)
    counts, _ = execute(client, True, "60015f555f5f5500", raw=raw)
    assert counts["SSTORE"] == (2, 110020)  # refill has a zero, never negative, step cost


def history(client, root):
    chain = genesis()
    # Keep the pending candidate stable across consecutive reads.
    chain["timestamp"] = "0x100000000"
    chain["alloc"][LOG_CONTRACT].update(
        code="0x5f548060011415600f5750335f55005b5f5260205f2000", storage={ZERO: "0x1"})
    with start(root, client, chain, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)
        assert check_block(rpc, parent, "earliest")["transactions"] == []
        assert rpc(TX, ZERO) is None
        for selector, name in [(ZERO, "hash " + ZERO), ("0x1", "0x1"),
                               (dict(blockHash=ZERO, requireCanonical=True), "canonical hash " + ZERO)]:
            assert rpc(BLOCK, selector, error=-32001)["message"] == "block not found: " + name
        for method, arg in [(BLOCK, "latest"), (TX, ZERO)]:
            rpc(method, error=-32602)
            rpc(method, arg, {}, error=-32602)
            rpc(method, "garbage", error=-32602)
        sibling = build(rpc, parent["hash"], dict(attrs(1, []), timestamp=hex(2**32 + 12)))
        assert payload(rpc, sibling, [])["status"] == "VALID"
        ids = [rpc("eth_sendRawTransaction", raw) for _, raw in LOG_CALLS]
        pending = rpc("eth_getBlockByNumber", "pending", False)
        pending_rows = check_block(rpc, pending, "pending")["transactions"]
        assert rpc(TX, ids[0]) is None and rpc("eth_blockNumber") == "0x0"
        block = install(rpc, parent["hash"], dict(attrs(2, []), timestamp=hex(2**32 + 24)))
        report = check_block(rpc, block, "latest")
        assert report["transactions"] == pending_rows == [rpc(TX, tx) for tx in ids]
        first, second = map(usage, pending_rows)
        assert "SSTORE" in first and "KECCAK256" not in first
        assert "SSTORE" not in second and second["KECCAK256"] == (1, 36)
        for tag in ["0x1", block["hash"], dict(blockNumber="0x1"), dict(blockHash=block["hash"])]:
            assert rpc(BLOCK, tag) == report
        # Canonical lookup follows a reorg. A retained side block remains
        # available by explicit hash unless canonicality is requested.
        other = sibling["executionPayload"]["blockHash"]
        rpc("engine_forkchoiceUpdatedV5", fc(other), None)
        assert rpc(BLOCK, "latest") == dict(blockHash=other, blockNumber=1, transactions=[])
        assert rpc(TX, ids[0]) is None and rpc(BLOCK, block["hash"]) == report
        assert rpc(ERROR, ids[0]) is None
        assert rpc(TRACE, ids[0]) is None
        rpc(BLOCK, dict(blockHash=block["hash"], requireCanonical=True), error=-32000)
        rpc("engine_forkchoiceUpdatedV5", fc(block["hash"]), None)
        assert rpc(TX, ids[1]) == pending_rows[1]
        assert rpc(ERROR, ids[1]) == "0x"
    limit = len(json.dumps(report, separators=(",", ":")))
    for n in [limit, limit - 1]:
        with patch.dict(os.environ, ETHCPP_TRACE_BYTES=str(n)), start(root, client, chain) as rpc:
            if n == limit:
                assert rpc(BLOCK, "latest") == report
            else:
                assert "response budget" in rpc(BLOCK, "latest", error=-32000)["message"]
            assert rpc(TX, ids[1]) == pending_rows[1]


def frames_and_bounds(client):
    counts, _ = execute(client, True, "5f50" * 2047 + "5f00")
    assert counts == {"PUSH0": (2048, 4096), "POP": (2047, 4094), "STOP": (1, 0)}
    chain = genesis()
    chain["alloc"]["0x" + DEST.hex()] = dict(balance="0x0", code="0x345f5260205f2000")
    chain["alloc"]["0x" + "0a" * 20]["code"] = "0x602a5f5260205f205f5ffd"
    chain["alloc"][LOG_CONTRACT]["code"] = "0x" + "5f50" * 2048 + "00"
    with tempfile.TemporaryDirectory() as tmp, start(Path(tmp), client, chain, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)
        first = install(rpc, parent["hash"], attrs(1, []))
        raw, txid = signed(0)
        assert rpc("eth_sendRawTransaction", raw) == txid
        block = install(rpc, first["hash"], attrs(2, []))
        single = rpc(TX, txid)
        assert check_block(rpc, block, "latest")["transactions"] == [single]
        # Two reverted frames, a skipped transfer and a final successful one.
        counts = usage(single)
        assert counts["KECCAK256"] == (3, 108) and counts["CALLVALUE"] == (2, 4)
        assert counts["REVERT"] == (1, 0)
        large = install(rpc, block["hash"], attrs(3, [LOG_CALLS[1][1]]))
        for method, arg in [(BLOCK, "latest"), (TX, large["transactions"][0])]:
            assert "step budget" in rpc(method, arg, error=-32000)["message"]
        assert rpc(TX, txid) == single
        assert rpc("eth_getBlockByNumber", "latest", False) == large


if __name__ == "__main__":
    for bogota in (False, True):
        transaction_error_cases(sys.argv[1], bogota)
        inspector_cases(sys.argv[1], bogota)
        print("Bogota" if bogota else "Cancun", "opcode gas inspector cases passed")
    state_gas(sys.argv[1])
    with tempfile.TemporaryDirectory() as directory:
        history(sys.argv[1], Path(directory))
    frames_and_bounds(sys.argv[1])
    print("Opcode gas state charges, replay, pending, reorg, frame rollback and budgets passed")
