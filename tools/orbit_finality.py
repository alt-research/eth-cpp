#!/usr/bin/env python3
"""Confirm a recorded public devnet head after the network finalizes it."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time

import orbit_sync


def confirm(raw, network=orbit_sync.DEFAULT_NETWORK):
    report = json.loads(raw)
    chain, anchor, _, _ = orbit_sync.pins(network)
    if (report["chainId"] != chain or report["genesis"] != anchor or
            report.get("network", network) != network):
        raise ValueError("report belongs to a different network")
    head = report["latest"]
    height = int(head["number"], 16)
    if (height < 0 or hex(height) != head["number"] or
            not height == report["blocksAfterGenesis"] == report["rpcVerifiedThrough"]):
        raise ValueError("recorded head differs from the audited height")
    if (height == 0) != (head["hash"] == anchor) or (height == 0 and head["slotNumber"] != "0x0"):
        raise ValueError("recorded head conflicts with pinned genesis")
    current = orbit_sync.snapshot(network)
    if height > int(current["finalized"]["number"], 16):
        raise orbit_sync.BeaconPending(f"execution block {height} has not finalized")
    by_number, by_hash = orbit_sync.rpc_batch(network, [
        ("eth_getBlockByNumber", [head["number"], False]),
        ("eth_getBlockByHash", [head["hash"], False])])
    for key in ("number", "hash", "stateRoot", "slotNumber"):
        if not by_number[key] == by_hash[key] == head[key]:
            raise ValueError(f"execution RPC disagrees with recorded {key}")
        for tag in ("finalized", "safe", "latest"):
            checkpoint = current[tag]
            if checkpoint["number"] == head["number"] and checkpoint[key] != head[key]:
                raise ValueError(f"{tag} tag disagrees with recorded {key}")
    result = dict(previousSHA256=hashlib.sha256(raw).hexdigest(), head=head,
                  slot=int(head["slotNumber"], 16), rpcMatchedByHashAndHeight=True, rpcSnapshot=current)
    if network != orbit_sync.DEFAULT_NETWORK:
        result.update(network=network, chainId=chain)
    if height:
        if network == orbit_sync.DEFAULT_NETWORK:
            orbit_sync.check_beacon(head)
        else:
            orbit_sync.check_beacon(head, network)
        result.update(beaconFinalized=True, executionOptimistic=False)
    else:
        # Genesis is a pinned allocation, not a finalized execution payload.
        result.update(beaconFinality={"status": "genesis"}, beaconFinalized=None, executionOptimistic=None)
    result["checked"] = datetime.now(timezone.utc).isoformat()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="saved synced.json from a verified dual replay")
    parser.add_argument("--network", choices=orbit_sync.networks(), default=orbit_sync.DEFAULT_NETWORK)
    parser.add_argument("--attempts", type=int, default=1, help="check every 30 seconds while pending")
    args = parser.parse_args()
    if args.attempts < 1:
        parser.error("expected a positive attempt count")
    # Pin the original bytes even if the client publishes a newer synced.json.
    raw = args.report.read_bytes()
    for attempt in range(args.attempts):
        try:
            print(json.dumps(confirm(raw, args.network), indent=2))
            return
        except orbit_sync.BeaconPending as exc:
            if attempt + 1 == args.attempts:
                raise SystemExit(str(exc)) from None
            time.sleep(30)


if __name__ == "__main__":
    main()
