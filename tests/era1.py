#!/usr/bin/env python3
"""Offline extraction regression with the pinned Nethermind, Nimbus and Geth checkouts."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import era1
FIRST_ROOT = "5ec1ffb8c3b146f42606c74ced973dc16ec5a107c0345858c343fc94780b4218"


def check(refs, work):
    chain = work / "chain.rlp"
    genesis = work / "genesis.json"
    geth = era1.checkout(refs, "ethereum/go-ethereum")
    nimbus = era1.checkout(refs, "status-im/nimbus-eth1", "tests/replay")
    archives = [refs / "nethermind" / era1.SAMPLE / name for name in era1.ARCHIVES]
    os.environ["GOPROXY"] = "off"
    binary = era1.build(geth, work)
    subprocess.run(["go", "test", "-mod=readonly", f"-overlay={work / 'overlay.json'}",
                    "./cmd/era"], cwd=geth, check=True)

    def run(*args, failure=None):
        options = era1.parse_args(list(map(str, ["--refs", refs, "--chain", chain, *args])))
        try:
            era1.export(options, binary, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as exc:
            if not failure or failure.encode() not in exc.stderr:
                raise ValueError(exc.stderr.decode()) from exc
        else:
            if failure:
                raise ValueError(f"expected {failure}")

    run("--genesis", genesis)
    spec = json.loads(genesis.read_text())
    ttd = spec["config"]["terminalTotalDifficulty"]
    if not isinstance(ttd, str) or int(ttd, 16) != 58750000000000000000000 or len(spec["alloc"]) != 8893:
        raise ValueError("mainnet genesis mismatch")
    if hashlib.sha256(chain.read_bytes()).hexdigest() != (
            "d8c0d80a06b4d9dbb2964d219e3cb454d84c7aa726ba3ceb33acbe1b6c5c7b6b"):
        raise ValueError("mainnet blocks 1-24575 changed")

    complete = chain.read_bytes()
    ere = nimbus / "tests/replay/mainnet-00000-a6860fef.ere"
    run(ere, *archives[1:])
    if chain.read_bytes() != complete:
        raise ValueError("Nimbus ERE and Nethermind Era1 disagree")

    head = "0xa6860fefa339c963e1bb622526cc8dd4344eedd2a9b969e74de5cccc445fbed4"
    run("--end", "1", "--archive-head", f"8191:{head}", ere)
    single = chain.read_bytes()
    assert single and complete.startswith(single)
    run("--end", "1", "--archive-head", f"8190:{head}", ere, failure="trusted checkpoint")
    run("--end", "1", "--archive-head", f"8191:{head[:-1]}5", ere, failure="trusted checkpoint")
    assert chain.read_bytes() == single

    run("--start", "8191", "--end", "8192", *archives[:2])
    pair = chain.read_bytes()
    if hashlib.sha256(pair).hexdigest() != (
            "9a3eadd6986d51371d09ce77f3bce71a4d93d0d5c9ffbd9135893586a2791862"):
        raise ValueError("wrong inclusive range across two archives")

    bad = bytearray(archives[0].read_bytes())
    bad[bad.index(bytes.fromhex(FIRST_ROOT))] ^= 1
    damaged = work / "tampered.era1"
    damaged.write_bytes(bad)
    run(damaged, failure="accumulator mismatch")
    run(archives[0], archives[2], failure="era discontinuity")
    run("--end", "8192", archives[0], failure="range absent or incomplete")
    profile = geth / "core/rawdb/eradb/testdata/noreceipts/sepolia-00000-deadbeef-noreceipts.ere"
    run(profile, failure="ERE omits receipts")
    if chain.read_bytes() != pair:
        raise ValueError("failed export replaced a valid output")
    print("Era1/ERE mainnet genesis, 24575 blocks, inclusive range and invalid archives passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refs", type=Path, default=ROOT / ".cache/refs")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        check(args.refs.resolve(), Path(folder))
