"""Offline, signed EIP-8141 tests for either execution backend."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from blobs import data, encode, group
from bogota_tracing import install
from engine import SENDER, ZERO, fc, start
from inclusion import attrs, build, genesis, payload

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


def integration(root, client):
    with start(root, client, genesis()) as rpc:
        raw, txid = signed(0)
        def reject(wire):
            rpc("eth_sendRawTransaction", wire, error=-32602)

        reject(raw)  # before activation
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, head, attrs(1, []))["hash"]
        corrupt, same = signed(0, bad=True)
        assert txid == same and corrupt != raw
        for wire in (corrupt, signed(0, flags=1)[0], signed(0, chain=1)[0], raw + "00"):
            reject(wire)
        assert rpc("eth_sendRawTransaction", raw) == txid
        block = install(rpc, head, attrs(2, []))
        assert block["transactions"] == [txid]
        receipt = rpc("eth_getTransactionReceipt", txid)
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
        assert all(row["status"] == "0x1" for row in receipt["frameReceipts"]), receipt
        assert rpc("eth_getCode", SENDER, "latest") == "0xef0101" + DEST.hex()
        print("Signed frame execution, rollback, key rotation and delegation", block["hash"])


def policy(root, client):
    expiry = "0x81413f0cf12e9b6a49b1d0439e081c577d57ffff"
    runtime = "0x60083614600a575f5ffd5b5f3560c01c4211601657005b5f5ffd"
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
    g["alloc"][expiry] = {"balance": "0x0", "code": runtime}
    packets = []
    for i, (code, deadline, allowed) in enumerate(programs):
        sender = bytes([i + 0x40]) * 20
        g["alloc"]["0x" + sender.hex()] = {
            "balance": hex(10**18), "code": "0x" + code + "60035f5faa"}
        frames = []
        if deadline is not None:
            frames.append([1, 0, data(expiry), [10000, 0], 0, deadline.to_bytes(8, "big")])
        frames.append([1, 3, b"", [20000, 0], 0, b""])
        raw = b"\x06" + rlp([31337, [], 0, sender, frames, [10**16, 10**9], []])
        packets.append((raw, allowed))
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
        print("Custom VERIFY contracts and expiry", block["hash"])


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
                    status = rpc("engine_forkchoiceUpdatedV5", fc(head), None)
                    assert status["payloadStatus"]["status"] == "VALID"
                else:
                    head = install(rpc, head, a)["hash"]
        receipt = rpc("eth_getTransactionReceipt", txid)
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
    with tempfile.TemporaryDirectory() as path:
        policy(Path(path), args.binary)
    if args.rattle:
        with tempfile.TemporaryDirectory() as path:
            key_request(Path(path), args.binary, args.rattle)
