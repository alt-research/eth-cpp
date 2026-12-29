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


def announcement(size, mask, tx_hash=HASH):
    return group(b"\x03", group(integer(size)), group(tx_hash), encode(mask))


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
        # An empty custody mask must not suppress a later usable offer.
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


def complementary(root, client, cells, geth):
    first, last = ODD[:8] + bytes(8), bytes(8) + ODD[8:]
    body = wrapper(True)
    envelope = group(integer(1), group(encode(body)))

    def ask(peer, offered, expected):
        send(peer, 8, announcement(len(body), offered))
        assert receive(peer, 9) == group(integer(1), group(HASH))
        send(peer, 10, envelope)
        request = receive(peer, 20)
        assert request == group(integer(2), group(HASH), encode(expected))
        return request

    with node(root / "mesh", client, 72, genesis=genesis(), count=5) as (rpc, peers):
        for peer in peers:
            send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x5")
        a, bad, slow, b, observer = peers
        req1 = ask(a, first, first)
        res1 = packet(2, first, cells[1:64:2])
        send(a, 21, res1)
        # A same-stream query is a barrier after the first validated batch.
        send(a, 9, group(integer(10), group(HASH)))
        assert receive(a, 10) == group(integer(10), group())
        assert rpc("txpool_status")["pending"] == "0x0"
        assert rpc("engine_getBlobsV2", [FIXTURE["blobHash"]]) is None
        # A bad column on another connection cannot poison the valid half.
        ask(bad, ODD, last)
        damaged = list(cells[65::2])
        damaged[1] = cells[1]
        send(bad, 21, packet(2, last, damaged))
        await_value(lambda: rpc("net_peerCount"), "0x4")
        # The next peer never sends its Cells response. Queue the honest
        # alternative before its claim expires, without any reannouncement.
        ask(slow, last, last)
        send(b, 8, announcement(len(body), ODD))
        # No gossip or served columns are allowed before full admission.
        send(observer, 20, group(integer(11), group(HASH), encode(FULL)))
        assert receive(observer, 21) == group(integer(11), group(), group(), encode(FULL))
        assert receive(b, 9) == group(integer(1), group(HASH))
        await_value(lambda: rpc("net_peerCount"), "0x3")
        send(b, 10, envelope)
        req2 = receive(b, 20)
        assert req2 == group(integer(2), group(HASH), encode(last))
        res2 = packet(2, last, cells[65::2])
        send(b, 21, res2)
        assert receive(observer, 8) == announcement(len(body), FULL)
        got, = rpc("engine_getBlobsV2", [FIXTURE["blobHash"]])
        assert data(got["blob"]) == BLOB and got["proofs"] == FIXTURE["proofs"]
        if geth:
            oracle = Path(__file__).resolve().parents[1] / "tools/geth/cells/main.go"
            packets = [announcement(len(body), first), envelope, req1, res1,
                       announcement(len(body), ODD), envelope, req2, res2]
            transcript = json.dumps([b64encode(x).decode() for x in packets])
            subprocess.run(["go", "run", "-mod=readonly", oracle], cwd=geth,
                           text=True, input=transcript, check=True)
    print("Five-peer assembly, overlapping offers, invalid partial proof and timeout failover passed")


def capacity(root, client, cells):
    # Exercise both limits via observable requests. Each partial transaction
    # has one verified column per blob and a distinct signed nonce.
    one, two, both = (bytes([i]) + bytes(15) for i in (1, 2, 3))
    # Use a separate connection per case to stay below the ordinary packet
    # rate limit even on faster machines.
    with node(root / "capacity", client, 72, genesis=genesis(), wallet=True, count=2) as (rpc, peers):
        for peer in peers:
            send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x2")

        def ask(tx, offered, want):
            nonlocal next_id
            tx_hash, body = tx
            send(sock, 8, announcement(len(body), offered, tx_hash))
            assert receive(sock, 9) == group(integer(next_id), group(tx_hash))
            send(sock, 10, group(integer(next_id), group(encode(body))))
            next_id += 1
            assert receive(sock, 20) == group(integer(next_id), group(tx_hash), encode(want))
            next_id += 1
            return integer(next_id - 1)

        for sock, (count, limit) in zip(peers, ((1, 32), (4, 16))):
            next_id = 1
            batches = []
            for nonce in range(limit + 1):
                tx = dict(DYNAMIC, nonce=hex(nonce), maxFeePerBlobGas="0x3e8",
                          blobVersionedHashes=[FIXTURE["blobHash"]] * count)
                signed = rpc("eth_signTransaction", tx)
                tx_hash = encode(data(signed["tx"]["hash"]))
                batches.append((tx_hash, wrapper(True, signed["raw"], count)))
                req = ask(batches[-1], one, one)
                values = group(group(encode(cells[0]) * count))
                send(sock, 21, group(req, group(tx_hash), values, encode(one)))
            # The oldest entry must now be gone, but the most recent entry
            # must still suppress duplicate downloads of the first column.
            for batch, want in ((batches[0], both), (batches[-1], two)):
                req = ask(batch, both, want)
                send(sock, 21, group(req, group(), group(), encode(want)))
        assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x0"}
    print("Verified partial cache eviction at 32 transactions and 64 incomplete blobs")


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
        complementary(root, args.client, cells, args.geth)
        capacity(root, args.client, cells)
        if args.helper:
            loopback(root, args.client, args.helper)
