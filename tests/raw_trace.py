"""Trace caller-supplied RLP blocks against canonical and detached parent states."""
import os
from pathlib import Path
import socket
import tempfile
from unittest.mock import patch

from bogota_tracing import install
from engine import HASH_CALL, LOG_CALLS, LOG_CONTRACT, SENDER, TO, ZERO, extended_genesis, start
from frame import signed
from inclusion import attrs, genesis
from peers import data, encode, group, integer, take
from prune import head, proposal, submit
from rpc_extra import websocket

METHOD = "debug_traceBlock"
CALLS = dict(tracer="callTracer", tracerConfig={"withLog": True})


def unpack(raw):
    _, fields, tail = take(raw)
    assert not tail
    items = []
    while fields:
        item, _, fields = take(fields)
        items.append(item)
    return items


def replace(raw, *, header=None, body=None):
    parts = unpack(data(raw))
    fields = unpack(parts[0])
    for i, encoded in (header or {}).items():
        fields[i] = encoded
    parts[0] = group(*fields)
    for i, encoded in (body or {}).items():
        parts[i] = encoded
    return "0x" + group(*parts).hex()


def listen():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()


def diagnostics(rpc, raw, expected):
    for arg in ({}, 3, "", raw[2:], "0x123", "0xzz"):
        rpc(METHOD, arg, error=-32602)
    rpc(METHOD, error=-32602)
    rpc(METHOD, raw, [], error=-32602)
    rpc(METHOD, raw, {}, None, error=-32602)
    rpc(METHOD, raw, dict(tracer="unknown"), error=-32602)
    rpc(METHOD, raw, dict(overrides={}), error=-32000)
    rpc("debug_traceBlockFromFile", raw, error=-32601)
    for arg in ("0x", "0xc0", raw[:-2], raw + "00", replace(raw, body={2: group(group())})):
        error = rpc(METHOD, arg, error=-32000)
        assert error["message"].startswith("could not decode block"), error
    for i, root in ((1, "transactions"), (3, "withdrawals")):
        error = rpc(METHOD, replace(raw, body={i: group()}), error=-32000)
        assert error["message"] == f"{root} root mismatch", error
    unknown = replace(raw, header={0: encode(data(ZERO))})
    assert rpc(METHOD, unknown, error=-32000)["message"] == "parent block not found"
    assert rpc(METHOD, rpc("debug_getRawBlock", "earliest"), error=-32000)["message"] == "genesis is not traceable"

    # Pinned Reth's trace_raw_block_requires_header_to_extend_parent cases.
    # Timestamps may be equal. The extra gas at the upper bound is inclusive.
    bound = 30_000_000 + 30_000_000 // 1024
    for changes in ({11: integer(12)}, {9: integer(bound)}):
        assert rpc(METHOD, replace(raw, header=changes)) == expected
    for changes in ({8: integer(3)}, {11: integer(11)}, {9: integer(bound + 1)}):
        rpc(METHOD, replace(raw, header=changes), error=-32602)
    rpc(METHOD, "0x" + "00" * ((8 << 20) + 1), error=-32005)
    rpc(METHOD, replace(raw, body={1: group(b"\\xc0" * 65537)}), error=-32005)
    assert rpc(METHOD, raw, dict(timeout="1ns"), error=-32000)["message"] == "execution timeout"
    assert rpc(METHOD, raw, None) == expected


def check(root):
    address = listen()
    args = ("--rpc-port", str(address[1]), "--rpc-trace", "--retain-states", "2")
    spec = extended_genesis()
    # Return the withdrawal recipient's balance to distinguish parent states.
    spec["alloc"][LOG_CONTRACT]["code"] = "0x73" + TO[2:] + "3160005260206000f3"
    with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP="1000000"), start(
            root, genesis=spec, extra=args, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        first = proposal(rpc, origin, 1)
        parent = submit(rpc, first)
        sibling = submit(rpc, proposal(rpc, origin, 1, amount=2))
        head(rpc, parent)
        one = rpc("debug_getRawBlock", parent)
        assert rpc(METHOD, one) == []
        txid = rpc("eth_sendRawTransaction", HASH_CALL)
        read = rpc("eth_sendRawTransaction", LOG_CALLS[1][1])
        tip = submit(rpc, proposal(rpc, parent, 2))
        head(rpc, tip)
        raw = rpc("debug_getRawBlock", tip)
        rows = rpc("debug_traceBlockByHash", tip)
        assert len(rows) == 2 and rpc(METHOD, raw) == rows
        calls = rpc("debug_traceBlockByHash", tip, CALLS)
        def output(traces, tx):
            return next(r["result"]["output"] for r in traces if r["txHash"] == tx)

        assert output(calls, txid) == parent
        opts = dict(tracer="muxTracer", tracerConfig={"callTracer": {}, "prestateTracer": {}})
        assert rpc(METHOD, raw, opts) == rpc("debug_traceBlockByNumber", "latest", opts)
        with websocket(address) as ws:
            assert ws(METHOD, raw, CALLS)["result"] == calls
        diagnostics(rpc, raw, rows)

        # The same bytes must follow their parent hash after a reorg, even
        # when a different state and BLOCKHASH are canonical at this height.
        head(rpc, sibling)
        pool = rpc("txpool_content")
        assert rpc(METHOD, raw, CALLS) == calls
        changed = replace(raw, header={0: encode(data(sibling))})
        alt = rpc(METHOD, changed, CALLS)
        assert output(alt, txid) == sibling
        assert int(output(alt, read), 16) - int(output(calls, read), 16) == 10**9
        assert rpc("eth_blockNumber") == "0x1" and rpc("txpool_content") == pool
        head(rpc, tip, tip)
        assert rpc("admin_prune")["oldestBlock"] == "0x1"
        assert rpc(METHOD, one, error=-32000)["message"] == "parent state unavailable"
        assert rpc(METHOD, raw) == rows

    # Replay an unimported block on a second node. The block and its
    # transaction index, state and receipts must remain absent afterwards.
    fresh = root / "fresh"
    fresh.mkdir()
    address = listen()
    with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP="100000000"), start(
            fresh, genesis=spec, extra=("--rpc-port", str(address[1]))) as rpc:
        with websocket(address) as ws:
            assert ws(METHOD, raw)["error"]["code"] == -32601
        assert submit(rpc, first) == parent
        head(rpc, parent)
        assert rpc(METHOD, raw, CALLS) == calls
        assert rpc(METHOD, replace(raw, header={9: integer(100_000_000)})) == rows
        rpc(METHOD, replace(raw, header={9: integer(100_000_001)}), error=-32602)
        assert rpc("eth_getBlockByHash", tip, False) is None
        assert rpc("eth_getTransactionByHash", txid) is None
        assert rpc("eth_getTransactionReceipt", txid) is None
        assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x0"
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == parent


def large_transaction(root):
    # A single transaction can legitimately be larger in bytes than the
    # list entry count limit. Exercise that path with a typed envelope.
    from wallet import DEV_FILE, DYNAMIC

    root.mkdir()
    path = root / "dev.wallet"
    path.touch(mode=0o600)
    path.write_text(DEV_FILE)
    with start(root, extra=("--wallet-key", str(path))) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        tx = dict(DYNAMIC, gas="0x100000", data="0x" + "00" * 65537)
        txid = rpc("eth_sendTransaction", tx)
        tip = submit(rpc, proposal(rpc, parent, 1))
        raw = rpc("debug_getRawBlock", tip)
        assert len(data(raw)) > 65536
        rows = rpc(METHOD, raw)
        assert [r["txHash"] for r in rows] == [txid]
        assert rows == rpc("debug_traceBlockByHash", tip)


def bogota(root):
    root.mkdir()
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), start(root, genesis=genesis()) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        parent = install(rpc, parent, attrs(1, []))["hash"]
        wire, txid = signed(0)
        assert rpc("eth_sendRawTransaction", wire) == txid
        block = install(rpc, parent, attrs(2, [LOG_CALLS[1][1]]))
        raw = rpc("debug_getRawBlock", block["hash"])
        for opts in ({}, CALLS, dict(tracer="noopTracer"), dict(tracer="prestateTracer")):
            rows = rpc(METHOD, raw, opts)
            assert len(rows) == 2 and txid in {r["txHash"] for r in rows}
            assert rows == rpc("debug_traceBlockByHash", block["hash"], opts)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(Path(folder))
        large_transaction(Path(folder) / "large")
        bogota(Path(folder) / "bogota")
    print("Raw traceBlock parent, canonical and detached execution, bounds and Bogota checks passed")
