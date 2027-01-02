#!/usr/bin/env python3
"""Compare first and repeated eth_getLogs scans on identical local chains."""
import argparse
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from engine import LOG_CALLS, LOG_CONTRACT, ZERO, extended_genesis, start
from prune import head, proposal, submit


def populate(folder, client, count):
    with start(folder, client, extended_genesis(), keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        ids = []
        for n in range(1, count + 1):
            if n in (1, count):
                ids.append(rpc("eth_sendRawTransaction", LOG_CALLS[len(ids)][1]))
            parent = submit(rpc, proposal(rpc, parent, n, amount=0))
            head(rpc, parent)
        first, last = [rpc("eth_getTransactionReceipt", tx)["logs"] for tx in ids]
        if len(first) != 2 or len(last) != 2 or last[-1]["blockHash"] != parent:
            raise RuntimeError("unexpected chain contents")
    return parent, {
        "both": (dict(fromBlock="0x1", address=LOG_CONTRACT), first + last),
        "miss": (dict(fromBlock="0x1", topics=[ZERO]), []),
        # At 2048 blocks the two ranges reuse the same slot for genesis and tip.
        "shift": (dict(fromBlock="earliest", toBlock=hex(count - 1)), first),
        "single": (dict(address=LOG_CONTRACT), last),
    }


def run(args, root):
    clients = {"previous": args.previous.resolve(), "candidate": args.candidate.resolve()}
    for name in clients:
        (root / name).mkdir()
    tip, queries = populate(root / "previous", clients["previous"], args.blocks)
    if args.topic_width:
        # Equal counts of concrete and wildcard alternatives. Keep
        # the range at the tip so scan time doesn't dominate parsing.
        misses = [f"0x{i:064x}" for i in range(3, args.topic_width + 2)]
        expected = queries["single"][1]
        if any(len(row["topics"]) != 1 or row["topics"][0] in [ZERO, *misses] for row in expected):
            raise RuntimeError("unexpected log topic")
        queries.update({
            "wildcard_first": (dict(topics=[[None, *misses]]), expected),
            "wildcard_last": (dict(topics=[[*misses, None]]), expected),
            "concrete_miss": (dict(topics=[[*misses, ZERO]]), []),
        })
    # The server can leave recently published blocks in the SQLite WAL.
    database = root / "previous/chain.sqlite"
    with closing(sqlite3.connect(database)) as db:
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise RuntimeError("cannot checkpoint test chain")
    shutil.copyfile(database, root / "candidate/chain.sqlite")
    samples = {name: {k: [] for k in ("first", *queries)} for name in clients}
    for rnd in range(args.rounds):
        with ExitStack() as stack:
            # Start both processes before opening persistent HTTP connections.
            # During a slow startup the first server can expire an idle socket.
            nodes = {
                name: stack.enter_context(start(root / name, client, extended_genesis(), keep_alive=True))
                for name, client in clients.items()
            }
            for rpc in nodes.values():
                if rpc("eth_getBlockByNumber", "latest", False)["hash"] != tip:
                    raise RuntimeError("inconsistent tip")
            for key in ("first", *queries):
                params, expected = queries["both" if key == "first" else key]
                repeat = 1 if key == "first" else args.repeat
                elapsed = dict.fromkeys(clients, 0)
                for i in range(repeat):
                    for name in list(nodes)[::-1 if (rnd + i) % 2 else 1]:
                        begin = time.perf_counter_ns()
                        rows = nodes[name]("eth_getLogs", params)
                        elapsed[name] += time.perf_counter_ns() - begin
                        if rows != expected:
                            raise RuntimeError(f"{name} returned incorrect logs in {key}")
                for name in clients:
                    samples[name][key].append(elapsed[name] / repeat / 1e6)
    return dict(blocks=args.blocks, head=tip, rounds=args.rounds, repeat=args.repeat,
                topic_width=args.topic_width,
                binary_sha256={n: hashlib.sha256(p.read_bytes()).hexdigest() for n, p in clients.items()},
                mean_ms=samples,
                median_ms={n: {k: statistics.median(v) for k, v in times.items()}
                           for n, times in samples.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("previous", type=Path)
    parser.add_argument("--blocks", type=int, default=2048)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--repeat", type=int, default=8)
    parser.add_argument("--topic-width", type=int, default=0,
                        help="include tip filters with 2 to 1024 alternatives per topic")
    args = parser.parse_args()
    if args.topic_width and not 2 <= args.topic_width <= 1024:
        parser.error("use 0 or 2 to 1024 topic alternatives")
    if not 2 <= args.blocks <= 2048 or min(args.rounds, args.repeat) < 1:
        parser.error("use 2 to 2048 blocks and positive rounds and repeats")
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps(run(args, Path(folder)), indent=2))
