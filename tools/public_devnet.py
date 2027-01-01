#!/usr/bin/env python3
"""Execute a finalized public devnet prefix and separately check two live block samples."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import orbit
import orbit_sync

REVISION = "b796790f986737f3c8541eaf0f2171c2e4fd3980"
NETWORKS = {
    "orb-devnet-2": ("orb/devnet-2", 708091751,
                     "5de46c76dfba20c646c525ebca1ed778725db12410ecb1edb8cc403e3c50aac8",
                     "0x74e07e53738298628622b93e4fcda6da1652115b66bd4ac71674ad230e3c21bc"),
    "hegota-devnet-1": ("hegota/devnet-1", 702633016,
                        "405a95f387c2381e54e4a0b8eb4b40408d9baec1e5c61c7f66a71877859064e1",
                        "0x7dac4ac0870055e4944c45803ed0fedfb860324968dba9300bdc84a7cf2c94a4"),
}
BY_NUMBER = "eth_getBlockByNumber"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(block):
    return json.dumps(block, sort_keys=True, separators=(",", ":")).encode()


def identity(block):
    return {k: block[k] for k in ("number", "hash", "parentHash", "stateRoot")} | (
        {"slotNumber": block["slotNumber"]} if "slotNumber" in block else {})


def target_height(value):
    if value == "finalized":
        return value
    if not re.fullmatch("[0-9]+", value):
        raise argparse.ArgumentTypeError("expected a nonnegative height or finalized")
    return int(value)


def snapshot(network, last):
    _, chain_id, _, anchor = NETWORKS[network]
    tags = ["0x0", "finalized", "latest"]
    if last != "finalized":
        tags.append(hex(last))
    chain, origin, final, head, *target = orbit.batch(
        [("eth_chainId", [])] + [(BY_NUMBER, [tag, False]) for tag in tags])
    if last == "finalized":
        end = final
        last = int(final["number"], 16)
    else:
        end, = target
    if int(chain, 16) != chain_id or origin["number"] != "0x0" or origin["hash"] != anchor:
        raise ValueError("RPC chain ID or genesis mismatch")
    if not last == int(end["number"], 16) <= int(final["number"], 16) <= int(head["number"], 16):
        raise ValueError("inconsistent head or requested prefix beyond finality")
    heights, hashes = {}, {}
    for block in (origin, end, final, head):
        number, key = int(block["number"], 16), block["hash"]
        if (heights.setdefault(number, identity(block)) != identity(block) or
                hashes.setdefault(key, number) != number):
            raise ValueError("conflicting RPC block identities")
    return end, final, head


def beacon(final):
    if int(final["number"], 16) == 0:
        return dict(status="genesis")
    if final.get("slotNumber") is None:
        return dict(status="unavailable", reason="RPC missing slotNumber")
    try:
        orbit_sync.check_beacon(final)
    except OSError as exc:
        return dict(status="unavailable", reason=str(exc)[:200])
    # A conflicting, optimistic or unfinalized envelope is a hard failure.
    return dict(status="confirmed", slot=int(final["slotNumber"], 16),
                finalized=True, executionOptimistic=False)


def prefix(root, last, anchor, end, *, volatile=None):
    root.mkdir(parents=True, exist_ok=True)
    # Head replays must never trust or populate the persistent cache above
    # finality. The caller supplies a new temporary directory for that suffix.
    stable, scratch = volatile if volatile is not None else (last, root)
    paths = [orbit.capture_path(root if i <= stable else scratch, i) for i in range(last + 1)]
    missing = [i for i, path in enumerate(paths) if path.suffix == ".json" and not path.exists()]
    for offset in range(0, len(missing), 4):
        batch = missing[offset:offset + 4]
        rows = orbit.batch([(BY_NUMBER, [hex(n), True]) for n in batch])
        for n, block in zip(batch, rows):
            if int(block["number"], 16) != n:
                raise ValueError(f"wrong RPC height for {n}")
            orbit.save(paths[n], encode(block))
        time.sleep(0.35)

    # Recheck every link even for an entirely cached run. The client verifies
    # the encoded headers, bodies and execution against the pinned allocation.
    expected = []
    sequence = hashlib.sha256()
    parent = None
    for n, path in enumerate(paths):
        raw = orbit.capture_bytes(path)
        block = json.loads(raw)
        if (int(block["number"], 16) != n or
                (block["parentHash"] != parent if n else block["hash"] != anchor) or
                (n == last and identity(block) != identity(end))):
            raise ValueError(f"cached prefix disagrees with canonical chain at {n}")
        parent = block["hash"]
        sequence.update(hashlib.sha256(raw).digest())
        expected.append((n, parent, len(block["transactions"]), int(block["gasUsed"], 16)))
    return paths, expected, sequence.hexdigest()


def samples(root, final, head):
    snapshots = (final, head)
    rows = orbit.batch([("eth_getBlockByHash", [b["hash"], True]) for b in snapshots])
    result, paths = {}, []
    for tag, header, block in zip(("finalized", "latest"), snapshots, rows):
        if identity(block) != identity(header):
            raise ValueError(f"{tag} sample differs from observed header")
        raw = encode(block)
        path = root / f"{tag}-{digest(raw)}.json"
        orbit.save(path, raw)
        paths.append(path)
        result[tag] = dict(identity(block), transactions=len(block["transactions"]), sha256=digest(raw))
    return result, paths


def tip_receipts(stdout):
    lines = re.findall(r"^tip-receipts (.*)$", stdout, re.MULTILINE)
    if len(lines) != 1:
        raise ValueError("expected exactly one tip-receipts line")
    return json.loads(lines[0])


def check_receipts(target, block, stdout):
    # The public lookup uses the pinned hash, never a moving finality tag.
    txs = block["transactions"]
    if (identity(target) != identity(block) or
            any(target[k] != block[k] for k in ("receiptsRoot", "logsBloom", "gasUsed")) or
            target["transactions"] != [tx["hash"] for tx in txs]):
        raise ValueError("receipt target differs from cached block")
    executed = tip_receipts(stdout)
    rows, = orbit.batch([("eth_getBlockReceipts", [target["hash"]])])
    try:
        return compare_receipts(target, txs, executed, rows)
    except ValueError as mismatch:
        # Some devnet RPCs omit frame data for one lookup method only.
        # Diagnose that case without accepting a failed hash lookup.
        confirmed = False
        try:
            header, numbered = orbit.batch([(BY_NUMBER, [target["number"], False]),
                                            ("eth_getBlockReceipts", [target["number"]])])
            if identity(header) == identity(target) and header["transactions"] == target["transactions"]:
                compare_receipts(target, txs, executed, numbered)
                confirmed = True
        except (OSError, ValueError, TypeError, KeyError):
            pass
        if confirmed:
            raise ValueError(f"{mismatch} by hash, but receipts by number match execution "
                             f"for the same block {target['hash']}") from mismatch
        raise


def compare_receipts(target, txs, executed, rows, *, other_lookups=()):
    """Validate the public hash lookup once and compare every source to it."""
    if not isinstance(rows, list) or len(rows) != len(txs):
        raise ValueError("wrong receipt count")
    gas = bloom = logs = 0
    for i, (row, tx) in enumerate(zip(rows, txs)):
        position = dict(blockHash=target["hash"], blockNumber=target["number"],
                        transactionHash=tx["hash"], transactionIndex=hex(i))
        if (not isinstance(row, dict) or any(row.get(k) != v for k, v in position.items()) or
                row.get("type") != tx["type"] or row.get("status") not in ("0x0", "0x1")):
            raise ValueError(f"wrong receipt identity, type or status at index {i}")
        if tx["type"] == "0x6" and (not isinstance(row.get("frameReceipts"), list) or
                                   not isinstance(row.get("payer"), str)):
            raise ValueError(f"missing frame receipt fields at index {i}")
        # Bogota header gas is the max of two gas pools, distinct from
        # the accumulated charge across transactions in the receipts.
        if not re.fullmatch(r"0x(?:0|[1-9a-f][0-9a-f]{0,15})", row["gasUsed"]):
            raise ValueError(f"invalid receipt gas at index {i}")
        gas += int(row["gasUsed"], 16)
        if row["cumulativeGasUsed"] != hex(gas):
            raise ValueError(f"wrong cumulative receipt gas at index {i}")
        if not re.fullmatch(r"0x[0-9a-f]{512}", row["logsBloom"]) or not isinstance(row["logs"], list):
            raise ValueError(f"invalid receipt bloom or logs at index {i}")
        bloom |= int(row["logsBloom"], 16)
        for event in row["logs"]:
            if (not isinstance(event, dict) or any(event.get(k) != v for k, v in position.items()) or
                    event.get("removed") is not False or event.get("logIndex") != hex(logs)):
                raise ValueError(f"wrong receipt log position at index {logs}")
            logs += 1
    if target["logsBloom"] != f"0x{bloom:0512x}":
        raise ValueError("aggregate receipt bloom differs from header")
    encoded = encode(rows)
    match_receipts(rows, encoded, executed)
    del executed
    for other in other_lookups:
        match_receipts(rows, encoded, other)
    return dict(number=target["number"], hash=target["hash"], receiptsRoot=target["receiptsRoot"],
                count=len(rows), logs=logs, cumulativeGasUsed=gas, matchedExecution=True,
                sha256=digest(encoded))


def match_receipts(rows, encoded, other):
    if not isinstance(other, list) or len(other) != len(rows):
        raise ValueError("wrong receipt count")
    # Preserve array order, optional metadata and JSON types, including nested
    # false versus 0. Only object key order may differ. Diagnose fields on failure.
    if encode(other) == encoded:
        return
    for i, (row, local) in enumerate(zip(rows, other)):
        if not isinstance(local, dict):
            raise ValueError(f"invalid executed receipt at index {i}")
        for key in sorted(row.keys() | local.keys()):
            if key not in row or key not in local or encode(row[key]) != encode(local[key]):
                raise ValueError(f"receipt {i} field {key} differs from execution")
    raise ValueError("receipt encodings differ")


def check_output(stdout, expected):
    pattern = r"^(\d+) (0x[0-9a-f]{64}) matched, (\d+) transactions, (\d+) gas$"
    matched = [(int(n), h, int(t), int(g)) for n, h, t, g in
               re.findall(pattern, stdout, re.MULTILINE)]
    if matched != expected:
        raise ValueError("client replay output does not match the complete prefix")


def genesis(root, network):
    chain, _, url, spec_sha = orbit_sync.pins(network)
    root.mkdir(parents=True, exist_ok=True)
    spec = root / "genesis.json"
    raw = spec.read_bytes() if spec.exists() else orbit.download(url)
    if digest(raw) != spec_sha or int(str(json.loads(raw)["config"]["chainId"]), 0) != chain:
        raise ValueError("genesis file does not match pinned network")
    if not spec.exists():
        orbit.save(spec, raw)
    return spec


def run(args):
    chain, anchor, url, spec_sha = orbit_sync.pins(args.network)
    root = args.cache.resolve() / args.network
    spec = genesis(root, args.network)
    end, _, _ = snapshot(args.network, args.to)
    # Pin the original finalized height even if finality advances during capture.
    last = int(end["number"], 16)
    blocks, expected, sequence = prefix(root / "blocks", last, anchor, end)
    # The first download may take a while. Snapshot the live tags again, then
    # fetch full blocks by immutable hash rather than resolving either tag twice.
    target, final, head = snapshot(args.network, last)
    observed = datetime.now(timezone.utc).isoformat()
    if identity(target) != identity(end):
        raise ValueError("finalized target changed during capture")
    checks, paths = samples(root, final, head)
    confirmation = beacon(final)
    client = args.client.resolve()
    extra = {}
    # Avoid repeating the cache path thousands of times against execve's ARG_MAX.
    cmd = [client, "orbit", "--network", args.network, "--jobs", str(args.jobs), "--genesis", spec,
           "--sample", paths[0], "--sample", paths[1]]
    if args.check_receipts:
        cmd.append("--tip-receipts")
    if args.in_memory:
        cmd.append("--in-memory")
        extra["inMemory"] = True
    cmd.extend(p.name for p in blocks)
    process = subprocess.run(cmd, cwd=root / "blocks", stdout=subprocess.PIPE, text=True)
    if process.returncode:
        raise ValueError(f"orbit replay exited with status {process.returncode}")
    check_output(process.stdout, expected)
    if args.check_receipts:
        extra["targetReceipts"] = check_receipts(target, json.loads(orbit.capture_bytes(blocks[-1])),
                                                 process.stdout)
    # The head may advance. The observed block must still be canonical.
    pins = (target, final, head)
    current = orbit.batch([(BY_NUMBER, [b["number"], False]) for b in pins])
    if any(identity(a) != identity(b) for a, b in zip(pins, current)):
        raise ValueError("canonical block changed during replay")
    return dict(network=args.network, chainId=chain, rpc=orbit.RPC, observed=observed,
                genesis=dict(hash=anchor, url=url, sha256=spec_sha),
                clientSHA256=digest(client.read_bytes()), jobs=args.jobs,
                prefix=dict(genesisVerified=True, executedBlocks=last, tip=identity(target),
                            transactions=sum(t for _, _, t, _ in expected[1:]),
                            gasUsed=sum(g for _, _, _, g in expected[1:]),
                            orderedFileDigestsSHA256=sequence),
                headerBodySamples=checks, beaconFinality=confirmation, **extra)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--network", choices=NETWORKS, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--to", type=target_height, required=True,
                        help="last inclusive height or 'finalized' at the start of capture")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--in-memory", action="store_true",
                        help="keep the temporary replay database in RAM instead of spilling to disk")
    parser.add_argument("--check-receipts", action="store_true",
                        help="cross-check the executed tip against eth_getBlockReceipts by hash")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 64:
        parser.error("need 1 to 64 jobs")
    orbit.RPC = f"https://rpc.{args.network}.ethpandaops.io/"
    orbit_sync.BEACON = (f"https://beacon.{args.network}.ethpandaops.io/"
                         "eth/v1/beacon/execution_payload_envelopes/")
    print(json.dumps(run(args), sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(str(exc))
