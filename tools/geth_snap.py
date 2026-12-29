#!/usr/bin/env python3
"""Sync the pinned 600-block Geth chain over real loopback RLPx, ETH and Snap/2."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from geth_chain import SOURCE, check, check_state
from upstream_vectors import read_blob, reference_pins

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from engine import fc, start
from peers import data, encode, send, take
from snap import code_rows, packet

FIRST, LAST, TAIL = 376, 600, 64
INITIAL, PIVOT = FIRST - TAIL, LAST - TAIL
BASE = INITIAL - 32


def observe(root, helper):
    """Record the standard helper's local frames without rewriting any packets."""
    check("loopback helper", urlsplit(sys.argv[1]).hostname, "127.0.0.1")
    node = socket.socket(fileno=0)
    parent, child = socket.socketpair()
    with node, parent, child, subprocess.Popen([helper, *sys.argv[1:]], stdin=child, stdout=child) as peer:
        child.close()
        try:
            bodies = 0
            with (root / "frames").open("a") as stream:
                while True:
                    for sock in select.select([node, parent], [], [])[0]:
                        code, raw = packet(sock)
                        if 0x20 <= code <= 0x29 or code == 254:
                            print(json.dumps([code, raw.hex()]), file=stream, flush=True)
                        if sock == node and code == 5 and (root / "interrupt").exists():
                            bodies += 1
                            if bodies == 2:
                                (root / "waiting").touch()
                                node.recv(1)
                                return
                        send(node if sock == parent else parent, code, raw)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            peer.terminate()


def sync(client, helper, geth, root, genesis, payloads):
    folder = root / "replica"
    folder.mkdir()
    transport = root / "record"
    transport.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'tools')!r})
from geth_snap import observe
observe(Path({str(root)!r}), {str(helper)!r})
""")
    transport.chmod(0o700)
    peers = root / "peers"
    flags = ["--sync", "snap", "--transport", transport, "--peers", peers]
    reference = [None]
    reports = []
    previous = 0
    for height in (FIRST, LAST):
        print(height, file=geth.stdin, flush=True)
        if not select.select([geth.stdout], [], [], 45)[0]:
            raise RuntimeError("Geth import stalled")
        update = json.loads(geth.stdout.readline())
        reference.extend(update["blocks"])
        check("Geth height", len(reference) - 1, height)
        check("Geth loopback", urlsplit(update["enode"]).hostname, "127.0.0.1")
        peers.write_text(update["enode"] + "\n")
        if height == FIRST:
            (root / "interrupt").touch()
        with start(folder, client, genesis, flags, keep_alive=(height == LAST)) as call:
            reply = call("engine_forkchoiceUpdatedV4", fc(payloads[height]["blockHash"]), None)
            check("fork choice", reply["payloadStatus"]["status"], "SYNCING")
            stop = time.monotonic() + 45
            while True:
                if height == FIRST and (root / "waiting").exists():
                    check("pre-publication head", call("eth_blockNumber"), "0x0")
                    check("pre-publication pivot", call("debug_getRawHeader", hex(INITIAL)), None)
                    (root / "interrupt").unlink()
                    break
                if height == LAST and call("eth_blockNumber") == hex(height):
                    check("head", call("eth_getBlockByNumber", "latest", False)["hash"], payloads[height]["blockHash"])
                    break
                if time.monotonic() > stop:
                    raise RuntimeError("Snap sync stalled")
                time.sleep(0.05)
        with (root / "frames").open() as f:
            f.seek(previous)
            frames = [(code, bytes.fromhex(raw)) for code, raw in map(json.loads, f)]
            previous = f.tell()
        reports.append(wire(frames, payloads, reference, height))
    return folder, reference, reports


def wire(frames, payloads, reference, height):
    """Correlate actual requests, BAL bytes and base roots with the replay."""
    if len(frames) < 3 or len(frames) % 2 == 0:
        raise ValueError("incomplete Snap exchange")
    code, caps = frames[0]
    check("Snap/2 negotiated", (code, caps[1:]), (254, b"\x02"))
    counts = Counter()
    first = height == FIRST
    begin = BASE + 1 if first else INITIAL + 1
    n = begin
    for index in range(1, len(frames), 2):
        kind, request = frames[index]
        response_kind, response = frames[index + 1]
        check("response kind", response_kind, kind + 1)
        if kind != 0x28 and not first:
            raise ValueError("resumed downloader repeated a state request")
        _, fields, _ = take(request)
        token, _, fields = take(fields)
        _, body, _ = take(response)
        reply_id, _, body = take(body)
        check("request ID", reply_id, token)
        _, records, proof = take(body)
        if not records:
            raise ValueError("empty Snap reply")
        counts["responseBytes"] += len(response)
        counts["responses"] += 1
        rows = code_rows(response)[1]
        if kind in (0x20, 0x22):
            _, root, _ = take(fields)
            check("base root", root, data(payloads[BASE]["stateRoot"]))
            if kind == 0x20:
                if not take(proof)[1]:
                    raise ValueError("missing account proof")
                counts["provedAccounts"] += len(rows)
            else:
                counts["storageRanges"] += len(rows)
        elif kind == 0x24:
            counts["codes"] += len(rows)
        elif kind == 0x28:
            hashes = code_rows(request)[1]
            if not 0 < len(rows) <= len(hashes) <= 32 or n + len(hashes) - 1 > height - TAIL:
                raise ValueError("invalid BAL batch")
            expected = [encode(data(payloads[i]["blockHash"])) for i in range(n, n + len(hashes))]
            check(f"BAL request order at {n}", hashes, expected)
            check(f"BAL RLP at {n}", rows, [data(row["BAL"]) for row in reference[n:n + len(rows)]])
            counts["largestBatch"] = max(counts["largestBatch"], len(rows))
            n += len(rows)
        else:
            raise ValueError(f"unexpected frame {kind}")
    check("last BAL", n - 1, height - TAIL)
    if counts["largestBatch"] < 2:
        raise ValueError("expected a multi-block BAL reply")
    if first and not all(counts[k] for k in ("provedAccounts", "storageRanges", "codes")):
        raise ValueError(f"missing ranges {counts}")
    return dict(eth=caps[0], snap=caps[1], firstBAL=begin, lastBAL=n - 1, **counts)


def check_replica(client, folder, genesis, reference, state, head):
    """Reopen without any peers. Require exact canonical bytes and query results."""
    with start(folder, client, genesis, keep_alive=True) as call:
        check("state floor", call("eth_capabilities")["state"]["oldestBlock"], hex(PIVOT))
        check("head hash", call("eth_getBlockByNumber", "latest", False)["hash"], head["hash"])
        check("pivot receipts unavailable", call("debug_getRawReceipts", hex(PIVOT)), None)
        totals = Counter()
        for i, row in enumerate(reference[1:], 1):
            tag = hex(i)
            check(f"header {i}", call("debug_getRawHeader", tag), row["Header"])
            check(f"block {i}", call("debug_getRawBlock", tag), row["Block"])
            totals["blocks"] += 1
            if i > BASE:
                check(f"BAL {i}", call("debug_getRawBlockAccessList", tag), row["BAL"])
                totals["accessLists"] += 1
            if i > PIVOT:
                check(f"receipts {i}", call("debug_getRawReceipts", tag), row["Receipts"])
                totals["executed"] += 1
                totals["receipts"] += len(row["Receipts"])
        totals.update(check_state(call, state))
        return totals


def reverse(root, client, helper, geth, genesis, reference, env):
    """The new Geth process gets only genesis and two trusted head headers."""
    source, fresh = root / "source", root / "fresh"
    source.mkdir()
    fresh.mkdir()
    (fresh / "genesis.json").write_bytes((root / "genesis.json").read_bytes())
    options = ["--testing", "--fixture-chain", root / "chain.rlp", "--p2p-port", "0", "--transport", helper]
    with start(source, client, genesis, options) as provider:
        check("C++ fixture height", provider("eth_blockNumber"), hex(LAST))
        peer = provider("admin_nodeInfo")["enode"]
        check("C++ loopback", urlsplit(peer).hostname, "127.0.0.1")
        cfg = dict(Peer=peer, Initial=reference[540]["Header"], Final=reference[LAST]["Header"])
        report = json.loads(subprocess.check_output([geth, "download", fresh], text=True,
                                                    input=json.dumps(cfg), timeout=65, env=env))
    rows = report.pop("blocks")
    check("Geth sync height", len(rows), LAST)
    check("Geth pivot", report["pivot"], PIVOT)
    for i, row in enumerate(rows, 1):
        for field, expected in reference[i].items():
            check(f"downloaded {field} at {i}", row[field], expected)
    for packet_id in ("snap/0x01", "snap/0x03", "snap/0x05", "snap/0x09", "eth/0x10", "eth/0x13"):
        if not report["packets"].get(packet_id):
            raise ValueError(f"missing Geth response {packet_id}")
    return report


def run(root, repo, pin, client, helper, geth, env):
    def load(name):
        return read_blob(repo, pin, SOURCE + "/" + name, text=False)

    raw = load("chain.rlp")
    (root / "chain.rlp").write_bytes(raw)
    (root / "genesis.json").write_bytes(load("genesis.json"))
    genesis = json.loads((root / "genesis.json").read_bytes())
    state, head = json.loads(load("headstate.json")), json.loads(load("headblock.json"))
    payloads = [msg["params"][0] for msg in json.loads(load("newpayload.json"))]
    check("fixture length", len(payloads), LAST + 1)
    check("fixture head root", "0x" + state["root"], head["stateRoot"])
    with subprocess.Popen([geth, "serve", root], text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, env=env) as server:
        try:
            folder, ref, packets = sync(client, helper, server, root, genesis, payloads)
            server.stdin.close()
            check("Geth provider exit", server.wait(timeout=10), 0)
        finally:
            if server.poll() is None:
                server.kill()

    check("reference body RLP", b"".join(data(row["Block"]) for row in ref[1:]), raw)
    lists = receipts = 0
    for i, row in enumerate(ref[1:], 1):
        check(f"executed BAL {i}", row["BAL"], payloads[i].get("blockAccessList", "0x"))
        lists += row["BAL"] != "0x"
        receipts += row["Transactions"]
    report = dict(geth=pin, head=head["hash"], stateRoot=head["stateRoot"],
                  replay=dict(blocks=LAST, receipts=receipts, accessLists=lists))
    reopened = check_replica(client, folder, genesis, ref, state, head)
    report["gethToCpp"] = dict(sessions=packets, pivot=PIVOT, reopened=reopened)
    report["cppToGeth"] = reverse(root, client, helper, geth, genesis, ref, env)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    args = parser.parse_args()
    repo = args.geth.resolve()
    pin = reference_pins()["ethereum/go-ethereum"]
    env = dict(os.environ, GOWORK="off", GOPROXY="off", GOMAXPROCS="3", GIT_ALLOW_PROTOCOL="",
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")

    def git(*commands):
        return subprocess.check_output(["git", *commands], text=True, cwd=repo, env=env).strip()

    check("Geth revision", git("rev-parse", "HEAD"), pin)
    check("clean Geth tree", git("status", "--porcelain"), "")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        helper, geth = root / "eth-rlpx", root / "snappeer"
        for name, exe in (("rlpx", helper), ("snappeer", geth)):
            sources = sorted((ROOT / "tools" / "geth" / name).glob("*.go"))
            subprocess.run(["go", "build", "-mod=readonly", "-p", "3", "-o", exe, *sources],
                           cwd=repo, env=env, check=True)
        print(json.dumps(run(root, repo, pin, args.client.resolve(), helper, geth, env), indent=2))


if __name__ == "__main__":
    main()
