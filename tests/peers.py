"""Run two fixed-fork nodes and relay ETH/69-72 packets on isolated Unix sockets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import socket
import sys
import tempfile
import zlib
from unittest.mock import patch

from engine import LOG_CALLS, SENDER, ZERO, TO, extended_genesis, fc, start
from peer_packets import await_value, data, encode, group, integer, receive, send, take
from wallet import DEV_FILE, DYNAMIC, LEGACY


@contextmanager
def node(root, client, version, wallet=False, genesis=None, count=1, *, keep_alive=False,
         fixture_chain=None, options=(), snap=0):
    root.mkdir(exist_ok=True)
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
os.write(1, bytes([254, 0, 0, 0, 2, {version}, {snap}]))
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
        # Keep databases, fixtures and transport scripts in TMPDIR. Only
        # the Unix sockets need a short path that fits sockaddr_un.
        if any(len(os.fsencode(path)) >= 104 or any(c.isspace() for c in path) for path in paths):
            short = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
            paths = [str(short / f"sock{i}") for i in range(count)]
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
        # A fresh offer can fill both an interior gap and an empty reply.
        # Repeated hashes and transactions already in the pool stay suppressed.
        announce(primary, [1, 2, 2, 3, 6])
        send(primary, 3, barrier)
        fresh = request(primary, 2, 6)
        assert receive(primary, 4) == done
        announce(primary, [2, 6])
        answer(primary, fresh, 2, 6)
        send(primary, 3, barrier)
        assert receive(primary, 4) == done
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


def frame_receipts(rpc, peer, head, version):
    # The type moves inside the wire list. The remaining fields are the
    # entire consensus payload, with no status or bloom at transaction level.
    from frame import rlp

    receipts = rpc("eth_getBlockReceipts", head)
    raw = rpc("debug_getRawReceipts", head)
    assert len(receipts) == len(raw) > 0
    rows = []
    for item, stored in zip(receipts, raw):
        assert rpc("eth_getTransactionReceipt", item["transactionHash"]) == item
        frames = []
        for frame in item["frameReceipts"]:
            gas = [int(frame[k], 16) for k in ("executionGasUsed", "stateGasUsed")]
            logs = [[data(log["address"]), list(map(data, log["topics"])), data(log["data"])]
                    for log in frame["logs"]]
            frames.append([int(frame["status"], 16), gas, logs])
        fields = [int(item["cumulativeGasUsed"], 16), data(item["payer"]), frames]
        assert data(stored) == b"\x06" + rlp(fields)
        rows.append(rlp([6, *fields]))
    key = encode(data(head))
    for skip in ([0, 1] if version >= 70 else [0]):
        index = integer(skip) if version >= 70 else b""
        flag = integer(0) if version >= 70 else b""
        send(peer, 15, group(integer(27), index, group(key, key)))
        assert receive(peer, 16) == group(integer(27), flag, group(group(*rows[skip:]), group(*rows)))
    return receipts


def frame_prices(root, client):
    # Both fee budgets are tight at the declared reservation. At settlement
    # only one cap still binds. Price each receipt using its own gas delta.
    from bogota_tracing import install
    from engine import LOG_CONTRACT
    from frame import rlp
    from inclusion import attrs, genesis

    spec = genesis()
    balance, fee = 10**18, 10**15
    tips = [10**9, 10**11]
    packets = []
    for i, tip in enumerate(tips):
        sender = bytes([0x42 + i]) * 20
        spec["alloc"]["0x" + sender.hex()] = dict(balance=hex(balance), code="0x60035f5faa")
        verify = [1, 3, b"", [20000, 0], 0, b""]
        action = [2, 0, data(LOG_CONTRACT), [1_000_000, 0], 0, b""]
        packets.append(b"\x06" + rlp([31337, [], 0, sender, [verify, action], [fee, tip], []]))

    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), \
            node(root / "prices", client, 72, genesis=spec) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, parent, attrs(1, []))["hash"]
        send(peer, 2, group(*(encode(raw) for raw in packets)))
        await_value(lambda: rpc("txpool_status")["pending"], "0x2")
        block = install(rpc, head, attrs(2, []))
        base = int(block["baseFeePerGas"], 16)
        receipts = frame_receipts(rpc, peer, block["hash"], 72)
        assert len(receipts) == 2
        rewards = []
        for i, receipt in enumerate(receipts):
            tx = rpc("eth_getTransactionByHash", receipt["transactionHash"])
            used = int(receipt["gasUsed"], 16)
            charged = balance - int(rpc("eth_getBalance", receipt["payer"], "latest"), 16)
            assert charged == min(fee, used * (base + tips[i]))
            assert len(receipt["frameReceipts"][1]["logs"]) == 2
            assert tx["gasPrice"] == hex(fee // int(tx["gas"], 16))
            assert receipt["effectiveGasPrice"] == hex(charged // used)
            rewards.append(hex(charged // used - base))
        assert rpc("eth_feeHistory", "0x1", "latest", [0, 100])["reward"] == [rewards]


def frame_relay(root, client, version, blob, *, elided=False, announce_full=False):
    # EIP-8141 gives an exact payload its own network identity. The
    # transaction hash used by RPC omits the variable proof bytes.
    from bogota_tracing import install
    from frame import rlp, signed
    from inclusion import attrs, build, genesis

    spec = genesis()
    if blob:
        import hashlib
        from cells import BLOB, FIXTURE, ODD

        sender = bytes([0x42]) * 20
        # Exercise a binding fee budget with a settled price above 64 bits.
        balance, fee, priority = (10**30, 10**28, 2**96) if elided else (10**18, 10**16, 10**9)
        spec["alloc"]["0x" + sender.hex()] = dict(balance=hex(balance), code="0x60035f5faa")
        verify = [1, 3, b"", [20000, 0], 0, b""]
        hashes = [FIXTURE["blobHash"]]
        body = rlp([31337, [], 0, sender, [verify], [fee, priority], [data(hashes[0])]])
        raw = "0x06" + body.hex()
        txid = "0x" + hashlib.shake_256(data(raw)).hexdigest(32)
        commitments = group(encode(data(FIXTURE["commitment"])))
        proofs = group(*(encode(data(p)) for p in FIXTURE["proofs"]))
        wire = b"\x06" + group(body, b"\x01", group(encode(BLOB)), commitments, proofs)
        empty = b"\x06" + group(body, b"\x01", group(), commitments, proofs)
        other = "0x" + wire.hex()
    else:
        raw, txid = signed(0)
        wire, hashes = data(raw), []
        other, same = signed(0, bad=True)
        assert same == txid and other != raw

    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), \
            node(root / "source", client, version, genesis=spec) as (a, first), \
            node(root / "relay", client, version, genesis=spec, count=4 if announce_full else 2) as (b, peers):
        second, observer, *bad_sizes = peers
        for sock in (first, *peers):
            send(sock, 0, receive(sock, 0))
        await_value(lambda: b("net_peerCount"), hex(len(peers)))
        for rpc in (a, b):
            parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            head = install(rpc, parent, attrs(1, []))["hash"]
        key, wrong = (a("web3_sha3", text) for text in (raw, other))
        assert len({key, wrong, txid}) == 3
        assert a("eth_sendRawTransaction", "0x" + wire.hex()) == txid
        if blob:
            # The same signed payload does not authenticate a new sidecar.
            damaged = wire[:-1] + bytes([wire[-1] ^ 1])
            a("eth_sendRawTransaction", "0x" + damaged.hex(), error=-32602)
            a("eth_sendRawTransaction", raw, error=-32602)
            assert a("eth_sendRawTransaction", "0x" + wire.hex()) == txid
        mask = encode(bytes(16)) if version >= 72 else b""
        announcement = group(b"\x06", group(integer(len(wire))), group(encode(data(key))), mask)
        assert receive(first, 8) == announcement

        # Neither a different proof nor the entire blob wrapper is a key.
        send(first, 9, group(integer(3), group(encode(data(txid)), encode(data(wrong)))))
        assert receive(first, 10) == group(integer(3), group())
        if elided:
            # Model a provider that extends EIP-8070 to blob frames. Our
            # ordinary outbound type-6 response still carries the full blob.
            assert version == 72 and blob
            ids = group(encode(data(key)))
            # Each incorrect size must disconnect only its own provider.
            # A correct offer of the same payload must still work afterwards.
            for sock, delta in zip(bad_sizes, (-1, 1)):
                send(sock, 8, group(b"\x06", group(integer(len(wire) + delta)), ids, encode(ODD)))
                req_id, _, asked = take(take(receive(sock, 9))[1])
                assert asked == ids
                send(sock, 10, group(req_id, group(encode(empty))))
                assert receive(sock, 253) == b"\x02"
                assert b("txpool_status")["pending"] == "0x0"
            await_value(lambda: b("net_peerCount"), "0x2")
            size = len(wire) if announce_full else len(empty)
            send(second, 8, group(b"\x06", group(integer(size)), ids, encode(ODD)))
        else:
            send(second, 8, announcement)
        request = receive(second, 9)
        token, _, asked = take(take(request)[1])
        assert asked == group(encode(data(key)))
        send(first, 9, request)
        reply = receive(first, 10)
        assert reply == group(token, group(encode(wire)))
        if elided:
            reply = group(token, group(encode(empty)))
        send(second, 10, reply)
        if elided:
            # The payload hash alone identifies GetCells and Cells. Split
            # 64 odd columns into two real provider replies to force recovery.
            send(first, 20, group(integer(4), group(encode(data(txid)), encode(data(wrong))),
                                  encode(ODD)))
            assert receive(first, 21) == group(integer(4), group(), group(), encode(ODD))
            low, high = ODD[:8] + bytes(8), bytes(8) + ODD[8:]
            for requested, offered, offset in ((ODD, low, 1), (high, high, 65)):
                query = receive(second, 20)
                cell_token, _, _ = take(take(query)[1])
                ids = group(encode(data(key)))
                assert query == group(cell_token, ids, encode(requested))
                assert b("txpool_status")["pending"] == "0x0"
                send(first, 20, group(cell_token, ids, encode(offered)))
                response = receive(first, 21)
                result, = a("engine_getBlobsV4", hashes, "0x" + offered.hex())
                columns = [data(cell) for cell in result["blob_cells"]]
                expected = FIXTURE["cellDigests"][offset:offset + 64:2]
                assert [hashlib.sha256(cell).hexdigest() for cell in columns] == expected
                flat = group(*(encode(cell) for cell in columns))
                assert response == group(cell_token, ids, group(flat), encode(offered))
                send(second, 21, response)
        assert receive(observer, 8) == announcement
        if elided:
            entry, = b("engine_getBlobsV2", hashes)
            assert data(entry["blob"]) == BLOB and entry["proofs"] == FIXTURE["proofs"]
            send(observer, 9, request)
            assert receive(observer, 10) == group(token, group(encode(wire)))
            pending, = b("eth_getBlockReceipts", "pending")
            rewards = b("eth_feeHistory", "0x1", "pending", [50])["reward"]
        assert b("eth_getRawTransactionByHash", txid) == raw
        assert b("eth_getRawTransactionByHash", key) is None

        made = build(b, head, attrs(2, []))
        block = made["executionPayload"]
        assert block["transactions"] == [raw]
        result = b("engine_newPayloadV6", block, hashes, ZERO, made["executionRequests"], [])
        assert result["status"] == "VALID" and result["inclusionListSatisfied"] is True
        assert b("engine_forkchoiceUpdatedV5", fc(block["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        receipt, = frame_receipts(b, observer, block["blockHash"], version)
        if elided:
            used = int(receipt["gasUsed"], 16)
            charged = balance - int(b("eth_getBalance", receipt["payer"], "latest"), 16)
            burn = int(receipt["blobGasUsed"], 16) * int(receipt["blobGasPrice"], 16)
            paid = (charged - burn) // used
            assert charged == fee and charged // used > paid > 2**64
            assert receipt["effectiveGasPrice"] == pending["effectiveGasPrice"] == hex(paid)
            assert rewards == [[hex(paid - int(block["baseFeePerGas"], 16))]]
            assert b("eth_feeHistory", "0x1", "latest", [50])["reward"] == rewards
        assert b("eth_getTransactionReceipt", txid)["transactionHash"] == txid
        assert b("eth_getTransactionReceipt", key) is None
        assert b("txpool_status")["pending"] == "0x0"
    print(f"ETH/{version} frame payload relay and RPC transaction ID passed, blob={blob}, elided={elided}")


def frame_peer_rejections(root, client):
    import hashlib
    from bogota_tracing import install
    from frame import DEST, SECP, rlp, signed
    from inclusion import attrs, genesis

    raw, txid = signed(0)
    bad, same = signed(0, bad=True)
    future, _ = signed(1)
    assert same == txid

    spec = genesis()
    owner = bytes([0x42]) * 20
    spec["alloc"]["0x" + owner.hex()] = dict(balance=hex(10**18), code="0x60035f5faa")
    verify = [1, 3, b"", [10000, 0], 0, b""]

    def large_frame(hashes=(), proofs=()):
        action = [2, 0, DEST, [10000, 0], 0, bytes(131072)]
        frames = [*proofs, verify, action]
        return b"\x06" + rlp([31337, [], 0, owner, frames, [10**17, 10**9], hashes])

    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), \
            node(root / "reject", client, 72, genesis=spec, count=7, options=("--testing",)) as (rpc, peers):
        for sock in peers:
            send(sock, 0, receive(sock, 0))
        await_value(lambda: rpc("net_peerCount"), "0x7")
        peer, early, malformed, static, wrong_chain, missing_blob, large_bad = peers
        # Size policy must never mask a failed protocol proof.
        claim = b"\x20\x20" + owner.rjust(32, b"\0") + bytes(32)
        proof = [3, 0, SECP, [3100, 0], 0, claim + bytes(65)]
        send(large_bad, 2, group(encode(large_frame(proofs=[proof]))))
        await_value(lambda: rpc("net_peerCount"), "0x6")

        def packet(frames, *, chain=31337, hashes=()):
            return encode(b"\x06" + rlp([chain, [], 0, data(SENDER), frames, [10**16, 10**9], hashes]))

        def still_connected(pending="0x0"):
            # An ordered header request acts as a barrier after peer admission.
            send(peer, 3, group(integer(7), group(integer(0) * 4)))
            assert receive(peer, 4) == group(integer(7), group())
            assert rpc("txpool_status") == dict(pending=pending, queued="0x0")

        # A peer can cross a fork before our head. Static invalidity and
        # bad proofs are still distinguishable from a local fork mismatch.
        send(peer, 2, group(encode(data(raw))))
        still_connected()
        send(early, 2, group(encode(data(bad))))
        await_value(lambda: rpc("net_peerCount"), "0x5")
        send(malformed, 2, group(encode(data(raw)[:-1])))
        await_value(lambda: rpc("net_peerCount"), "0x4")
        send(static, 2, group(packet([])))
        await_value(lambda: rpc("net_peerCount"), "0x3")
        send(wrong_chain, 2, group(packet([verify], chain=1)))
        await_value(lambda: rpc("net_peerCount"), "0x2")
        send(missing_blob, 2, group(packet([verify], hashes=[b"\x01" + bytes(31)])))
        await_value(lambda: rpc("net_peerCount"), "0x1")

        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        head = install(rpc, parent, attrs(1, []))["hash"]
        # An oversized verification prefix is a public pool restriction.
        send(peer, 2, group(packet([[1, 3, b"", [100001, 0], 0, b""]])))
        still_connected()
        # This signed envelope fits a block but exceeds our 128 KiB pool cap.
        large = large_frame()
        text = "0x" + large.hex()
        made = rpc("testing_buildBlockV1", head, attrs(2, []), [text])
        assert made["executionPayload"]["transactions"] == [text]
        rpc("eth_sendRawTransaction", text, error=-32602)
        send(peer, 2, group(encode(large)))
        still_connected()

        # Repeat with an elided zero blob. The commitment and all 128
        # proofs are the point at infinity. Recover 64 columns before
        # declining the fully verified envelope on the same size policy.
        infinity = b"\xc0" + bytes(47)
        payload = large_frame([b"\x01" + hashlib.sha256(infinity).digest()[1:]])
        elided = b"\x06" + group(payload[1:], b"\x01", group(), group(encode(infinity)),
                                  group(encode(infinity) * 128))
        ids = group(encode(data(rpc("web3_sha3", "0x" + payload.hex()))))
        mask = encode(b"\xff" * 8 + bytes(8))
        send(peer, 8, group(b"\x06", group(integer(len(elided))), ids, mask))
        token, _, requested = take(take(receive(peer, 9))[1])
        assert requested == ids
        send(peer, 10, group(token, group(encode(elided))))
        token, _, requested = take(take(receive(peer, 20))[1])
        assert requested == ids + mask
        send(peer, 21, group(token, ids, group(group(encode(bytes(2048)) * 64)), mask))
        still_connected()
        # A requested future nonce and a broadcast of an already mined
        # transaction are both valid payloads rejected by the local pool.
        key = data(rpc("web3_sha3", future))
        send(peer, 8, group(b"\x06", group(integer(len(data(future)))), group(encode(key)),
                            encode(bytes(16))))
        token, _, requested = take(take(receive(peer, 9))[1])
        assert requested == group(encode(key))
        send(peer, 10, group(token, group(encode(data(future)))))
        still_connected()
        assert rpc("eth_sendRawTransaction", raw) == txid
        # Same transaction ID, different proof. The pending entry wins
        # before proof execution and is still served only by payload hash.
        send(peer, 2, group(encode(data(bad))))
        still_connected("0x1")
        assert rpc("eth_sendRawTransaction", raw) == txid
        rpc("eth_sendRawTransaction", bad, error=-32000)
        for wire, reply in ((bad, group()), (raw, group(encode(data(raw))))):
            key = encode(data(rpc("web3_sha3", wire)))
            send(peer, 9, group(integer(8), group(key)))
            assert receive(peer, 10) == group(integer(8), reply)
        assert rpc("eth_getRawTransactionByHash", txid) == raw
        assert install(rpc, head, attrs(2, []))["transactions"] == [txid]
        send(peer, 2, group(encode(data(raw))))
        still_connected()
        send(peer, 2, group(encode(data(bad))))
        await_value(lambda: rpc("net_peerCount"), "0x0")
    print("ETH/72 frame fork and nonce rejection, static validity and proof checks passed")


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
        # Pipeline a reply larger than a small local socket buffer and an
        # empty reply. The transport must preserve both boundaries and IDs.
        many = group(integer(17), group(group(body) * 128))
        assert len(many) > 8192
        send(second, 5, group(integer(17), group(key * 129)))
        send(second, 5, group(integer(18), group(unknown)))
        assert receive(second, 6) == many
        assert receive(second, 6) == group(integer(18), group())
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
        for offset in ([0, 1, 2, (1 << 64) - 1] if version >= 70 else [0]):
            fields = integer(offset) if version >= 70 else b""
            flag = integer(0) if version >= 70 else b""
            send(second, 15, group(integer(19), fields, group(key, key, unknown, key)))
            assert receive(second, 16) == group(integer(19), flag,
                                                group(group(*rows[offset:]), group(*rows)))
        # A nine-byte request ID must be included in both envelope lengths.
        # Exercise empty replies and the 128-block limit on the same stream.
        maximum = integer((1 << 64) - 1)
        zero = integer(0) if version >= 70 else b""
        for keys, count in ((unknown, 0), (key * 129, 128)):
            send(second, 15, group(maximum, zero, group(keys)))
            assert receive(second, 16) == group(maximum, zero, group(group(*rows) * count))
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


def expire_active_query(root, client, *, partial=False, shutdown=False):
    # The gossip connection owns the socket after popping the sync query.
    # Never reply to it. Its slot must be released even when the peer sends
    # nothing more. The original worker continued polling indefinitely.
    with node(root / f"silent-{partial}-{shutdown}", client, 71) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        target = "0x" + "31" * 32
        status = rpc("engine_forkchoiceUpdatedV3", fc(target), None)
        assert status["payloadStatus"]["status"] == "SYNCING"
        assert data(target) in receive(peer, 3)
        if partial:
            # The response type arrived, but the length and body are pending.
            peer.sendall(b"\x04")
        if shutdown:
            rpc.process.terminate()
            assert rpc.process.wait(timeout=3) == 0
            return
        peer.settimeout(7)
        assert peer.recv(1) == b""
        await_value(lambda: rpc("net_peerCount"), "0x0")


def large_body_transport(root, client):
    # A real transaction makes the reply much larger than either local
    # socket buffer. Exercise a short frame behind it and a blocked writer.
    with node(root / "large-body", client, 71, wallet=True, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        tx = dict(LEGACY, gas="0x50000", data="0x" + "ab" * 12288)
        raw = rpc("eth_signTransaction", tx)["raw"]
        txid = rpc("eth_sendRawTransaction", raw)
        assert data(txid) in receive(peer, 8)
        genesis = rpc("eth_getBlockByNumber", "earliest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        method = "engine_forkchoiceUpdatedV3"
        proposal = rpc(method, fc(genesis), attrs)
        payload = rpc("engine_getPayloadV3", proposal["payloadId"])["executionPayload"]
        assert payload["transactions"] == [raw]
        assert rpc("engine_newPayloadV3", payload, [], ZERO)["status"] == "VALID"
        head = payload["blockHash"]
        assert rpc(method, fc(head), None)["payloadStatus"]["status"] == "VALID"
        _, block, _ = take(data(rpc("debug_getRawBlock", head)))
        _, _, body = take(block)
        token = integer((1 << 64) - 1)
        query = group(token, group(encode(data(head)) * 128))
        expected = group(token, group(group(body) * 128))
        assert 1 << 20 < len(expected) < 2 << 20
        send(peer, 5, query)
        send(peer, 5, group(integer(1), group()))
        assert receive(peer, 6) == expected
        assert receive(peer, 6) == group(integer(1), group())

        # Read only the first byte. Cancellation must wake the write even
        # when the relay has stopped draining a partially written payload.
        send(peer, 5, query)
        assert peer.recv(1) == b"\x06"
        rpc.process.terminate()
        assert rpc.process.wait(timeout=5) == 0


def bytecode_replies(root, client, snap):
    spec = extended_genesis()
    lengths = (52, 53, 54, 55, 250, 251, 253, 254, 1020, 1021)
    codes = {n: b"\x60" * n for n in lengths}
    for n, code in codes.items():
        spec["alloc"][f"0x{0xb000 + n:040x}"] = dict(balance="0x0", code="0x" + code.hex())
    with node(root / f"codes-{snap}", client, 71, genesis=spec, snap=snap) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        codes[0] = b""
        keys = {n: encode(data(rpc("web3_sha3", "0x" + c.hex()))) for n, c in codes.items()}
        keys[None] = encode(bytes(32))  # Absent, unlike the hash of empty code.

        def check(reqid, requested, returned, budget=1 << 20):
            token = integer(reqid)
            send(peer, 0x24, group(token, group(*(keys[n] for n in requested)), integer(budget)))
            expected = group(token, group(*(encode(codes[n]) for n in returned)))
            assert receive(peer, 0x25) == expected, (snap, reqid, requested, budget)

        check(0, [], [])
        check(127, [None], [])
        check(128, [None, 0, None, 0], [0, 0])
        # At ID zero the first two pairs cross outer list lengths 55/56
        # and 255/256. The other two pairs cross the inner boundaries.
        for reqid in (0, 127, 128, (1 << 64) - 1):
            for length in (52, 53, 250, 251, 54, 55, 253, 254):
                check(reqid, [length], [length])
        # An encoded 1021-byte code takes exactly 1024 bytes. Exercise
        # 65535/65536 on the inner list and both sides of 64 lookups.
        prefix = [1021] * 63
        for tail in ([1020], [1021], [1021, 52]):
            check(128, prefix + tail, prefix + tail)
        check(0, prefix + [None], prefix)
        check(127, [52, 55] * 31 + [None, 55], [52, 55] * 31 + [55])
        check(128, [52, 55, 52], [52, 55], budget=52)
        check(128, [52, 55, 52], [52], budget=51)


def storage_ranges(root, client, snap):
    spec = extended_genesis()
    contract = "0x" + "09" * 20  # Genesis slot zero contains 42.
    pair = "0x" + "0d" * 20
    spec["alloc"][pair] = dict(spec["alloc"][contract], storage={"0x0": "0x2a", "0x1": "0x2b"})
    with node(root / f"storage-{snap}", client, 71, genesis=spec, snap=snap) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        state = encode(data(rpc("eth_getBlockByNumber", "latest", False)["stateRoot"]))
        empty, full, slot = (encode(data(rpc("web3_sha3", h))) for h in (SENDER, contract, ZERO))
        absent = encode(bytes(32))
        row = group(group(slot, integer(42)))

        def check(reqid, owners, ranges, *, origin=b"", limit=b"", proof=(), budget=1 << 20):
            request = group(integer(reqid), state, group(*owners), encode(origin), encode(limit), integer(budget))
            send(peer, 0x22, request)
            assert receive(peer, 0x23) == group(integer(reqid), group(*ranges), group(*proof)), (snap, reqid)

        # A missing owner declines the entire batch. A known empty trie
        # keeps its position so later ranges verify against the right root.
        check(1, [full, absent], [])
        check(2, [absent, full], [])
        check(3, [empty], [group()])
        check(4, [empty, full], [group(), row])
        check(5, [full, empty], [row, group()])
        witness = rpc("eth_getProof", contract, [ZERO], "latest")
        proof = witness["storageProof"][0]
        nodes = [encode(data(n)) for n in proof["proof"]]
        assert nodes and proof["value"] == "0x2a"
        if snap == 1:
            # Both root path forms resolve to the first proof node.
            # An empty storage trie still occupies its own empty position.
            account_root = encode(data(witness["accountProof"][0]))
            blank = encode(b"")
            paths = group(group(blank), group(b"\x00"), group(full, blank, b"\x00"), group(empty, blank))
            send(peer, 0x26, group(integer(13), state, paths, integer(1 << 20)))
            expected = group(account_root, account_root, nodes[0], nodes[0], blank)
            assert receive(peer, 0x27) == group(integer(13), expected)
        # The soft cap still permits a first slot after an empty owner.
        # Crossing it on the final leaf needs no proof.
        check(6, [empty, full], [group(), row], budget=0)
        # A cursor beyond the last slot gets an absence proof alone.
        check(7, [full], [], origin=b"\xff" * 32, proof=nodes)
        check(8, [full], [row], budget=1)

        # Slot zero sorts first. The zero origin proves absence at the
        # root, already included in the proof for the first slot.
        owner = encode(data(rpc("web3_sha3", pair)))
        one = "0x" + "00" * 31 + "01"
        second = data(rpc("web3_sha3", one))
        assert slot < encode(second)
        first_proof, last_proof = rpc("eth_getProof", pair, [ZERO, one], "latest")["storageProof"]
        assert [first_proof["value"], last_proof["value"]] == ["0x2a", "0x2b"]
        left, right = ([encode(data(n)) for n in p["proof"]] for p in (first_proof, last_proof))
        assert left and right
        check(9, [owner], [row], budget=1, proof=left)
        # Each slot costs 33 bytes. The second crosses the budget but
        # exhausts the trie, unless the request started at a nonzero key.
        tail = group(encode(second), integer(43))
        check(10, [owner], [group(group(slot, integer(42)), tail)], budget=34)
        check(11, [owner], [group(tail)], origin=second, budget=1, proof=right)
        check(12, [full, owner], [row, row], budget=34, proof=left)
        # A finite hash limit ends the response. Include a boundary proof
        # only if a slot is missing or the request used a nonzero origin.
        first = data(rpc("web3_sha3", ZERO))
        both = group(group(slot, integer(42)), tail)
        between = (int.from_bytes(second, "big") - 1).to_bytes(32, "big")
        assert first < between < second
        check(14, [owner], [row], limit=first, proof=left)
        check(15, [owner], [both], limit=second)
        check(16, [owner, full], [both], limit=between, budget=34)
        check(17, [owner], [group(tail)], origin=second, limit=second, proof=right)
        # Even an owner beyond the soft cutoff can invalidate the response.
        check(18, [full, absent], [], budget=1)
        check(19, [owner, absent], [], budget=1)
        check(20, [owner, empty, absent], [], limit=first)
        check(21, [owner, empty, full], [row], budget=1, proof=left)
        # A bounded range cannot spill into another trie. In particular,
        # its proof would start below the requested cursor after an empty trie.
        check(22, [empty, owner], [group()], origin=second, budget=1)
        check(23, [full, owner], [row], limit=second)
        check(24, [empty, owner, absent], [], origin=second)
        check(25, [empty, owner], [group(), row], origin=bytes(32), limit=b"\xff" * 32,
              budget=1, proof=left)


def damaged_access_lists(root, client):
    import sqlite3
    from contextlib import closing
    from inclusion import attrs, genesis

    spec = genesis()
    del spec["config"]["bogotaTime"]
    with start(root, client, spec) as rpc:
        hashes = [rpc("eth_getBlockByNumber", "earliest", False)["hash"]]
        for slot in (1, 2, 3):
            a = attrs(slot, [])
            del a["inclusionListTransactions"]
            a["withdrawals"] = [dict(index=hex(slot), validatorIndex="0x1", address=TO, amount=hex(slot))]
            proposal = rpc("engine_forkchoiceUpdatedV4", fc(hashes[-1]), a)
            built = rpc("engine_getPayloadV6", proposal["payloadId"])
            block = built["executionPayload"]
            good = data(block["blockAccessList"])
            assert good and good != group()
            reply = rpc("engine_newPayloadV5", block, [], ZERO, built["executionRequests"])
            assert reply["status"] == "VALID", reply
            hashes.append(block["blockHash"])
            assert rpc("engine_forkchoiceUpdatedV4", fc(hashes[-1]), None)["payloadStatus"]["status"] == "VALID"

    damaged = [(b"a" + data(h), value) for h, value in zip(hashes[1:3], (b"", group()))]
    with closing(sqlite3.connect(root / "chain.sqlite")) as db, db:
        for key, value in damaged:
            assert db.execute("UPDATE kv SET v=? WHERE k=?", (value, key)).rowcount == 1
    with node(root, client, 72, genesis=spec, snap=2) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        keys = group(*(encode(data(h)) for h in hashes))
        expected = group(integer(9), group(group(), encode(b""), encode(b""), good))
        for code, budget in ((18, b""), (0x28, integer(1 << 20))):
            send(peer, code, group(integer(9), keys, budget))
            assert receive(peer, code + 1) == expected, code
    with closing(sqlite3.connect(root / "chain.sqlite")) as db:
        for key, value in damaged:
            assert db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone() == (value,)


def stop_during_handshake(root, client):
    # Keep the other end open after reading Status. A blocked handshake
    # would otherwise keep the process waiting for the 20-second deadline.
    with node(root / "stalled", client, 71) as (rpc, peer):
        assert receive(peer, 0)
        assert rpc("net_peerCount") == "0x0"
        rpc.process.terminate()
        assert rpc.process.wait(timeout=5) == 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        damaged_access_lists(Path(d), sys.argv[1])
        for snap in (1, 2):
            storage_ranges(Path(d), sys.argv[1], snap)
            bytecode_replies(Path(d), sys.argv[1], snap)
    # Overlap the two real peer deadlines with the protocol tests. Each
    # silent peer has its own node, socket and data directory. Join before
    # the frame tests change the process environment.
    with tempfile.TemporaryDirectory() as root, ThreadPoolExecutor(max_workers=2) as workers:
        silent = [workers.submit(expire_active_query, Path(root), sys.argv[1], partial=partial)
                  for partial in (False, True)]
        for version in (69, 70, 71, 72):
            with tempfile.TemporaryDirectory() as d:
                check(Path(d), sys.argv[1], version)
                replacement_origin(Path(d), sys.argv[1], version)
                short_replies(Path(d), sys.argv[1], version)
                branch_headers(Path(d), sys.argv[1], version)
        for query in silent:
            query.result()
    with tempfile.TemporaryDirectory() as d:
        expire_active_query(Path(d), sys.argv[1], partial=True, shutdown=True)
        large_body_transport(Path(d), sys.argv[1])
        stop_during_handshake(Path(d), sys.argv[1])
        fork_handshake(Path(d), sys.argv[1])
        fork_gas(Path(d), sys.argv[1])
        frame_peer_rejections(Path(d), sys.argv[1])
        frame_prices(Path(d), sys.argv[1])
    for version, blob in ((71, False), (72, True)):
        with tempfile.TemporaryDirectory() as d:
            frame_relay(Path(d), sys.argv[1], version, blob)
    for announce_full in (False, True):
        with tempfile.TemporaryDirectory() as d:
            frame_relay(Path(d), sys.argv[1], 72, True, elided=True, announce_full=announce_full)
