#!/usr/bin/env python3
"""Compare two local clients on repeated traces of a signed, mixed Bogota block."""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from bogota_tracing import install_mixed_frames
from engine import start
from inclusion import genesis


def sample(client, options, requests):
    with tempfile.TemporaryDirectory() as folder, start(
            Path(folder), client, genesis(), extra=["--testing"], keep_alive=True) as rpc:
        block = install_mixed_frames(rpc)
        ids = block["transactions"]

        def trace():
            return rpc("debug_traceBlockByHash", block["hash"], options)

        expected = trace()
        if [r["txHash"] for r in expected] != ids:
            raise ValueError("unexpected transaction order")
        begin = time.perf_counter()
        for _ in range(requests):
            if trace() != expected:
                raise ValueError("inconsistent trace")
        return time.perf_counter() - begin, expected


def digest(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--requests", type=int, default=512)
    parser.add_argument("--pairs", type=int, default=7)
    args = parser.parse_args()
    if min(args.pairs, args.requests) < 1:
        parser.error("expected positive sample and request counts")
    clients = {"previous": args.previous.resolve(), "candidate": args.candidate.resolve()}
    hashes = {k: digest(v.read_bytes()) for k, v in clients.items()}
    results = {}
    for name, options in (("callTracer", {"tracer": "callTracer"}), ("structLogger", {})):
        times = {key: [] for key in clients}
        reference = None
        for i in range(-1, args.pairs):
            for key in reversed(clients) if i % 2 else clients:
                elapsed, rows = sample(clients[key], options, args.requests)
                if reference is None:
                    reference = rows
                elif rows != reference:
                    raise ValueError(f"{name} result mismatch for {key} at pair {i}")
                if i >= 0:
                    times[key].append(elapsed)
        results[name] = dict(seconds=times, medianSeconds={k: median(v) for k, v in times.items()},
                             resultSHA256=digest(json.dumps(reference, sort_keys=True).encode()))
    print(json.dumps(dict(requests=args.requests, pairs=args.pairs, binarySHA256=hashes,
                          results=results), indent=2))


if __name__ == "__main__":
    main()
