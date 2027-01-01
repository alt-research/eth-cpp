"""Exercise EIP-8070 provider relay, partial replies and ETH/71 downgrade."""
import argparse
from base64 import b64encode
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

from blobs import data, encode, group
from engine import LOG_CALLS, SENDER, TO, ZERO, extended_genesis, fc, start
from peers import await_value, integer, node, receive, send, take
from wallet import DYNAMIC, PREFIX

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


def packet(request, mask, cells, tx_hash=HASH):
    flat = group(*(encode(cell) for cell in cells))
    return group(integer(request), group(tx_hash), group(flat), encode(mask))


@contextmanager
def connected(root, client, version=72, wallet=False, spec=None):
    with node(root, client, version, genesis=spec or genesis(), wallet=wallet, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        yield rpc, peer


def fork_boundary(root, client):
    # The transaction hash excludes the wrapper. Keep one ETH/71 connection
    # while the same signed transaction changes proof formats in both directions.
    spec = genesis()
    spec["config"].update(pragueTime=12, osakaTime=12)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                    "0x0000bbddc7ce488642fb579f8b00f3a590007251"):
        spec["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    before = b"\x03" + group(data(FIXTURE["payload"])[1:], group(encode(BLOB)),
                             group(encode(data(FIXTURE["commitment"]))),
                             group(encode(data(FIXTURE["proof"]))))
    after = wrapper(False)
    assert hashlib.sha256(before).hexdigest() == FIXTURE["wrappers"][0]
    marker = [FIXTURE["blobHash"]]
    method = "engine_forkchoiceUpdatedV3"
    with node(root, client, 71, genesis=spec, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")

        def check(wire, request, announced=True):
            if wire and announced:
                assert receive(peer, 8) == group(b"\x03", group(integer(len(wire))), group(HASH))
            send(peer, 9, group(integer(request), group(HASH)))
            assert receive(peer, 10) == group(integer(request), group(encode(wire)) if wire else group())

        assert rpc("eth_sendRawTransaction", "0x" + before.hex()) == FIXTURE["txHash"]
        check(before, 1)
        parent = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        built = rpc("engine_getPayloadV5", rpc(method, fc(parent), attrs)["payloadId"])
        block = built["executionPayload"]
        assert block["transactions"] == []
        assert rpc("engine_newPayloadV4", block, [], ZERO, built["executionRequests"])["status"] == "VALID"

        def activate(request):
            assert rpc(method, fc(block["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
            assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x0"}
            check(None, request)

        activate(2)
        assert rpc("eth_sendRawTransaction", "0x" + after.hex()) == FIXTURE["txHash"]
        check(after, 3)
        assert rpc("engine_getBlobsV2", marker)[0]["proofs"] == FIXTURE["proofs"]
        assert rpc(method, fc(parent), None)["payloadStatus"]["status"] == "VALID"
        check(before, 4)
        assert rpc("engine_getBlobsV1", marker)[0]["proof"] == FIXTURE["proof"]

        # This time learn about the changed wrapper from the peer itself.
        activate(5)
        send(peer, 8, group(b"\x03", group(integer(len(after))), group(HASH)))
        _, fields, _ = take(receive(peer, 9))
        request, _, hashes = take(fields)
        assert hashes == group(HASH)
        send(peer, 10, group(request, group(encode(after))))
        check(after, 6, announced=False)
        assert rpc("engine_getBlobsV2", marker)[0]["proofs"] == FIXTURE["proofs"]
    with start(root, client, spec) as rpc:
        assert rpc("txpool_status") == {"pending": "0x1", "queued": "0x0"}
        assert rpc("engine_getBlobsV2", marker)[0]["proofs"] == FIXTURE["proofs"]
    print("ETH/71 same-hash proof change, Osaka rewind and journal restart passed")

    # A short response can straddle activation. Re-request the regular tail
    # but wait for a fresh announcement of the same hash with its new size.
    with connected(root.parent / "crossing", client, 71, spec=spec) as (rpc, peer):
        assert rpc("engine_newPayloadV4", block, [], ZERO, built["executionRequests"])["status"] == "VALID"
        first, last = (data(raw) for _, raw in LOG_CALLS)
        a, b = (encode(data(rpc("web3_sha3", raw))) for _, raw in LOG_CALLS)
        sizes = group(integer(len(first)), integer(len(before)), integer(len(last)))
        send(peer, 8, group(encode(bytes([0, 3, 0])), sizes, group(a, HASH, b)))
        _, fields, _ = take(receive(peer, 9))
        token, _, hashes = take(fields)
        assert hashes == group(a, HASH, b)
        assert rpc(method, fc(block["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        send(peer, 10, group(token, group(first)))
        _, fields, _ = take(receive(peer, 9))
        tail, _, hashes = take(fields)
        assert token != tail and hashes == group(b)
        send(peer, 10, group(tail, group(last)))
        send(peer, 8, group(b"\x03", group(integer(len(after))), group(HASH)))
        _, fields, _ = take(receive(peer, 9))
        request, _, hashes = take(fields)
        assert request != tail and hashes == group(HASH)
        send(peer, 10, group(request, group(encode(after))))
        await_value(lambda: rpc("txpool_status")["pending"], "0x3")
        assert rpc("engine_getBlobsV2", marker)[0]["proofs"] == FIXTURE["proofs"]
    print("ETH/71 short reply spanning Osaka discarded stale proof metadata and retained regular tail")


def limited_blobs(root, client):
    # Ethrex's ETH/71 provider stops before the transaction that would
    # cross 2 MiB. Three six-blob wrappers cross it, but two fit.
    with connected(root / "limited", client, 71, wallet=True) as (rpc, peer):
        hashes, bodies = [], []
        for i in range(3):
            tx = dict(DYNAMIC, nonce=hex(i), maxFeePerBlobGas="0x3e8",
                      blobVersionedHashes=[FIXTURE["blobHash"]] * 6)
            signed = rpc("eth_signTransaction", tx)
            hashes.append(encode(data(signed["tx"]["hash"])))
            bodies.append(wrapper(False, signed["raw"], 6))

        sizes = group(*(integer(len(body)) for body in bodies))
        assert sum(map(len, bodies[:2])) < (2 << 20) < sum(map(len, bodies))
        send(peer, 8, group(encode(bytes([3] * 3)), sizes, group(*hashes)))
        _, fields, _ = take(receive(peer, 9))
        token, _, query = take(fields)
        assert query == group(*hashes)
        send(peer, 10, group(token, group(encode(bodies[0]), encode(bodies[1]))))
        # The barrier distinguishes a continuation from losing the last offer.
        send(peer, 9, group(integer(91), group(hashes[0])))
        _, fields, _ = take(receive(peer, 9))
        tail, _, query = take(fields)
        assert tail != token and query == group(hashes[2])
        assert receive(peer, 10) == group(integer(91), group(encode(bodies[0])))
        send(peer, 10, group(tail, group(encode(bodies[2]))))
        await_value(lambda: rpc("txpool_status")["pending"], "0x3")
        send(peer, 9, group(integer(92), group(hashes[2])))
        assert receive(peer, 10) == group(integer(92), group(encode(bodies[2])))
    print("ETH/71 recovered and served the last full wrapper after a 2 MiB response cap")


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
    spec = genesis()
    spec["config"].update(amsterdamTime=0, bpo1Time=0, bpo2Time=0)
    with connected(root / "provider", client, wallet=True, spec=spec) as (rpc, sock):
        # This EL reconstructs full blobs. A sparse or empty CL custody set
        # must leave all 128 columns available to peers and Engine callers.
        head = fc(rpc("eth_getBlockByNumber", "latest", False)["hash"])
        update = rpc("engine_forkchoiceUpdatedV4", head, None, "0x" + ODD.hex())
        assert update["payloadStatus"]["status"] == "VALID"
        assert rpc(*submit) == FIXTURE["txHash"]
        announce = receive(sock, 8)
        assert announce == announcement(len(empty), FULL)
        update = rpc("engine_forkchoiceUpdatedV4", head, None, "0x" + "00" * 16)
        assert update["payloadStatus"]["status"] == "VALID"
        entry, = rpc("engine_getBlobsV4", [FIXTURE["blobHash"]], "0x" + FULL.hex())
        assert entry["proofs"] == FIXTURE["proofs"]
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
        # Return one group per distinct transaction in first-seen order,
        # even with a missing hash. Keep both blobs of the second transaction.
        repeated = group(second, encode(bytes(32)), second, HASH, second, HASH)
        send(sock, 20, group(integer(5), repeated, encode(mask)))
        assert receive(sock, 21) == group(integer(5), group(second, HASH),
                                          group(group(pair * 2), group(pair)), encode(mask))
        # Duplicates do not exhaust the byte budget before the 64th hash.
        all_cells = b"".join(encode(cell) for cell in cells)
        send(sock, 20, group(integer(6), group(HASH * 63, second), encode(FULL)))
        assert receive(sock, 21) == group(integer(6), group(HASH, second),
                                          group(group(all_cells), group(all_cells * 2)), encode(FULL))
        send(sock, 20, group(integer(7), group(HASH * 64, second), encode(mask)))
        assert receive(sock, 21) == packet(7, mask, [cells[0], cells[-1]])
        if geth:
            oracle = Path(__file__).resolve().parents[1] / "tools/geth/cells/main.go"
            transcript = json.dumps([b64encode(x).decode() for x in (announce, answer, request, response)])
            subprocess.run(["go", "run", "-mod=readonly", oracle], cwd=geth,
                           text=True, input=transcript, check=True)
    print("ETH/72 elision, little-endian column selection, Geth cell digests and ETH/71 fallback passed")
    return cells


def download(root, client, cells, case, *, slow_split=False):
    mask = ODD if case in ("partial", "extra", "split") else FULL
    body = bytearray(wrapper(case != "unelided"))
    if case == "proof":
        body[-1] ^= 1
    size = len(body)
    if case in ("ethrex", "under", "over", "other-hash"):
        size = len(wrapper(False)) + {"under": -1, "over": 1}.get(case, 0)
    offered = encode(bytes([1]) * 32) if case == "other-hash" else HASH
    with connected(root / case, client) as (rpc, sock):
        # An empty custody mask must not suppress a later usable offer.
        send(sock, 8, announcement(len(body), bytes(16)))
        send(sock, 8, announcement(size, mask, offered))
        assert receive(sock, 9) == group(integer(1), group(offered))
        if case == "split" and slow_split:
            # A single five-second deadline covers the envelope and both cell
            # replies. The first local KZG setup must precede that deadline.
            time.sleep(3.65)
        send(sock, 10, group(integer(1), group(encode(body))))
        if case in ("under", "over", "other-hash"):
            # Disconnect for mismatched metadata before requesting any cells.
            assert receive(sock, 253) == b"\x02"
        elif case != "unelided":
            assert receive(sock, 20) == group(integer(2), group(HASH), encode(mask))
            assert rpc("txpool_status")["pending"] == "0x0"
            if case in ("omitted", "zero"):
                reply = (packet(2, bytes(16), []) if case == "zero" else
                         group(integer(2), group(), group(), encode(mask)))
                send(sock, 21, reply)
                send(sock, 8, announcement(len(body), FULL))
                assert receive(sock, 9) == group(integer(3), group(HASH))
                send(sock, 10, group(integer(3), group(encode(body))))
                assert receive(sock, 20) == group(integer(4), group(HASH), encode(FULL))
                send(sock, 21, packet(4, FULL[:8] + bytes(8), cells[:64]))
            elif case == "zero-extra":
                send(sock, 21, packet(2, bytes(16), cells[:1]))
            elif case == "zero-missing":
                send(sock, 21, group(integer(2), group(HASH), group(), encode(bytes(16))))
            elif case == "split":
                first, last = ODD[:8] + bytes(8), bytes(8) + ODD[8:]
                send(sock, 21, packet(2, first, cells[1:64:2]))
                assert receive(sock, 20) == group(integer(3), group(HASH), encode(last))
                assert rpc("txpool_status")["pending"] == "0x0"
                assert rpc("engine_hasBlobs", [FIXTURE["blobHash"]]) == [False]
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
        if case in ("full", "partial", "split", "omitted", "zero", "ethrex"):
            await_value(lambda: rpc("txpool_status")["pending"], "0x1")
            assert rpc("engine_hasBlobs", [FIXTURE["blobHash"]]) == [True]
            got, = rpc("engine_getBlobsV2", [FIXTURE["blobHash"]])
            assert data(got["blob"]) == BLOB and got["proofs"] == FIXTURE["proofs"]
        else:
            await_value(lambda: rpc("net_peerCount"), "0x0")
            assert rpc("txpool_status")["pending"] == "0x0"
            assert rpc("engine_getBlobsV2", [FIXTURE["blobHash"]]) is None


def geth_sizes(root, client, cells):
    with node(root / "geth-sizes", client, 72, genesis=genesis(), wallet=True,
              count=4, keep_alive=True) as (rpc, peers):
        for peer in peers:
            send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x4")
        tx = dict(DYNAMIC, nonce="0x0", gas=hex(1_000_000), data="0x" + "00" * 60_000,
                  maxFeePerBlobGas="0x3e8", blobVersionedHashes=[FIXTURE["blobHash"]])
        signed = rpc("eth_signTransaction", tx)
        key = encode(data(signed["tx"]["hash"]))
        large = wrapper(True, signed["raw"])
        # Mirror Geth's BlobTxForPool.txSizeWithoutBlob. The network wrapper
        # crosses the 64 KiB RLP boundary while the sidecar alone does not.
        sidecar = group(b"\x01", group(), group(encode(data(FIXTURE["commitment"]))),
                        group(*(encode(data(p)) for p in FIXTURE["proofs"])))
        estimate = len(data(signed["raw"])) + len(sidecar)
        assert len(sidecar) < 65536 < len(large) == estimate + 1

        def deliver(peer, tx_hash, body, size):
            send(peer, 8, announcement(size, FULL, tx_hash))
            assert receive(peer, 9) == group(integer(1), group(tx_hash))
            send(peer, 10, group(integer(1), group(encode(body))))

        # No generic one-byte tolerance and no rounding of the Geth estimate.
        small = wrapper(True)
        for peer, (tx_hash, body, size) in zip(peers, (
                (HASH, small, len(small) - 1), (key, large, estimate - 1), (key, large, len(large) + 1))):
            deliver(peer, tx_hash, body, size)
            assert receive(peer, 253) == b"\x02"
        await_value(lambda: rpc("net_peerCount"), "0x1")
        assert rpc("txpool_status")["pending"] == "0x0"
        peer = peers[-1]
        deliver(peer, key, large, estimate)
        assert receive(peer, 20) == group(integer(2), group(key), encode(FULL))
        send(peer, 21, packet(2, FULL, cells, key))
        await_value(lambda: rpc("txpool_status")["pending"], "0x1")
        got, = rpc("engine_getBlobsV2", [FIXTURE["blobHash"]])
        assert data(got["blob"]) == BLOB and got["proofs"] == FIXTURE["proofs"]
    print("ETH/72 accepted Geth's exact blob size estimate and rejected three false sizes")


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

    with node(root / "mesh", client, 72, genesis=genesis(), count=5, keep_alive=True) as (rpc, peers):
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
    with node(root / "capacity", client, 72,
              genesis=genesis(), wallet=True, count=2, keep_alive=True) as (rpc, peers):
        for peer in peers:
            send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x2")

        def ask(tx, offered, want, size=None):
            nonlocal next_id
            tx_hash, body = tx
            send(sock, 8, announcement(size or len(body), offered, tx_hash))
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
                size = len(wrapper(False, signed["raw"], count)) if nonce == 0 else None
                req = ask(batches[-1], one, one, size)
                values = group(group(encode(cells[0]) * count))
                send(sock, 21, group(req, group(tx_hash), values, encode(one)))
            # The oldest entry must now be gone, but the most recent entry
            # must still suppress duplicate downloads of the first column.
            for batch, want in ((batches[0], both), (batches[-1], two)):
                req = ask(batch, both, want)
                send(sock, 21, group(req, group(), group(), encode(want)))
        assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x0"}
    print("Verified partial cache eviction at 32 transactions and 64 incomplete blobs")


def cancun_loopback(root, client, helper):
    """Hive Cancun #7. Only A receives forkchoice updates. B remains at genesis."""
    maker, relay = root / "cancun-maker", root / "cancun-relay"
    for n, directory in enumerate((maker, relay), 1):
        directory.mkdir()
        # These two public development accounts are funded in extended_genesis.
        key = directory / "wallet"
        key.touch(mode=0o600)
        key.write_text(PREFIX + format(n, "064x") + "\n")

    # Use distinct valid v0 sidecars for A and B. The zero polynomial has
    # the point at infinity as both commitment and proof.
    infinity = "0xc0" + "00" * 47
    zero_hash = "0x01" + hashlib.sha256(data(infinity)).hexdigest()[2:]
    hashes = [FIXTURE["blobHash"]] * 5 + [zero_hash]
    blobs = ["0x" + BLOB.hex()] * 5 + ["0x" + "00" * len(BLOB)]
    commitments = [FIXTURE["commitment"]] * 5 + [infinity]
    proofs = [FIXTURE["proof"]] * 5 + [infinity]

    def submit(rpc, sender, indices, price):
        def selected(values):
            return group(*(encode(data(values[i])) for i in indices))

        sidecar = selected(blobs) + selected(commitments) + selected(proofs)
        sent = []
        for nonce in range(5):
            tx = dict(DYNAMIC, nonce=hex(nonce), maxFeePerBlobGas=hex(price),
                      blobVersionedHashes=[hashes[i] for i in indices])
            tx["from"] = sender
            signed = rpc("eth_signTransaction", tx)
            wrapper = "0x03" + group(data(signed["raw"])[1:], sidecar).hex()
            assert rpc("eth_sendRawTransaction", wrapper) == signed["tx"]["hash"]
            sent.append(signed["raw"])
        return sent

    flags = ["--p2p-port", "0", "--transport", helper, "--wallet-key", maker / "wallet",
             "--local-discovery"]
    with start(maker, client, extended_genesis(), flags, keep_alive=True) as a:
        peers = maker / "peers"
        peers.write_text(a("admin_nodeInfo")["enode"] + "\n")
        opts = ["--gossip", "--connections", "1", "--peers", peers, "--transport", helper,
                "--wallet-key", relay / "wallet"]
        with start(relay, client, extended_genesis(), opts, keep_alive=True) as b:
            await_value(lambda: a("net_peerCount"), "0x1")
            await_value(lambda: b("net_peerCount"), "0x1")
            caps = a("admin_peers")[0]["caps"]
            head = a("eth_getBlockByNumber", "latest", False)["hash"]
            for height in range(1, 7):
                attrs = dict(timestamp=hex(12 * height), prevRandao=ZERO, suggestedFeeRecipient=TO,
                             parentBeaconBlockRoot=ZERO, withdrawals=[])
                ident = a("engine_forkchoiceUpdatedV3", fc(head), attrs)["payloadId"]
                if height == 2:
                    # Match Hive's first two-second build window for peer gossip.
                    time.sleep(2)
                result = a("engine_getPayloadV3", ident)
                payload, bundle = result["executionPayload"], result["blobsBundle"]
                count = 0 if height == 1 else 6
                assert len(bundle["blobs"]) == count, (height, caps, len(bundle["blobs"]),
                                                       a("txpool_status"), b("txpool_status"))
                if height > 1:
                    assert payload["transactions"] == [large[height - 2], small[height - 2]]
                    assert bundle == dict(blobs=blobs, commitments=commitments, proofs=proofs)
                if height == 2:
                    assert "eth/71" in caps and "snap/2" in caps, caps
                    # Both peers learned all five transactions from the other sender.
                    for rpc in (a, b):
                        await_value(lambda: rpc("txpool_status"), dict(pending="0xa", queued="0x0"))
                assert payload["blobGasUsed"] == hex(count * 131072)
                assert a("engine_newPayloadV3", payload, hashes[:count], ZERO)["status"] == "VALID"
                head = payload["blockHash"]
                assert a("engine_forkchoiceUpdatedV3", fc(head), None)["payloadStatus"]["status"] == "VALID"
                if height == 1:
                    large = submit(a, SENDER, range(5), 120)
                    small = submit(b, LOG_CALLS[1][0], [5], 100)
            assert a("txpool_status") == dict(pending="0x0", queued="0x0")
            assert b("eth_blockNumber") == "0x0"
    print("Cancun ETH/71 + Snap/2 live RLPx, two senders and five full 5+1 blob payloads passed")


def loopback(root, client, helper):
    maker, replica = root / "maker", root / "replica"
    maker.mkdir()
    replica.mkdir()
    flags = ["--p2p-port", "0", "--transport", helper, "--local-discovery"]
    with start(maker, client, genesis(), flags, keep_alive=True) as source:
        peers = root / "peers"
        peers.write_text(source("admin_nodeInfo")["enode"] + "\n")
        opts = ["--gossip", "--connections", "1", "--peers", peers, "--transport", helper]
        with start(replica, client, genesis(), opts, keep_alive=True) as target:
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
    parser.add_argument("--slow-split", action="store_true",
                        help="delay the initial ETH/72 envelope before two timely cell replies")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        fork_boundary(root / "fork", args.client)
        limited_blobs(root, args.client)
        cells = provider(root, args.client, args.geth)
        geth_sizes(root, args.client, cells)
        for case in ("ethrex", "under", "over", "other-hash", "full", "partial", "split",
                     "omitted", "zero", "zero-extra", "zero-missing",
                     "proof", "extra", "short", "parity",
                     "wrong-id", "unelided"):
            download(root, args.client, cells, case, slow_split=args.slow_split)
        print("Full and elided sizes, sparse, split and retried recovery plus eleven invalid ETH/72 cases passed")
        complementary(root, args.client, cells, args.geth)
        capacity(root, args.client, cells)
        if args.helper:
            cancun_loopback(root, args.client, args.helper)
            loopback(root, args.client, args.helper)
