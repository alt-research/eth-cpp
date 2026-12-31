"""Exercise ETH/69–72 block range updates, full body scheduling and recovery."""
import fcntl
import json
from pathlib import Path
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile

# Dedicated transports import this module once per dial. Load the RPC and
# peer fixtures only in the parent process.
from peer_packets import await_value, code_rows, data, encode, group, integer, packet, receive, send, take

HEIGHT = 270
SPLIT = 140


def chain(root, client, genesis):
    from engine import TO, ZERO

    spec, empty = root / "genesis", root / "empty"
    spec.write_text(json.dumps(genesis))
    empty.touch()
    calls = []

    def add(method, *params):
        calls.append(json.dumps(dict(jsonrpc="2.0", id=len(calls), method=method, params=params)))

    # Every body differs, including across the boundary between providers.
    for n in range(1, HEIGHT + 1):
        withdrawal = dict(index=hex(n), validatorIndex="0x1", address=TO, amount=hex(n))
        attrs = dict(timestamp=hex(12 * n), prevRandao=ZERO, suggestedFeeRecipient=TO,
                     withdrawals=[withdrawal], slotNumber=hex(n), parentBeaconBlockRoot=ZERO,
                     targetGasLimit=genesis["gasLimit"])
        add("testing_commitBlockV1", attrs, [])
        add("debug_getRawBlock", "latest")
    out = subprocess.check_output([client, "rpc-fixtures", spec, empty], text=True, timeout=45,
                                  input="\n".join(calls) + "\n")
    values = [json.loads(row)["result"] for row in out.splitlines()]
    hashes, headers, bodies = {}, {}, {}
    for n in range(1, HEIGHT + 1):
        hashes[n] = values[2 * n - 2]
        raw = data(values[2 * n - 1])
        _, block, _ = take(raw)
        headers[n], _, fields = take(block)
        bodies[n] = group(fields)
    return hashes, headers, bodies


def check(folder, client, genesis, blocks, version, mode):
    from engine import fc
    from peers import node

    hashes, headers, bodies = blocks
    numbers = {encode(data(h)): n for n, h in hashes.items()}

    def status(low, high):
        # A peer's latest hash cannot substitute for the requested fork choice.
        return integer(low) + integer(high) + encode(data(hashes[min(HEIGHT, high) - 1]))

    ranges = [(SPLIT + 1, HEIGHT), (0, SPLIT)]
    if mode in ("fault", "rewind", "partial", "sparse", "holes", "tails"):
        ranges = [(0, HEIGHT), (0, HEIGHT)]
    elif mode == "revisit":
        ranges = [(0, HEIGHT)] * 3
    elif mode == "lag":
        ranges[0] = (SPLIT + 1, HEIGHT - 1)
    elif mode == "bridge":
        ranges[1] = (0, SPLIT - 1)
    elif mode == "limit":
        ranges[0] = (SPLIT + 1, (1 << 64) - 1)
    # Serving bodies can leave the HTTP connection idle beyond the
    # server's one-second keep-alive interval. Poll on fresh connections.
    with node(folder, client, version, count=len(ranges), genesis=genesis) as (call, peers):
        if mode == "older":
            # The first seed has the prefix but not the target's header.
            peers.reverse()
        for i, peer in enumerate(peers):
            _, fields, _ = take(receive(peer, 0))
            prefix = b""
            for _ in range(4):
                field, _, fields = take(fields)
                prefix += field
            initial = (0, HEIGHT) if mode == "update" else ranges[i]
            send(peer, 0, group(prefix, status(*initial)))
        await_value(lambda: call("net_peerCount"), hex(len(ranges)))
        result = call("engine_forkchoiceUpdatedV4", fc(hashes[HEIGHT]), None)
        assert result["payloadStatus"]["status"] == "SYNCING"
        if mode == "older":
            _, fields, _ = take(receive(peers[1], 3))
            token, _, query = take(fields)
            key = take(take(query)[1])[0]
            assert numbers[key] == HEIGHT
            send(peers[1], 4, group(token, group()))
        tip = HEIGHT
        tokens = set()
        while tip:
            _, fields, _ = take(receive(peers[0], 3))
            token, _, query = take(fields)
            _, params, _ = take(query)
            key, _, params = take(params)
            _, count, flags = take(params)
            count = int.from_bytes(count, "big")
            assert numbers[key] == tip and flags == integer(0) + integer(1)
            if mode == "fragmented":
                # A fast source can answer one header at a time. Exceed a
                # single receive window without unsolicited traffic or sleeps.
                assert token not in tokens and 0 < count <= 192
                tokens.add(token)
                if tip == HEIGHT:
                    # Serve the other direction with our sync call outstanding.
                    send(peers[0], 3, group(integer(9), group(integer(0) * 4)))
                    assert receive(peers[0], 4) == group(integer(9), group())
                if tip > HEIGHT - 130:
                    count = 1
            if mode == "update" and tip == HEIGHT:
                # Advertise the new split after headers have started. Wait for
                # a barrier on the other session before answering the head.
                for peer, bounds in zip(peers, ranges):
                    send(peer, 17, group(status(*bounds)))
                send(peers[1], 3, group(integer(9), group(integer(0) * 4)))
                assert receive(peers[1], 4) == group(integer(9), group())
            end = max(0, tip - count)
            send(peers[0], 4, group(token, group(*(headers[n] for n in range(tip, end, -1)))))
            tip = end
        if mode == "fragmented":
            assert len(tokens) > 128

        received = set()
        counts = [[] for _ in peers]
        repairs = []
        while len(received) < HEIGHT:
            ready = select.select(peers, [], [], 4)[0]
            assert ready, (mode, counts)
            for peer in ready:
                i = peers.index(peer)
                token, ids = code_rows(receive(peer, 5))
                want = [numbers[h] for h in ids]
                assert 0 < len(want) <= 128 and not received.intersection(want)
                assert want == list(range(want[0], want[0] + len(want)))
                if mode in ("rewind", "partial"):
                    # A range change can also arrive during a body reply.
                    # Only the second provider now serves the final segment.
                    if i == 0:
                        assert want == list(range(1, 129)), counts
                        # A short response also changes the destination
                        # of the unserved suffix within this batch.
                        send(peer, 17, group(status(0, 17 if mode == "partial" else 128)))
                elif mode not in ("fault", "sparse", "holes", "revisit", "tails"):
                    assert all((n > SPLIT) == (i == 0) for n in want), (version, mode, i, want)
                counts[i].append(len(want))
                if mode == "fault" and i == 0:
                    # A shifted body followed by a backwards step is invalid.
                    # Only the prefix may survive. In particular, the other
                    # provider must be asked for body 3 again.
                    assert counts[i] == [128] and want[0] == 1
                    send(peer, 6, group(token, group(bodies[1], bodies[3], bodies[2])))
                    received.add(1)
                    continue
                if mode == "sparse":
                    # Each provider is missing one distinct hash in its own
                    # batch. Ethrex skips it in place, Geth returns a prefix
                    # and then an empty list when asked at the gap.
                    if i == 0 and want[0] == 1:
                        want = [1, 3]
                    elif i == 1 and want[0] == 129:
                        want = [129]
                    elif i == 1 and want[0] == 130:
                        want = []
                    elif len(want) == 1:
                        assert want == ([130] if i == 0 else [2])
                        assert call("eth_blockNumber") == "0x0"
                elif mode == "holes" and i == 0 and want[0] == 1:
                    # Two gaps, one consecutive. Neither can be filled by
                    # guessing a body from its position in the reply.
                    want = [n for n in want if n not in (2, 5, 6)]
                elif mode == "tails":
                    # Both providers return a prefix followed by an empty
                    # reply for its last hash. Each holds the other's tail.
                    if want == [128 * (i + 1)]:
                        want = []
                    elif len(want) == 1:
                        assert len(received) >= HEIGHT - 2
                        assert call("eth_blockNumber") == "0x0"
                        repairs.append((i, want[0]))
                    elif want[0] == 257:
                        assert i == 0 and want == list(range(257, HEIGHT + 1))
                    else:
                        assert want == list(range(128 * i + 1, 128 * (i + 1) + 1))
                        want = want[:-1]
                elif mode == "revisit":
                    if len(want) > 1:
                        start = 128 * i + 1
                        assert want == list(range(start, min(start + 128, HEIGHT + 1)))
                        if i == 0:
                            want = [n for n in want if n not in (2, 5)]
                    else:
                        # B lacks #2 but holds #5. C holds #2 and lacks #5.
                        # The two repairs must reuse established sessions
                        # after the other initial batches have completed.
                        assert len(received) >= HEIGHT - 2
                        assert call("eth_blockNumber") == "0x0"
                        repairs.append((i, want[0]))
                        if (i, want[0]) in ((1, 2), (2, 5)):
                            want = []
                if mode == "partial" and i == 0:
                    want = want[:17]
                if mode == "short" and len(counts[i]) == 1:
                    want = want[:9]
                send(peer, 6, group(token, group(*(bodies[n] for n in want))))
                received.update(want)
        if mode == "rewind":
            assert counts == [[128], [128, 14]], counts
        if mode == "partial":
            assert counts == [[128], [128, 111, 14]], counts
        if mode == "sparse":
            assert counts == [[128, 125, 14, 1], [128, 127, 126, 1]], counts
        if mode == "holes":
            assert counts == [[128, 14], [128, 1, 2]], counts
        if mode == "tails":
            assert repairs == [(1, 128), (0, 256)], repairs
            assert counts == [[128, 1, 14, 1], [128, 1, 1]], counts
        if mode == "revisit":
            assert repairs == [(1, 2), (2, 2), (2, 5), (1, 5)], repairs
            assert counts == [[128], [128, 1, 1], [14, 1, 1]], counts
        assert received == set(range(1, HEIGHT + 1))
        await_value(lambda: call("eth_blockNumber"), hex(HEIGHT))
        assert call("eth_getBlockByNumber", "latest", False)["hash"] == hashes[HEIGHT]
        assert call("debug_getBadBlocks") == [] and call("eth_syncing") is False
        gaps = (3, 5, 6, 130) if mode in ("sparse", "holes", "revisit") else ()
        if mode == "tails":
            gaps = (128, 256, 257)
        for n in (1, 2, *gaps, SPLIT, SPLIT + 1, HEIGHT):
            _, payload, _ = take(bodies[n])
            assert data(call("debug_getRawBlock", hex(n))) == group(headers[n], payload)
        print(f"ETH/{version} {mode} body requests {counts}", flush=True)


def pending_probes(root, peer, token, missing):
    offers, mask, cells = json.loads((root / "pool.json").read_text())
    mask = encode(data(mask))
    rows = group(group(*(encode(data(c)) for c in cells)))
    ids = group(missing, *(encode(data(h)) for h, _ in offers))
    for i, (tx_hash, elided) in enumerate(offers):
        # Both directions may use the same ID while GetBlockHeaders is pending.
        send(peer, 9, group(token, ids))
        assert receive(peer, 10) == group(token, group(encode(data(elided))))
        send(peer, 20, group(token, ids, mask))
        assert receive(peer, 21) == group(token, group(encode(data(tx_hash))), rows, mask)
        if not i:
            (root / "probed").touch()
            await_value(lambda: (root / "replaced").exists(), True)


def dedicated(root, head, header, body):
    """Inject a range update on a dedicated downloader's outstanding header request."""
    mode = sys.argv[1].split("://")[1]
    with socket.socket(fileno=0) as peer:
        send(peer, 254, bytes((72, 2)))
        send(peer, 0, receive(peer, 0))
        token, _, _ = take(take(receive(peer, 3))[1])
        update = group(integer(2 if mode == "reversed" else 1), integer(1),
                       encode(bytes(32) if mode == "zero" else data(head)))
        try:
            send(peer, 17, update)
            if mode == "valid":
                # A lagging range keeps the dedicated session for possible
                # forkchoice extensions. Its body can still be requested.
                genesis = take(take(header)[1])[0]
                send(peer, 17, group(integer(0), integer(0), genesis))
                # Keep the header request outstanding while the remote peer
                # probes the advertised genesis block in both directions.
                missing = encode(data(head))
                for code, args, item in ((5, b"", group(group(), group(), group())),
                                         (15, integer(0), group())):
                    for ids, expected in (([missing, genesis], b""), ([genesis, missing], item)):
                        send(peer, code, group(integer(17), args, group(*ids)))
                        assert receive(peer, code + 1) == group(integer(17), args, group(expected))
                ids = group(missing, genesis, missing)
                rows = group(b"\x80", group(), b"\x80")
                for code, budget, expected in ((18, b"", rows), (0x28, integer(512), rows),
                                               (0x28, integer(1), group(b"\x80"))):
                    send(peer, code, group(integer(18), ids, budget))
                    assert receive(peer, code + 1) == group(integer(18), expected)
                empty = encode(data("0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"))
                for ids, expected in ((group(missing, empty, missing, empty), group(b"\x80", b"\x80")),
                                      (group(missing), group()),
                                      (group(missing * 1024, empty), group())):
                    send(peer, 0x24, group(integer(19), ids, integer(0)))
                    assert receive(peer, 0x25) == group(integer(19), expected)
                pending_probes(root, peer, token, missing)
            send(peer, 4, group(token, group(header)))
            kind, request = packet(peer)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            return
        assert kind == 5
        token, ids = code_rows(request)
        assert ids == [encode(data(head))]
        (root / "winner").write_text(mode)
        # The downloader closes its pipe and signals the helper before
        # waiting for exit. Hold that last step until an RPC can read the tip.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        send(peer, 6, group(token, group(body)))
        assert peer.recv(1) == b""
        (root / "closing").touch()
        try:
            await_value(lambda: (root / "release").exists(), True)
            (root / "release").unlink()
        except AssertionError:
            (root / "blocked").touch()


def check_dedicated(root, client, genesis, blocks):
    import hashlib
    from cells import FIXTURE, wrapper
    from engine import fc, start
    from wallet import DEV_FILE, DYNAMIC

    root.mkdir()
    hashes, headers, bodies = blocks
    transport, peers = root / "transport", root / "peers"
    transport.write_text(f"""#!{sys.executable} -S
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from body_ranges import dedicated
dedicated(Path({str(root)!r}), {hashes[1]!r}, {headers[1]!r}, {bodies[1]!r})
""")
    transport.chmod(0o700)
    peers.write_text("enode://reversed\nenode://zero\nenode://valid\n")
    wallet = root / "dev.wallet"
    wallet.touch(mode=0o600)
    wallet.write_text(DEV_FILE)
    flags = ["--sync", "snap", "--transport", transport, "--peers", peers, "--wallet-key", wallet]
    with start(root, client, genesis, flags) as call:
        # Two local bids for the same nonce. Only the incumbent should be
        # retrievable, even when the session spans a pool replacement.
        offers, submissions = [], []
        for factor in (1, 2):
            tx = dict(DYNAMIC, nonce="0x0", maxFeePerGas=hex(2_000_000_000 * factor),
                      maxPriorityFeePerGas=hex(factor), maxFeePerBlobGas=hex(1000 * factor),
                      blobVersionedHashes=[FIXTURE["blobHash"]])
            signed = call("eth_signTransaction", tx)
            offers.append((signed["tx"]["hash"], "0x" + wrapper(True, signed["raw"]).hex()))
            submissions.append("0x" + wrapper(False, signed["raw"]).hex())
        assert call("eth_sendRawTransaction", submissions[0]) == offers[0][0]
        mask = "0x01" + "00" * 14 + "80"
        entry, = call("engine_getBlobsV4", [FIXTURE["blobHash"]], mask)
        cells = entry["blob_cells"]
        assert [hashlib.sha256(data(c)).hexdigest() for c in cells] == FIXTURE["cellDigests"][::127]
        (root / "pool.json").write_text(json.dumps([offers, mask, cells]))
        call("engine_forkchoiceUpdatedV4", fc(hashes[1]), None)
        await_value(lambda: (root / "probed").exists(), True)
        assert call("eth_sendRawTransaction", submissions[1]) == offers[1][0]
        (root / "replaced").touch()
        try:
            await_value(lambda: (root / "closing").exists(), True)
            assert call("eth_blockNumber") == "0x1"
            assert not (root / "blocked").exists(), "RPC blocked on peer teardown"
        finally:
            (root / "release").touch()
        await_value(lambda: not (root / "release").exists(), True)
        assert (root / "winner").read_text() == "valid"
        assert call("eth_getBlockByNumber", "latest", False)["hash"] == hashes[1]
    print("Dedicated ETH/72 checked range bounds and served pending blobs across replacement")


def unavailable(root, mode):
    """A dedicated provider with no pivot state and partial body history."""
    full = mode in ("full", "backfill")
    assert sys.argv[2:] == (["--mux"] if full else ["--mux-one"])
    provider = sys.argv[1].split("://")[1]
    rows = json.loads((root.parent / "chain.json").read_text())
    numbers = {encode(data(row[0])): n for n, row in enumerate(rows) if n}
    first, last = (SPLIT + 1, HEIGHT) if provider == "tip" else (0, SPLIT)
    high = last
    if mode == "lag" and first:
        high -= 1
    if mode == "gap" and not first:
        high = last = SPLIT - 1
    if mode == "moving" and not first:
        high = last = HEIGHT - 11
    if mode == "backfill" and not first:
        high = last = 100
    if mode == "advance" and not first:
        high = last = 64  # More than the 64-block lag allowance below SPLIT.

    def availability(start):
        return integer(start) + integer(high) + encode(data(rows[high][0]))

    def event(*values):
        with (root / "events").open("a") as events:
            print(json.dumps([provider, *values]), file=events)

    with socket.socket(fileno=0) as peer, (root / "slot").open("a") as slot:
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            (root / "overlap").touch()
            raise
        peer.settimeout(5)
        send(peer, 254, bytes((72, 2) if full else (71, 1)))
        _, fields, _ = take(receive(peer, 0))
        prefix = b""
        for _ in range(4):
            field, _, fields = take(fields)
            prefix += field
        send(peer, 0, group(prefix, availability(first)))
        while True:
            try:
                kind, raw = packet(peer)
            except (EOFError, ConnectionResetError):
                return
            token, _, fields = take(take(raw)[1])
            if kind == 3:
                key, _, args = take(take(fields)[1])
                count = int.from_bytes(take(args)[1], "big")
                n = numbers[key]
                want = range(n, max(0, n - count), -1) if n <= last else ()
                send(peer, 4, group(token, group(*(data(rows[i][1]) for i in want))))
            elif kind == 0x20:
                event("pivot")
                accounts = encode(b"bad") if mode == "malformed" else group()
                send(peer, 0x21, group(token, accounts, group()))
            else:
                assert kind == 5, kind
                want = [numbers[h] for h in code_rows(raw)[1]]
                assert 0 < len(want) <= 128 and want[0] >= first, want
                served = [n for n in want if n <= last]
                if mode == "moving" and first == SPLIT + 1:
                    first = HEIGHT - 10
                    send(peer, 17, group(availability(first)))
                    served = served[:17]
                # Change coverage immediately before answering the last
                # batch in full. Only this connection knows the new range.
                if mode == "backfill" and provider == "tip" and want[-1] == HEIGHT:
                    first = 101
                    send(peer, 17, group(availability(first)))
                if mode == "advance" and not first and high == 64:
                    high = last = SPLIT
                    send(peer, 17, group(availability(first)))
                if mode == "bad-body" and provider == "old":
                    assert served[:2] == [1, 2]
                    event("body", want, [1])
                    send(peer, 6, group(token, group(data(rows[1][2]), data(rows[3][2]))))
                else:
                    event("body", want, served)
                    send(peer, 6, group(token, group(*(data(rows[i][2]) for i in served))))


def prepare_fallback(root, client, blocks):
    # All modes use the same immutable chain and launchers. Invoke the
    # launchers via case-local links to keep logs, locks and state separate.
    root.mkdir()
    hashes, headers, bodies = blocks
    rows = [None] + [[hashes[n], "0x" + headers[n].hex(), "0x" + bodies[n].hex()] for n in hashes]
    (root / "chain.json").write_text(json.dumps(rows))
    transport = root / "transport"
    transport.write_text(f"""#!{sys.executable} -S
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from body_ranges import unavailable
case = Path(sys.argv[0]).parent
unavailable(case, case.name)
""")
    transport.chmod(0o700)
    wrapper = root / "client"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(str(client))} "$@" 2>"${{0%/*}}/errors"\n')
    wrapper.chmod(0o700)


def check_fallback(root, client, genesis, blocks, mode):
    """Full execution must verify every body, even across a history cutoff."""
    from engine import fc, start

    root = root / mode
    root.mkdir()
    hashes, _, _ = blocks
    transport, peers = root / "transport", root / "peers"
    log, wrapper = root / "errors", root / "client"
    transport.symlink_to("../transport")
    wrapper.symlink_to("../client")
    seeds = ["tip", "old"]
    if mode in ("older", "full"):
        seeds.reverse()
    elif mode == "bad-body":
        seeds.append("spare")
    elif mode == "solo":
        seeds.pop()
    peers.write_text("".join(f"enode://{name}\n" for name in seeds))
    flags = ["--connections", "1", "--transport", transport, "--peers", peers]
    full = mode in ("full", "backfill")
    if mode == "full":
        spec = root / "genesis.json"
        spec.write_text(json.dumps(genesis))
        for extra, message in (([], "peer mode requires"),
                               (["--sync", "full", "--history", "256"], "--history requires --sync snap"),
                               (["--sync", "full", "--snap-version", "1"], "--snap-version requires --sync snap")):
            result = subprocess.run([client, "serve", "--genesis", spec, "--data", root / "invalid",
                                     "--port", "0", *flags, *extra], capture_output=True, text=True, timeout=5)
            assert result.returncode and message in result.stderr, result.stderr
    if full:
        flags += ["--sync", "full"]
    else:
        flags += ["--sync", "snap", "--snap-version", "1"]
    with start(root, wrapper, genesis, flags, keep_alive=True) as call:
        result = call("engine_forkchoiceUpdatedV4", fc(hashes[HEIGHT]), None)
        assert result["payloadStatus"]["status"] == "SYNCING"
        if mode in ("gap", "malformed", "solo"):
            def exhausted():
                # Check isolation throughout the bounded wait and keep the
                # test connection active while transports change hands.
                assert call("eth_blockNumber") == "0x0"
                return "no remaining peers" in log.read_text()

            await_value(exhausted, True)
            assert call("debug_getRawHeader", hex(HEIGHT - 64)) is None
        else:
            await_value(lambda: call("eth_blockNumber"), hex(HEIGHT))
            assert call("eth_getBlockByNumber", "latest", False)["hash"] == hashes[HEIGHT]
            assert call("eth_capabilities")["state"]["oldestBlock"] == "0x0"
            assert call("debug_getRawReceipts", "0x1") == []
        assert call("debug_getBadBlocks") == []
    assert not (root / "overlap").exists(), "single slot used by two simultaneous connections"
    events = [json.loads(line) for line in (root / "events").read_text().splitlines()]
    assert any(kind == "pivot" for _, kind, *_ in events) == (not full)
    requests = [(name, *rest) for name, kind, *rest in events if kind == "body"]
    if mode in ("malformed", "solo"):
        assert not requests and "executing from genesis" not in log.read_text()
    else:
        assert ("executing from genesis" in log.read_text()) == (not full)
        delivered = sorted(n for _, _, got in requests for n in got)
        wanted = [n for n in hashes if mode != "gap" or n != SPLIT]
        assert delivered == wanted, (mode, len(delivered), len(wanted))
        if mode == "bad-body":
            assert next(q for name, q, _ in requests if name == "spare")[0] == 2
        if mode == "backfill":
            assert [q for name, q, _ in requests if name == "tip"] == [
                list(range(141, 269)), [269, 270], list(range(101, 141))]
            assert [q for name, q, _ in requests if name == "old"] == [list(range(1, 101))]
        if mode == "advance":
            assert [q for name, q, _ in requests if name == "old"] == [
                list(range(1, 65)), list(range(65, SPLIT + 1))]
    print(f"Dedicated {mode} body requests {[(n, len(q)) for n, q, _ in requests]}", flush=True)


if __name__ == "__main__":
    from engine import extended_genesis

    client = Path(sys.argv[1]).resolve()
    spec = extended_genesis()
    spec["config"].update(pragueTime=0, osakaTime=0, bpo1Time=0, bpo2Time=0, amsterdamTime=0)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002", "0x0000bbddc7ce488642fb579f8b00f3a590007251",
                    "0x0000bff46984e3725691fa540a8c7589300d8282", "0x000064d678505ad48f8ccb093bc65613800e8282"):
        spec["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        blocks = chain(root, client, spec)
        check_dedicated(root / "direct", client, spec, blocks)
        for version, mode in ((69, "static"), (70, "short"), (71, "lag"), (72, "update"),
                              (72, "bridge"), (72, "limit"), (72, "fault"), (72, "rewind"),
                              (72, "older"), (72, "partial"), (72, "fragmented"),
                              (70, "tails"), (71, "sparse"), (72, "holes"), (72, "revisit")):
            check(root / mode, client, spec, blocks, version, mode)
        prepare_fallback(root / "fallback", client, blocks)
        for mode in ("tip", "older", "moving", "bad-body", "gap", "malformed", "solo", "lag", "full",
                     "backfill", "advance"):
            check_fallback(root / "fallback", client, spec, blocks, mode)
