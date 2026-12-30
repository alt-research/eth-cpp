"""Run two fixed-fork nodes and relay ETH/69-72 packets on isolated Unix sockets."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import socket
import sys
import tempfile
import time
import zlib

from engine import LOG_CALLS, SENDER, ZERO, TO, extended_genesis, fc, start
from blobs import data, encode, group
from wallet import DEV_FILE, DYNAMIC, LEGACY


def integer(n):
    return encode(n.to_bytes((n.bit_length() + 7) // 8, "big")) if n == 0 or n >= 128 else bytes([n])


def take(raw):
    n = raw[0]
    if n < 128:
        return raw[:1], raw[:1], raw[1:]
    size = n - (192 if n >= 192 else 128)
    offset = 1
    if size >= 56:
        offset = size - 54
        size = int.from_bytes(raw[1:offset], "big")
    assert len(raw) >= offset + size
    return raw[:offset + size], raw[offset:offset + size], raw[offset + size:]


def receive(s, expected):
    def full(n):
        raw = b""
        while len(raw) < n:
            part = s.recv(n - len(raw))
            assert part, "unexpected peer disconnect"
            raw += part
        return raw
    header = full(5)
    assert header[0] == expected, (header[0], expected)
    return full(int.from_bytes(header[1:], "big"))


def send(s, code, raw):
    s.sendall(bytes([code]) + len(raw).to_bytes(4, "big") + raw)


def await_value(getter, expected):
    until = time.monotonic() + 7
    while getter() != expected:
        assert time.monotonic() < until, expected
        time.sleep(0.025)


@contextmanager
def node(root, client, version, wallet=False, genesis=None, count=1, *, keep_alive=False,
         fixture_chain=None, options=()):
    root.mkdir()
    genesis = genesis or extended_genesis()
    flags = ["--mux"]
    # The pinned Geth packet fixture ends after Osaka even though genesis
    # predates activation. Other mock peers start from the supplied genesis.
    if fixture_chain is None and genesis["config"].get("osakaTime", 1) != 0:
        flags.append("--eth71")
    transport = root / "transport"
    transport.write_text(f"""#!{sys.executable}
import os, select, socket, sys
assert sys.argv[2:] == {flags!r}, sys.argv
sock = socket.socket(socket.AF_UNIX)
sock.connect(sys.argv[1].split("://")[1])
os.write(1, bytes([254, 0, 0, 0, 2, {version}, 0]))
while True:
    for fd in select.select([0, sock.fileno()], [], [])[0]:
        chunk = os.read(fd, 65536)
        if not chunk:
            sys.exit()
        if not fd:
            sock.sendall(chunk)
        else:
            while chunk:
                chunk = chunk[os.write(1, chunk):]
""")
    transport.chmod(0o700)
    peers = root / "peers"
    with ExitStack() as stack:
        servers = []
        paths = [str(root / f"sock{i}") for i in range(count)]
        for path in paths:
            server = stack.enter_context(socket.socket(socket.AF_UNIX))
            server.bind(path)
            server.listen()
            server.settimeout(10)
            servers.append(server)
        peers.write_text("".join("enode://" + path + "\n" for path in paths))
        extra = ["--gossip", "--peers", peers, "--transport", transport, "--connections", str(count)]
        if fixture_chain is not None:
            extra += ["--testing", "--fixture-chain", fixture_chain]
        if wallet:
            keyfile = root / "dev.wallet"
            keyfile.write_text(DEV_FILE)
            keyfile.chmod(0o600)
            extra += ["--wallet-key", keyfile]
        extra.extend(options)
        rpc = stack.enter_context(start(root, client, genesis, extra, keep_alive=keep_alive))
        connected = [stack.enter_context(server.accept()[0]) for server in servers]
        for peer in connected:
            peer.settimeout(10)
        yield rpc, connected[0] if count == 1 else connected


def nonce_gap(rpc, peer, mask):
    # Nonce zero is already pending. Announcing an unrelated sender gives
    # us a deterministic barrier without relying on a sleep or a timeout.
    one = rpc("eth_signTransaction", dict(LEGACY, nonce="0x1"))
    two = rpc("eth_signTransaction", dict(LEGACY, nonce="0x2"))
    high = rpc("eth_sendRawTransaction", two["raw"])
    assert rpc("txpool_status") == {"pending": "0x1", "queued": "0x1"}
    assert rpc("txpool_besuStatistics") == dict(maxSize=4096, localCount=2, remoteCount=0)
    assert rpc("txpool_besuTransactions")[-1]["hash"] == high
    other = LOG_CALLS[1][1]
    marker = rpc("eth_sendRawTransaction", other)
    assert receive(peer, 8) == group(b"\x00", group(integer(len(data(other)))),
                                     group(encode(data(marker))), mask)
    low = rpc("eth_sendRawTransaction", one["raw"])
    assert rpc("txpool_status") == {"pending": "0x4", "queued": "0x0"}
    sizes = group(integer(len(data(one["raw"]))), integer(len(data(two["raw"]))))
    hashes = group(encode(data(low)), encode(data(high)))
    assert receive(peer, 8) == group(encode(bytes(2)), sizes, hashes, mask)
    send(peer, 9, group(integer(23), hashes))
    assert receive(peer, 10) == group(integer(23), group(data(one["raw"]), data(two["raw"])))


def short_replies(root, client, version):
    """Sparse and byte-limited PooledTransactions replies with a second provider."""
    spec = extended_genesis()
    if version == 72:
        spec["config"].update(pragueTime=0, osakaTime=0)
    with node(root / "partial", client, version, wallet=True, count=2,
              genesis=spec, keep_alive=True) as (rpc, peers):
        primary, alternate = peers
        for sock in peers:
            send(sock, 0, receive(sock, 0))
        await_value(lambda: rpc("net_peerCount"), "0x2")
        signed = [rpc("eth_signTransaction", dict(DYNAMIC if i % 2 else LEGACY, nonce=hex(i)))
                  for i in range(9)]
        raw = [data(entry["raw"]) for entry in signed]
        keys = [encode(data(entry["tx"]["hash"])) for entry in signed]
        kinds = [int(entry["tx"]["type"], 16) for entry in signed]
        wire = [encode(tx) if kinds[i] else tx for i, tx in enumerate(raw)]

        def announce(sock, indices, wrong_size=False):
            mask = encode(bytes(16)) if version >= 72 else b""
            types = bytes(kinds[i] for i in indices)
            if len(types) > 1:
                types = encode(types)
            sizes = group(*(integer(len(raw[i]) + (42 if wrong_size and i == 8 else 0)) for i in indices))
            send(sock, 8, group(types, sizes, group(*(keys[i] for i in indices)), mask))

        def request(sock, *indices):
            _, fields, trailing = take(receive(sock, 9))
            token, _, hashes = take(fields)
            assert not trailing and hashes == group(*(keys[i] for i in indices)), indices
            return token

        def answer(sock, token, *indices):
            send(sock, 10, group(token, group(*(wire[i] for i in indices))))

        # A zero-limit header query makes absence of an extra request observable
        # without relying on a sleep or a socket timeout.
        barrier = group(integer(91), group(integer(0) * 4))
        done = group(integer(91), group())
        announce(primary, range(7))
        first = request(primary, *range(7))
        announce(alternate, [0])
        send(alternate, 3, barrier)
        assert receive(alternate, 4) == done  # The primary still owns this claim.

        # Nonces 0 and 2 are unavailable on this peer. Nonce 4 arrived as
        # a broadcast while in flight. Only 5 and 6 should be retried here.
        send(primary, 2, group(wire[4]))
        answer(primary, first, 1, 3)
        send(primary, 3, barrier)
        second = request(primary, 5, 6)
        assert receive(primary, 4) == done
        other = request(alternate, 0)
        answer(primary, second, 5)
        third = request(primary, 6)
        assert len({first, second, third}) == 3
        answer(primary, third)
        send(primary, 3, barrier)
        assert receive(primary, 4) == done  # No retry after a completely empty reply.
        assert rpc("txpool_status") == {"pending": "0x0", "queued": "0x4"}
        answer(alternate, other, 0)
        await_value(lambda: rpc("txpool_status")["pending"], "0x2")
        send(primary, 2, group(wire[2], wire[6]))
        await_value(lambda: rpc("txpool_status"), {"pending": "0x7", "queued": "0x0"})
        assert rpc("txpool_besuStatistics") == dict(maxSize=4096, localCount=0, remoteCount=7)

        # Metadata and request IDs remain binding on every continuation.
        announce(primary, [7, 8], wrong_size=version % 2 == 0)
        initial = request(primary, 7, 8)
        answer(primary, initial, 7)
        tail = request(primary, 8)
        assert initial != tail
        answer(primary, initial if version % 2 else tail, 8)
        await_value(lambda: rpc("net_peerCount"), "0x1")
        assert rpc("eth_getRawTransactionByHash", signed[8]["tx"]["hash"]) is None
        assert rpc("txpool_status") == {"pending": "0x8", "queued": "0x0"}
    print(f"ETH/{version} sparse pool replies, continuations, alternate source and strict metadata passed")


def replacement_origin(root, client, version):
    # A local discount applies in neither direction across the peer boundary.
    with node(root / "bump", client, version, wallet=True, genesis=peer_genesis(version),
              options=["--txpool-local-price-bump", "0"], keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        local = rpc("eth_sendTransaction", LEGACY)
        weak = rpc("eth_signTransaction", dict(LEGACY, gasPrice=hex(2_000_000_001)))
        # A second sender in the packet proves the first bid was processed.
        send(peer, 2, group(data(weak["raw"]), data(LOG_CALLS[1][1])))
        await_value(lambda: rpc("txpool_status")["pending"], "0x2")
        assert rpc("eth_getTransactionByHash", local)["hash"] == local
        better = rpc("eth_signTransaction", dict(LEGACY, gasPrice=hex(2_200_000_000)))
        send(peer, 2, group(data(better["raw"])))
        await_value(lambda: rpc("eth_getRawTransactionByHash", better["tx"]["hash"]), better["raw"])
        rpc("eth_sendTransaction", dict(LEGACY, gasPrice=hex(2_200_000_001)), error=-32000)
        assert rpc("txpool_besuStatistics")["remoteCount"] == 2
    print(f"ETH/{version} local replacement policy isolated from peer transactions")


def peer_genesis(version):
    spec = extended_genesis()
    if version >= 71:
        # Keep an existing ETH/71 session alive through Osaka, and exercise
        # ETH/72 on an Osaka genesis where cell proofs are available.
        activation = 0 if version >= 72 else 12
        spec["config"].update(pragueTime=activation, osakaTime=activation)
        for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                        "0x0000bbddc7ce488642fb579f8b00f3a590007251"):
            spec["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    return spec


def sibling_chains(rpc, osaka):
    """Build two branches sharing blocks 0–2 with distinct withdrawals after the split."""
    method = "engine_forkchoiceUpdatedV3"

    def extend(path, height, amount):
        result = path[:]
        for n in range(len(path), height + 1):
            withdrawal = dict(index=hex(n), validatorIndex="0x1", address=TO, amount=hex(amount))
            attrs = dict(timestamp=hex(n * 12), prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[withdrawal])
            proposal = rpc(method, fc(result[-1]), attrs)
            built = rpc("engine_getPayloadV5" if osaka else "engine_getPayloadV3", proposal["payloadId"])
            block = built["executionPayload"]
            if osaka:
                reply = rpc("engine_newPayloadV4", block, [], ZERO, built["executionRequests"])
            else:
                reply = rpc("engine_newPayloadV3", block, [], ZERO)
            assert reply["status"] == "VALID", reply
            result.append(block["blockHash"])
            assert rpc(method, fc(result[-1]), None)["payloadStatus"]["status"] == "VALID"
        return result

    shared = extend([rpc("eth_getBlockByNumber", "earliest", False)["hash"]], 2, 1)
    displaced = extend(shared, 7, 2)
    canonical = extend(shared, 6, 3)
    assert displaced[3] != canonical[3]
    return displaced, canonical


def branch_headers(root, client, version):
    spec = peer_genesis(version)
    with node(root / "branches", client, version, genesis=spec, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        left, right = sibling_chains(rpc, version >= 71)
        headers = {h: data(rpc("debug_getRawHeader", h)) for h in left + right}
        request = 0

        def query(origin, want, reverse=True, skip=0, count=12):
            nonlocal request
            request += 1
            start = integer(origin) if isinstance(origin, int) else encode(data(origin))
            args = group(start, integer(count), integer(skip), integer(int(reverse)))
            send(peer, 3, group(integer(request), args))
            result = receive(peer, 4)
            expected = group(integer(request), group(*(headers[h] for h in want)))
            assert result == expected, (version, request, origin, len(result), len(expected))

        # Left extends above the current head. Below that height both
        # branches exist, but numeric requests follow the canonical branch.
        query(left[7], left[::-1])
        query(left[6], left[6::-1])
        query(left[5], left[5:2:-1], count=3)
        query(left[3], [left[3]], reverse=False)
        query(left[4], [left[4]], reverse=False, skip=1)
        for skip in (1, 2, 4, 6):
            query(left[7], left[::-(skip + 1)], skip=skip)
        query(left[6], [left[6]], skip=2**64 - 1)
        query(left[7], [], count=0)
        query("0x" + "ff" * 32, [])
        query(7, [])
        query(6, right[::-1])
        query(3, right[3:], reverse=False)
        query(left[2], right[2:], reverse=False)
        query(left[2], right[2::2], reverse=False, skip=1)

        # Switch branches while retaining this session. The same height now
        # has a new canonical hash. Exact hashes still bind each parent walk.
        method = "engine_forkchoiceUpdatedV3"
        assert rpc(method, fc(left[7]), None)["payloadStatus"]["status"] == "VALID"
        query(6, left[6::-1])
        query(right[6], right[::-1])
        query(right[5], right[5::-2], skip=1)
        query(right[3], [right[3]], reverse=False)
        query(left[2], left[2:], reverse=False)
        assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == left[7]
    print(f"ETH/{version} exact-hash ancestry and canonical numeric queries across reorg passed")


def fork_handshake(root, client):
    chain = extended_genesis()
    chain["timestamp"] = "0x10"
    chain["config"].update(pragueTime=24, osakaTime=36)
    with node(root / "forks", client, 71, genesis=chain, count=5) as (rpc, peers):
        status = [receive(peer, 0) for peer in peers]
        assert all(message == status[0] for message in status)
        _, fields, trailing = take(status[0])
        assert not trailing
        version, _, fields = take(fields)
        network, _, fields = take(fields)
        genesis, origin, fields = take(fields)
        fork, _, bounds = take(fields)
        checksum = zlib.crc32(origin)
        future = zlib.crc32((24).to_bytes(8, "big"), checksum)

        def fork_id(value, next_fork):
            return group(encode(value.to_bytes(4, "big")), integer(next_fork))

        assert fork == fork_id(checksum, 24)
        # Unknown future and no next fork are both compatible. A known
        # superset can announce its own schedule, even before we catch up.
        offers = [(checksum, 0), (checksum, 25), (future, 48),
                  (checksum, 16), (checksum ^ 1, 0)]
        for peer, offer in zip(peers, offers):
            send(peer, 0, group(version, network, genesis, fork_id(*offer), bounds))
        for peer in peers[3:]:
            assert peer.recv(1) == b"", "incompatible fork accepted"
        await_value(lambda: rpc("net_peerCount"), "0x3")
    print("ETH status accepted compatible future forks and rejected stale and unknown forks")


def fork_gas(root, client):
    chain = extended_genesis()
    chain["config"].update(pragueTime=0, osakaTime=0, bpo1Time=0, bpo2Time=0, amsterdamTime=12)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                    "0x0000bbddc7ce488642fb579f8b00f3a590007251",
                    "0x0000bff46984e3725691fa540a8c7589300d8282",
                    "0x000064d678505ad48f8ccb093bc65613800e8282"):
        chain["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    with node(root / "gas", client, 71, wallet=True, genesis=chain, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        transfer = dict(LEGACY, gas=hex(12000), to=SENDER, value="0x0")
        signed = rpc("eth_signTransaction", transfer)

        def broadcast(entry, request, accepted):
            raw, digest = data(entry["raw"]), data(entry["tx"]["hash"])
            send(peer, 2, group(raw))
            send(peer, 9, group(integer(request), group(encode(digest))))
            assert receive(peer, 10) == group(integer(request), group(raw) if accepted else group())

        # This exact self-transfer is valid only after EIP-2780 activates.
        broadcast(signed, 24, False)
        head = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        expected = []
        for slot in (1, 2):
            attrs = dict(timestamp=hex(slot * 12), prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[], targetGasLimit=chain["gasLimit"],
                         slotNumber=hex(slot))
            choice = rpc("engine_forkchoiceUpdatedV4", fc(head), attrs)
            built = rpc("engine_getPayloadV6", choice["payloadId"])
            block = built["executionPayload"]
            assert block["transactions"] == expected
            result = rpc("engine_newPayloadV5", block, [], ZERO, built["executionRequests"])
            assert result["status"] == "VALID", result
            head = block["blockHash"]
            rpc("engine_forkchoiceUpdatedV4", fc(head), None)
            if slot == 1:
                broadcast(signed, 25, True)
                # The next block's base fee falls again. A distinct nonce
                # fits the projected fee, though not the current block's.
                next_price = rpc("eth_baseFee")
                assert int(next_price, 16) < int(block["baseFeePerGas"], 16)
                followup = rpc("eth_signTransaction", dict(transfer, nonce="0x1", gasPrice=next_price))
                broadcast(followup, 26, True)
                expected = [signed["raw"], followup["raw"]]
        receipt = rpc("eth_getTransactionReceipt", signed["tx"]["hash"])
        assert receipt["status"] == "0x1" and receipt["gasUsed"] == hex(12000)
        print("ETH/71 EIP-2780 self-transfer at activation passed")


def check(root, client, version):
    spec = peer_genesis(version)
    with node(root / "a", client, version, wallet=True, genesis=spec, keep_alive=True) as (a, first), \
            node(root / "b", client, version, genesis=spec, keep_alive=True) as (b, second):
        status = receive(first, 0)
        assert status == receive(second, 0)
        for sock in (first, second):
            send(sock, 0, status)
        await_value(lambda: a("net_peerCount"), "0x1")
        await_value(lambda: b("net_peerCount"), "0x1")
        raw = data(LOG_CALLS[0][1])
        tid = a("eth_sendRawTransaction", LOG_CALLS[0][1])
        announce = receive(first, 8)
        mask = encode(bytes(16)) if version >= 72 else b""
        assert announce == group(b"\x00", group(integer(len(raw))), group(encode(data(tid))), mask)
        send(second, 8, announce)
        pull = receive(second, 9)
        send(first, 9, pull)
        reply = receive(first, 10)
        assert reply == group(integer(1), group(raw))
        # Unknown pooled hashes are gaps, not a reason to stop. Check
        # both sides of the 4096-lookup bound used by the pinned Geth.
        misses = b"".join(encode(i.to_bytes(32, "big")) for i in range(4095))
        match = encode(data(tid))
        send(first, 9, group(integer(2), group(misses, match)))
        assert receive(first, 10) == group(integer(2), group(raw))
        send(first, 9, group(integer(3), group(misses, encode(bytes(32)), match)))
        assert receive(first, 10) == group(integer(3), group())
        send(second, 10, reply)
        await_value(lambda: b("eth_getRawTransactionByHash", tid), LOG_CALLS[0][1])
        stats, entries = "txpool_besuStatistics", "txpool_besuTransactions"
        assert a(stats) == dict(maxSize=4096, localCount=1, remoteCount=0)
        assert b(stats) == dict(maxSize=4096, localCount=0, remoteCount=1)
        # A local duplicate must leave a peer's original admission intact.
        [remote] = b(entries)
        assert b("eth_sendRawTransaction", LOG_CALLS[0][1]) == tid
        assert b(entries) == [remote] and remote["isReceivedFromLocalSource"] is False
        nonce_gap(a, first, mask)
        send(second, 2, group(data(LOG_CALLS[1][1])))
        await_value(lambda: b("txpool_status")["pending"], "0x2")
        assert b(stats) == dict(maxSize=4096, localCount=0, remoteCount=2)
        genesis = b("eth_getBlockByNumber", "earliest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = b("engine_forkchoiceUpdatedV3", fc(genesis), attrs)
        built = b("engine_getPayloadV5" if version >= 71 else "engine_getPayloadV3", choice["payloadId"])
        payload = built["executionPayload"]
        assert payload["transactions"] == [x[1] for x in LOG_CALLS]
        if version >= 71:
            result = b("engine_newPayloadV4", payload, [], ZERO, built["executionRequests"])
        else:
            result = b("engine_newPayloadV3", payload, [], ZERO)
        assert result["status"] == "VALID", result
        head = payload["blockHash"]
        b("engine_forkchoiceUpdatedV3", fc(head), None)
        key = encode(data(head))
        headers = [data(b("debug_getRawHeader", tag)) for tag in ("earliest", "latest")]
        for start_at, rev in [(integer(0), 0), (key, 1)]:
            send(second, 3, group(integer(12), group(start_at, integer(2), integer(0), integer(rev))))
            assert receive(second, 4) == group(integer(12), group(*headers[::1 - 2 * rev]))
        send(second, 5, group(integer(15), group(key)))
        _, block, _ = take(data(b("debug_getRawBlock", head)))
        _, _, body = take(block)
        assert receive(second, 6) == group(integer(15), group(group(body)))
        # Pinned Geth's GetBlockBodies tests stop at the first missing
        # body, before a later result can shift into the wrong header slot.
        unknown = encode(bytes(32))
        for order, expected in [([unknown, key], []), ([key, unknown, key], [group(body)])]:
            send(second, 5, group(integer(16), group(*order)))
            assert receive(second, 6) == group(integer(16), group(*expected))
        rows = []
        for receipt in b("debug_getRawReceipts", head):
            _, fields, _ = take(data(receipt))
            status, _, fields = take(fields)
            gas, _, fields = take(fields)
            _, bloom, logs = take(fields)
            assert len(bloom) == 256
            rows.append(group(integer(0), status, gas, logs))
        # An unknown block ends the response. Only ETH/70+ includes a
        # receipt offset and continuation flag. The offset applies once.
        for offset in ([0, 1, 2] if version >= 70 else [0]):
            fields = integer(offset) if version >= 70 else b""
            flag = integer(0) if version >= 70 else b""
            send(second, 15, group(integer(19), fields, group(key, key, unknown, key)))
            assert receive(second, 16) == group(integer(19), flag,
                                                group(group(*rows[offset:]), group(*rows)))
        if version >= 71:
            # Pre-Amsterdam and unknown blocks both need positional holes.
            send(second, 18, group(integer(20), group(key, unknown, key)))
            assert receive(second, 19) == group(integer(20), group(encode(b"") * 3))
        # Neither the gossip message nor the announced transaction was echoed.
        # A second, unsolicited response must not resurrect either transaction.
        send(second, 10, reply)
        await_value(lambda: b("net_peerCount"), "0x0")
        assert b("txpool_status")["pending"] == "0x0"
        assert b(entries) == []
        b("engine_forkchoiceUpdatedV3", fc(genesis), None)
        assert b(stats) == dict(maxSize=4096, localCount=0, remoteCount=2)
        # A new hash replacing a peer transaction takes its own origin.
        better = a("eth_signTransaction", dict(LEGACY, gasPrice=hex(3_000_000_000)))
        replacement = b("eth_sendRawTransaction", better["raw"])
        assert b(stats) == dict(maxSize=4096, localCount=1, remoteCount=1)
        origins = {row["hash"]: row["isReceivedFromLocalSource"] for row in b(entries)}
        assert tid not in origins and origins[replacement] and sum(origins.values()) == 1
        print(f"ETH/{version} announcements, pool retrieval, headers, bodies and receipts passed")
    with start(root / "b", client, genesis=spec, keep_alive=True) as restored:
        assert restored(stats) == dict(maxSize=4096, localCount=1, remoteCount=1)
        assert {row["hash"]: row["isReceivedFromLocalSource"] for row in restored(entries)} == origins


if __name__ == "__main__":
    for version in (69, 70, 71, 72):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            check(Path(d), sys.argv[1], version)
            replacement_origin(Path(d), sys.argv[1], version)
            short_replies(Path(d), sys.argv[1], version)
            branch_headers(Path(d), sys.argv[1], version)
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        fork_handshake(Path(d), sys.argv[1])
        fork_gas(Path(d), sys.argv[1])
