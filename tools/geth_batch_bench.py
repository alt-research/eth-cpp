#!/usr/bin/env python3
"""Compare warm mixed JSON-RPC batches with the pinned Geth test chain."""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import tempfile
import time

from geth_rpc_bench import callenv_boundary, check, encode, run, validate

WIDTHS = (1, 4, 8, 16, 32)
REPEAT = 32


def equal(value, wanted):
    actual = encode(value)
    if actual == wanted:
        return True
    # Distinguish booleans from numbers while allowing equal numeric spellings.
    from decimal import Decimal
    def number(text):
        return (Decimal(text),)
    return json.loads(actual, parse_int=number, parse_float=number) == json.loads(
        wanted, parse_int=number, parse_float=number)


def verify(raw, expected, batch):
    """Validate returned IDs independently of the server's response order."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj

    # JSON has one numeric type. The fee history ratios may use 0 or 0.0.
    replies = json.loads(raw, object_pairs_hook=unique)
    if not batch:
        replies = [replies]
    if not isinstance(replies, list) or len(replies) != len(expected):
        raise ValueError("invalid response count")
    remaining = expected.copy()
    for reply in replies:
        if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0" or "error" in reply:
            raise ValueError(f"RPC failure: {str(reply)[:200]}")
        key = reply.get("id")
        if type(key) is not int or key not in remaining:
            raise ValueError(f"invalid or repeated response ID {key}")
        wanted = remaining.pop(key)
        if "result" not in reply or not equal(reply["result"], wanted):
            raise ValueError(f"incorrect result for ID {key}")
    if remaining:
        raise ValueError("missing responses")


def exchange(api, body, expected, batch, warm=False):
    conn = api.conn
    previous = conn.sock
    start = time.perf_counter_ns()
    conn.request("POST", "/", body, api.headers)
    response = conn.getresponse()
    data = response.read()
    elapsed = time.perf_counter_ns() - start
    check("HTTP status", response.status, 200)
    if not warm and (previous is None or conn.sock is not previous):
        raise ValueError("timed request reconnected")
    verify(data, expected, batch)
    return elapsed


def stream(plans, expected, rnd):
    # Every width gets the same ordered requests, IDs and exact expected values.
    out = []
    for offset in range(rnd * REPEAT, (rnd + 1) * REPEAT):
        for variants in plans.values():
            body = variants[offset % len(variants)]
            msg = json.loads(body)
            msg["id"] = len(out) + 1
            out.append((encode(msg), msg["id"], expected[body]))
    return out


def measure(args, nodes, plans):
    # The post-import pause is longer than C++'s idle keep-alive timeout.
    for api in nodes.values():
        api.conn.close()
    expected, excluded = validate(nodes, plans)
    boundary = callenv_boundary(nodes, plans, expected)
    expected = {body: encode(result) for body, result in expected.items()}
    digest = hashlib.sha256()
    for body in sorted(expected):
        digest.update(body + b"\n" + expected[body] + b"\n")
    primer = plans["eth_chainId"][0]
    rounds = []
    names = list(nodes)
    for rnd in range(args.rounds):
        requests = stream(plans, expected, rnd)
        workloads = {}
        for width in WIDTHS[rnd % len(WIDTHS):] + WIDTHS[:rnd % len(WIDTHS)]:
            elapsed = dict.fromkeys(names, 0)
            for i in range(0, len(requests), width):
                group = requests[i:i + width]
                chunks = [r[0] for r in group]
                body = chunks[0] if width == 1 else b"[" + b",".join(chunks) + b"]"
                by_id = {key: result for _, key, result in group}
                index = i // width
                order = names[::1 if (rnd + index) % 2 == 0 else -1]
                if index % 64 == 0:
                    for name in order:
                        api = nodes[name]
                        api.conn.close()
                        exchange(api, primer, {1: expected[primer]}, False, warm=True)
                for name in order:
                    elapsed[name] += exchange(nodes[name], body, by_id, width > 1)
            workloads[str(width)] = elapsed
        rounds.append(dict(first=names[rnd % 2],
                           request_sha256=hashlib.sha256(b"\n".join(r[0] for r in requests)).hexdigest(),
                           ns=workloads))
    return dict(client_order=names, expected_sha256=digest.hexdigest(), excluded=excluded,
                callenv_boundary=boundary, variants={k: len(v) for k, v in plans.items()},
                distinct_requests=len(expected), calls_per_width=len(requests), rounds=rounds)


def summarize(runs):
    first = runs[0]
    for i, report in enumerate(runs):
        check("startup order", report["client_order"], ["cpp", "geth"][::1 if i % 2 == 0 else -1])
        for key in ("head", "state_root", "geth", "clients", "variants", "expected_sha256",
                    "callenv_boundary", "excluded", "calls_per_width", "distinct_requests"):
            check(key, report[key], first[key])
        check("request digests", [r["request_sha256"] for r in report["rounds"]],
              [r["request_sha256"] for r in first["rounds"]])
    results = {}
    count = first["calls_per_width"]
    for width in WIDTHS:
        samples = [row["ns"][str(width)] for r in runs for row in r["rounds"]]
        times = {name: median(s[name] for s in samples) / count / 1000 for name in ("cpp", "geth")}
        ratios = [s["geth"] / s["cpp"] for s in samples]
        results[str(width)] = dict(median_us_per_call=times, paired_geth_over_cpp=median(ratios),
                                   cpp_wins=sum(x > 1 for x in ratios), pairs=len(samples),
                                   calls_per_client=count * len(samples),
                                   posts_per_client=count // width * len(samples))
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("cpp", type=Path)
    p.add_argument("geth", type=Path)
    p.add_argument("--source", type=Path, default=Path(".cache/refs/go-ethereum"))
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--starts", type=int, default=2)
    p.add_argument("--geth-cache", type=int, help="Geth cache in MB, omitted for default")
    args = p.parse_args()
    if min(args.rounds, args.starts) < 1 or (args.geth_cache is not None and args.geth_cache < 1):
        p.error("counts and cache must be positive")
    runs = []
    for i in range(args.starts):
        args.geth_first = bool(i % 2)
        with tempfile.TemporaryDirectory() as tmp:
            runs.append(run(args, Path(tmp), measure))
    print(json.dumps(dict(summary=summarize(runs), runs=runs), indent=2))


if __name__ == "__main__":
    main()
