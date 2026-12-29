#!/usr/bin/env python3
"""Replay Nimbus' pinned Parity trace RPC suite against a local C++ client."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import tempfile

from besu_engine import rpc
from besu_tests import diff
from upstream_vectors import read_blob, reference_pins

BASE = "tests/trace_compat"


def cases(repo, revision):
    paths = subprocess.check_output(
        ["git", "-C", repo, "ls-tree", "-r", "--name-only", revision, "--", BASE],
        text=True, env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL=""))
    for path in paths.splitlines():
        if path.endswith(".io"):
            lines = [s for s in read_blob(repo, revision, path).splitlines()
                     if s.startswith((">> ", "<< "))]
            if len(lines) != 2 or not lines[0].startswith(">> ") or not lines[1].startswith("<< "):
                raise ValueError(f"unexpected request/response framing in {path}")
            yield path, json.loads(lines[0][3:]), json.loads(lines[1][3:])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--nimbus", type=Path, default=Path(".cache/refs/nimbus-eth1"))
    args = parser.parse_args()
    revision = reference_pins()["status-im/nimbus-eth1"]
    print("Nimbus", revision)
    rows = list(cases(args.nimbus, revision))
    if not rows:
        raise ValueError("missing trace RPC cases")
    passed, total = Counter(), Counter()
    with tempfile.TemporaryDirectory() as temp:
        for name in ("genesis.json", "chain.rlp"):
            (Path(temp) / name).write_bytes(read_blob(args.nimbus, revision, f"{BASE}/{name}",
                                                     text=False))
        head = json.loads(read_blob(args.nimbus, revision, f"{BASE}/headfcu.json"))
        with subprocess.Popen([args.client.resolve(), "rpc-fixtures", "genesis.json", "chain.rlp"],
                              cwd=temp, text=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as proc:
            latest = rpc(proc, dict(jsonrpc="2.0", id=1, method="eth_getBlockByNumber",
                                    params=["latest", False]))
            if latest["result"]["hash"] != head["params"][0]["headBlockHash"]:
                raise ValueError("client did not import the pinned chain tip")
            for path, request, expected in rows:
                actual = rpc(proc, request)
                method = request["method"]
                total[method] += 1
                # JSON object order is irrelevant. Preserve array order, fields,
                # number types, nulls, error messages and exact hex representation.
                if json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True):
                    passed[method] += 1
                else:
                    print(path, diff(actual, expected) or "JSON types differ")
        if proc.returncode:
            raise RuntimeError(f"client exited with status {proc.returncode}")
    for method in sorted(total):
        print(f"{method} {passed[method]}/{total[method]}")
    print(f"Total {sum(passed.values())}/{len(rows)}")
    return int(passed != total)


if __name__ == "__main__":
    raise SystemExit(main())
