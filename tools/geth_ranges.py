#!/usr/bin/env python3
"""Sync full or Snap history across two complementary Geth ETH peers on loopback."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import select
import signal
import subprocess
import time
from urllib.parse import urlsplit

from geth_chain import SOURCE, check, check_state
from geth_snap import ROOT, LAST, PIVOT, binaries, recorder, recording, wire as snap_wire
from upstream_vectors import read_blob
from engine import fc, start
from peers import data, encode, group, integer, take
from snap import code_rows

# An unaligned split exercises partial batches on both sides of the handoff.
FLOOR = 307
BASE = PIVOT - 32


def wire(path, blocks, payloads, low, high, snap, codes, repaired, oldest):
    frames = [(c, bytes.fromhex(raw)) for c, raw in map(json.loads, path.read_text().splitlines())]
    check("negotiation", [c for c, _ in frames[:2]], [254, 0])
    _, status, _ = take(frames[1][1])
    for _ in range(4):
        _, _, status = take(status)
    expected = integer(low) + integer(high) + encode(data(payloads[high]["blockHash"]))
    check("advertised range", status, expected)
    numbers = {encode(data(b["blockHash"])): i for i, b in enumerate(payloads)}
    wanted = list(range(max(low, 1, oldest), high + 1))
    if repaired and low:
        # The cache damage affects one retained body. Everything else
        # in the completed batch must still be reused on restart.
        staged, number = repaired
        wanted.insert(staged, number)
    cursor = 0
    connections = 1
    state = []
    header_requests = 0
    missing_headers = []
    header = pending = None
    batches = []
    for code, raw in frames[2:]:
        if snap and code == 254:
            if pending or header:
                raise ValueError("restart during an outstanding request")
            check("reconnected capabilities", raw, frames[0][1])
            connections += 1
        elif snap and code == 0:
            check("reconnected status", raw, frames[1][1])
        elif snap and 0x20 <= code <= 0x29:
            if not low or connections != 1:
                raise ValueError("unexpected state request on prefix provider or restart")
            state.append((code, raw))
        elif code == 17:
            check("range update", take(raw)[1], expected)
        elif code == 3:
            if header:
                raise ValueError("concurrent header requests on one session")
            _, fields, _ = take(raw)
            token, _, query = take(fields)
            origin, _, fields = take(take(query)[1])
            _, count, flags = take(fields)
            check("reverse header request", flags, integer(0) + integer(1))
            header = token, numbers[origin], int.from_bytes(count, "big")
            header_requests += 1
        elif code == 4:
            token, rows = code_rows(raw)
            if not header or token != header[0] or len(rows) > header[2]:
                raise ValueError("unexpected header response")
            n = header[1]
            if n > high:
                check("unknown head", rows, [])
                missing_headers.append(n)
            elif not rows:
                raise ValueError(f"missing retained header {n}")
            for row in rows:
                _, block, _ = take(data(blocks[n - 1]["Block"]))
                check(f"header {n}", row, take(block)[0])
                n -= 1
            header = None
        elif code == 5:
            if pending:
                raise ValueError("concurrent body requests on one session")
            token, ids = code_rows(raw)
            actual = [numbers[h] for h in ids]
            if not 0 < len(ids) <= 128:
                raise ValueError("invalid body request size")
            check(f"body request for [{low}, {high}]", actual,
                  wanted[cursor:cursor + len(ids)])
            pending = token, len(ids)
        elif code == 6:
            token, rows = code_rows(raw)
            if not pending or pending[0] != token or not 0 < len(rows) <= pending[1]:
                raise ValueError("unexpected or empty body reply")
            for row in rows:
                n = wanted[cursor]
                _, block, _ = take(data(blocks[n - 1]["Block"]))
                _, _, body = take(block)
                check(f"body {n}", row, group(body))
                cursor += 1
            batches.append(len(rows))
            pending = None
        else:
            raise ValueError(f"unexpected message {code}")
    check("completed body count", cursor, len(wanted))
    check("outstanding request", (header, pending), (None, None))
    report = dict(eth=frames[0][1][0], first=low, last=high, headerRequests=header_requests,
                  missingHeaders=missing_headers, bodyReplies=batches)
    if snap:
        report["connections"] = connections
        if low:
            report["state"] = snap_wire([frames[0], *state], payloads, [None, *blocks], LAST,
                                        [], False, codes, None, fresh_base=BASE)
    return report


def break_cache(folder, payloads, reference):
    """Corrupt one staged body without changing the header or claimed branch."""
    files = {row["blockHash"]: i for i, row in enumerate(payloads)}
    staged = sorted(files[p.stem] for p in (folder / "blocks").glob("*.rlp"))
    if not 1 < len(staged) <= 128:
        raise ValueError(f"unexpected staged block count {len(staged)}")
    check("staged span", staged, list(range(FLOOR, FLOOR + len(staged))))
    for n in staged:
        file = folder / "blocks" / (payloads[n]["blockHash"] + ".rlp")
        check(f"staged block {n}", file.read_bytes(), data(reference[n - 1]["Block"]))
    n = staged[len(staged) // 2]
    file = folder / "blocks" / (payloads[n]["blockHash"] + ".rlp")
    file.write_bytes(group(data(reference[n - 1]["Header"]), encode(b"damaged")))
    return len(staged), n


def run(client, repo, root, pin, helper, geth, env, *, older_first, snap, restart, connections, history):
    def load(name):
        return read_blob(repo, pin, SOURCE + "/" + name, text=False)

    pivot = PIVOT if snap and restart != "full" else 0
    oldest = pivot - history if history and pivot > history + 1 else 0
    chain = load("chain.rlp")
    genesis = json.loads(load("genesis.json"))
    state = json.loads(load("headstate.json"))
    payloads = [msg["params"][0] for msg in json.loads(load("newpayload.json"))]
    (root / "chain.rlp").write_bytes(chain)
    (root / "genesis.json").write_bytes(load("genesis.json"))
    providers = [(FLOOR, LAST), (0, FLOOR - 1)]
    urls, reference, processes = [], [], []
    folder = root / "replica"
    folder.mkdir()
    with ExitStack() as stack:
        for low, high in providers:
            args = [geth, "serve", root]
            if low:
                args.append(f'{low}:{payloads[low]["blockHash"]}')
            proc = stack.enter_context(subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                        text=True, env=env))
            stack.callback(proc.terminate)
            processes.append(proc)
            print(json.dumps({"Height": high}), file=proc.stdin, flush=True)
            if not select.select([proc.stdout], [], [], 45)[0]:
                raise RuntimeError("Geth replay timed out")
            reply = json.loads(proc.stdout.readline())
            urls.append(reply["enode"])
            check("Geth loopback", urlsplit(urls[-1]).hostname, "127.0.0.1")
            if low:
                reference = reply["blocks"]
                check("original chain", b"".join(data(r["Block"]) for r in reference), chain)
            else:
                check("older provider", reply["blocks"], reference[:high])

        peers = root / "peers"
        order = reversed(urls) if older_first else urls
        peers.write_text("".join(u + "\n" for u in order))
        flags = ["--connections", str(connections), "--transport", recorder(root, helper, True),
                 "--peers", peers]
        repaired = None
        for interrupt in ([True, False] if restart else [False]):
            mode = ["--sync", "snap"] if snap else ["--gossip"]
            if restart == "full" and not interrupt:
                mode = ["--sync", "full"]
            elif history:
                mode += ["--history", str(history)]
            if interrupt:
                (root / "interrupt").touch()
            with start(folder, client, genesis, flags + mode, keep_alive=True) as call:
                deadline = time.monotonic() + 45
                while not snap and call("net_peerCount") != "0x2":
                    if time.monotonic() > deadline:
                        raise RuntimeError("missing Geth peer")
                    time.sleep(0.05)
                result = call("engine_forkchoiceUpdatedV4", fc(payloads[LAST]["blockHash"]), None)
                check("fork choice", result["payloadStatus"]["status"], "SYNCING")
                while call("eth_blockNumber") != hex(LAST):
                    if interrupt and (root / "waiting").exists():
                        check("unpublished head", call("eth_blockNumber"), "0x0")
                        check("unpublished pivot", call("debug_getRawHeader", hex(PIVOT)), None)
                        (root / "interrupt").unlink()
                        break
                    if time.monotonic() > deadline:
                        raise RuntimeError("body sync timed out")
                    time.sleep(0.05)
            if interrupt:
                check("interruption point reached", (root / "waiting").exists(), True)
                repaired = break_cache(folder, payloads, reference)
        for proc in processes:
            proc.stdin.close()
            check("provider exit", proc.wait(timeout=10), 0)
        codes = {encode(data(v["codeHash"])): encode(data(v["code"]))
                 for v in state["accounts"].values() if v.get("code")}
        sessions = [wire(recording(root, url), reference, payloads, low, high, snap, codes, repaired, oldest)
                    for url, (low, high) in zip(urls, providers)]

    with start(folder, client, genesis, keep_alive=True) as call:
        caps = call("eth_capabilities")
        check("state floor", caps["state"]["oldestBlock"], hex(pivot))
        check("history floor", caps["blocks"]["oldestBlock"], hex(oldest))
        if pivot:
            check("pivot receipts unavailable", call("debug_getRawReceipts", hex(pivot)), None)
        for n, row in enumerate(reference, 1):
            if n < oldest:
                check(f"retained header {n}", call("debug_getRawHeader", hex(n)), row["Header"])
            block = None if n < oldest else row["Block"]
            check(f"imported block {n}", call("debug_getRawBlock", hex(n)), block)
            if snap and n > PIVOT:
                check(f"receipts {n}", call("debug_getRawReceipts", hex(n)), row["Receipts"])
            if row["BAL"] != "0x" and (not pivot or n > BASE):
                check(f"executed BAL {n}", call("debug_getRawBlockAccessList", hex(n)), row["BAL"])
        counts = check_state(call, state)
        head = call("eth_getBlockByNumber", "latest", False)
        check("head", head["hash"], payloads[LAST]["blockHash"])
        check("state root", head["stateRoot"], "0x" + state["root"])
    result = dict(geth=pin, head=head["hash"], stateRoot=head["stateRoot"], blocks=len(reference) - max(0, oldest - 1),
                  sessions=sessions, **counts)
    if snap:
        result.update(pivot=pivot, oldest=oldest, connections=connections)
    if repaired:
        result.update(staged=repaired[0], repaired=repaired[1])
    return result


def timed_out(*_):
    raise TimeoutError("Geth body range replay exceeded 180 seconds")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    parser.add_argument("--older-first", action="store_true", help="try the shorter chain for the tip first")
    parser.add_argument("--snap", action="store_true", help="download a Snap/2 pivot before the bodies")
    parser.add_argument("--restart", choices=("snap", "full"), nargs="?", const="snap",
                        help="stop Snap, damage one staged body and resume in this mode")
    parser.add_argument("--history", type=int, help="limit the bodies retained before the Snap pivot")
    parser.add_argument("--connections", type=int, choices=(1, 2), default=2)
    args = parser.parse_args()
    if not args.snap and (args.restart or args.connections == 1 or args.history is not None):
        parser.error("--restart, --history and --connections 1 require --snap")
    if args.history is not None and not 256 <= args.history < 2 ** 64:
        parser.error("--history requires a uint64 of at least 256")
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(180)
    repo = args.geth.resolve()
    with binaries(repo) as built:
        print(json.dumps(run(args.client.resolve(), repo, *built, older_first=args.older_first,
                             snap=args.snap, restart=args.restart, connections=args.connections,
                             history=args.history), indent=2))
