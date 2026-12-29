#!/usr/bin/env python3
"""Run Hive GraphQL requests in the original order, including the pending transaction checks."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from besu_tests import diff


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--hive", type=Path, default=Path(".cache/refs/hive"))
    args = p.parse_args()
    root = Path(__file__).resolve().parents[1]
    rev = dict(line.split() for line in (root / "references.lock").read_text().splitlines()
               if line and not line.startswith("#"))["ethereum/hive"]
    path = "simulators/ethereum/graphql"
    cmd = ["git", "-C", str(args.hive)]
    if subprocess.check_output([*cmd, "rev-parse", "HEAD"], text=True).strip() != rev:
        p.error("wrong Hive revision")
    if subprocess.check_output([*cmd, "status", "--porcelain", "--", path]):
        p.error("modified Hive GraphQL inputs")
    suite = args.hive / path
    files = sorted((suite / "testcases").glob("*.json"))
    if len(files) != 51:
        p.error("expected all 51 pinned cases")
    command = [args.client.resolve(), "rpc-fixtures", suite / "init/testGenesis.json",
               suite / "init/testBlockchain.blocks"]
    failed = {}
    with subprocess.Popen(command, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for f in files:
            test = json.loads(f.read_bytes())
            print(json.dumps({"query": test["request"]}), file=proc.stdin, flush=True)
            reply = json.loads(proc.stdout.readline())
            status, body = reply["status"], reply["body"]
            # Hive checks error status only, and accepts any listed success response.
            if status != test["statusCode"]:
                failed[f.name] = f"HTTP {status} expected {test['statusCode']}: {str(body)[:140]}"
            elif status == 200 and body not in test["responses"]:
                failed[f.name] = diff(body, test["responses"][0])
        proc.stdin.close()
        if proc.wait(timeout=10):
            raise RuntimeError("client failed")
    print(json.dumps(dict(hive=rev, passed=len(files) - len(failed), failed=len(failed),
                          differences=failed), indent=2))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
