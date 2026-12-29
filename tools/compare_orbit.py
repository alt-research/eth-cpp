#!/usr/bin/env python3
"""Compare every import row in two genesis replays through a recorded Orbit head."""
import argparse
import hashlib
import json
from pathlib import Path


def compare(snapshot, first, second):
    total = snapshot["blocksAfterGenesis"]
    gas = transactions = 0
    checkpoints = {int(snapshot[tag]["number"], 16): snapshot[tag] for tag in ("safe", "finalized", "latest")}
    fingerprint = hashlib.sha256()
    for n in range(1, total + 1):
        line = first.readline()
        fields = line.split()
        if len(fields) != 5 or int(fields[0]) != n or fields != second.readline().split():
            raise ValueError(f"missing or mismatched import at height {n}")
        _, block_hash, count, used, root = fields
        if n in checkpoints and (block_hash != checkpoints[n]["hash"] or root != checkpoints[n]["stateRoot"]):
            raise ValueError(f"checkpoint mismatch at {n}")
        fingerprint.update((" ".join(fields) + "\n").encode("ascii"))
        transactions += int(count)
        gas += int(used)
    if gas != snapshot["gasUsed"] or transactions != snapshot["transactions"]:
        raise ValueError("wrong totals")
    if int(snapshot["latest"]["number"], 16) != total:
        raise ValueError("wrong head height")
    if snapshot.get("matchingImportRowsSha256", fingerprint.hexdigest()) != fingerprint.hexdigest():
        raise ValueError("import rows differ from the recorded digest")
    print(f"{total} matching blocks, {transactions} transactions, {gas} gas")
    print(f"SHA-256 of matching import rows {fingerprint.hexdigest()}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("snapshot", type=Path)
    p.add_argument("first", type=Path)
    p.add_argument("second", type=Path)
    args = p.parse_args()
    with args.first.open() as first, args.second.open() as second:
        compare(json.loads(args.snapshot.read_bytes()), first, second)
