#!/usr/bin/env python3
"""Confirm the recorded orb-devnet-1 head after the network finalizes it."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time

import orbit
import orbit_sync


def confirm(raw):
    report = json.loads(raw)
    if report["chainId"] != 708091751 or report["genesis"] != orbit.ANCHOR:
        raise ValueError("report belongs to a different network")
    head = report["latest"]
    height = int(head["number"], 16)
    if not height == report["blocksAfterGenesis"] == report["rpcVerifiedThrough"]:
        raise ValueError("recorded head differs from the audited height")
    current = orbit_sync.snapshot()
    if height > int(current["finalized"]["number"], 16):
        raise orbit_sync.BeaconPending(f"execution block {height} has not finalized")
    by_number, by_hash = orbit.batch([("eth_getBlockByNumber", [head["number"], False]),
                                      ("eth_getBlockByHash", [head["hash"], False])])
    for key in ("number", "hash", "stateRoot", "slotNumber"):
        if not by_number[key] == by_hash[key] == head[key]:
            raise ValueError(f"execution RPC disagrees with recorded {key}")
        for tag in ("finalized", "safe", "latest"):
            checkpoint = current[tag]
            if checkpoint["number"] == head["number"] and checkpoint[key] != head[key]:
                raise ValueError(f"{tag} tag disagrees with recorded {key}")
    orbit_sync.check_beacon(head)
    return dict(checked=datetime.now(timezone.utc).isoformat(),
                previousSHA256=hashlib.sha256(raw).hexdigest(), head=head,
                slot=int(head["slotNumber"], 16), rpcMatchedByHashAndHeight=True,
                beaconFinalized=True, executionOptimistic=False, rpcSnapshot=current)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="saved synced.json from a verified dual replay")
    parser.add_argument("--attempts", type=int, default=1, help="check every 30 seconds while pending")
    args = parser.parse_args()
    if args.attempts < 1:
        parser.error("expected a positive attempt count")
    # Pin the original bytes even if the client publishes a newer synced.json.
    raw = args.report.read_bytes()
    for attempt in range(args.attempts):
        try:
            print(json.dumps(confirm(raw), indent=2))
            return
        except orbit_sync.BeaconPending as exc:
            if attempt + 1 == args.attempts:
                raise SystemExit(str(exc)) from None
            time.sleep(30)


if __name__ == "__main__":
    main()
