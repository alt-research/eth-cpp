#!/usr/bin/env python3
"""Replay Besu's debug RPC tests without modifying the chain or responses."""
import argparse
import collections
import json
from pathlib import Path
import subprocess
import sys

def diff(a, b, path=""):
    if a == b:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            nxt = path + "." + key
            if key not in a:
                return nxt + " missing"
            if key not in b:
                return nxt + " extra"
            if mismatch := diff(a[key], b[key], nxt):
                return mismatch
    if isinstance(a, list) and isinstance(b, list):
        for i, (x, y) in enumerate(zip(a, b)):
            if mismatch := diff(x, y, f"{path}[{i}]"):
                return mismatch
        return f"{path} length {len(a)} expected {len(b)}"
    return f"{path} got {str(a)[:76]} expected {str(b)[:76]}"

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--besu", type=Path, default=Path(".cache/refs/besu"))
    args = parser.parse_args()
    base = args.besu / "ethereum/api/src/test/resources/org/hyperledger/besu/ethereum/api/jsonrpc/debug-geth"
    chain = base / "chain-data"
    results = collections.defaultdict(collections.Counter)
    paths = sorted((base / "specs").rglob("*.json"))
    if not paths:
        raise ValueError("missing Besu debug fixtures")
    with subprocess.Popen([args.client.resolve(), "rpc-fixtures", chain / "genesis.json", chain / "blocks.bin"],
                          text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for path in paths:
            spec = json.loads(path.read_text())
            request = spec["request"]
            proc.stdin.write(json.dumps(request)+"\n")
            proc.stdin.flush()
            actual = json.loads(proc.stdout.readline())
            name = path.relative_to(base / "specs")
            mismatch = diff(actual, spec["response"])
            if mismatch:
                print(name, mismatch, file=sys.stderr)
            results[name.parts[0]]["failed" if mismatch else "passed"] += 1
        proc.stdin.close()
        if proc.wait():
            raise RuntimeError("fixture driver failed")
    print(json.dumps(results,indent=2))
    return int(any(row["failed"] for row in results.values()))

if __name__ == "__main__":
    sys.exit(main())
