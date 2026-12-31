#!/usr/bin/env python3
"""Sync the published orb-devnet-1 chain from RLPx peers, anchored by fork choice."""
import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import orbit

DORA = "https://dora.orb-devnet-1.ethpandaops.io/clients/execution"
BEACON = "https://beacon.orb-devnet-1.ethpandaops.io/eth/v1/beacon/execution_payload_envelopes/"
BOOTNODES = orbit.GENESIS.rsplit("/", 2)[0] + "/bootnodes.yaml"
BOOTNODES_SHA256 = "41f37e52d8fee3f99d1e6e1c527e88814aa080c05259c0e751e862fe399cbd6f"
GETH = Path(__file__).resolve().parents[1] / ".cache/refs/go-ethereum"


def peers(data):
    # Take only the published EL listeners. Dora also displays ephemeral
    # source ports for incoming connections. Never dial those.
    valid = set()
    for match in re.finditer(rb'enode://[0-9a-fA-F]{128}@([0-9.]+):30303\b', data):
        try:
            ip = ipaddress.IPv4Address(match[1].decode())
        except ipaddress.AddressValueError:
            continue
        if ip.is_global and not ip.is_multicast:
            valid.add(match[0].decode())
    return sorted(valid)


def discover(transport):
    config = orbit.download(BOOTNODES)
    if hashlib.sha256(config).hexdigest() != BOOTNODES_SHA256:
        raise ValueError("incorrect orb-devnet-1 bootnodes file")
    seeds = re.findall(r"^\s*enode: (enode://\S+)", config.decode(), re.MULTILINE)
    if not seeds:
        raise ValueError("missing execution bootnodes")
    result = subprocess.check_output([transport, "--discover", *seeds], text=True, timeout=30)
    nodes = []
    for node in result.splitlines():
        match = re.fullmatch(r"enode://[0-9a-fA-F]{128}@([0-9.]+):[0-9]+(?:\?discport=[0-9]+)?", node)
        if match:
            ip = ipaddress.IPv4Address(match[1])
            if ip.is_global and not ip.is_multicast:
                nodes.append(node)
    print(f"discv4 returned {len(nodes)} public EL candidates", file=sys.stderr)
    return nodes


def snapshot():
    method = "eth_getBlockByNumber"
    chain, origin, final, safe, head = orbit.batch([("eth_chainId", [])] +
        [(method, [tag, False]) for tag in ("0x0", "finalized", "safe", "latest")])
    if int(chain, 16) != 708091751 or origin["hash"] != orbit.ANCHOR:
        raise ValueError("wrong chain ID or genesis")
    def summary(block):
        return {k: block[k] for k in ("number", "hash", "stateRoot", "slotNumber")}
    checkpoints = [summary(block) for block in (final, safe, head)]
    heights = [int(block["number"], 16) for block in checkpoints]
    if heights != sorted(heights):
        raise ValueError("inconsistent forkchoice heights")
    # Multiple tags can name the same block. Reject conflicting identities
    # before passing the fork choice to either execution database.
    by_height = {}
    by_hash = {orbit.ANCHOR: 0}
    for height, block in zip(heights, checkpoints):
        if (by_height.setdefault(height, block) != block or
                by_hash.setdefault(block["hash"], height) != height or
                (height == 0 and block["hash"] != orbit.ANCHOR)):
            raise ValueError("inconsistent forkchoice checkpoints")
    return dict(observed=datetime.now(timezone.utc).isoformat(), genesis=orbit.ANCHOR,
                finalized=checkpoints[0], safe=checkpoints[1], latest=checkpoints[2])


class BeaconPending(ValueError):
    """A matching envelope still lacks non-optimistic finalization."""


def check_beacon(checkpoint):
    slot = int(checkpoint["slotNumber"], 16)
    envelope = json.loads(orbit.download(BEACON + str(slot)))
    payload = envelope["data"]["message"]["payload"]
    fields = (("block_hash", "hash"), ("state_root", "stateRoot"),
              ("block_number", "number"), ("slot_number", "slotNumber"))
    for beacon_key, rpc_key in fields:
        expected = checkpoint[rpc_key]
        actual = payload[beacon_key]
        if rpc_key in ("number", "slotNumber"):
            expected, actual = int(expected, 16), int(actual)
        if actual != expected:
            raise ValueError(f"beacon {beacon_key} disagrees with execution RPC at slot {slot}")
    if envelope["execution_optimistic"] is not False:
        raise BeaconPending(f"beacon execution still optimistic at slot {slot}")
    if envelope["finalized"] is not True:
        raise BeaconPending(f"beacon envelope not yet finalized at slot {slot}")
    print(f"Beacon API confirmed finalized execution block {int(payload['block_number'])} at slot {slot}",
          file=sys.stderr)


def confirm_or_retry(checkpoint, attempt, rounds):
    try:
        check_beacon(checkpoint)
        return True
    except BeaconPending as exc:
        if attempt + 1 >= rounds:
            raise
        # A retry must fetch a new fork choice as well as a new envelope.
        print(f"{exc}, retrying fork choice", file=sys.stderr)
        time.sleep(min(12, 2 ** min(4, attempt)))
        return False


def tip_matches(snap, *, latest=False):
    tip = snap["latest"]
    tags = [tip["number"]]
    if latest:
        tags.append("latest")
    try:
        current = orbit.batch([("eth_getBlockByNumber", [tag, False]) for tag in tags])
    except orbit.MissingHeight as exc:
        # A shorter chain can temporarily have no block at our old tip.
        # Never treat a hole below the current head as a successful check.
        finalized = int(snap["finalized"]["number"], 16)
        if exc.height <= finalized:
            raise
        head, = orbit.batch([("eth_getBlockByNumber", ["latest", False])])
        if finalized <= int(head["number"], 16) < exc.height:
            return False
        raise
    return all(block["hash"] == tip["hash"] for block in current)


def prepare(args):
    args.data.mkdir(parents=True, exist_ok=True)
    spec = args.data / "genesis.json"
    raw = spec.read_bytes() if spec.exists() else orbit.download(orbit.GENESIS)
    if hashlib.sha256(raw).hexdigest() != orbit.SPEC_SHA256:
        raise ValueError("incorrect orb-devnet-1 genesis file")
    if not spec.exists():
        orbit.save(spec, raw)
    if not args.transport:
        args.transport = args.client.resolve().with_name("eth-rlpx")
        source = Path(__file__).resolve().parent / "geth/rlpx/main.go"
        root = source.parents[3]
        expected = dict(line.split() for line in (root / "references.lock").read_text().splitlines())
        if not (GETH / ".git").exists():
            subprocess.run([sys.executable, root / "tools/references.py", "--only", "ethereum/go-ethereum"],
                           check=True, stdout=sys.stderr)
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=GETH, text=True).strip()
        if rev != expected["ethereum/go-ethereum"] or subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=GETH):
            raise ValueError("transport build needs the clean, pinned go-ethereum checkout")
        subprocess.run(["go", "build", "-mod=readonly", "-o", args.transport, *sorted(source.parent.glob("*.go"))],
                       cwd=GETH, check=True)
    if not args.peers:
        args.peers = args.data / "peers.txt"
        available = discover(args.transport) if args.discv4 else []
        try:
            directory = peers(orbit.download(DORA))
            available.extend(node for node in directory if node not in available)
        except OSError:
            if not available:
                raise
        if not available:
            raise ValueError("no public EL listeners, supply --peers FILE")
        orbit.save(args.peers, ("\n".join(available) + "\n").encode())
    return spec


def separate_databases(primary, replay):
    first, second = (folder.resolve() / "chain.sqlite" for folder in (primary, replay))
    if first == second or (first.exists() and second.exists() and first.samefile(second)):
        raise ValueError("the verification database must be separate from the peer database")


def audit_command(client, data, jobs):
    command = [client.resolve(), "audit", data / "chain.sqlite", data / "genesis.json"]
    if jobs > 1:
        command.extend(["--jobs", str(jobs)])
    return command


def verify_replay(args, snap, spec):
    """Replay the downloaded branch on a second client and check both canonical histories."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import redirect_stdout
    import compare_orbit

    replay = args.verify_data
    separate_databases(args.data, replay)
    replay.mkdir(parents=True, exist_ok=True)
    replay_spec = replay / "genesis.json"
    if replay_spec.exists():
        if replay_spec.read_bytes() != spec.read_bytes():
            raise ValueError("replay genesis differs from peer genesis")
    else:
        orbit.save(replay_spec, spec.read_bytes())

    tip = snap["latest"]
    command = [args.verify_with.resolve(), "sync", "--db", replay / "chain.sqlite",
               "--genesis", replay_spec, "--cache", args.cache or args.data / "blocks",
               "--height", str(int(tip["number"], 16)), "--hash", tip["hash"],
               "--safe", snap["safe"]["hash"], "--finalized", snap["finalized"]["hash"],
               "--jobs", str(args.jobs), "--commit-interval", str(args.commit_interval)]
    # No peer or RPC connection participates in the second execution.
    subprocess.run(command, stdout=subprocess.DEVNULL, check=True)

    def audit(client, data, output):
        with output.open("wb") as rows:
            result = subprocess.run([*audit_command(client, data, args.audit_jobs), "--rows"],
                                    check=True, stdout=rows, stderr=subprocess.PIPE)
        report = json.loads(result.stderr)
        for name in ("genesis", "finalized", "safe", "latest"):
            if snap[name] != report[name]:
                raise ValueError(f"{data} disagrees with {name}")
        return report

    with tempfile.TemporaryDirectory(dir=args.data) as work:
        first, second = (Path(work) / name for name in ("peer", "replay"))
        with ThreadPoolExecutor(2) as pool:
            left = pool.submit(audit, args.client, args.data, first)
            right = pool.submit(audit, args.verify_with, replay, second)
            report = left.result()
            if report != right.result():
                raise ValueError("independent audit reports disagree")
        # A reorg can replace the tip between the Engine checkpoint and
        # the end of the second execution. Only that case is retryable.
        if not tip_matches(snap):
            return False
        with first.open() as a, second.open() as b, redirect_stdout(sys.stderr):
            try:
                fingerprint = compare_orbit.compare_rpc(report, a, b, args.rpc_cache,
                                                        save=args.rpc_cache is not None)
            except (compare_orbit.RpcMismatch, orbit.MissingHeight) as exc:
                if isinstance(exc, orbit.MissingHeight) and exc.height <= int(snap["finalized"]["number"], 16):
                    raise
                if not tip_matches(snap):
                    return False
                raise
        if not tip_matches(snap):
            return False
        first.replace(args.data / "verified.rows")
        snap.update(report)
        snap["matchingImportRowsSha256"] = fingerprint
        snap["rpcVerifiedThrough"] = report["blocksAfterGenesis"]
        return True


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--data", type=Path, default=Path(".cache/orbit-node"))
    p.add_argument("--cache", type=Path, help="hash-indexed raw blocks, defaults to DATA/blocks")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--audit-jobs", type=int, default=1,
                   help="commitment check workers per database during a post-import audit")
    p.add_argument("--connections", type=int, default=3, help="concurrent peer limit (1 to 8)")
    p.add_argument("--commit-interval", type=int, default=32, help="blocks per durable commit (1 to 256)")
    sources = p.add_mutually_exclusive_group()
    sources.add_argument("--discv4", action="store_true",
                         help="query published UDP bootnodes before trying Dora listeners")
    sources.add_argument("--peers", type=Path, help="one complete enode or ENR per line, defaults to Dora")
    p.add_argument("--transport", type=Path, help="already built eth-rlpx executable")
    p.add_argument("--audit", action="store_true", help="recheck the saved canonical chain and report totals")
    p.add_argument("--verify-with", type=Path, help="independent replay client, plus per-height RPC checks")
    p.add_argument("--verify-data", type=Path, help="separate replay database directory")
    p.add_argument("--rpc-cache", type=Path, help="reuse and save checked finalized RPC blocks")
    p.add_argument("--stage-snap", type=Path,
                   help="publish a provisional Snap target while the second execution runs")
    p.add_argument("--rounds", type=int, default=6, help="bounded catch-up attempts")
    args = p.parse_args()
    if not 1 <= args.audit_jobs <= 64:
        p.error("expected 1 to 64 audit jobs")
    if not 1 <= args.jobs <= 64 or args.rounds < 1:
        p.error("expected positive rounds and 1 to 64 jobs")
    if not 1 <= args.connections <= 8 or not 1 <= args.commit_interval <= 256:
        p.error("expected 1 to 8 connections and 1 to 256 blocks per commit")
    if bool(args.verify_with) != bool(args.verify_data):
        p.error("--verify-with and --verify-data must be set together")
    if args.rpc_cache and not args.verify_with:
        p.error("--rpc-cache requires --verify-with")
    if args.stage_snap and not args.verify_with:
        p.error("--stage-snap requires --verify-with")
    if args.stage_snap and (args.stage_snap.exists() or args.stage_snap.is_symlink()):
        p.error("--stage-snap needs a new path for each run")
    if args.stage_snap and args.stage_snap.resolve() in (
            args.data.resolve() / "synced.json", args.data.resolve() / "verified.rows"):
        p.error("--stage-snap must be separate from the verified report")
    if args.verify_data:
        separate_databases(args.data, args.verify_data)
    spec = prepare(args)
    for attempt in range(args.rounds):
        snap = snapshot()
        tip = snap["latest"]
        number = int(tip["number"], 16)
        print(f"{snap['observed']} targeting {number} {tip['hash']}", file=sys.stderr)
        # sync commits the finalized label even when no blocks need importing
        # or the live head moves before we can recheck it.
        if not confirm_or_retry(snap["finalized"], attempt, args.rounds):
            continue
        cmd = [args.client.resolve(), "sync", "--genesis", spec, "--cache", args.cache or args.data / "blocks",
               "--db", args.data / "chain.sqlite", "--transport", args.transport, "--peers", args.peers,
               "--connections", str(args.connections), "--commit-interval", str(args.commit_interval),
               "--jobs", str(args.jobs), "--height", str(number), "--hash", tip["hash"],
               "--safe", snap["safe"]["hash"], "--finalized", snap["finalized"]["hash"]]
        subprocess.run(cmd, check=True)
        if tip_matches(snap, latest=True):
            snap["rechecked"] = datetime.now(timezone.utc).isoformat()
            if not confirm_or_retry(snap["finalized"], attempt, args.rounds):
                continue
            if args.verify_with:
                if args.stage_snap:
                    # Publish only the first target. A reorg invalidates that
                    # replica even if a later replay succeeds.
                    with tempfile.NamedTemporaryFile(dir=args.stage_snap.parent) as out:
                        out.write(json.dumps(snap).encode())
                        out.flush()
                        os.link(out.name, args.stage_snap)
                    args.stage_snap = None
                if not verify_replay(args, snap, spec):
                    print(f"reorg at {number} during replay, refreshing fork choice", file=sys.stderr)
                    continue
            elif args.audit:
                result = json.loads(subprocess.check_output(
                    audit_command(args.client, args.data, args.audit_jobs)))
                for name in ("genesis", "finalized", "safe", "latest"):
                    if snap[name] != result[name]:
                        raise ValueError("database disagrees with " + name)
                snap.update(result)
                print(f"Audited {result['blocksAfterGenesis']} blocks after genesis, "
                      f"{result['transactions']} transactions, {result['gasUsed']} gas", file=sys.stderr)
            orbit.save(args.data / "synced.json", (json.dumps(snap, indent=2) + "\n").encode())
            print(f"{snap['rechecked']} latest execution block {number} matched {tip['hash']}", file=sys.stderr)
            return
        if attempt + 1 < args.rounds:
            time.sleep(0.2)
    raise ValueError("head moved during every catch-up round, rerun to resume")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
