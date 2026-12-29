#!/usr/bin/env python3
"""Sync full history across two complementary Geth ETH peers on loopback."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import select
import subprocess
import time
from urllib.parse import urlsplit

from geth_chain import SOURCE, check, check_state
from geth_snap import ROOT, LAST, binaries, recorder, recording
from upstream_vectors import read_blob
from engine import fc, start
from peers import data, encode, group, integer, take
from snap import code_rows

# An unaligned split exercises partial batches on both sides of the handoff.
FLOOR = 307


def wire(path, blocks, payloads, low, high):
    frames = [(c, bytes.fromhex(raw)) for c, raw in map(json.loads, path.read_text().splitlines())]
    check("negotiation", [c for c, _ in frames[:2]], [254, 0])
    _, status, _ = take(frames[1][1])
    for _ in range(4):
        _, _, status = take(status)
    expected = integer(low) + integer(high) + encode(data(payloads[high]["blockHash"]))
    check("advertised range", status, expected)
    numbers = {encode(data(b["blockHash"])): i for i, b in enumerate(payloads)}
    cursor = max(low, 1)
    header_requests = 0
    missing_headers = []
    header = pending = None
    batches = []
    for code, raw in frames[2:]:
        if code == 17:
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
                  list(range(cursor, min(cursor + len(ids), high + 1))))
            pending = token, len(ids)
        elif code == 6:
            token, rows = code_rows(raw)
            if not pending or pending[0] != token or not 0 < len(rows) <= pending[1]:
                raise ValueError("unexpected or empty body reply")
            for row in rows:
                _, block, _ = take(data(blocks[cursor - 1]["Block"]))
                _, _, body = take(block)
                check(f"body {cursor}", row, group(body))
                cursor += 1
            batches.append(len(rows))
            pending = None
        else:
            raise ValueError(f"unexpected message {code}")
    check("last full block", cursor - 1, high)
    check("outstanding request", (header, pending), (None, None))
    return dict(eth=frames[0][1][0], first=low, last=high, headerRequests=header_requests,
                missingHeaders=missing_headers, bodyReplies=batches)


def run(client, repo, root, pin, helper, geth, env, *, older_first=False):
    def load(name):
        return read_blob(repo, pin, SOURCE + "/" + name, text=False)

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
        flags = ["--gossip", "--connections", "2", "--transport", recorder(root, helper, True),
                 "--peers", peers]
        with start(folder, client, genesis, flags, keep_alive=True) as call:
            deadline = time.monotonic() + 45
            while call("net_peerCount") != "0x2":
                if time.monotonic() > deadline:
                    raise RuntimeError("missing Geth peer")
                time.sleep(0.05)
            result = call("engine_forkchoiceUpdatedV4", fc(payloads[LAST]["blockHash"]), None)
            check("fork choice", result["payloadStatus"]["status"], "SYNCING")
            while call("eth_blockNumber") != hex(LAST):
                if time.monotonic() > deadline:
                    raise RuntimeError("full sync timed out")
                time.sleep(0.05)
        for proc in processes:
            proc.stdin.close()
            check("provider exit", proc.wait(timeout=10), 0)
        sessions = [wire(recording(root, url), reference, payloads, low, high)
                    for url, (low, high) in zip(urls, providers)]

    with start(folder, client, genesis, keep_alive=True) as call:
        check("state floor", call("eth_capabilities")["state"]["oldestBlock"], "0x0")
        for n, row in enumerate(reference, 1):
            check(f"imported block {n}", call("debug_getRawBlock", hex(n)), row["Block"])
            if row["BAL"] != "0x":
                check(f"executed BAL {n}", call("debug_getRawBlockAccessList", hex(n)), row["BAL"])
        counts = check_state(call, state)
        head = call("eth_getBlockByNumber", "latest", False)
        check("head", head["hash"], payloads[LAST]["blockHash"])
        check("state root", head["stateRoot"], "0x" + state["root"])
    return dict(geth=pin, head=head["hash"], stateRoot=head["stateRoot"], blocks=len(reference),
                sessions=sessions, **counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    parser.add_argument("--older-first", action="store_true", help="try the shorter chain for the tip first")
    args = parser.parse_args()
    repo = args.geth.resolve()
    with binaries(repo) as built:
        print(json.dumps(run(args.client.resolve(), repo, *built, older_first=args.older_first), indent=2))
