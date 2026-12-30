"""Small, dependency-free RLP and transport helpers for IPC peer tests."""
import time


def data(value):
    return bytes.fromhex(value[2:])


def encode(payload, base=128):
    size = len(payload)
    if size < 56:
        return bytes([base + size]) + payload
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([base + 55 + len(length)]) + length + payload


def group(*items):
    return encode(b"".join(items), 192)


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


def packet(sock):
    def full(n):
        buf = bytearray()
        while len(buf) < n:
            part = sock.recv(n - len(buf))
            if not part:
                raise EOFError
            buf.extend(part)
        return bytes(buf)

    head = full(5)
    return head[0], full(int.from_bytes(head[1:], "big"))


def code_rows(packet):
    _, fields, _ = take(packet)
    token, _, fields = take(fields)
    _, entries, _ = take(fields)
    rows = []
    while entries:
        row, _, entries = take(entries)
        rows.append(row)
    return token, rows
