#!/usr/bin/env python3
"""Compare two eth-cpp builds over persistent HTTP/1.1 on Linux.

Run from the repository root. Each series uses two untimed warm-up calls
followed by checked responses on the same connection. Results are JSONL.
"""
from contextlib import ExitStack, closing, contextmanager
import argparse
import ctypes
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path
import platform
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

if sys.platform != "linux":
    raise SystemExit("Run on an authorized Linux VM")
sys.path.insert(0, str(Path.cwd() / "tests"))
from engine import LOG_CALLS, LOG_CONTRACT, enc, extended_genesis, start
from prune import head, proposal, submit


def fixture(root, binary, events):
    spec = extended_genesis()
    spec["alloc"][LOG_CONTRACT]["code"] = "0x" + "3360006000a1" * events
    with start(root, binary, spec, keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        ids = [rpc("eth_sendRawTransaction", raw) for _, raw in LOG_CALLS]
        block = submit(rpc, proposal(rpc, parent, 1, amount=0))
        head(rpc, block)
        receipts = [rpc("eth_getTransactionReceipt", tx) for tx in ids]
        if any(r["blockHash"] != block or len(r["logs"]) != events for r in receipts):
            raise RuntimeError("unexpected fixture receipts")
        receipts.sort(key=lambda row: int(row["transactionIndex"], 16))
        logs = [log for row in receipts for log in row["logs"]]
        return block, [("eth_chainId", [], hex(spec["config"]["chainId"])),
                       ("eth_getLogs", [dict(fromBlock="0x1", toBlock="latest")], logs),
                       ("eth_getBlockReceipts", [block], receipts)]


@contextmanager
def serve(path, binary, cpu):
    # Inherit affinity before creating server threads. Restore the driver pin.
    previous = os.sched_getaffinity(0)
    os.sched_setaffinity(0, {cpu})
    try:
        proc = subprocess.Popen([binary, "serve", "--data", path, "--genesis", path / "test-genesis.json",
                                 "--port", "0", "--rpc-port", "auto"], stdout=subprocess.PIPE, text=True)
    finally:
        os.sched_setaffinity(0, previous)
    try:
        ports = {}
        for mode, prefix in (("engine", "listening"), ("public", "rpc listening")):
            line = proc.stdout.readline()
            if not line.startswith(prefix + " 127.0.0.1:"):
                raise RuntimeError(line)
            ports[mode] = int(line.rsplit(":", 1)[1])
        clock = ctypes.c_int()
        if ctypes.CDLL(None).clock_getcpuclockid(proc.pid, ctypes.byref(clock)):
            raise RuntimeError("process CPU clock unavailable")
        yield ports, bytes.fromhex((path / "jwt.hex").read_text()[2:]), clock.value
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise


def measure(node, mode, query, args):
    ports, key, clock = node
    method, params, expected = query
    body = json.dumps(dict(id=1, jsonrpc="2.0", method=method, params=params)).encode()
    headers = {"Content-Type": "application/json"}
    if mode == "engine":
        jwt = enc(b'{"alg":"HS256","typ":"JWT"}') + b"." + enc(json.dumps({"iat": int(time.time())}).encode())
        headers["Authorization"] = "Bearer " + (jwt + b"." + enc(hmac.digest(key, jwt, "sha256"))).decode()
    full, tail = [], []
    with closing(http.client.HTTPConnection("127.0.0.1", ports[mode], timeout=5)) as conn:
        conn.connect()
        sock = conn.sock
        for i in range(-2, args.repeat):
            if conn.sock is not sock:
                raise RuntimeError("connection closed during series, reduce --repeat")
            if args.delayed_ack:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 0)
            if i == 0:
                cpu = time.clock_gettime_ns(clock)
            begin = time.perf_counter_ns()
            conn.request("POST", "/", body, headers)
            response = conn.getresponse()
            ready = time.perf_counter_ns()
            data = response.read()
            end = time.perf_counter_ns()
            if response.status != 200 or json.loads(data) != dict(id=1, jsonrpc="2.0", result=expected):
                raise RuntimeError(f"{mode} {method} response mismatch ({response.status})")
            if i >= 0:
                full.append((end - begin) / 1e6)
                tail.append((end - ready) / 1e6)
        cpu = (time.clock_gettime_ns(clock) - cpu) / 1e3 / args.repeat
    return dict(ms=full, body_ms=tail, server_cpu_us_per_request=cpu, bytes=len(data))


def summarize(rows):
    ms = [v for row in rows for v in row["ms"]]
    tail = [v for row in rows for v in row["body_ms"]]
    means = [statistics.mean(row["ms"]) for row in rows]
    return dict(bytes=rows[0]["bytes"], n=len(ms), median_ms=statistics.median(ms),
                p95_ms=sorted(ms)[math.ceil(.95 * len(ms)) - 1], mean_ms=statistics.mean(ms),
                round_mean_sd_ms=statistics.stdev(means), body_median_ms=statistics.median(tail),
                body_ge20ms=sum(x >= 20 for x in tail),
                server_cpu_us=statistics.mean(r["server_cpu_us_per_request"] for r in rows), rows=rows)


def run(root, args):
    os.sched_setaffinity(0, {args.driver_cpu})
    builds = {"A": args.previous.resolve(), "B": args.candidate.resolve()}
    seed = root / "seed"
    seed.mkdir()
    block, queries = fixture(seed, builds["A"], args.events)
    print(json.dumps(dict(kernel=platform.release(), block=block, args=vars(args),
                          sha256={k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in builds.items()}),
                     default=str), flush=True)
    with ExitStack() as stack:
        nodes = {}
        for name, binary in builds.items():
            path = root / name
            path.mkdir()
            (path / "test-genesis.json").write_bytes((seed / "test-genesis.json").read_bytes())
            with closing(sqlite3.connect(seed / "chain.sqlite")) as src, closing(sqlite3.connect(path / "chain.sqlite")) as dst:
                src.backup(dst)
            nodes[name] = stack.enter_context(serve(path, binary, args.server_cpu))
        for mode in ("public", "engine"):
            for query in queries:
                samples = {name: [] for name in builds}
                for rnd in range(args.rounds):
                    for name in ("AB" if rnd % 2 == 0 else "BA"):
                        samples[name].append(measure(nodes[name], mode, query, args))
                print(json.dumps(dict(mode=mode, method=query[0], A=summarize(samples["A"]),
                                      B=summarize(samples["B"]))), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--server-cpu", type=int, required=True)
    parser.add_argument("--driver-cpu", type=int, required=True)
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--repeat", type=int, default=8)
    parser.add_argument("--events", type=int, default=44,
                        help="LOG1 events in each of the two signed transactions")
    parser.add_argument("--delayed-ack", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.events <= 48:
        parser.error("use 1 to 48 events per transaction")
    if args.rounds < 2 or args.rounds % 2 or args.repeat < 1:
        parser.error("use even rounds >= 2 and a positive repeat")
    cpus = {args.server_cpu, args.driver_cpu}
    if len(cpus) != 2 or not cpus.issubset(os.sched_getaffinity(0)):
        parser.error("choose two different available CPUs")
    with tempfile.TemporaryDirectory() as directory:
        run(Path(directory), args)
