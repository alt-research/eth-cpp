"""Offline, signed EIP-8141 and EIP-7702 tests for either execution backend."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
from unittest.mock import patch

from blobs import data, encode, group
from bogota_tracing import install
from engine import HASH_CALL, HASH_CONTRACT, LOG_CALLS, LOG_CONTRACT, SENDER, TO, ZERO, fc, start
from inclusion import attrs, build, genesis, payload
from wallet import AUTH, DEV_FILE

# Deterministic compact signatures produced by libsecp256k1 for the local
# development account (private key 1). Each signs the SHAKE256 hash below.
SIGS = [
    "00eb8170369fadeb20bbc2bd7a09f0cc4ef01d53fb32f831d26a8dcb93f33aafd2"
    "15d557cbd951d529b15af772cf05e8fb8a62c3fdb2a1563b34bcf54c729ab887",
    "00df81441cb3f3db3c36a601cf4c3b23e0199cf7cb238c6c4198bfc7af1703960d"
    "52da71aa7833e4b2c1d5fac4195e3ee0dffc28cc3c27fd843acca8be2f5250ad",
]
DEST = bytes.fromhex("11" * 20)
SECP = (0x81A1).to_bytes(20, "big")
EXPIRY = "0x81413f0cf12e9b6a49b1d0439e081c577d57ffff"
EXPIRY_CODE = "0x60083614600a575f5ffd5b5f3560c01c4211601657005b5f5ffd"


def rlp(value):
    if isinstance(value, (list, tuple)):
        return group(*(rlp(x) for x in value))
    if isinstance(value, int):
        value = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return value if len(value) == 1 and value[0] < 128 else encode(value)


def signed(nonce, *, flags=3, bad=False, chain=31337):
    sender = data(SENDER)
    claim = bytes([32, 32]) + sender.rjust(32, b"\0") + bytes(32)
    verify = [1, flags, b"", [10000, 0], 0, b""]
    if nonce == 0:
        # Transfer, revert, skip. A final transfer is outside the batch.
        actions = [[2, 4, DEST, [30000, 200000], 300, b""],
                   [2, 4, bytes.fromhex("0a" * 20), [30000, 200000], 0, b""],
                   [2, 0, DEST, [30000, 200000], 500, b""],
                   [2, 0, DEST, [30000, 200000], 700, b""]]
    else:
        key = b"\x01" + SECP + sender.rjust(32, b"\0")
        actions = [[2, 0, b"", [80000, 400000], 0, key],
                   [2, 0, b"", [10000, 0], 0, b"\x02" + bytes([1]) * 64],
                   [2, 0, b"", [30000, 0], 0, b"\x00" + DEST]]

    def packet(proof_flags, proof):
        frames = [[3, proof_flags, SECP, [3100, 0], 0, claim + proof], verify, *actions]
        return b"\x06" + rlp([chain, [], nonce, sender, frames, [10**16, 10**9], []])

    preimage = packet(0x40, (65).to_bytes(4, "big"))
    digest = hashlib.shake_256(preimage).digest(32)
    sig = bytearray.fromhex(SIGS[nonce])
    if bad:
        sig[-1] ^= 1
    return "0x" + packet(0, sig).hex(), "0x" + digest.hex()


def calls(rpc):
    # Geth's ValidKey ecRecover vector, also exercised in tests/core.cpp.
    signature = ("0x18c547e4f7b0f325ad1e56f57e26c745b09a3e503d86e00e5255ff7f715d3d1c"
                 "000000000000000000000000000000000000000000000000000000000000001c"
                 "73b1693892219d736caba55bdb67216e485557ea6b6af75f37096c9aa6a5a75f"
                 "eeb940b1d03b21e36b0e47e79769f095fe2ab855bd91e3a38756b7d75a9c4549")
    owner = "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b"
    expected = "0x" + owner[2:].rjust(64, "0")
    recover = dict(to="0x" + "00" * 19 + "01", input=signature)
    with_code = {owner: {"code": "0x00"}}
    assert rpc("eth_call", recover, "earliest", with_code) == expected
    assert rpc("eth_call", recover, "latest", with_code) == "0x"
    assert rpc("eth_call", recover, "latest") == expected
    # VOUCH(keccak256(calldata), 1), then STATICCALL ecRecover over that data.
    program = "0x365f5f376001365f20a560205f365f60015afa503d5ff3"
    voucher = {owner: {"code": program}}
    call = dict(to=owner, input=signature)
    gas = rpc("eth_estimateGas", call, "latest", voucher)
    assert rpc("eth_call", dict(call, gas=gas), "latest", voucher) == expected
    steps = rpc("debug_traceCall", call, "latest", dict(stateOverrides=voucher))
    assert steps["returnValue"] == expected and any(op["op"] == "VOUCH" for op in steps["structLogs"])
    # Relocation must preserve the EIP-8151 code check at the destination.
    elsewhere = "0x" + "e1" * 20
    relocated = {recover["to"]: {"movePrecompileToAddress": elsewhere}}
    moved = dict(recover, to=elsewhere)
    for overrides, result in [(relocated, expected), ({**relocated, **with_code}, "0x")]:
        gas = rpc("eth_estimateGas", moved, "latest", overrides)
        assert rpc("eth_call", dict(moved, gas=gas), "latest", overrides) == result
        trace = rpc("debug_traceCall", moved, "latest", dict(stateOverrides=overrides))
        assert trace["returnValue"] == result
    test = dict(blockStateCalls=[dict(calls=[moved], stateOverrides=relocated),
                                 dict(calls=[moved], stateOverrides={**relocated, **with_code})])
    one, two = rpc("eth_simulateV1", test, "latest")
    assert one["calls"][0]["returnData"] == expected
    assert two["calls"][0]["returnData"] == "0x"
    assert rpc("eth_call", recover, "latest", with_code) == "0x"
    assert rpc("eth_getCode", owner, "latest") == "0x"
    rpc("eth_call", call, "earliest", voucher, error=-32000)
    rpc("eth_call", dict(to="0x" + SECP.hex()), "latest", error=-32000)
    # eth_call may use the full allowance. Estimates retain the block cap.
    block = rpc("eth_getBlockByNumber", "latest", False)
    ordinary = {"from": SENDER, "to": TO}
    remaining = rpc("eth_call", ordinary, "latest", {TO: {"code": "0x5a5f5260205ff3"}})
    assert int(remaining, 16) == int(block["gasLimit"], 16) - 15002
    overrides = {TO: {"code": "0x60015f555f545f5260205ff3"}}
    gas = rpc("eth_estimateGas", ordinary, "latest", overrides)
    assert int(rpc("eth_call", dict(ordinary, gas=gas), "latest", overrides), 16) == 1
    access = rpc("eth_createAccessList", ordinary, "latest", overrides)
    assert access["accessList"] == [{"address": TO, "storageKeys": [ZERO]}]
    assert rpc("eth_getStorageAt", TO, "0x0", "latest") == ZERO


def frame_access_lists(rpc):
    # Ethrex 4ee3793b frame_call_tests.rs, with code in a disposable overlay.
    sender, target, child, skipped = ("0x" + value * 20 for value in ("5e", "c0", "07", "dd"))
    verify = dict(mode="0x1", flags="0x3", executionGas="0x90ba", stateGas="0x0", value="0x0", data="0x")
    execute = dict(verify, mode="0x0", flags="0x0", executionGas="0xc350", target=target)

    def entry(address, *slots):
        return dict(address=address, storageKeys=[f"0x{x:064x}" for x in slots])

    def check(code, entries, gas, *, revert=False, clear=False, batch=None):
        call = {"type": "0x6", "from": sender, "frames": [verify, *(batch or [execute])]}
        state = {sender: dict(balance=hex(10**18), code="0x600360006000aa"),
                 target: dict(code="0x" + code), child: dict(code="0x600654505f5ffd"),
                 skipped: dict(code="0x6007545000")}
        if clear:
            state[target]["stateDiff"] = {ZERO: f"0x{1:064x}"}
        result = dict(accessList=entries, gasUsed=hex(gas))
        if revert:
            result["error"] = "Transaction Reverted"
        for _ in range(2):
            actual = rpc("eth_createAccessList", call, "latest", state)
            assert actual == result, (actual, result)
        trace = rpc("debug_traceCall", call, "latest", dict(stateOverrides=state))
        assert trace["gas"] == gas and trace["failed"] == revert
        # EIP-8141 has no field that can carry the reported storage keys.
        if entries:
            rpc("eth_createAccessList", dict(call, accessList=entries), "latest", state, error=-32000)

    check("6005545000", [entry(target, 5)], 18164)
    check("60dd3100", [], 19062)  # No ordinary account-only rows.
    check("60055450600654505f5ffd", [entry(target, 5, 6)], 20273, revert=True)
    # The third action is skipped when the second reverts the first, so
    # only slots 5 and 6 are observed. Slot 7 belongs to the skipped action.
    batch = [dict(execute, flags="0x4"), dict(execute, flags="0x4", target=child),
             dict(execute, target=skipped)]
    check("6005545000", [entry(child, 6), entry(target, 5)], 24223, batch=batch, revert=True)
    # A child either reverts or runs out of gas attempting SLOAD(6).
    # Its parent reads slot 5 and succeeds in both cases.
    for grant, gas in [("5a", 23290), ("6103e8", 22182)]:
        program = "5f" * 5 + "73" + child[2:] + grant + "f1506005545000"
        check(program, [entry(child, 6), entry(target, 5)], gas)
    # EIP-7778 block gas is 28,163. The payer receives a capped refund.
    check("5f5f5500", [entry(target, 0)], 22531, clear=True)
    assert rpc("eth_getStorageAt", target, ZERO, "latest") == ZERO


def authority_access_lists(rpc):
    # Geth TestCreateAccessListAuthorizationGas with the offline
    # types.SignSetCode vector. The signer is already delegated.
    authority = LOG_CALLS[1][0]
    target = "0x" + "bb" * 20
    state = {authority: dict(code="0xef0100" + target[2:])}
    call = {"from": SENDER, "to": SENDER, "authorizationList": [AUTH]}
    entry = dict(address=authority, storageKeys=[])
    for tag in ("earliest", "latest"):
        gas = rpc("eth_estimateGas", call, tag, state)
        result = rpc("eth_createAccessList", dict(call, gas=gas), tag, state)
        assert result == dict(accessList=[], gasUsed=gas), result
        # An explicit entry, BALANCE or storage read is still reported.
        prior = rpc("eth_createAccessList", dict(call, accessList=[entry]), tag, state)
        assert prior["accessList"] == [entry]
        code = {**state, target: dict(code="0x73" + authority[2:] + "3100")}
        explicit = rpc("eth_createAccessList", dict(call, to=target), tag, code)
        assert explicit["accessList"] == [entry]
        storage = {**state, TO: dict(code="0x60055400")}
        delegated = rpc("eth_createAccessList", dict(call, to=authority), tag, storage)
        assert dict(entry, storageKeys=[f"0x{5:064x}"]) in delegated["accessList"]


def frame_call(rpc, receipt, block, reverted=False):
    tx = rpc("eth_getTransactionByHash", receipt["transactionHash"])
    call = {k: tx[k] for k in
            ("from", "type", "gas", "nonce", "frames", "maxFee", "maxPriorityFeePerGas")}
    access = rpc("eth_createAccessList", call, block)
    assert access["gasUsed"] == receipt["gasUsed"], access
    for opts in ({}, {"tracer": "callTracer", "tracerConfig": {"withLog": True}},
                 {"tracer": "prestateTracer", "tracerConfig": {"diffMode": True}}):
        trace = rpc("debug_traceTransaction", receipt["transactionHash"], opts)
        replay = dict(opts, txIndex=receipt["transactionIndex"])
        assert trace == rpc("debug_traceCall", call, receipt["blockNumber"], replay)
        if not opts:
            assert trace["failed"] == reverted
            assert trace["gas"] == int(receipt["gasUsed"], 16)
    if reverted:
        assert access["error"]
        for method in ("eth_call", "eth_estimateGas"):
            assert rpc(method, call, block, error=3)["data"] == "0x"
    else:
        assert rpc("eth_call", call, block) == "0x"
        assert rpc("eth_estimateGas", call, block) == tx["gas"]
    for method in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
        rpc(method, dict(call, gas=hex(int(tx["gas"], 16) - 1)), block, error=-32000)
    proof = call["frames"][0]["data"]
    call["frames"][0]["data"] = proof[:-2] + f"{int(proof[-2:], 16) ^ 1:02x}"
    rpc("eth_call", call, block, error=-32000)
    return access["accessList"]


def integration(root, client):
    with start(root, client, genesis()) as rpc:
        raw, txid = signed(0)
        def reject(wire):
            rpc("eth_sendRawTransaction", wire, error=-32602)

        reject(raw)  # before activation
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, head, attrs(1, []))["hash"]
        calls(rpc)
        frame_access_lists(rpc)
        authority_access_lists(rpc)
        corrupt, same = signed(0, bad=True)
        assert txid == same and corrupt != raw
        for wire in (corrupt, signed(0, flags=1)[0], signed(0, chain=1)[0], raw + "00"):
            reject(wire)
        assert rpc("eth_sendRawTransaction", raw) == txid
        block = install(rpc, head, attrs(2, []))
        assert block["transactions"] == [txid]
        # Frame transaction IDs exclude the proof bytes.
        assert rpc("ots_getTransactionBySenderAndNonce", SENDER, 0) == txid
        receipt = rpc("eth_getTransactionReceipt", txid)
        access = frame_call(rpc, receipt, "0x1", reverted=True)
        # The signed atomic batch rolls back the SSTORE in genesis.json.
        assert access == [dict(address="0x" + "0a" * 20, storageKeys=[ZERO])], access
        assert receipt["payer"] == SENDER
        frames = receipt["frameReceipts"]
        assert [int(row["status"], 16) for row in frames] == [1, 1, 1, 0, 2, 1], frames
        assert frames[2]["logs"] == [] and frames[2]["stateGasUsed"] == "0x0"
        assert frames[4]["gasUsed"] == "0x0"
        assert rpc("eth_getBalance", "0x" + DEST.hex(), "latest") == hex(700)
        assert rpc("eth_getRawTransactionByHash", txid) == raw
        reject(raw)  # stale nonce
        raw, txid = signed(1)
        assert rpc("eth_sendRawTransaction", raw) == txid
        block = install(rpc, block["hash"], attrs(3, []))
        receipt = rpc("eth_getTransactionReceipt", txid)
        frame_call(rpc, receipt, "0x2")
        assert all(row["status"] == "0x1" for row in receipt["frameReceipts"]), receipt
        assert rpc("eth_getCode", SENDER, "latest") == "0xef0101" + DEST.hex()
        assert rpc("ots_hasCode", SENDER) is True
        assert rpc("ots_getTransactionBySenderAndNonce", SENDER, 1) == txid
        print("Signed frame execution, rollback, key rotation and delegation", block["hash"])


def overwritten_indicator_witness(root, client, write_first):
    # SET_KEY writes the default indicator. SET_DELEGATE replaces it
    # before settlement. A separate account already has the first code.
    chain = genesis()
    twin = "0x" + "bc" * 20
    indicator = "0xef0101" + "00" * 18 + "8141"
    probe = "0x73" + twin[2:] + "3b5f5fa100"  # LOG1 with EXTCODESIZE(twin) as its topic.
    chain["alloc"][twin] = dict(balance="0x0", nonce="0x1", code=indicator)
    chain["alloc"][LOG_CONTRACT]["code"] = probe
    with start(root, client, chain, extra=["--testing"]) as rpc:
        install(rpc, rpc("eth_getBlockByNumber", "latest", False)["hash"], attrs(1, []))
        first, first_id = signed(0)
        rotate, rotate_id = signed(1)
        read = LOG_CALLS[1][1]
        read_id = rpc("web3_sha3", read)
        order = [(rotate, rotate_id), (read, read_id)]
        if not write_first:
            order.reverse()
        attributes = attrs(2, [])
        del attributes["inclusionListTransactions"]
        head = rpc("testing_commitBlockV1", attributes, [first, *(tx for tx, _ in order)])
        assert rpc("eth_getBlockByHash", head, False)["transactions"] == [first_id, *(h for _, h in order)]
        receipt = rpc("eth_getTransactionReceipt", rotate_id)
        assert [f["status"] for f in receipt["frameReceipts"]] == ["0x1"] * 5, receipt
        assert rpc("eth_getCode", SENDER, "latest") == "0xef0101" + DEST.hex()
        assert rpc("eth_getCode", twin, "latest") == indicator
        read_receipt = rpc("eth_getTransactionReceipt", read_id)
        assert read_receipt["status"] == "0x1", read_receipt
        logs = read_receipt["logs"]
        assert [log["topics"] for log in logs if log["address"] == LOG_CONTRACT] == [[f"0x{23:064x}"]]
        raw = rpc("debug_getRawBlock", head)
        witness = rpc("debug_executionWitness", head)
        assert probe in witness["codes"] and indicator not in witness["state"]
        if not write_first:
            assert indicator in witness["codes"]
        hashes = {code: rpc("web3_sha3", code) for code in (probe, indicator)}

    # Replay exactly what the node emitted, then remove only one bytecode.
    # The later rotation cannot recover a missing earlier read.
    path = root / "witness.json"
    for omit in (None, indicator, probe):
        codes = [code for code in witness["codes"] if code != omit]
        path.write_text(json.dumps(dict(block=raw, witness=dict(witness, codes=codes))))
        replay = subprocess.run([client, "replay", "--genesis", root / "test-genesis.json", path],
                                capture_output=True, text=True, timeout=15)
        if omit is None or (omit == indicator and write_first):
            assert replay.returncode == 0 and head in replay.stdout, replay
        else:
            assert replay.returncode == 1 and "unchecked: missing node or code " + hashes[omit] in replay.stderr, replay


def synchronous_frames(root, client):
    sync = "eth_sendRawTransactionSync"
    with start(root, client, genesis()) as rpc:
        first, first_id = signed(0)
        future, future_id = signed(1)
        rpc(sync, future, 1, error=-32602)  # not activated
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, origin, attrs(1, []))["hash"]
        # The proof bytes are omitted from the frame ID. An invalid proof
        # sharing a future transaction's ID must still fail authentication.
        bad, same = signed(1, bad=True)
        assert same == future_id and bad != future
        for raw in (bad, signed(1, chain=1)[0], signed(1, flags=1)[0]):
            rpc(sync, raw, 1, error=-32602)
        rpc("eth_sendRawTransaction", future, error=-32602)
        assert rpc(sync, future, 1, error=6)["data"] == "0x0"
        assert rpc("eth_getTransactionByHash", future_id) is None
        assert rpc("txpool_status") == dict(pending="0x0", queued="0x0")
        assert rpc(sync, first, 1, error=4)["data"] == first_id
        block = install(rpc, head, attrs(2, []))
        assert block["transactions"] == [first_id]
        rpc(sync, first, 1, error=-32602)  # stale
        assert rpc(sync, future, 1, error=4)["data"] == future_id
        assert install(rpc, block["hash"], attrs(3, []))["transactions"] == [future_id]


def pool_packet(sender, deadline=None):
    frames = []
    if deadline is not None:
        frames.append([1, 0, data(EXPIRY), [10000, 0], 0, deadline.to_bytes(8, "big")])
    frames.append([1, 3, b"", [20000, 0], 0, b""])
    return b"\x06" + rlp([31337, [], 0, sender, frames, [10**16, 10**9], []])


def frame_reservations(root, client):
    # Bogota reserves execution (including intrinsic costs) and state gas
    # independently. Only the fee budget must cover their sum.
    limit = 12_000_000
    sender = bytes([0x42]) * 20
    spec = genesis()
    spec["gasLimit"] = hex(limit)
    spec["alloc"]["0x" + sender.hex()] = dict(balance=hex(10**20), code="0x60035f5faa")

    def packet(execution, state):
        verify = [1, 3, b"", [20000, 0], 0, b""]
        send = [2, 0, DEST, [execution, state], 0, b""]
        return "0x06" + rlp([31337, [], 0, sender, [verify, send], [10**18, 10**9], []]).hex()

    def attributes(slot, target=limit):
        return dict(attrs(slot, []), targetGasLimit=hex(target))

    def choose(head):
        assert rpc("engine_forkchoiceUpdatedV5", fc(head), None)["payloadStatus"]["status"] == "VALID"

    with start(root, client, spec, extra=["--testing"]) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, parent, attributes(1))["hash"]
        branches = []
        for attributes_at_head in (attributes(2), attributes(3, limit - 1)):
            made = build(rpc, head, attributes_at_head)
            assert payload(rpc, made, [])["status"] == "VALID"
            branches.append(made["executionPayload"]["blockHash"])
        same, lower = branches
        assert rpc("eth_getBlockByHash", lower, False)["gasLimit"] == hex(limit - 1)
        # One over the state limit, or one full execution grant before
        # intrinsic gas, cannot fit even in an otherwise empty block.
        flags = ["trace"]
        for raw in (packet(10000, limit + 1), packet(limit, 0)):
            rpc("eth_sendRawTransaction", raw, error=-32602)
            rpc("trace_rawTransaction", raw, flags, error=-32602)
        raw = packet(3_000_000, limit)
        made = rpc("testing_buildBlockV1", head, attributes(2), [raw])
        assert made["executionPayload"]["transactions"] == [raw]
        txid = rpc("eth_sendRawTransaction", raw)
        tx = rpc("eth_getTransactionByHash", txid)
        total = int(tx["gas"], 16)
        assert total > limit
        call = {k: tx[k] for k in ("from", "nonce", "frames", "maxFee", "maxPriorityFeePerGas")}
        traced = rpc("trace_rawTransaction", raw, flags)
        assert rpc("trace_call", call, flags) == traced
        assert rpc("trace_callMany", [[dict(call, gas=hex(total)), flags]]) == [traced]
        rpc("trace_call", dict(call, gas=hex(total - 1)), flags, error=-32602)
        assert rpc("eth_call", call, "latest") == "0x"
        assert rpc("eth_estimateGas", call, "latest") == hex(total)
        assert "error" not in rpc("eth_createAccessList", call, "latest")
        assert not rpc("debug_traceCall", call, "latest", {})["failed"]
        for method in ("eth_call", "eth_estimateGas", "eth_createAccessList"):
            rpc(method, dict(call, gas=hex(total - 1)), "latest", error=-32000)
        for strict in (False, True):
            plan = dict(validation=strict, blockStateCalls=[dict(calls=[call])])
            block, = rpc("eth_simulateV1", plan, "latest")
            assert block["calls"][0]["status"] == "0x1"
        choose(same)
        assert rpc("eth_getRawTransactionByHash", txid) == raw
        choose(lower)
        assert rpc("eth_getRawTransactionByHash", txid) is None
        # The same envelope on the competing branch exceeds just the state
        # pool by one. A larger RPC allowance cannot make it fit.
        rpc("eth_call", call, "latest", error=-32000)
        rpc("eth_simulateV1", dict(blockStateCalls=[dict(calls=[call])]), "latest", error=-38015)
        choose(same)
        assert rpc("eth_getRawTransactionByHash", txid) == raw
        assert install(rpc, same, attributes(4))["transactions"] == [txid]
        rows = rpc("trace_transaction", txid)
        assert rows == rpc("trace_block", "latest") and rows[0]["action"]["gas"] == tx["gas"]
        replay = rpc("trace_replayTransaction", txid, flags)
        assert replay["trace"] == traced["trace"]
        assert rpc("trace_replayBlockTransactions", "latest", flags) == [replay]

    # An operator's cap on call gas still applies to the combined reservation.
    with patch.dict(os.environ, ETHCPP_RPC_GAS_CAP=str(total - 1)), start(root, client, spec) as rpc:
        rpc("eth_call", call, "0x1", error=-32000)
        rpc("eth_simulateV1", dict(blockStateCalls=[dict(calls=[call])]), "0x1", error=-38015)
        rpc("trace_call", call, flags, "0x1", error=-32602)
        rpc("trace_rawTransaction", raw, flags, "0x1", error=-32000)


def revalidate(root, client):
    g = genesis()
    g["alloc"][EXPIRY] = {"balance": "0x0", "code": EXPIRY_CODE}
    # HASH_CALL writes two to slot zero. A VERIFY with empty calldata
    # approves only while that slot contains its original value of one.
    g["alloc"][HASH_CONTRACT] = dict(balance=hex(10**18), storage={ZERO: "0x1"},
                                    code="0x3615600a5760025f55005b5f546001146016575f5ffd5b60035f5faa")
    timed, regular = (bytes([i]) * 20 for i in (0x4a, 0x4b))
    for sender in (timed, regular):
        g["alloc"]["0x" + sender.hex()] = dict(balance=hex(10**18), code="0x60035f5faa")

    def pending():
        return {x["hash"] for x in rpc("txpool_besuTransactions")}

    def choose(head):
        result = rpc("engine_forkchoiceUpdatedV5", fc(head), None)
        assert result["payloadStatus"]["status"] == "VALID", result

    with start(root, client, g, keep_alive=True) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, origin, attrs(1, []))["hash"]

        # Prepare three valid siblings before filling the pool.
        def branch(slot, listed):
            made = build(rpc, head, attrs(slot, listed))
            assert made["executionPayload"]["transactions"] == listed
            assert payload(rpc, made, listed)["status"] == "VALID"
            return made["executionPayload"]["blockHash"]

        at, past, changed = branch(2, []), branch(3, []), branch(2, [HASH_CALL])
        ordinary = rpc("web3_sha3", HASH_CALL)
        frames = (pool_packet(timed, 24), pool_packet(data(HASH_CONTRACT)), pool_packet(regular))
        a, b, c = (rpc("eth_sendRawTransaction", "0x" + raw.hex()) for raw in frames)
        choose(at)
        # Equality is valid at the head. Only a later proposal skips a.
        assert pending() == {a, b, c}
        assert rpc("eth_getBlockByNumber", "pending", False)["transactions"] == [b, c]
        assert build(rpc, at, attrs(3, []))["executionPayload"]["transactions"] == [
            "0x" + raw.hex() for raw in frames[1:]]
        assert pending() == {a, b, c}
        choose(past)
        assert pending() == {b, c}
        # Reorg back to the deadline. Fresh admission restores a, while
        # changing the verifier's storage invalidates b at the same nonce.
        choose(changed)
        assert int(rpc("eth_getStorageAt", HASH_CONTRACT, "0x0", "latest"), 16) == 2
        assert pending() == {a, c}
        choose(past)
        assert pending() == {b, c, ordinary}
        choose(changed)
        assert pending() == {a, c}
    # Check eviction before startup has an opportunity to repair the journal.
    with closing(sqlite3.connect((root / "chain.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        assert {row[0] for row in db.execute("SELECT id FROM pending_tx")} == {data(a), data(c)}
    with start(root, client, g) as rpc:
        assert pending() == {a, c}
        choose(origin)
        assert pending() == {ordinary}  # pre-Bogota


def replacement(root, client):
    # The same sender can change its verification gas without changing
    # the nonce. Only the two signed fees determine the replacement bid.
    sender = bytes([0x40]) * 20
    g = genesis()
    g["alloc"]["0x" + sender.hex()] = dict(balance=hex(10**18), code="0x60035f5faa")

    def packet(gas, fee, tip):
        verify = [1, 3, b"", [gas, 0], 0, b""]
        return "0x06" + rlp([31337, [], 0, sender, [verify], [fee, tip], []]).hex()

    with start(root, client, g, extra=["--txpool-local-price-bump", "0"]) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, parent, attrs(1, []))["hash"]
        old = packet(50000, 10**16, 10**9)
        original = rpc("eth_sendRawTransaction", old)
        fee, tip = 11 * 10**15, 11 * 10**8
        for low in (packet(20000, fee - 1, tip), packet(20000, fee, tip - 1)):
            rpc("eth_sendRawTransaction", low, error=-32000)
            assert rpc("eth_getRawTransactionByHash", original) == old
        replacement = packet(80000, fee, tip)
        winner = rpc("eth_sendRawTransaction", replacement)
        assert rpc("eth_getRawTransactionByHash", original) is None
    with start(root, client, g) as rpc:
        assert rpc("txpool_status") == dict(pending="0x1", queued="0x0")
        assert rpc("eth_getRawTransactionByHash", winner) == replacement
        assert install(rpc, head, attrs(2, []))["transactions"] == [winner]


def deploy_prefix(root, client):
    factory = "0x4e59b44847b379578588920ca78fbf26c0b4956c"
    runtime = ("0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffe0"
               "3601600081602082378035828234f58015156039578182fd5b8082525050506014600cf3")
    spec = genesis()
    spec["alloc"][factory] = dict(balance="0x0", nonce="0x1", code=runtime)
    spec["alloc"][EXPIRY] = dict(balance="0x0", code=EXPIRY_CODE)
    salt = bytes(32)
    # Store a value and return a five-byte APPROVE(3) verifier.
    init = bytes.fromhex("60015f556460035f5faa5f526005601bf3")
    clock = bytes.fromhex("4250") + init
    with tempfile.TemporaryDirectory() as empty, start(Path(empty), client, genesis()) as rpc:
        def keccak(raw):
            return data(rpc("web3_sha3", "0x" + raw.hex()))

        sender, timed = [keccak(b"\xff" + data(factory) + salt + keccak(code))[12:]
                         for code in (init, clock)]
    for owner in (sender, timed):
        spec["alloc"]["0x" + owner.hex()] = dict(balance=hex(10**18))

    def packet(owner=sender, code=init, gas=70000, state=480000):
        frames = [[1, 0, data(EXPIRY), [10000, 0], 0, (48).to_bytes(8, "big")],
                  [0, 0, data(factory), [gas, state], 0, salt + code],
                  [1, 3, b"", [20000, 20000], 0, b""],
                  [2, 0, DEST, [10000, 0], 0, b""]]
        return "0x06" + rlp([31337, [], 0, owner, frames, [10**16, 10**9], []]).hex()

    with start(root, client, spec, extra=["--testing"]) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, origin, attrs(1, []))["hash"]
        for raw in (packet(gas=70001), packet(state=480001), packet(timed), packet(timed, clock)):
            rpc("eth_sendRawTransaction", raw, error=-32602)
        txid = rpc("eth_sendRawTransaction", packet())
        address = "0x" + sender.hex()
        assert rpc("eth_getCode", address, "latest") == "0x"
        assert install(rpc, head, attrs(2, []))["transactions"] == [txid]
        assert rpc("eth_getCode", address, "latest") == "0x60035f5faa"
        assert int(rpc("eth_getStorageAt", address, "0x0", "latest"), 16) == 1
        assert rpc("eth_getTransactionReceipt", txid)["payer"] == address
        # Reading TIMESTAMP in initcode excludes a transaction from the
        # public pool but remains valid for explicit block execution.
        a = attrs(3, [])
        del a["inclusionListTransactions"]
        rpc("testing_commitBlockV1", a, [packet(timed, clock)])
        assert rpc("eth_getCode", "0x" + timed.hex(), "latest") == "0x60035f5faa"

    # Unreachable trailing STOP preserves execution but changes factory identity.
    spec["alloc"][factory]["code"] += "00"
    with tempfile.TemporaryDirectory() as other, start(Path(other), client, spec) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        install(rpc, origin, attrs(1, []))
        rpc("eth_sendRawTransaction", packet(), error=-32602)


def policy(root, client):
    # The contracts all end in APPROVE(3). Only the validation trace and
    # deadline distinguish successful and rejected submissions here.
    programs = [
        ("", None, True),
        ("60015450", None, True),  # SLOAD from sender
        ("5f5f5f5f60045afa50", None, True),  # GAS + STATICCALL to identity
        ("5f5f5f5f60015afa50", None, False),  # ECRECOVER reads state
        ("5a50", None, False),  # GAS + POP
        ("4250", None, False),  # TIMESTAMP
        ("5f3150", None, False),  # BALANCE
        ("", 11, False),  # expired
        ("", 24, True),  # deadline equals block timestamp
        ("600a5fb350", 24, False),  # FRAMEPARAM execution gas used
    ]
    g = genesis()
    g["alloc"][EXPIRY] = {"balance": "0x0", "code": EXPIRY_CODE}
    packets = []
    for i, (code, deadline, allowed) in enumerate(programs):
        sender = bytes([i + 0x40]) * 20
        g["alloc"]["0x" + sender.hex()] = {
            "balance": hex(10**18), "code": "0x" + code + "60035f5faa"}
        packets.append((pool_packet(sender, deadline), allowed))
    with start(root, client, g) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, head, attrs(1, []))["hash"]
        accepted = set()
        for raw, allowed in packets:
            wire = "0x" + raw.hex()
            if allowed:
                txid = "0x" + hashlib.shake_256(raw).hexdigest(32)
                assert rpc("eth_sendRawTransaction", wire) == txid
                accepted.add(txid)
            else:
                rpc("eth_sendRawTransaction", wire, error=-32602)
        block = install(rpc, head, attrs(2, []))
        assert set(block["transactions"]) == accepted, block["transactions"]
        traces = rpc("debug_traceBlockByHash", block["hash"], {})
        assert [row["txHash"] for row in traces] == block["transactions"]
        for row in traces:
            assert row["result"]["structLogs"][-1]["op"] == "APPROVE"
            assert rpc("debug_traceTransaction", row["txHash"], {}) == row["result"]

        # A contract proof executes in the restricted interpreter even while
        # tracing. The allowed code is visible, but SLOAD must reject the proof.
        verifier = "0x" + "55" * 20
        approval = dict(mode="0x1", flags="0x3", target=None, executionGas="0x4e20",
                        stateGas="0x0", value="0x0", data="0x")
        proof = dict(approval, mode="0x3", flags="0x0", target=verifier,
                     data="0x2020" + "11" * 64)
        request = {"type": "0x6", "from": "0x" + "40" * 20, "frames": [proof, approval],
                   "maxFee": hex(10**16), "maxPriorityFeePerGas": hex(10**9)}
        opts = dict(stateOverrides={verifier: {"code": "0x5f5000"}})
        trace = rpc("debug_traceCall", request, "latest", opts)
        assert [s["op"] for s in trace["structLogs"]] == [
            "PUSH0", "POP", "STOP", "PUSH1", "PUSH0", "PUSH0", "APPROVE"]
        assert rpc("debug_traceCall", request, "latest", dict(opts, tracer="noopTracer")) == {}
        # An active precompile cannot act as a contract verifier. Moving
        # it away lets the verifier's bytecode execute at the old address.
        identity = "0x" + "00" * 19 + "04"
        override = {identity: dict(movePrecompileToAddress=verifier, code="0x5f5000")}
        swapped = dict(request, frames=[dict(proof, target=identity), approval])
        rpc("debug_traceCall", swapped, "latest", {}, error=-32000)
        moved = rpc("debug_traceCall", swapped, "latest", dict(stateOverrides=override))
        assert [s["op"] for s in moved["structLogs"]] == [s["op"] for s in trace["structLogs"]]
        assert rpc("eth_call", swapped, "latest", override) == "0x"
        assert rpc("eth_createAccessList", swapped, "latest", override)["gasUsed"] == hex(moved["gas"])
        # The relocated implementation now occupies the other address.
        rpc("debug_traceCall", request, "latest", dict(stateOverrides=override), error=-32000)
        rpc("eth_call", swapped, "latest", error=-32000)
        # A priced execution frame also sees the exact override.
        execution = dict(approval, mode="0x2", flags="0x0", target=verifier)
        test = dict(request, frames=[approval, execution])
        price = (1 << 200) + 7
        frame_opts = dict(stateOverrides={verifier: dict(code="0x4a5000")},
                          blockOverrides=dict(blobBaseFee=hex(price)))
        steps = rpc("debug_traceCall", test, "latest", frame_opts)["structLogs"]
        fee = next(i for i, step in enumerate(steps) if step["op"] == "BLOBBASEFEE")
        assert int(steps[fee + 1]["stack"][-1], 16) == price
        # Tracing a verifier still enforces its timeout after the prefix
        # has filled. Aborting must leave the original approval unaffected.
        looping = dict(request, frames=[dict(proof, executionGas="0x400000"), approval])
        stopped = dict(timeout="1ms", limit=1, stateOverrides={verifier: {"code": "0x5b5f56"}})
        error = rpc("debug_traceCall", looping, "latest", stopped, error=-32000)
        assert error["message"] == "execution timeout", error
        assert rpc("debug_traceCall", request, "latest", opts) == trace
        opts["stateOverrides"][verifier]["code"] = "0x6001545000"
        rpc("debug_traceCall", request, "latest", opts, error=-32000)
        print("Custom VERIFY contracts and expiry", block["hash"])


def authorization_isolation(root, client):
    # AUTH is the offline Geth types.SignSetCode vector from tests/wallet.py.
    # Its signer is the funded second account of this private test chain.
    chain = genesis()
    second = LOG_CALLS[1][0]
    alt = "0x" + "ab" * 20
    chain["alloc"][TO] = dict(balance="0x0", code="0x602a5f5260205ff3")
    chain["alloc"][alt] = dict(balance="0x0", code="0x602b5f5260205ff3")
    key = root / "dev.wallet"
    key.touch(mode=0o600)
    key.write_text(DEV_FILE)
    with start(root, client, chain, extra=("--wallet-key", key), keep_alive=True) as rpc:
        initial = rpc("eth_getBlockByNumber", "latest", False)
        head = install(rpc, initial["hash"], attrs(1, []))
        unsigned = dict(chainId="0x7a69", address=TO, nonce="0x0", authority=second)
        call = {"from": SENDER, "to": second, "gas": hex(500000), "nonce": "0x0",
                "maxPriorityFeePerGas": "0x0", "maxFeePerGas": "0x77359400"}

        def simulate(*entries, strict=True, state=None, error=None):
            row = dict(calls=[dict(call, authorizationList=entries)], stateOverrides=state or {})
            plan = dict(blockStateCalls=[row], validation=strict, returnFullTransactions=True)
            result = rpc("eth_simulateV1", plan, "latest", error=error)
            return result if error else result[0]

        signed, explicit = simulate(AUTH), simulate(unsigned)
        for field in ("calls", "gasUsed", "stateRoot", "receiptsRoot", "blockAccessListHash"):
            assert signed[field] == explicit[field], field
        value = "0x" + "00" * 31
        assert explicit["calls"][0]["returnData"] == value + "2a"
        assert simulate(dict(unsigned, chainId="0x0"), strict=False)["calls"][0]["returnData"] == value + "2a"
        entry, = explicit["transactions"][0]["authorizationList"]
        assert entry == dict(chainId="0x7a69", address=TO, nonce="0x0", yParity="0x0", r="0x1", s="0x1")
        # Invalid chain and nonce entries are skipped. A contract and an
        # EIP-7851 ECDSA-disabled account cannot be redelegated by a tuple.
        for invalid in (dict(unsigned, chainId="0x1"), dict(unsigned, nonce="0x1"),
                        dict(unsigned, nonce="0xffffffffffffffff")):
            assert simulate(invalid)["calls"][0]["returnData"] == "0x"
        for code in (chain["alloc"][alt]["code"], "0xef0101" + alt[2:]):
            item = simulate(unsigned, state={second: dict(code=code)})
            assert item["calls"][0]["returnData"] == value + "2b"

        # Mixed lists apply in order. A later signed tuple with the very
        # same placeholder bytes has no explicit authority of its own.
        change = dict(unsigned, nonce="0x1", address=alt)
        mixed = simulate(AUTH, change)
        assert mixed["calls"][0]["returnData"] == value + "2b"
        assert mixed["transactions"][0]["authorizationList"][0] == AUTH
        stale = dict(entry, nonce="0x1", address=alt)
        clear = dict(unsigned, nonce="0x2", address="0x" + "00" * 20)
        calls = [dict(call, nonce=hex(i), authorizationList=[auth])
                 for i, auth in enumerate((unsigned, stale, change, clear))]
        rows = rpc("eth_simulateV1", dict(validation=True, blockStateCalls=[dict(calls=calls)]), "latest")
        assert [x["returnData"] for x in rows[0]["calls"]] == [
            value + "2a", value + "2a", value + "2b", "0x"]
        # Only authorization tuples can select an identity. Reject the
        # internal VM mapping at both levels before executing the plan.
        invalid = dict(entry, r="0x0", s="0x0")
        row = dict(calls=[dict(call, authorizationList=[invalid])])
        injected = dict(row, authorities=[[second]])
        for plan in (dict(blockStateCalls=[row], authorities=[[second]]),
                     dict(blockStateCalls=[injected]),
                     dict(blockStateCalls=[injected], authorities=[[second]])):
            rpc("eth_simulateV1", plan, "latest", error=-32602)
        result = rpc("eth_simulateV1", dict(blockStateCalls=[row]), "latest")
        assert result[0]["calls"][0]["returnData"] == "0x"
        for field in ("v", "yParity", "r", "s"):
            simulate(dict(unsigned, **{field: "0x1"}), error=-32602)
        alias = dict(AUTH)
        alias["v"] = alias.pop("yParity")
        assert simulate(alias) == signed
        simulate(dict(alias, yParity="0x1"), error=-32602)
        for entry in (unsigned, dict(AUTH, authority=second)):
            tx = dict(call, authorizationList=[entry])
            for method in ("eth_fillTransaction", "eth_signTransaction", "eth_sendTransaction",
                           "eth_call", "eth_estimateGas", "eth_createAccessList"):
                rpc(method, tx, error=-32602)
            rpc("debug_traceCall", tx, "latest", {}, error=-32602)
        assert rpc("eth_call", dict(call, authorizationList=[alias])) == value + "2a"
        assert rpc("eth_getCode", second, "latest") == "0x"
        assert rpc("eth_getTransactionCount", second, "latest") == "0x0"
        assert rpc("eth_getTransactionCount", SENDER, "pending") == "0x0"

        # Reconstruct the simulated wire and compare its hash. The pool
        # and Engine must reject the zero outer signature even when the
        # payload's state, receipt, BAL and block commitments match.
        wire = "0x04" + rlp([31337, 0, 0, 2 * 10**9, 500000, data(second), 0, b"", [],
                             [[31337, data(TO), 0, 0, 1, 1]], 0, 0, 0]).hex()
        txid = rpc("web3_sha3", wire)
        assert txid == explicit["transactions"][0]["hash"]
        rpc("eth_sendRawTransaction", wire, error=-32602)
        real = rpc("eth_signTransaction", dict(call, authorizationList=[AUTH]))
        candidate = build(rpc, head["hash"], attrs(2, [real["raw"]]))
        body = candidate["executionPayload"]
        assert body["transactions"] == [real["raw"]]
        for field in ("stateRoot", "receiptsRoot", "gasUsed"):
            assert body[field] == explicit[field]
        assert rpc("web3_sha3", body["blockAccessList"]) == explicit["blockAccessListHash"]
        synthetic = dict(body, blockHash=explicit["hash"], transactions=[wire])
        status = payload(rpc, dict(candidate, executionPayload=synthetic), [])
        assert status["status"] == "INVALID" and status["latestValidHash"] == head["hash"], status
        assert any(word in status["validationError"] for word in ("signature", "recovery")), status
        assert rpc("eth_getBlockByHash", explicit["hash"], False) is None
        assert rpc("eth_getTransactionByHash", txid) is None
        assert rpc("eth_getCode", second, "latest") == "0x"
        assert payload(rpc, candidate, [real["raw"]])["status"] == "VALID"
        assert rpc("engine_forkchoiceUpdatedV5", fc(body["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        assert rpc("eth_getCode", second, "latest") == "0xef0100" + TO[2:]
        assert rpc("eth_getTransactionByHash", txid) is None
        # A valid outer signature does not bind the placeholder signature
        # to the simulated account. The next block leaves it unchanged.
        following = dict(call, nonce="0x1", authorizationList=[stale])
        raw = rpc("eth_signTransaction", following)["raw"]
        imported = install(rpc, body["blockHash"], attrs(3, [raw]))
        assert imported["transactions"] == [rpc("web3_sha3", raw)]
        assert rpc("eth_getCode", second, "latest") == "0xef0100" + TO[2:]
        assert rpc("eth_getTransactionCount", second, "latest") == "0x1"
        print("Bogota simulated EIP-7702 isolation and signed Engine import", body["blockHash"])


def key_request(root, client, source):
    files = source / "bin/client/tests"
    rust = (files / "engine.rs").read_text()

    def constant(key):
        raw = re.search(r'const ' + key + r': &str = "([^"]+)";', rust)[1]
        return "".join(raw.replace("\\", "").split())

    g = json.loads((files / "genesis-1.json").read_text())
    with start(root, client, g) as rpc:
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        for slot in range(1, 5):
            a = attrs(slot, [])
            a.update(timestamp=hex(int(g["timestamp"], 16) + 12 * slot), targetGasLimit=g["gasLimit"])
            if int(a["timestamp"], 16) < g["config"]["bogotaTime"]:
                del a["inclusionListTransactions"]
                choice = rpc("engine_forkchoiceUpdatedV4", fc(head), a)
                block = rpc("engine_getPayloadV6", choice["payloadId"])
                status = rpc("engine_newPayloadV5", block["executionPayload"], [], ZERO,
                             block["executionRequests"])
                assert status["status"] == "VALID", status
                head = block["executionPayload"]["blockHash"]
            else:
                if slot == 4:
                    txid = rpc("eth_sendRawTransaction", constant("KEY_REQUEST"))
                    assert txid == constant("KEY_REQUEST_HASH")
                    made = build(rpc, head, a)
                    request = "0x05" + SENDER[2:] + "b1" * 48 + "00" * 32 + "b2" * 48 + "0000"
                    assert made["executionRequests"] == [request], made["executionRequests"]
                    assert payload(rpc, made, [])["status"] == "VALID"
                    head = made["executionPayload"]["blockHash"]
                    assert rpc("debug_getRawExecutionRequests", head) == [request]
                    status = rpc("engine_forkchoiceUpdatedV5", fc(head), None)
                    assert status["payloadStatus"]["status"] == "VALID"
                    assert rpc("debug_getRawExecutionRequests", "latest") == [request]
                else:
                    head = install(rpc, head, a)["hash"]
        receipt = rpc("eth_getTransactionReceipt", txid)
        access = frame_call(rpc, receipt, "0x3")
        assert any(item["address"] == "0x8874c93c00294137fc7f76089058d1cdf40a8483"
                   and item["storageKeys"] for item in access), access
        assert receipt["gasUsed"] == "0xafc45" and receipt["blockHash"] == head
        assert head == "0x9249a60b320314ca5c0102521b8df36b654568d9a47591033c38c30bbb9fe37f"
        print("eth-rattle KEY_REQUEST", txid, head)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    parser.add_argument("--rattle", type=Path)
    args = parser.parse_args()
    os.environ["ETHCPP_NATIVE_BOGOTA"] = "1"
    with tempfile.TemporaryDirectory() as path:
        integration(Path(path), args.binary)
    for write_first in (True, False):
        with tempfile.TemporaryDirectory() as path:
            overwritten_indicator_witness(Path(path), args.binary, write_first)
    with tempfile.TemporaryDirectory() as path:
        synchronous_frames(Path(path), args.binary)
    with tempfile.TemporaryDirectory() as path:
        frame_reservations(Path(path), args.binary)
    with tempfile.TemporaryDirectory() as path:
        deploy_prefix(Path(path), args.binary)
    with tempfile.TemporaryDirectory() as path:
        policy(Path(path), args.binary)
    with tempfile.TemporaryDirectory() as path:
        replacement(Path(path), args.binary)
    with tempfile.TemporaryDirectory() as path:
        revalidate(Path(path), args.binary)
    with tempfile.TemporaryDirectory() as path:
        authorization_isolation(Path(path), args.binary)
    if args.rattle:
        with tempfile.TemporaryDirectory() as path:
            key_request(Path(path), args.binary, args.rattle)
