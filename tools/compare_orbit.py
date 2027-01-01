#!/usr/bin/env python3
"""Compare two genesis replays through a recorded Orbit head, optionally against RPC."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import tempfile
import time

import orbit
import orbit_sync


def check_network(snapshot, network):
    chain_id, anchor, _, _ = orbit_sync.pins(network)
    if (snapshot["chainId"] != chain_id or snapshot["genesis"] != anchor or
            snapshot.get("network", network) != network):
        raise ValueError("snapshot belongs to a different network")


def read_capture(path):
    """Discard transaction bodies before passing a finalized capture between processes."""
    block = json.loads(orbit.capture_bytes(path))
    if isinstance(block, dict) and isinstance(block.get("transactions"), list):
        # Preserve the shape so validation unwraps exactly one object level,
        # including when a malformed capture has a non-string hash.
        block["transactions"] = [{"hash": tx.get("hash")} if isinstance(tx, dict) else tx
                                 for tx in block["transactions"]]
    return block


def rpc_blocks(snapshot, cache=None, staging=None, *, network=orbit_sync.DEFAULT_NETWORK, compact=True,
               readers=None):
    """Use cached finalized RPC captures when available. Query the rest by height."""
    check_network(snapshot, network)
    total = snapshot["blocksAfterGenesis"]
    finalized = int(snapshot["finalized"]["number"], 16)
    queried = False
    start = 0
    while start <= total:
        # Bound the lookahead by paths, not block bodies. Cache hits don't
        # consume one of the 16 RPC slots, even across a gap.
        cached, missing = {}, []
        end = start
        while end <= total and len(missing) < 16 and len(cached) < 256:
            if cache and end <= finalized:
                for folder in ("checked-headers", "blocks"):
                    path = orbit.capture_path(cache / folder, end)
                    if path.is_file():
                        cached[end] = path
                        break
            if end not in cached:
                missing.append(end)
            end += 1
        fetched = {}
        if missing:
            if queried:
                time.sleep(0.35)
            calls = [("eth_getBlockByNumber", [hex(n), False]) for n in missing]
            fetched = dict(zip(missing, orbit_sync.rpc_batch(network, calls), strict=True))
            queried = True
        # Only full captures warrant parallel decoding. Keep the RPC lookups,
        # digest updates and staging in canonical order in the parent process.
        full = [path for path in cached.values() if path.parent.name == "blocks"]
        decoded = readers.map(read_capture, full, chunksize=4) if readers and full else None
        for height in range(start, end):
            if height not in cached:
                block = fetched[height]
                if staging and height <= finalized:
                    (staging / f"{height:06d}.json").write_text(json.dumps(block, separators=(",", ":")))
            else:
                path = cached[height]
                if decoded is not None and path.parent.name == "blocks":
                    block = next(decoded)
                else:
                    block = json.loads(orbit.capture_bytes(path))
                # Only compact full captures when both local audits supply
                # the ordered digest. The staged files stay private until
                # every RPC transaction hash has been checked against it.
                if (compact and staging and path.parent.name == "blocks" and
                        "sha256OfOrderedTransactionHashes" in snapshot and
                        isinstance(block, dict) and isinstance(block.get("transactions"), list) and
                        (height or not block["transactions"])):
                    hashes = [tx.get("hash") if isinstance(tx, dict) else tx
                              for tx in block["transactions"]]
                    header = dict(block, transactions=hashes)
                    (staging / f"{height:06d}.json").write_text(json.dumps(header, separators=(",", ":")))
            yield block
        start = end


class RpcMismatch(ValueError):
    """An RPC block differs from both local executions."""


def verify_block(block, n, block_hash, parent, count, used, root):
    if (int(block["number"], 16) != n or block["hash"] != block_hash or
            block["parentHash"] != parent or block["stateRoot"] != root or
            int(block["gasUsed"], 16) != used or not isinstance(block["transactions"], list) or
            len(block["transactions"]) != count):
        raise RpcMismatch(f"RPC mismatch at height {n}")


def transaction_id(tx, height):
    # The replay cache contains full RPC objects. Hash-only responses come
    # from live queries and the compact finalized cache.
    value = tx.get("hash") if isinstance(tx, dict) else tx
    if isinstance(value, str) and len(value) == 66 and value.startswith("0x"):
        try:
            raw = bytes.fromhex(value[2:])
            if len(raw) == 32:
                return raw
        except ValueError:
            pass
    raise RpcMismatch(f"invalid RPC transaction hash at height {height}")


def compare(snapshot, first, second, blocks=None):
    if second is None and (blocks is None or "sha256OfOrderedTransactionHashes" not in snapshot):
        raise ValueError("single database audit requires RPC blocks and an ordered transaction digest")
    total = snapshot["blocksAfterGenesis"]
    gas = transactions = 0
    checkpoints = {}
    parent = snapshot["genesis"]
    last = 0
    for tag in ("finalized", "safe", "latest"):
        row = snapshot[tag]
        number = int(row["number"], 16)
        if not last <= number <= total or (number == 0 and row["hash"] != parent):
            raise ValueError(f"invalid {tag} checkpoint")
        identity = row["hash"], row["stateRoot"]
        if checkpoints.setdefault(number, identity) != identity:
            raise ValueError(f"conflicting checkpoints at {number}")
        last = number
    if last != total:
        raise ValueError("wrong head height")
    if blocks is not None:
        genesis = next(blocks, None)
        if not genesis or int(genesis["number"], 16) != 0 or genesis["hash"] != parent:
            raise ValueError("RPC genesis mismatch")
    fingerprint = hashlib.sha256()
    ids = hashlib.sha256() if blocks is not None and "sha256OfOrderedTransactionHashes" in snapshot else None
    for n in range(1, total + 1):
        line = first.readline()
        fields = line.split()
        if (len(fields) != 5 or int(fields[0]) != n or
                (second is not None and fields != second.readline().split())):
            raise ValueError(f"missing or mismatched import at height {n}")
        _, block_hash, count, used, root = fields
        if n in checkpoints and (block_hash, root) != checkpoints[n]:
            raise ValueError(f"checkpoint mismatch at {n}")
        if blocks is not None:
            block = next(blocks, None)
            if not block:
                raise ValueError(f"missing RPC block at height {n}")
            verify_block(block, n, block_hash, parent, int(count), int(used), root)
            if ids is not None:
                for tx in block["transactions"]:
                    ids.update(transaction_id(tx, n))
        parent = block_hash
        fingerprint.update((" ".join(fields) + "\n").encode("ascii"))
        transactions += int(count)
        gas += int(used)
    if first.read(1) or (second is not None and second.read(1)):
        raise ValueError("unexpected trailing audit rows")
    if gas != snapshot["gasUsed"] or transactions != snapshot["transactions"]:
        raise ValueError("wrong totals")
    if ids is not None and "0x" + ids.hexdigest() != snapshot["sha256OfOrderedTransactionHashes"]:
        raise RpcMismatch("ordered RPC transaction hashes disagree with the audit")
    if any(snapshot[k] != fingerprint.hexdigest()
           for k in ("matchingImportRowsSha256", "auditRowsSha256") if k in snapshot):
        raise ValueError("import rows differ from the recorded digest")
    print(f"{total} matching blocks, {transactions} transactions, {gas} gas")
    print(f"SHA-256 of matching import rows {fingerprint.hexdigest()}")
    if blocks is not None:
        print(f"RPC matched genesis and every block through {total} {parent}")
        if ids is not None:
            print(f"RPC matched all {transactions} transaction hashes in order")
    return fingerprint.hexdigest()


def compare_rpc(snapshot, first, second, cache=None, save=False, *, network=orbit_sync.DEFAULT_NETWORK,
                jobs=1):
    if not save:
        return compare(snapshot, first, second, rpc_blocks(snapshot, cache, network=network))
    # Public RPC returns transaction hashes here. orbit.py's replay cache
    # holds full transactions, so keep the two formats separate.
    checked = cache / "checked-headers"
    checked.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=checked) as scratch, ExitStack() as stack:
        staging = Path(scratch)
        readers = None
        if jobs > 1 and "sha256OfOrderedTransactionHashes" in snapshot:
            readers = stack.enter_context(ProcessPoolExecutor(max_workers=min(jobs, 4)))
        # A single-database check only saves newly fetched finalized headers.
        # Leave existing full captures alone unless a second execution agrees.
        blocks = rpc_blocks(snapshot, cache, staging, network=network, compact=second is not None,
                            readers=readers)
        digest = compare(snapshot, first, second, blocks)
        # Never publish a response before all requested checks agree.
        for path in staging.iterdir():
            path.replace(checked / path.name)
        return digest


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("first", type=Path)
    p.add_argument("second", type=Path)
    p.add_argument("--network", choices=orbit_sync.networks(), default=orbit_sync.DEFAULT_NETWORK)
    p.add_argument("--check-rpc", action="store_true", help="also compare each height with public Orbit RPC")
    p.add_argument("--rpc-cache", type=Path, help="reuse finalized captures from tools/orbit.py")
    p.add_argument("--save-finalized", action="store_true",
                   help="cache newly checked finalized blocks in a separate hash-only directory")
    args = p.parse_args()
    if args.save_finalized and not args.rpc_cache:
        p.error("--save-finalized requires --rpc-cache")
    if args.rpc_cache and not args.check_rpc:
        p.error("--rpc-cache requires --check-rpc")
    snapshot = json.loads(args.snapshot.read_bytes())
    if args.network != orbit_sync.DEFAULT_NETWORK or "network" in snapshot:
        check_network(snapshot, args.network)
    with args.first.open() as first, args.second.open() as second:
        if args.check_rpc:
            compare_rpc(snapshot, first, second, args.rpc_cache, args.save_finalized, network=args.network)
        else:
            compare(snapshot, first, second)
