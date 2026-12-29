"""Prove and import a multi-page Snap pivot from a live loopback EL.

Run with the RLPx helper built from this tree and the pinned Geth checkout.
The proxy injects four distinct invalid answers before a healthy peer is
allowed to finish the sync. No test-only execution or RPC paths are enabled.
"""
import argparse
from base64 import b64encode
import json
from pathlib import Path
import select
import socket
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

from engine import TO, ZERO, extended_genesis, fc, start
from peers import encode, group, send, take

HEIGHT = 384
PIVOT = HEIGHT - 64
HISTORY = 256
CONTRACT = "0x" + "d4" * 20
FAULTS = ("gap", "proof", "code", "storage")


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


def omit_second(entries):
    first, _, rest = take(entries)
    _, _, rest = take(rest)
    assert rest, "expected a range with interior leaves"
    return group(first, rest)


def inject(code, response, mode):
    _, fields, _ = take(response)
    request_id, _, fields = take(fields)
    raw, entries, proof = take(fields)
    if mode == "gap" and code == 0:
        return group(request_id, omit_second(entries), proof)
    if mode == "proof" and code == 0:
        # Keep wire encoding and both boundary leaves intact.
        _, nodes, _ = take(proof)
        root, _, rest = take(nodes)
        damaged = root[:-1] + bytes([root[-1] ^ 1])
        return group(request_id, raw, group(damaged, rest))
    if mode == "code" and code == 4:
        return response[:-1] + bytes([response[-1] ^ 1])
    if mode == "storage" and code == 2 and proof != group():
        # In a multi-account reply only the final range can be partial.
        prior = b""
        while entries:
            row, slots, rest = take(entries)
            if not rest:
                return group(request_id, group(prior, omit_second(slots)), proof)
            prior += row
            entries = rest
    return response


def proxy(directory, helper):
    # Each enode uses the same loopback endpoint with a distinct discovery
    # port. Discovery is disabled. The port identifies the fault to inject.
    url, flags = sys.argv[1:]
    assert flags == "--mux-one" and urlsplit(url).hostname == "127.0.0.1"
    index = int(parse_qs(urlsplit(url).query)["discport"][0]) - 30000
    mode = (*FAULTS, "clean")[index]
    node = socket.socket(fileno=0)
    parent, child = socket.socketpair()
    pending = {}
    bodies = 0
    with node, parent, child, subprocess.Popen([helper, url, flags], stdin=child, stdout=child) as peer:
        child.close()
        try:
            while True:
                for sock in select.select([node, parent], [], [])[0]:
                    code, raw = packet(sock)
                    if sock is node:
                        if code == 5 and (directory / "interrupt").exists():
                            bodies += 1
                            if bodies == 2:
                                (directory / "waiting").touch()
                                node.recv(1)
                                return
                        if code in (0x20, 0x22, 0x24):
                            pending[code + 1] = raw
                        send(parent, code, raw)
                        continue
                    if code in pending:
                        request = pending.pop(code)
                        kind = code - 0x21
                        changed = inject(kind, raw, mode)
                        if changed != raw:
                            (directory / mode).touch()
                        if kind in (0, 2):
                            record = dict(code=kind, request=b64encode(request).decode(),
                                          response=b64encode(changed).decode(), invalid=changed != raw)
                            with (directory / "ranges").open("a") as log:
                                print(json.dumps(record), file=log)
                        raw = changed
                    send(node, code, raw)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            peer.terminate()


def grow(source):
    parent = source("eth_getBlockByNumber", "latest", False)["hash"]
    for number in range(1, HEIGHT + 1):
        withdrawal = dict(index=hex(number), validatorIndex="0x1", address=TO, amount=hex(number))
        attrs = dict(timestamp=hex(number * 12), prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[withdrawal])
        choice = source("engine_forkchoiceUpdatedV3", fc(parent), attrs)
        payload = source("engine_getPayloadV3", choice["payloadId"])["executionPayload"]
        assert source("engine_newPayloadV3", payload, [], ZERO)["status"] == "VALID"
        parent = payload["blockHash"]
    assert source("engine_forkchoiceUpdatedV3", fc(parent), None)["payloadStatus"]["status"] == "VALID"
    return parent


def check(client, helper, oracle, root):
    genesis = extended_genesis()
    # Both account and storage ranges exceed a 256 KiB sync page.
    for i in range(8192):
        genesis["alloc"][f"0x{0x10000+i:040x}"] = {"balance": hex(i + 1)}
    genesis["alloc"][CONTRACT] = dict(balance="0x0", code="0xc080",
                                      storage={hex(i): hex(1 + i) for i in range(8192)})
    maker, replica = root / "source", root / "replica"
    maker.mkdir()
    replica.mkdir()
    wrapper = root / "transport"
    wrapper.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from snap import proxy
proxy(Path({str(root)!r}), {str(helper)!r})
""")
    wrapper.chmod(0o700)
    with start(maker, client, genesis, ["--p2p-port", "0", "--transport", helper]) as source:
        head = grow(source)
        pivot = source("eth_getBlockByNumber", hex(PIVOT), False)
        enode = source("admin_nodeInfo")["enode"]
        peers = root / "peers"
        peers.write_text("".join(f"{enode}?discport={30000+i}\n" for i in range(len(FAULTS) + 1)))
        options = ["--sync", "snap", "--peers", peers, "--transport", wrapper, "--history", str(HISTORY)]
        with start(replica, client, genesis, options) as target:
            reply = target("engine_forkchoiceUpdatedV3", fc(head), None)
            assert reply["payloadStatus"]["status"] == "SYNCING", reply
            deadline = time.monotonic() + 30
            while target("eth_blockNumber") != hex(HEIGHT):
                assert time.monotonic() < deadline, "snapshot import timed out"
                time.sleep(0.05)
            assert all((root / mode).exists() for mode in FAULTS), "invalid response accepted"
            assert target("eth_syncing") is False
            caps = target("eth_capabilities")
            for kind, n in (("state", PIVOT), ("receipts", PIVOT + 1), ("blocks", PIVOT - HISTORY)):
                assert caps[kind]["oldestBlock"] == hex(n), caps
            assert target("eth_getBlockByNumber", hex(PIVOT - HISTORY - 1), False) is None
            assert target("eth_getBlockByNumber", hex(PIVOT), False) == pivot
            target("eth_getBalance", TO, hex(PIVOT - 1), error=-32000)
        with start(replica, client, genesis) as reopened:
            assert reopened("eth_getBlockByNumber", "latest", False)["hash"] == head
            for method, params in (("eth_getCode", [CONTRACT]), ("eth_getBalance", [TO]),
                                   ("eth_getStorageAt", [CONTRACT, "0x1ffe"]),
                                   ("eth_getProof", [CONTRACT, ["0x3", "0x1fff"]])):
                for tag in (hex(PIVOT), "latest"):
                    assert reopened(method, *params, tag) == source(method, *params, tag)
        with (root / "ranges").open("rb") as transcript:
            subprocess.run([oracle, pivot["stateRoot"]], stdin=transcript, check=True)
        print(f"Snap pivot {PIVOT}, verified head {HEIGHT}, corrupt replies, history window and restart passed")
        # Stop between body batches, with all state ranges already proved.
        staged, full = root / "staged", root / "full"
        staged.mkdir()
        peers.write_text(f"{enode}?discport={30000 + len(FAULTS)}\n")
        (root / "interrupt").touch()
        with start(staged, client, genesis, options[:-2]) as target:
            target("engine_forkchoiceUpdatedV3", fc(head), None)
            deadline = time.monotonic() + 30
            while not (root / "waiting").exists():
                assert time.monotonic() < deadline, "interrupted sync never received the first batch"
                time.sleep(0.05)
            assert target("eth_blockNumber") == "0x0"
        (root / "interrupt").unlink()
        before = (root / "ranges").stat().st_size
        shutil.copytree(staged, full)
        with start(full, client, genesis, ["--gossip", "--peers", peers, "--transport", helper]) as target:
            n = int(target("eth_blockNumber"), 16)
            assert 0 < n < PIVOT, n
            assert target("eth_getBlockByNumber", "latest", False) == source("eth_getBlockByNumber", hex(n), False)
        with start(staged, client, genesis, options[:-2]) as target:
            target("engine_forkchoiceUpdatedV3", fc(head), None)
            deadline = time.monotonic() + 30
            while target("eth_blockNumber") != hex(HEIGHT):
                assert time.monotonic() < deadline, "resumed sync timed out"
                time.sleep(0.05)
            assert target("eth_getBlockByNumber", "latest", False)["hash"] == head
            assert before == (root / "ranges").stat().st_size
        print(f"Resumed Snap without downloading ranges again and full-sync replayed {n} cached blocks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("client", type=Path)
    parser.add_argument("helper", type=Path)
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        oracle = root / "snap-check"
        source = Path(__file__).resolve().parents[1] / "tools/geth/snap/main.go"
        subprocess.run(["go", "build", "-mod=readonly", "-o", oracle, source], cwd=args.geth, check=True)
        check(args.client.resolve(), args.helper.resolve(), oracle, root)
