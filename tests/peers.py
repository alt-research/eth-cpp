"""Run two fixed-fork nodes and relay ETH/69-71 packets on isolated Unix sockets."""
from contextlib import contextmanager
from pathlib import Path
import socket
import sys
import tempfile
import time

from engine import LOG_CALLS, ZERO, TO, extended_genesis, fc, start
from blobs import data, encode, group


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
def node(root, client, version):
    root.mkdir()
    transport = root / "transport"
    transport.write_text(f"""#!{sys.executable}
import os, select, socket, sys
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
    path = str(root / "sock")
    peers = root / "peers"
    peers.write_text("enode://" + path + "\n")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen()
        server.settimeout(8)
        extra = ["--gossip", "--peers", peers, "--transport", transport, "--connections", "1"]
        with start(root, client, extended_genesis(), extra) as rpc, server.accept()[0] as peer:
            peer.settimeout(8)
            yield rpc, peer


def check(root, client, version):
    with node(root / "a", client, version) as (a, first), node(root / "b", client, version) as (b, second):
        status = receive(first, 0)
        assert status == receive(second, 0)
        for sock in (first, second):
            send(sock, 0, status)
        await_value(lambda: a("net_peerCount"), "0x1")
        await_value(lambda: b("net_peerCount"), "0x1")
        raw = data(LOG_CALLS[0][1])
        tid = a("eth_sendRawTransaction", LOG_CALLS[0][1])
        announce = receive(first, 8)
        assert announce == group(b"\x00", group(integer(len(raw))), group(encode(data(tid))))
        send(second, 8, announce)
        pull = receive(second, 9)
        send(first, 9, pull)
        reply = receive(first, 10)
        assert reply == group(integer(1), group(raw))
        send(second, 10, reply)
        await_value(lambda: b("eth_getRawTransactionByHash", tid), LOG_CALLS[0][1])
        send(second, 2, group(data(LOG_CALLS[1][1])))
        await_value(lambda: b("txpool_status")["pending"], "0x2")
        genesis = b("eth_getBlockByNumber", "earliest", False)["hash"]
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        choice = b("engine_forkchoiceUpdatedV3", fc(genesis), attrs)
        payload = b("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert payload["transactions"] == [x[1] for x in LOG_CALLS]
        assert b("engine_newPayloadV3", payload, [], ZERO)["status"] == "VALID"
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
        unknown = encode(bytes(32))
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
        print(f"ETH/{version} announcements, pool retrieval, headers, bodies and receipts passed")


if __name__ == "__main__":
    for version in (69, 70, 71):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            check(Path(d), sys.argv[1], version)
