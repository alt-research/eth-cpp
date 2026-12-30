#!/usr/bin/env python3
"""Sync the pinned 600-block Geth chain over real loopback RLPx, ETH and Snap/2."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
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
from peers import data, encode, group, send, take
from snap import code_rows, packet

FIRST, ROLL_FIRST, LAST, TAIL = 376, 132, 600, 64
GETH_FIRST = 540
PIVOT = LAST - TAIL
RETAINED_BASE = PIVOT - 256
# The deterministic deployer is present at genesis and remains outside
# Geth's execution cache after the first import of this pinned corpus.
DEPLOYER = "0x4e59b44847b379578588920ca78fbf26c0b4956c"
GAPS = {FIRST: [282, 308], ROLL_FIRST: [38, 64], LAST: [314, 341, 455, 523, 536]}


def recording(root, url):
    return root / f"frames-{urlsplit(url).port}"


def observe(root, helper, blocks=False):
    """Record the standard helper's local frames without rewriting any packets."""
    check("loopback helper", urlsplit(sys.argv[1]).hostname, "127.0.0.1")
    node = socket.socket(fileno=0)
    parent, child = socket.socketpair()
    with node, parent, child, subprocess.Popen([helper, *sys.argv[1:]], stdin=child, stdout=child) as peer:
        child.close()
        try:
            bodies = 0
            with recording(root, sys.argv[1]).open("a") as stream:
                while True:
                    for sock in select.select([node, parent], [], [])[0]:
                        code, raw = packet(sock)
                        if sock == node and code == 5 and (root / "interrupt").exists():
                            bodies += 1
                            if bodies == 2:
                                (root / "waiting").touch()
                                node.recv(1)
                                return
                        # Log only forwarded packets. An interrupted request
                        # never reaches the transport.
                        eth = blocks and code in ((3, 5) if sock == node else (0, 4, 6, 17))
                        if eth or 0x20 <= code <= 0x29 or code == 254:
                            print(json.dumps([code, raw.hex()]), file=stream, flush=True)
                        send(node if sock == parent else parent, code, raw)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            peer.terminate()


def recorder(root, helper, blocks=False):
    transport = root / "record"
    transport.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'tools')!r})
from geth_snap import observe
observe(Path({str(root)!r}), {str(helper)!r}, blocks={blocks!r})
""")
    transport.chmod(0o700)
    return transport


def sync(client, helper, providers, root, genesis, payloads, codes, missing, initial_head):
    folder = root / "replica"
    folder.mkdir()
    transport = recorder(root, helper)
    peers = root / "peers"
    flags = ["--sync", "snap", "--transport", transport, "--peers", peers]
    reference = [None]
    reports = []
    for height in (initial_head, LAST):
        holes = GAPS[height] if len(providers) > 1 else []
        gap = missing if height == initial_head else None
        urls = []
        for i, geth in enumerate(providers):
            command = dict(Height=height, Missing=[] if i else holes, MissingCode=None if i else gap)
            print(json.dumps(command), file=geth.stdin, flush=True)
            if not select.select([geth.stdout], [], [], 45)[0]:
                raise RuntimeError("Geth import stalled")
            update = json.loads(geth.stdout.readline())
            if not i:
                reference.extend(update["blocks"])
                check("Geth height", len(reference) - 1, height)
            else:
                start_index = 1 if height == initial_head else initial_head + 1
                check("second Geth replay", update["blocks"], reference[start_index:])
            check("Geth loopback", urlsplit(update["enode"]).hostname, "127.0.0.1")
            urls.append(update["enode"])
        peers.write_text("".join(url + "\n" for url in urls))
        if height == initial_head:
            (root / "interrupt").touch()
        with start(folder, client, genesis, flags, keep_alive=(height == LAST)) as call:
            reply = call("engine_forkchoiceUpdatedV4", fc(payloads[height]["blockHash"]), None)
            check("fork choice", reply["payloadStatus"]["status"], "SYNCING")
            stop = time.monotonic() + 45
            while True:
                if height == initial_head and (root / "waiting").exists():
                    check("pre-publication head", call("eth_blockNumber"), "0x0")
                    check("pre-publication pivot", call("debug_getRawHeader", hex(initial_head - TAIL)), None)
                    (root / "interrupt").unlink()
                    break
                if height == LAST and call("eth_blockNumber") == hex(height):
                    check("head", call("eth_getBlockByNumber", "latest", False)["hash"], payloads[height]["blockHash"])
                    break
                if time.monotonic() > stop:
                    raise RuntimeError("Snap sync stalled")
                time.sleep(0.05)
        for i, url in enumerate(urls):
            path = recording(root, url)
            if not path.exists():
                raise ValueError("no request to alternate Snap/2 provider")
            frames = [(code, bytes.fromhex(raw)) for code, raw in map(json.loads, path.read_text().splitlines())]
            path.unlink()
            reports.append(wire(frames, payloads, reference, height, holes, bool(i), codes, gap,
                                initial_head=initial_head))
    return folder, reference, reports


def wire(frames, payloads, reference, height, holes, alternate, codes, gap, *,
         fresh_base=None, initial_head=FIRST):
    """Correlate actual requests, BAL bytes and base roots with the replay."""
    if len(frames) < 3 or len(frames) % 2 == 0:
        raise ValueError("incomplete Snap exchange")
    code, caps = frames[0]
    check("Snap/2 negotiated", (code, caps[1:]), (254, b"\x02"))
    counts = Counter()
    first = height == initial_head or fresh_base is not None
    base = initial_head - TAIL - 32 if fresh_base is None else fresh_base
    begin = base + 1 if first else initial_head - TAIL + 1
    wanted = holes if alternate else range(begin, height - TAIL + 1)
    code_requests = []
    missing = encode(data(gap)) if gap else None
    n = 0
    for index in range(1, len(frames), 2):
        kind, request = frames[index]
        response_kind, response = frames[index + 1]
        check("response kind", response_kind, kind + 1)
        code_repair = missing and kind == 0x24
        if kind != 0x28 and (not first or (alternate and not code_repair)):
            raise ValueError("unexpected state request during BAL recovery")
        _, fields, _ = take(request)
        token, _, fields = take(fields)
        _, body, _ = take(response)
        reply_id, _, body = take(body)
        check("request ID", reply_id, token)
        _, records, proof = take(body)
        if not records and kind != 0x24:
            raise ValueError("empty Snap reply")
        counts["responseBytes"] += len(response)
        counts["responses"] += 1
        rows = code_rows(response)[1]
        if kind in (0x20, 0x22):
            _, root, _ = take(fields)
            check("base root", root, data(payloads[base]["stateRoot"]))
            if kind == 0x20:
                if not take(proof)[1]:
                    raise ValueError("missing account proof")
                counts["provedAccounts"] += len(rows)
            else:
                counts["storageRanges"] += len(rows)
        elif kind == 0x24:
            hashes = code_rows(request)[1]
            code_requests.append(hashes)
            expected = [codes[h] for h in hashes if alternate or h != missing]
            check("ordered bytecodes", rows, expected)
            counts["codes"] += len(rows)
        elif kind == 0x28:
            hashes = code_rows(request)[1]
            if not 0 < len(rows) <= len(hashes) <= 32 or n + len(hashes) > len(wanted):
                raise ValueError("invalid BAL batch")
            numbers = wanted[n:n + len(hashes)]
            expected = [encode(data(payloads[i]["blockHash"])) for i in numbers]
            check(f"BAL request order at {numbers[0]}", hashes, expected)
            expected = [b"\x80" if i in holes and not alternate else data(reference[i]["BAL"])
                        for i in numbers[:len(rows)]]
            check(f"BAL RLP at {numbers[0]}", rows, expected)
            counts["largestBatch"] = max(counts["largestBatch"], len(rows))
            n += len(rows)
        else:
            raise ValueError(f"unexpected frame {kind}")
    check("requested BAL count", n, len(wanted))
    if first:
        expected = [] if alternate else [sorted(codes)]
        if missing:
            expected.append([missing])
        check("bytecode requests by hash", code_requests, expected)
    if alternate:
        report = dict(eth=caps[0], snap=caps[1], filled=holes, **counts)
        if gap:
            report["filledCodeHash"] = gap
        return report
    if counts["largestBatch"] < 2:
        raise ValueError("expected a multi-block BAL reply")
    if first and not all(counts[k] for k in ("provedAccounts", "storageRanges", "codes")):
        raise ValueError(f"missing ranges {counts}")
    report = dict(eth=caps[0], snap=caps[1], firstBAL=begin, lastBAL=height - TAIL, **counts)
    if gap:
        report["omittedCodeHash"] = gap
    return report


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
            if i == RETAINED_BASE:
                call("debug_getRawBlockAccessList", tag, error=4444)
            if i > RETAINED_BASE:
                check(f"BAL {i}", call("debug_getRawBlockAccessList", tag), row["BAL"])
                totals["accessLists"] += 1
            if i > PIVOT:
                check(f"receipts {i}", call("debug_getRawReceipts", tag), row["Receipts"])
                totals["executed"] += 1
                totals["receipts"] += len(row["Receipts"])
        totals.update(check_state(call, state))
        return totals


def compare_download(report, reference, payloads, delay=None):
    """Distinguish bytes received by Geth from BALs it actually stored."""
    hashes = {encode(data(p["blockHash"])): i for i, p in enumerate(payloads)}
    pending, seen = {}, {"eth": set(), "snap": set()}
    totals, errors = Counter(), defaultdict(list)
    for frame in report.pop("balFrames"):
        proto, code, raw = frame["Protocol"], frame["Code"], data(frame["Data"])
        request = {"eth": 0x12, "snap": 0x08}[proto]
        token, entries = code_rows(raw)
        key = proto, token
        if code == request:
            if key in pending:
                raise ValueError(f"duplicate {proto} BAL request ID")
            pending[key] = [hashes[h] for h in entries]
            continue
        if code != request + 1 or key not in pending:
            raise ValueError(f"unmatched {proto} BAL reply")
        numbers = pending.pop(key)
        totals[proto + "Replies"] += 1
        totals[proto + "Entries"] += len(entries)
        # These fixture batches fit in one reply. Check positions, values and
        # packet shape, even for requests cancelled by the pivot change.
        if len(entries) != len(numbers) or raw != group(token, group(*entries)):
            errors[proto + "Packet"].append(numbers)
        for i, entry in zip(numbers, entries):
            if entry != data(reference[i]["BAL"]):
                errors[proto + "Wire"].append(i)
            else:
                seen[proto].add(i)
    for proto, packet in (("eth", "eth/0x13"), ("snap", "snap/0x09")):
        total = report["packets"].get(packet, 0)
        if not total or total != totals[proto + "Replies"]:
            errors[proto + "ReplyCount"].append(total)
        totals[proto + "Unique"] = len(seen[proto])
    pivot = report["pivot"]
    window = set(range(pivot - report["catchUp"] + 1, pivot + 1))
    if seen["snap"] != window:
        errors["snapWindow"] = sorted(seen["snap"] ^ window)
    if delay is not None:
        totals["delayedETHHeight"] = delay
        if delay not in seen["eth"]:
            errors["missingDelayedReply"].append(delay)
    if pending:
        totals["outstandingRequests"] = len(pending)

    rows = report.pop("blocks")
    for i, row in enumerate(rows, 1):
        for field, expected in reference[i].items():
            if row[field] != expected:
                if field == "BAL" and row[field] == "0x":
                    errors["missingAfterETH" if i in seen["eth"] else "missingWithoutETH"].append(i)
                else:
                    errors["stored" + field].append(i)
        totals["storedBALs"] += row["BAL"] != "0x"
    if errors:
        raise ValueError("Geth download mismatch " + json.dumps(dict(checks=totals, errors=errors)))
    return totals


def reverse(root, client, helper, geth, genesis, reference, payloads, env, delay):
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
        cfg = dict(Peer=peer, Initial=reference[GETH_FIRST]["Header"], Final=reference[LAST]["Header"])
        command = [geth, "download", fresh]
        if delay is not None:
            command.append(payloads[delay]["blockHash"])
        report = json.loads(subprocess.check_output(command, text=True,
                                                    input=json.dumps(cfg), timeout=65, env=env))
    check("Geth sync height", len(report["blocks"]), LAST)
    check("Geth pivot", report["pivot"], PIVOT)
    check("Geth pivot movement", report["catchUp"], LAST - GETH_FIRST)
    report["balChecks"] = compare_download(report, reference, payloads, delay)
    for packet_id in ("snap/0x01", "snap/0x03", "snap/0x05", "snap/0x09", "eth/0x10", "eth/0x13"):
        if not report["packets"].get(packet_id):
            raise ValueError(f"missing Geth response {packet_id}")
    return report


def run(root, repo, pin, client, helper, geth, env, sparse, sparse_code, delay=None, roll=False):
    def load(name):
        return read_blob(repo, pin, SOURCE + "/" + name, text=False)

    raw = load("chain.rlp")
    (root / "chain.rlp").write_bytes(raw)
    (root / "genesis.json").write_bytes(load("genesis.json"))
    genesis = json.loads((root / "genesis.json").read_bytes())
    state, head = json.loads(load("headstate.json")), json.loads(load("headblock.json"))
    contracts = {k.lower(): v for k, v in state["accounts"].items() if v.get("code")}
    codes = {encode(data(v["codeHash"])): encode(data(v["code"])) for v in contracts.values()}
    missing = contracts[DEPLOYER]["codeHash"] if sparse_code else None
    payloads = [msg["params"][0] for msg in json.loads(load("newpayload.json"))]
    check("fixture length", len(payloads), LAST + 1)
    if delay is not None and not (0 < delay <= PIVOT and "blockAccessList" in payloads[delay]):
        raise ValueError("expected an Amsterdam block at or before the pivot")
    check("fixture head root", "0x" + state["root"], head["stateRoot"])
    with ExitStack() as stack:
        providers = []
        try:
            for _ in range(2 if sparse or sparse_code else 1):
                peer = subprocess.Popen([geth, "serve", root], text=True, env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                providers.append(stack.enter_context(peer))
            folder, ref, packets = sync(client, helper, providers, root, genesis, payloads,
                                        codes, missing, ROLL_FIRST if roll else FIRST)
            for server in providers:
                server.stdin.close()
                check("Geth provider exit", server.wait(timeout=10), 0)
        finally:
            for server in providers:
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
    report["cppToGeth"] = reverse(root, client, helper, geth, genesis, ref, payloads, env, delay)
    return report


@contextmanager
def binaries(repo):
    pin = reference_pins()["ethereum/go-ethereum"]
    env = dict(os.environ, GOWORK="off", GOPROXY="off", GOMAXPROCS="3", GIT_ALLOW_PROTOCOL="",
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")

    def git(*commands):
        return subprocess.check_output(["git", *commands], text=True, cwd=repo, env=env, timeout=20).strip()

    check("Geth revision", git("rev-parse", "HEAD"), pin)
    check("clean Geth tree", git("status", "--porcelain"), "")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        helper, geth = root / "eth-rlpx", root / "snappeer"
        for name, exe in (("rlpx", helper), ("snappeer", geth)):
            sources = sorted((ROOT / "tools" / "geth" / name).glob("*.go"))
            subprocess.run(["go", "build", "-mod=readonly", "-p", "3", "-o", exe, *sources],
                           cwd=repo, env=env, check=True, timeout=120)
        yield root, pin, helper, geth, env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    parser.add_argument("--sparse", action="store_true", help="fill missing BALs from a second Geth node")
    parser.add_argument("--sparse-code", action="store_true", help="also omit a contract on the first provider")
    parser.add_argument("--delay-eth-bal", type=int, metavar="HEIGHT",
                        help="diagnose late BALs by delaying the matching ETH request 50 ms")
    parser.add_argument("--roll", action="store_true", help="advance across 500 BALs after restart")
    args = parser.parse_args()
    repo = args.geth.resolve()
    with binaries(repo) as (root, pin, helper, geth, env):
        print(json.dumps(run(root, repo, pin, args.client.resolve(), helper, geth, env,
                             args.sparse, args.sparse_code, args.delay_eth_bal, args.roll), indent=2))


if __name__ == "__main__":
    main()
