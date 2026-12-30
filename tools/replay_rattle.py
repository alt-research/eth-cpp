#!/usr/bin/env python3
"""Replay a mainnet range backwards from an independently pinned block hash."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile


LIMIT = 128 << 20
HASH = r"0x[0-9a-f]{64}"


def request(port, method, params):
    # Use the node's user listener. Never send credentials or follow redirects.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=45)
    try:
        body = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params))
        conn.request("POST", "/", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"{method}: HTTP {response.status}")
        raw = response.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError(f"{method}: response too large")
        reply = json.loads(raw)
        if (reply.get("jsonrpc") != "2.0" or reply.get("id") != 1 or
                reply.get("result") is None or "error" in reply):
            raise ValueError(f"{method}: {str(reply.get('error', 'no result'))[:200]}")
        return reply["result"]
    finally:
        conn.close()


def parent_hash(block):
    """Read the parent from the same raw RLP block that C++ hashes and executes."""
    if not isinstance(block, str) or not block.startswith("0x"):
        raise ValueError("missing raw block")
    raw = bytes.fromhex(block[2:])
    # A mainnet block and its header both exceed the short-list limit.
    start, end = 0, len(raw)
    for outer in (True, False):
        if start >= end or raw[start] < 0xf8:
            raise ValueError("missing RLP block or header list")
        pos = start + 1 + raw[start] - 0xf7
        if pos >= end or raw[start + 1] == 0:
            raise ValueError("invalid RLP length")
        size = int.from_bytes(raw[start + 1:pos], "big")
        if size <= 55 or pos + size > end or (outer and pos + size != end):
            raise ValueError("invalid RLP list extent")
        start, end = pos, pos + size
    if raw[start] != 0xa0:
        raise ValueError("invalid parent hash")
    return "0x" + raw[start + 1:start + 33].hex()


def check(args, path, number, expected):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > LIMIT:
        raise ValueError(f"invalid or oversized witness {path}")
    gas = None
    for client in (args.client, getattr(args, "compare_client", None)):
        if client is None:
            continue
        result = subprocess.run([client, "replay", "--network", "mainnet", "--jobs",
                                 str(args.jobs), path], check=True, text=True,
                                stdout=subprocess.PIPE, timeout=180)
        after = path.lstat()
        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError(f"witness changed during replay: {path}")
        match = re.fullmatch(rf"{number} {expected} is valid, with ([0-9]+) gas\n?", result.stdout)
        if not match:
            raise ValueError(f"{client} did not match pinned block {number} {expected}")
        if gas is not None and gas != int(match[1]):
            raise ValueError(f"clients disagree on gas at {number}: {gas} vs {match[1]}")
        gas = int(match[1])
    with path.open("rb") as stream:
        contents = stream.read(before.st_size + 1)
        after = os.fstat(stream.fileno())
    if (not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns
            or len(contents) != before.st_size):
        raise ValueError(f"witness changed during replay: {path}")
    return dict(number=number, hash=expected, gas=gas,
                parentHash=parent_hash(json.loads(contents)["block"]),
                witnessFileSHA256=hashlib.sha256(contents).hexdigest())


def replay(args):
    expected = args.end_hash
    connected = False
    for number in range(args.end, args.end - args.count, -1):
        path = args.cache / f"{number}.json"
        if path.is_symlink():
            raise ValueError(f"refusing symlink {path}")
        if path.exists() or args.offline:
            if not path.is_file():
                raise ValueError(f"missing witness {path}")
            row = check(args, path, number, expected)
        else:
            if not connected:
                if request(args.port, "eth_chainId", []) != "0x1":
                    raise ValueError("expected Ethereum mainnet")
                connected = True
            if shutil.disk_usage(args.cache).free < (args.min_free_gib << 30) + LIMIT:
                raise OSError("witness cache would cross the free space reserve")
            # Exact hash lookups prevent a fork choice change between the two calls
            # from silently changing which block is being checked.
            block = request(args.port, "debug_getRawBlock", [expected])
            witness = request(args.port, "debug_executionWitness", [expected])
            data = json.dumps(dict(block=block, witness=witness), separators=(",", ":")).encode()
            if len(data) > LIMIT:
                raise ValueError("witness file too large")
            # An unverified input must never be mistaken for a cache hit.
            with tempfile.NamedTemporaryFile(dir=args.cache, prefix=f"pending-{number}-",
                                             suffix=".json", delete=False) as tmp:
                candidate = Path(tmp.name)
                tmp.write(data)
            try:
                row = check(args, candidate, number, expected)
                if not getattr(args, "stream", False):
                    os.link(candidate, path)  # Publish once, never replace a racing writer.
            except BaseException:
                print(f"Retained witness at {candidate}", file=sys.stderr)
                raise
            candidate.unlink()
        print(json.dumps(row), flush=True)
        expected = row["parentHash"]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--compare-client", type=Path, help="require a second client to agree on every block")
    p.add_argument("--stream", action="store_true",
                   help="with --port, discard only fresh witnesses after successful replay")
    p.add_argument("--cache", type=Path, required=True, help="directory of NUMBER.json witnesses")
    p.add_argument("--end", type=int, required=True, help="height of the newest block")
    p.add_argument("--end-hash", required=True, help="independently trusted canonical hash at --end")
    p.add_argument("--count", type=int, default=1, help="number of blocks, including --end")
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--min-free-gib", type=int, default=20)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--port", type=int, help="eth-rattle user RPC port on 127.0.0.1")
    mode.add_argument("--offline", action="store_true", help="use cached files only")
    args = p.parse_args()
    if not 1 <= args.count <= args.end or not re.fullmatch(HASH, args.end_hash):
        p.error("expected a positive range and a lowercase 32-byte --end-hash")
    if args.port is not None and not 1 <= args.port <= 65535:
        p.error("invalid port")
    if args.stream and args.offline:
        p.error("--stream requires --port")
    if not 1 <= args.jobs <= 64 or args.min_free_gib < 0:
        p.error("jobs must be 1..64 and min-free-gib nonnegative")
    args.client = args.client.resolve(strict=True)
    if args.compare_client:
        args.compare_client = args.compare_client.resolve(strict=True)
        if args.client.samefile(args.compare_client):
            p.error("--compare-client must be a different binary")
    if args.cache.is_symlink():
        p.error("refusing symlink as witness cache")
    if not args.offline:
        args.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    replay(args)


if __name__ == "__main__":
    main()
