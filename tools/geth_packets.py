#!/usr/bin/env python3
"""Verify raw C++ ETH replies against the pinned Geth devp2p test chain."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

from geth_chain import SOURCE
from upstream_vectors import read_blob, reference_pins

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from peers import await_value, data, encode, group, integer, node, receive, send, take


def check(ok, message):
    if not ok:
        raise ValueError(message)


def items(buf):
    while buf:
        raw, _, buf = take(buf)
        yield raw


def packet(reader, code):
    header = reader.read(5)
    check(len(header) == 5 and header[0] == code, f"unexpected response to {code-1}: {header!r}")
    size = int.from_bytes(header[1:], "big")
    check(0 < size <= 10 << 20, f"invalid packet size {size}")
    raw = reader.read(size)
    check(len(raw) == size, "truncated reply")
    return raw


def receipts(sock, reader, keys, payloads, large, version, outfile, rounds):
    request_id = partial = 0
    # Include both neighbors before the large block and the following block,
    # as in Geth's TestGetLargeReceipts. ETH/69 lacks continuation framing.
    windows = [(0, large - 2), (large - 2, large + 2), (large + 2, len(keys))]
    if version == 69:
        # An unsplittable block must not be truncated or leak a partial
        # row. A later request for the remaining range is independent.
        send(sock, 15, group(integer(88), group(keys[large])))
        check(packet(reader, 16) == group(integer(88), group()),
              "ETH/69 truncated an oversized block")
        windows = [(0, large), (large + 1, len(keys))]
    for pos, stop in windows:
        skip = 0
        while pos < stop:
            request_id += 1
            batch = keys[pos:min(stop, pos + 128)]
            offset = integer(skip) if version >= 70 else b""
            req = group(integer(request_id), offset, group(*batch))
            send(sock, 15, req)
            raw = packet(reader, 16)
            outfile.write(raw)
            _, fields, tail = take(memoryview(raw))
            tag, _, fields = take(fields)
            check(not tail and tag == integer(request_id), "wrong receipts response ID")
            incomplete = False
            if version >= 70:
                flag, _, fields = take(fields)
                check(flag in (integer(0), integer(1)), "bad receipt flag")
                incomplete = flag == integer(1)
            _, lists, tail = take(fields)
            blocks = list(items(lists))
            check(not tail and 0 < len(blocks) <= len(batch), f"short batch at {pos}")
            for index, block in enumerate(blocks):
                _, entries, _ = take(block)
                rows = list(items(entries))
                skip += len(rows)
                total = len(payloads[pos]["transactions"])
                if incomplete and index == len(blocks) - 1:
                    check(pos == large and rows and skip < total,
                          f"empty or spurious continuation at {pos}")
                    partial += 1
                    if rounds:
                        durations = []
                        # Keep total bytes below the existing per-peer rate cap.
                        for _ in range(rounds):
                            start = time.perf_counter_ns()
                            send(sock, 15, req)
                            reply = packet(reader, 16)
                            durations.append((time.perf_counter_ns() - start) / 1e6)
                            check(reply == raw, "continuation response changed")
                        print(f"ETH/{version} block {pos} first {skip}/{total} receipts "
                              f"{len(raw)} bytes median {statistics.median(durations):.3f} ms "
                              f"n={len(durations)}")
                else:
                    check(skip == total, f"expected {total} receipts at {pos}, received {skip}")
                    skip = 0
                    pos += 1
    if version >= 70:
        check(partial > 0, "no partial receipt response")


def run(root, client, verifier, spec, payloads, large, version, rounds):
    keys = [encode(data(block["blockHash"])) for block in payloads]
    bodies = []
    for raw in items(memoryview((root / "chain.rlp").read_bytes())):
        _, fields, _ = take(raw)
        _, _, body = take(fields)
        bodies.append(group(bytes(body)))
    check(len(bodies) + 1 == len(keys), "unexpected Geth chain length")
    with node(root / f"p{version}", client, version, genesis=spec, keep_alive=True,
              fixture_chain=root / "chain.rlp") as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc("net_peerCount"), "0x1")
        check(rpc("eth_getBlockByNumber", "latest", False)["hash"] == payloads[-1]["blockHash"],
              "fixture head mismatch")
        with peer.makefile("rb") as reader, tempfile.TemporaryFile() as out:
            receipts(peer, reader, keys, payloads, large, version, out, rounds)
            for start in range(0, len(bodies), 128):
                send(peer, 5, group(integer(99), group(*keys[start+1:start+129])))
                actual = packet(reader, 6)
                check(actual == group(integer(99), group(*bodies[start:start+128])),
                      f"body mismatch at {start + 1}")
            if version >= 71:
                for start in range(0, len(keys), 128):
                    batch = keys[start:start+128]
                    send(peer, 18, group(integer(100), group(encode(bytes(32)), *batch)))
                    values = [data(p.get("blockAccessList", "0x80")) for p in payloads[start:start+128]]
                    check(packet(reader, 19) == group(integer(100), group(b"\x80", *values)),
                          f"BAL mismatch at {start}")
            out.seek(0)
            subprocess.run([verifier, str(version), root / "newpayload.json", root / "txinfo.json"],
                           stdin=out, check=True)
            status = f"ETH/{version} verified {len(bodies)} bodies"
            if version >= 71:
                n = sum("blockAccessList" in p for p in payloads)
                status += f" and {len(keys)} BAL positions ({n} available)"
            print(status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    parser.add_argument("--version", type=int, choices=range(69, 73))
    parser.add_argument("--rounds", type=int, choices=range(9), default=0)
    args = parser.parse_args()
    rev = reference_pins()["ethereum/go-ethereum"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in ("chain.rlp", "genesis.json", "txinfo.json", "newpayload.json"):
            (root / name).write_bytes(read_blob(args.geth, rev, f"{SOURCE}/{name}", text=False))
        spec = json.loads((root / "genesis.json").read_bytes())
        large = json.loads((root / "txinfo.json").read_bytes())["tx-largereceipt"]
        payloads = [m["params"][0] for m in json.loads((root / "newpayload.json").read_bytes())]
        verifier = root / "packetcheck"
        check(subprocess.check_output(["git", "-C", args.geth, "rev-parse", "HEAD"],
                                      text=True).strip() == rev, "wrong Geth checkout")
        subprocess.run(["git", "-C", args.geth, "diff", "--exit-code", "--quiet", rev,
                        "--", "*.go", "go.mod", "go.sum"], check=True)
        source = Path(__file__).resolve().parent / "geth/packetcheck/main.go"
        subprocess.run(["go", "build", "-p", "2", "-mod=readonly", "-o", verifier, source],
                       cwd=args.geth, check=True,
                       env=dict(os.environ, GOPROXY="off", GOMAXPROCS="2", GOWORK="off"))
        for version in ([args.version] if args.version else range(69, 73)):
            run(root, args.client.resolve(), verifier, spec, payloads, large, version, args.rounds)


if __name__ == "__main__":
    main()
