"""Diagnose the extra field reported by the strict Reth fixture run."""
import json
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[1] / ".cache/refs/reth/crates/rpc/rpc-e2e-tests/testdata/rpc-compat"
cmd = [sys.argv[1], "rpc-fixtures", root / "genesis.json", root / "chain.rlp"]
count = 0
with subprocess.Popen(cmd, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
    def rpc(req):
        print(json.dumps(req), file=proc.stdin, flush=True)
        return json.loads(proc.stdout.readline())

    fcu = rpc(json.loads((root / "headfcu.json").read_text()))
    if fcu["result"]["payloadStatus"]["status"] != "VALID":
        raise ValueError("fixture head was rejected")
    for path in sorted((root / "eth_getLogs").glob("*.io")):
        calls = [json.loads(line[3:]) for line in path.read_text().splitlines()
                 if line.startswith((">> ", "<< "))]
        if len(calls) != 2:
            raise ValueError(path)
        request, expected = calls
        response = rpc(request)
        n = len(response["result"])
        for row in response["result"]:
            block = rpc(dict(jsonrpc="2.0", id=1, method="eth_getBlockByNumber",
                             params=[row["blockNumber"], False]))["result"]
            if row.pop("blockTimestamp") != block["timestamp"] or row["blockHash"] != block["hash"]:
                raise ValueError(f"{path.name}: inconsistent block reference")
        if response != expected:
            raise ValueError(f"{path.name}: differences beyond blockTimestamp")
        count += n
        print(path.name, n, "log timestamps verified")
    proc.stdin.close()
    if proc.wait() or not count:
        sys.exit("incomplete fixture check")
