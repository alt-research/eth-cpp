#!/usr/bin/env python3
"""Replay Besu RPC fixtures on the C++ node with strict response comparisons."""
import argparse
import collections
import json
from pathlib import Path
import subprocess
import sys
import tempfile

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
    parser.add_argument("--suite", choices=["debug-geth", "eth/simulateV1", "testing_buildBlockV1"],
                        default="debug-geth")
    args = parser.parse_args()
    base = args.besu / "ethereum/api/src/test/resources/org/hyperledger/besu/ethereum/api/jsonrpc" / args.suite
    chain = base / "chain-data"
    results = collections.defaultdict(collections.Counter)
    folder = base if args.suite == "testing_buildBlockV1" else base / "specs"
    paths = sorted(p for p in folder.rglob("*.json") if chain not in p.parents)
    if not paths:
        raise ValueError("missing Besu debug fixtures")
    with tempfile.TemporaryDirectory() as directory:
        genesis = json.loads((chain / "genesis.json").read_bytes())
        cfg = genesis["config"]
        # Besu's case-insensitive chainID spelling. Its Amsterdam-from-genesis
        # configuration also implies the prerequisite Osaka activation.
        if "chainID" in cfg:
            cfg["chainId"] = cfg.pop("chainID")
        if cfg.get("amsterdamTime") == 0:
            cfg.setdefault("osakaTime", 0)
        if args.suite == "testing_buildBlockV1":
            # TestingBuildBlockJsonRpcHttpBySpecTest uses a canned Amsterdam
            # history from before EIP-7843. Retain and verify its original
            # headers. Only new payloads carry a slot number.
            cfg["testPreSlotHeaders"] = True
        config = Path(directory) / "genesis.json"
        config.write_text(json.dumps(genesis))
        command = [args.client.resolve(), "rpc-fixtures", config, chain / "blocks.bin"]
        return compare(command, folder, paths, results, args.suite)


def compare(command, folder, paths, results, suite):
    with subprocess.Popen(command, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        if suite == "testing_buildBlockV1":
            # The upstream Java mock inserts a signed EIP-1559 transfer. The
            # same wire bytes are a public request input in this suite.
            source = json.loads((folder / "06_with_transaction.json").read_text())
            [tx] = source["request"]["params"][2]
            seed = dict(jsonrpc="2.0", id=0, method="eth_sendRawTransaction", params=[tx])
            print(json.dumps(seed), file=proc.stdin, flush=True)
            line = proc.stdout.readline()
            if not line or "result" not in json.loads(line):
                raise RuntimeError(f"mock transaction refused: {line}")
        for path in paths:
            spec = json.loads(path.read_text())
            request = spec["request"]
            proc.stdin.write(json.dumps(request)+"\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                sys.exit(f"{suite}: fixture driver stopped before {path.name}")
            actual = json.loads(line)
            name = path.relative_to(folder)
            mismatch = diff(actual, spec["response"])
            if mismatch:
                print(name, mismatch, file=sys.stderr)
            results[name.parts[0] if len(name.parts) > 1 else suite]["failed" if mismatch else "passed"] += 1
        proc.stdin.close()
        if proc.wait():
            raise RuntimeError("fixture driver failed")
    print(json.dumps(results,indent=2))
    return int(any(row["failed"] for row in results.values()))

if __name__ == "__main__":
    sys.exit(main())
