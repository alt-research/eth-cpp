"""Measure successful sibling traces and step budget rejection over loopback HTTP."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from bogota_tracing import install
from engine import start
from inclusion import attrs, genesis


def sample(binary, reject):
    sender, target = ("0x" + "00" * 18 + suffix for suffix in ("1000", "2000"))
    state = genesis()
    code = "0x5b5f56" if reject else "0x" + "60116022905050" * 1000 + "00"
    state["alloc"][sender] = {"balance": hex(10_000_000), "code": "0x60035f5faa"}
    state["alloc"][target] = {"balance": "0x0", "code": code}
    verify = dict(mode="0x1", flags="0x3", executionGas=hex(1000),
                  stateGas=hex(1000), value="0x0", data="0x")
    action = dict(verify, mode="0x2", flags="0x0", target=target,
                  executionGas=hex(220000), stateGas=hex(97920))
    tx = {"type": "0x6", "from": sender, "frames": [verify, action, action]}
    with tempfile.TemporaryDirectory() as root, start(Path(root), binary, state, keep_alive=True) as rpc:
        install(rpc, rpc("eth_getBlockByNumber", "latest", False)["hash"], attrs(1, []))
        start_ns = perf_counter_ns()
        result = rpc("trace_call", tx, ["vmTrace"], error=-32000 if reject else None)
        duration = (perf_counter_ns() - start_ns) / 1e6
        if reject:
            assert result["message"] == "vmTrace exceeds step budget", result
        else:
            _, left, right = result["vmTrace"]["ops"]
            for row, access in ((left, 3000), (right, 100)):
                steps = row["sub"]["ops"]
                assert len(steps) == 5001 and steps[-1]["op"] == "STOP"
                assert steps[0]["ex"]["used"] == 220000 - access - 3
                assert all(op["ex"]["push"] == ["0x22", "0x11"] for op in steps[2::5])
        digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
        return duration, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--pairs", type=int, default=12)
    args = parser.parse_args()
    if not __debug__ or args.pairs < 2 or args.pairs % 2:
        parser.error("enable assertions and specify an even number of pairs >= 2")
    os.environ["ETHCPP_NATIVE_BOGOTA"] = "1"
    clients = [path.resolve(strict=True) for path in (args.previous, args.candidate)]
    result = dict(binarySHA256=[hashlib.sha256(c.read_bytes()).hexdigest() for c in clients])
    for name, reject in (("siblings", False), ("stepBudget", True)):
        trials, digests = [], set()
        for trial in range(-1, args.pairs):
            times = [None, None]
            for index in ((0, 1) if trial % 2 == 0 else (1, 0)):
                times[index], digest = sample(clients[index], reject)
                digests.add(digest)
                assert len(digests) == 1, "different RPC results"
            if trial >= 0:
                trials.append(times)
        result[name] = dict(milliseconds=trials, responseSHA256=digests.pop(),
                            pairedSpeedup=median(old / new for old, new in trials))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
