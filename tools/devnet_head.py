#!/usr/bin/env python3
"""Replay the same public head from genesis with native and LEVM binaries."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import orbit
import orbit_sync
import public_devnet as public


def binary_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def replay(args, spec, paths, expected):
    cwd = spec.parent / "blocks"
    argv = ["orbit", "--network", args.network, "--genesis", spec, "--jobs", str(args.jobs),
            "--in-memory", "--tip-receipts", *(os.path.relpath(path, cwd) for path in paths)]
    clients = {"native": args.native.resolve(), "levm": args.levm.resolve()}
    hashes = {name: binary_digest(path) for name, path in clients.items()}
    if hashes["native"] == hashes["levm"]:
        raise ValueError("supply distinct native and LEVM builds")

    def execute(name):
        env = os.environ.copy()
        if name == "native":
            env["ETHCPP_NATIVE_BOGOTA"] = "1"
        else:
            env.pop("ETHCPP_NATIVE_BOGOTA", None)
        output = subprocess.check_output([clients[name], *argv], cwd=cwd, env=env)
        if binary_digest(clients[name]) != hashes[name]:
            raise ValueError(f"{name} binary changed during replay")
        public.check_output(output.decode(), expected)
        return output

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(execute, clients)
    if first != second:
        raise ValueError("native and LEVM replay outputs differ")
    return first.decode(), hashes


def verify_tip(target, body, output):
    result = public.check_receipts(target, body, output)
    local = public.tip_receipts(output)
    rows, numbered, hashed = orbit.batch([
        ("eth_getBlockReceipts", [target["number"]]),
        (public.BY_NUMBER, [target["number"], False]),
        ("eth_getBlockByHash", [target["hash"], False])])
    for header in (numbered, hashed):
        if (public.identity(header) != public.identity(target) or
                any(header[k] != target[k] for k in ("transactions", "gasUsed", "logsBloom", "receiptsRoot"))):
            raise ValueError("head changed during replay")
    public.compare_receipts(target, body["transactions"], local, rows)
    return result


def run(args):
    net = args.network
    _, anchor, url, sha = orbit_sync.pins(net)
    root = args.cache.resolve() / net
    spec = public.genesis(root, net)
    snap = orbit_sync.snapshot(net)
    head, final = snap["latest"], snap["finalized"]
    height = int(head["number"], 16)
    status = orbit_sync.check_beacon(final, net) or "confirmed"
    target, = orbit.batch([(public.BY_NUMBER, [head["number"], False])])
    with TemporaryDirectory(dir=root) as temp:
        paths, expected, sequence = public.prefix(
            root / "blocks", height, anchor, target, volatile=(int(final["number"], 16), Path(temp)))
        for tag in ("finalized", "safe", "latest"):
            pin = snap[tag]
            block = json.loads(orbit.capture_bytes(paths[int(pin["number"], 16)]))
            if any(block[k] != v for k, v in pin.items()):
                raise ValueError(f"captured prefix disagrees with {tag} checkpoint")
        output, hashes = replay(args, spec, paths, expected)
        receipts = verify_tip(target, json.loads(orbit.capture_bytes(paths[-1])), output)
    orbit_sync.check_beacon(final, net)
    snap.update(rechecked=datetime.now(timezone.utc).isoformat(),
                beaconFinality=dict(status=status, slot=int(final["slotNumber"], 16)),
                genesisURL=url, genesisSHA256=sha, clientSHA256=hashes, jobs=args.jobs,
                inMemory=True, blocksAfterGenesis=height, rpcVerifiedThrough=height,
                transactions=sum(t for _, _, t, _ in expected[1:]),
                gasUsed=sum(g for _, _, _, g in expected[1:]),
                matchingOutputSHA256=public.digest(output.encode()),
                orderedFileDigestsSHA256=sequence, headReceiptsByHashAndHeight=receipts)
    return snap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native", type=Path, help="eth-cpp built with BOGOTA=OFF")
    parser.add_argument("levm", type=Path, help="eth-cpp built with BOGOTA=ON")
    parser.add_argument("--network", choices=public.NETWORKS, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=3, help="workers per build")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 64:
        parser.error("need 1 to 64 jobs per build")
    orbit.RPC = f"https://rpc.{args.network}.ethpandaops.io/"
    print(json.dumps(run(args), indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
