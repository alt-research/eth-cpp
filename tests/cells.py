"""Exercise EIP-8070 provider relay, partial replies and ETH/71 downgrade."""
import argparse
from base64 import b64encode
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from blobs import data, encode, group
from engine import extended_genesis, start
from peers import await_value, integer, node, receive, send, take
from wallet import DYNAMIC

FIXTURE = json.loads(Path(__file__).with_name("blob.json").read_bytes())
HASH = encode(data(FIXTURE["txHash"]))
FULL = bytes([255] * 16)
ODD = bytes([170] * 16)
BLOB = bytearray(131072)
for offset in range(31, len(BLOB), 32):
    BLOB[offset] = offset * 19 % 256


def genesis():
    spec = extended_genesis()
    spec["config"].update(pragueTime=0, osakaTime=0)
    spec["alloc"][FIXTURE["sender"]] = {"balance": "0xde0b6b3a7640000"}
    return spec


def wrapper(elided, payload=FIXTURE["payload"], count=1):
    proofs = group(*(encode(data(p)) for p in FIXTURE["proofs"] * count))
    blobs = group() if elided else group(encode(BLOB) * count)
    return b"\x03" + group(data(payload)[1:], b"\x01", blobs,
                            group(encode(data(FIXTURE["commitment"])) * count), proofs)


def announcement(size, mask):
    return group(b"\x03", group(integer(size)), group(HASH), encode(mask))


def packet(request, mask, cells):
    flat = group(*(encode(cell) for cell in cells))
    return group(integer(request), group(HASH), group(flat), encode(mask))


@contextmanager
def connected(root, client, version=72, wallet=False):
    with node(root, client, version, genesis=genesis(), wallet=wallet) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        yield rpc, peer


def provider(root, client, geth):
    full, empty = wrapper(False), wrapper(True)
    assert hashlib.sha256(full).hexdigest() == FIXTURE["wrappers"][1]
    submit = ("eth_sendRawTransaction", "0x" + full.hex())
    query = group(integer(1), group(HASH))
    with connected(root / "old", client, 71) as (rpc, sock):
        assert rpc(*submit) == FIXTURE["txHash"]
        assert receive(sock, 8) == group(b"\x03", group(integer(len(full))), group(HASH))
        send(sock, 9, query)
        assert receive(sock, 10) == group(integer(1), group(encode(full)))
    with connected(root / "provider", client, wallet=True) as (rpc, sock):
        assert rpc(*submit) == FIXTURE["txHash"]
        announce = receive(sock, 8)
        assert announce == announcement(len(empty), FULL)
        send(sock, 9, query)
        answer = receive(sock, 10)
        assert answer == group(integer(1), group(encode(empty)))
        request = group(integer(2), group(HASH), encode(FULL))
        send(sock, 20, request)
        response = receive(sock, 21)
        _, fields, _ = take(response)
        _, _, fields = take(fields)
        _, _, fields = take(fields)
        _, rows, _ = take(fields)
        _, flat, _ = take(rows)
        cells = []
        while flat:
            _, cell, flat = take(flat)
            cells.append(cell)
        assert [hashlib.sha256(c).hexdigest() for c in cells] == FIXTURE["cellDigests"]
        assert response == packet(2, FULL, cells)
        # Bit zero in the first byte and bit seven in the last byte.
        mask = bytes([1] + [0] * 14 + [128])
        send(sock, 20, group(integer(3), group(encode(bytes(32)), HASH), encode(mask)))
        assert receive(sock, 21) == packet(3, mask, [cells[0], cells[-1]])
        # Keep transaction order and group by blob first, then cell index.
        tx = dict(DYNAMIC, nonce="0x0", maxFeePerBlobGas="0x3e8",
                  blobVersionedHashes=[FIXTURE["blobHash"]] * 2)
        payload = rpc("eth_signTransaction", tx)["raw"]
        second = encode(data(rpc("eth_sendRawTransaction", "0x" + wrapper(False, payload, 2).hex())))
        assert receive(sock, 8) == group(b"\x03", group(integer(len(wrapper(True, payload, 2)))),
                                         group(second), encode(FULL))
        send(sock, 20, group(integer(4), group(second, HASH), encode(mask)))
        pair = encode(cells[0]) + encode(cells[-1])
        assert receive(sock, 21) == group(integer(4), group(second, HASH),
                                          group(group(pair * 2), group(pair)), encode(mask))
        if geth:
            oracle = Path(__file__).resolve().parents[1] / "tools/geth/cells/main.go"
            transcript = json.dumps([b64encode(x).decode() for x in (announce, answer, request, response)])
            subprocess.run(["go", "run", "-mod=readonly", oracle], cwd=geth,
                           text=True, input=transcript, check=True)
    print("ETH/72 elision, little-endian column selection, Geth cell digests and ETH/71 fallback passed")
    return cells


def download(root, client, cells, case):
    mask = ODD if case in ("partial", "extra", "split") else FULL
    body = bytearray(wrapper(case != "unelided"))
    if case == "proof":
        body[-1] ^= 1
    with connected(root / case, client) as (rpc, sock):
        # Fewer than 64 columns cannot satisfy the full-provider policy.
        # A later, usable offer of the same hash must still work.
        send(sock, 8, announcement(len(body), bytes(16)))
        send(sock, 8, announcement(len(body), mask))
        assert receive(sock, 9) == group(integer(1), group(HASH))
        send(sock, 10, group(integer(1), group(encode(body))))
        if case != "unelided":
            assert receive(sock, 20) == group(integer(2), group(HASH), encode(mask))
            assert rpc("txpool_status")["pending"] == "0x0"
            if case == "omitted":
                send(sock, 21, group(integer(2), group(), group(), encode(mask)))
                send(sock, 8, announcement(len(body), FULL))
                assert receive(sock, 9) == group(integer(3), group(HASH))
                send(sock, 10, group(integer(3), group(encode(body))))
                assert receive(sock, 20) == group(integer(4), group(HASH), encode(FULL))
                send(sock, 21, packet(4, FULL[:8] + bytes(8), cells[:64]))
            elif case == "split":
                first, last = ODD[:8] + bytes(8), bytes(8) + ODD[8:]
                send(sock, 21, packet(2, first, cells[1:64:2]))
                assert receive(sock, 20) == group(integer(3), group(HASH), encode(last))
                assert rpc("txpool_status")["pending"] == "0x0"
                send(sock, 21, packet(3, last, cells[65::2]))
            else:
                selected = list(cells)
                if case == "partial":
                    selected = selected[1::2]
                if case == "extra":
                    mask = FULL
                if case == "short":
                    selected.pop()
                if case == "parity":
                    selected[-1] = selected[0]
                send(sock, 21, packet(7 if case == "wrong-id" else 2, mask, selected))
        if case in ("full", "partial", "split", "omitted"):
            await_value(lambda: rpc("txpool_status")["pending"], "0x1")
            got, = rpc("engine_getBlobsV2", [FIXTURE["blobHash"]])
            assert data(got["blob"]) == BLOB and got["proofs"] == FIXTURE["proofs"]
        else:
            await_value(lambda: rpc("net_peerCount"), "0x0")
            assert rpc("txpool_status")["pending"] == "0x0"
            assert rpc("engine_getBlobsV2", [FIXTURE["blobHash"]]) is None


def loopback(root, client, helper):
    maker, replica = root / "maker", root / "replica"
    maker.mkdir()
    replica.mkdir()
    flags = ["--p2p-port", "0", "--transport", helper, "--local-discovery"]
    with start(maker, client, genesis(), flags) as source:
        peers = root / "peers"
        peers.write_text(source("admin_nodeInfo")["enode"] + "\n")
        opts = ["--gossip", "--connections", "1", "--peers", peers, "--transport", helper]
        with start(replica, client, genesis(), opts) as target:
            await_value(lambda: target("net_peerCount"), "0x1")
            await_value(lambda: source("net_peerCount"), "0x1")
            assert "eth/72" in source("admin_peers")[0]["caps"]
            assert source("eth_sendRawTransaction", "0x" + wrapper(False).hex()) == FIXTURE["txHash"]
            await_value(lambda: target("txpool_status")["pending"], "0x1")
            got, = target("engine_getBlobsV2", [FIXTURE["blobHash"]])
            assert data(got["blob"]) == BLOB
    print("Live RLPx relay of an elided transaction and recovered blob passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("client", type=Path)
    parser.add_argument("--helper", type=Path)
    parser.add_argument("--geth", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        cells = provider(root, args.client, args.geth)
        for case in ("full", "partial", "split", "omitted", "proof", "extra", "short", "parity",
                     "wrong-id", "unelided"):
            download(root, args.client, cells, case)
        print("Full, sparse, split and retried recovery plus six invalid ETH/72 cases passed")
        if args.helper:
            loopback(root, args.client, args.helper)
