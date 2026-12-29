"""KECCAK256 input tracing on both Bogota execution backends."""
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from engine import LOG_CALLS, LOG_CONTRACT, SENDER, ZERO, start
from inclusion import attrs, genesis
from tracing import PREIMAGE, check_keccak


def check_preimages(client, backend, install):
    opts = {"tracer": PREIMAGE}
    call = {"from": SENDER, "to": LOG_CONTRACT}

    def trace(rpc, code, config=opts, error=None):
        overrides = {LOG_CONTRACT: dict(code="0x" + code)}
        return rpc("debug_traceCall", call, "latest", dict(config, stateOverrides=overrides), error=error)

    chain = genesis()
    # The first sender replaces an existing storage word. Only the second
    # transaction reads it into memory and hashes it.
    chain["alloc"][LOG_CONTRACT].update(
        code="0x5f548060011415600f5750335f55005b5f5260205f2000", storage={ZERO: "0x1"})
    with tempfile.TemporaryDirectory() as tmp, start(Path(tmp), client, chain, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)
        block = install(rpc, parent["hash"], attrs(1, [raw for _, raw in LOG_CALLS]))
        txs = block["transactions"]
        assert len(txs) == 2
        sender = rpc("eth_getTransactionByHash", txs[0])["from"]
        word = "0x" + sender[2:].rjust(64, "0")
        expected = [{}, {rpc("web3_sha3", word): word}]
        rows = rpc("debug_traceBlockByHash", block["hash"], opts)
        assert rows == rpc("debug_traceBlockByNumber", "latest", opts)
        assert rows == [dict(txHash=tx, result=expected[i]) for i, tx in enumerate(txs)], rows
        mux = dict(tracer="muxTracer", tracerConfig={PREIMAGE: None, "callTracer": {}, "prestateTracer": {}})
        mixed = rpc("debug_traceBlockByHash", block["hash"], mux)
        for i, tx in enumerate(txs):
            assert rpc("debug_traceTransaction", tx, opts) == expected[i]
            assert rpc("debug_traceCall", call, "latest", dict(opts, txIndex=hex(i))) == expected[i]
            assert mixed[i] == dict(txHash=tx, result=rpc("debug_traceTransaction", tx, mux))
            assert mixed[i]["result"][PREIMAGE] == expected[i]
        assert rpc("eth_getStorageAt", LOG_CONTRACT, "0x0", "latest") == word
        assert rpc("eth_getBlockByNumber", "latest", False) == block
        check_keccak(rpc)

        # Unaligned slices can straddle two 32-byte memory chunks. Include
        # a read past the ordinary logger's 64-step memory capture limit.
        code = "5f50" * 100 + "60aa601f5360bb6020536006601d2000"
        data = "0x0000aabb0000"
        assert trace(rpc, code, dict(opts, tracerConfig=None)) == {rpc("web3_sha3", data): data}
        assert trace(rpc, "60017f" + "ff" * 32 + "20") == {}
        if backend == "levm":
            # Fail the whole mux instead of returning a truncated prefix.
            exact = "5f50" * 2046 + "60015f2000"
            assert trace(rpc, exact) == {rpc("web3_sha3", "0x00"): "0x00"}
            excessive = "5f50" + exact
            assert "step budget" in trace(rpc, excessive, mux, -32000)["message"]
            large = "5f6202000053" + "5f50" * 135
            err = trace(rpc, large + "60015f2000", error=-32000)
            assert "memory snapshot budget" in err["message"]
            assert trace(rpc, large + "00") == {}
            assert rpc("debug_traceCall", call, "latest", opts) == expected[1]

    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, ETHCPP_TRACE_BYTES="512"):
        with start(Path(tmp), client, chain, keep_alive=True) as rpc:
            install(rpc, parent["hash"], attrs(1, []))
            assert "response budget" in trace(rpc, "6102005f2000", error=-32000)["message"]
            # Single-entry maps take 75 + 2 * length compact JSON bytes.
            # A duplicate should consume no extra output budget.
            assert "response budget" in trace(rpc, "60db5f2000", error=-32000)["message"]
            data = "0x" + "00" * 218
            assert trace(rpc, "60da5f205060da5f2000") == {rpc("web3_sha3", data): data}
    check_rollback(client, install)


def check_rollback(client, install):
    from frame import DEST, signed

    # The first two EXECUTE frames run, then revert as an atomic group.
    # The third is skipped. The independent final transfer still executes.
    g = genesis()
    dest = "0x" + DEST.hex()
    g["alloc"][dest] = dict(balance="0x0", code="0x345f5260205f2000")
    g["alloc"]["0x" + "0a" * 20]["code"] = "0x602a5f5260205f205f5ffd"
    with tempfile.TemporaryDirectory() as tmp, start(Path(tmp), client, g, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)
        head = install(rpc, parent["hash"], attrs(1, []))
        raw, txid = signed(0)
        assert rpc("eth_sendRawTransaction", raw) == txid
        block = install(rpc, head["hash"], attrs(2, []))
        assert block["transactions"] == [txid]
        receipt = rpc("eth_getTransactionReceipt", txid)
        assert [int(f["status"], 16) for f in receipt["frameReceipts"]] == [1, 1, 1, 0, 2, 1]
        words = [f"0x{value:064x}" for value in (300, 42, 700)]
        expected = {rpc("web3_sha3", data): data for data in words}
        opts = dict(tracer=PREIMAGE)
        assert rpc("debug_traceTransaction", txid, opts) == expected
        assert rpc("debug_traceBlockByHash", block["hash"], opts) == [dict(txHash=txid, result=expected)]
        tx = rpc("eth_getTransactionByHash", txid)
        call = {k: tx[k] for k in ("from", "type", "gas", "nonce", "frames", "maxFee",
                                   "maxPriorityFeePerGas")}
        assert rpc("debug_traceCall", call, "latest", dict(opts, txIndex="0x0")) == expected
        mux = dict(tracer="muxTracer", tracerConfig={PREIMAGE: {}, "callTracer": {}})
        result = rpc("debug_traceTransaction", txid, mux)
        assert result[PREIMAGE] == expected and result["callTracer"]["gasUsed"] == receipt["gasUsed"]
        assert rpc("eth_getBalance", dest, "latest") == hex(700)
        assert rpc("eth_getTransactionReceipt", txid) == receipt
