"""Compare a fresh live Orbit Snap/2 node with two previously audited full executions."""
import argparse
from contextlib import ExitStack, closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

from engine import start

tools = Path(__file__).resolve().parents[1] / "tools"
if not (tools / "orbit.py").is_file():
    raise ImportError(f"live Snap comparison requires {tools / 'orbit.py'} alongside the tests")
sys.path.insert(0, str(tools))
import orbit_sync
from compare_orbit import check_network


def inputs(path, advance, network=orbit_sync.DEFAULT_NETWORK):
    snap = json.loads((path / "synced.json").read_bytes())
    raw = (path / "verified.rows").read_bytes()
    n = int(snap["latest"]["number"], 16)
    check_network(snap, network)
    assert n == snap["rpcVerifiedThrough"] == snap["blocksAfterGenesis"]
    assert hashlib.sha256(raw).hexdigest() == snap["matchingImportRowsSha256"]
    rows = [None] + [line.split() for line in raw.decode("ascii").splitlines()]
    assert len(rows) == n + 1
    transactions = gas = 0
    for i, row in enumerate(rows[1:], 1):
        if len(row) != 5 or row[0] != str(i) or not (row[2].isdigit() and row[3].isdigit()):
            raise ValueError(f"invalid Orbit audit row at block {i}")
        transactions += int(row[2])
        gas += int(row[3])
    if (transactions, gas) != (snap["transactions"], snap["gasUsed"]):
        raise ValueError("Orbit audit totals differ from the recorded snapshot")
    final, safe = (int(snap[k]["number"], 16) for k in ("finalized", "safe"))
    assert n - advance > 96 and 0 < final <= safe <= n - advance
    for height, tag in ((n, "latest"), (safe, "safe"), (final, "finalized")):
        assert rows[height][1] == snap[tag]["hash"] and rows[height][4] == snap[tag]["stateRoot"]
    return snap, rows


def check_pending_network(snap, network):
    # Orbit 1 provisional targets predate the chainId field. The completed
    # audit must still supply it, and both must match the pinned genesis.
    if network == orbit_sync.DEFAULT_NETWORK and "chainId" not in snap:
        snap = dict(snap, chainId=orbit_sync.pins(network)[0])
    if "chainId" not in snap:
        raise ValueError("missing provisional chain ID")
    check_network(snap, network)


def staging_targets(snap, advance, step, network=orbit_sync.DEFAULT_NETWORK):
    # Only these identities are needed to stage the replica. None of them
    # substitutes for the two complete executions checked after download.
    n = int(snap["latest"]["number"], 16)
    initial = n - advance
    check_pending_network(snap, network)
    if (not snap["rechecked"] or initial <= 96 or
            not 0 < int(snap["finalized"]["number"], 16) <= int(snap["safe"]["number"], 16) <= initial):
        raise ValueError("invalid provisional Orbit fork choice")
    heights = [initial - 64, *range(initial, n, step), n]
    blocks = orbit_sync.rpc_batch(network, [("eth_getBlockByNumber", [hex(i), False]) for i in heights])
    targets = {}
    for i, block in zip(heights, blocks, strict=True):
        if int(block["number"], 16) != i:
            raise ValueError("wrong provisional Orbit height")
        targets[i] = (block["hash"], block["stateRoot"])
    if targets[n] != (snap["latest"]["hash"], snap["latest"]["stateRoot"]):
        raise ValueError("provisional Orbit head changed")
    return targets


def await_audit(directory, pending, targets, advance, deadline, network=orbit_sync.DEFAULT_NETWORK):
    check_pending_network(pending, network)
    report = directory / "synced.json"
    while time.monotonic() < deadline:
        if report.is_file() and json.loads(report.read_bytes()).get("rechecked") == pending["rechecked"]:
            snap, rows = inputs(directory, advance, network)
            for key in ("observed", "rechecked", "genesis", "latest", "safe", "finalized"):
                if snap[key] != pending[key]:
                    raise ValueError(f"audited Orbit {key} changed during staging")
            for i, identity in targets.items():
                if identity != (rows[i][1], rows[i][4]):
                    raise ValueError(f"audited Orbit block {i} changed during staging")
            return snap, rows
        time.sleep(0.5)
    raise TimeoutError("no matching dual Orbit audit for provisional Snap target")


def ensure_unpublished(call, height):
    # An old state root may have expired at the provider. A fresh pivot
    # download can then publish without ever extending the staged range.
    # Once published there is no staging directory left to interrupt.
    head = int(call("eth_blockNumber"), 16)
    if head:
        raise AssertionError(f"published block {head} before staged interruption at {height}")


def damage_pages(staged):
    # Work only on a stopped replica in the test's temporary directory.
    # Leave a truncated RLP prefix. A partial download is never a candidate.
    pages = {}
    for code in (0, 2):
        candidates = [p for p in staged.glob(f"{code}-0x*")
                      if p.is_file() and not p.is_symlink() and not p.suffix]
        assert candidates, f"missing staged Snap page for code {code}"
        page = max(candidates, key=lambda p: p.stat().st_size)
        original = page.read_bytes()
        assert len(original) > 1
        pages[page] = hashlib.sha256(original).hexdigest()
    for page in pages:
        page.write_bytes(b"\xff")
    return pages


def restored(pages):
    # A rejected packet disappears until its replacement is atomically renamed.
    try:
        return all(p.stat().st_size > 1 for p in pages)
    except FileNotFoundError:
        return False


def check(args, directory, provider=None):
    if args.during_audit:
        snap = json.loads(args.during_audit.read_bytes())
        targets = staging_targets(snap, args.advance, args.restart_every, args.network)
        n = int(snap["latest"]["number"], 16)
    else:
        snap, rows = inputs(args.verified, args.advance, args.network)
        n = len(rows) - 1
    spec = args.genesis.read_bytes()
    chain_id, anchor, _, spec_hash = orbit_sync.pins(args.network)
    assert hashlib.sha256(spec).hexdigest() == spec_hash
    genesis = json.loads(spec)
    initial = n - args.advance
    interrupts = list(range(initial, n, args.restart_every)) if args.restart_every else []
    first_pivot = initial - 64
    pivot = n - 64 if interrupts else first_pivot
    first_list = first_pivot - 31
    opts = ["--devnet", args.network, "--sync", "snap", "--jobs", str(args.jobs), "--history", "256",
            "--peers", args.peers, "--transport", args.transport]
    deadline = time.monotonic() + args.timeout

    def choose(call, height):
        head = targets[height][0] if args.during_audit else rows[height][1]
        choice = dict(headBlockHash=head, safeBlockHash=snap["safe"]["hash"],
                      finalizedBlockHash=snap["finalized"]["hash"])
        status = call("engine_forkchoiceUpdatedV5", choice, None)["payloadStatus"]
        assert status["status"] == "SYNCING", status

    # Stop the first download after state verification but before publication.
    # On later attempts wait for a new BAL packet in the original pivot cache.
    # A retry which silently downloads a fresh pivot must fail this test.
    root = targets[first_pivot][1] if args.during_audit else rows[first_pivot][4]
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", root):
        raise ValueError("invalid Orbit staging root")
    staged = directory / "snap" / root
    damaged = {}
    repairs = []
    for height in interrupts:
        existing = set(staged.glob("8-0x*"))
        with start(directory, args.client, genesis, opts) as call:
            assert call("eth_blockNumber") == "0x0"
            choose(call, height)
            next_check = time.monotonic() + 1
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"no staged Orbit progress for target {height}")
                new = set(staged.glob("8-0x*")) - existing
                if (any(p.suffix != ".part" for p in new) and restored(damaged)
                        and any((directory / "blocks").glob("*.rlp"))):
                    assert any(staged.glob("0-0x*"))
                    ensure_unpublished(call, height)
                    break
                if time.monotonic() >= next_check:
                    ensure_unpublished(call, height)
                    next_check = time.monotonic() + 1
                time.sleep(0.05)
        print(f"Interrupted staged Snap/2 target {height}", file=sys.stderr)
        if damaged:
            assert restored(damaged)
            for page, before in damaged.items():
                after = hashlib.sha256(page.read_bytes()).hexdigest()
                repairs.append(dict(packet=page.name, originalSha256=before, recoveredSha256=after))
            print(f"Recovered account and storage pages at {height}", file=sys.stderr)
            damaged.clear()
        if args.repair_pages and height == initial:
            damaged = damage_pages(staged)
    if args.repair_pages:
        assert len(repairs) == 2 and not damaged

    with start(directory, args.client, genesis, opts) as call:
        assert call("eth_getBlockByNumber", "earliest", False)["hash"] == anchor
        assert call("eth_chainId") == hex(chain_id)
        assert call("eth_blockNumber") == "0x0"
        choose(call, n if interrupts else initial)
        advanced = bool(interrupts) or not args.advance
        while call("eth_blockNumber") != hex(n):
            if time.monotonic() > deadline:
                raise TimeoutError("live Snap bootstrap did not reach the recorded Orbit head")
            if not advanced:
                progress = call("eth_syncing")
                if progress and progress.get("highestBlock") == hex(initial):
                    choose(call, n)
                    advanced = True
            time.sleep(1 if advanced else 0.1)
        assert advanced and call("eth_syncing") is False
        bounds = call("eth_capabilities")
        for key, expected in (("state", pivot), ("receipts", pivot + 1),
                              ("blocks", max(0, pivot - 256))):
            assert int(bounds[key]["oldestBlock"], 16) == expected, bounds

    # Release the provider's exclusive SQLite lock before reading its
    # receipts. The replica must now answer without any peer available.
    if provider is not None:
        provider.close()

    if args.during_audit:
        snap, rows = await_audit(args.verified, snap, targets, args.advance, deadline, args.network)

    # Restart offline. A full execution fallback or Snap/1 cannot satisfy
    # both the pivot floor and the pre-pivot block access list checks.
    with start(directory, args.client, genesis, ["--devnet", args.network]) as call:
        for tag in ("latest", "safe", "finalized"):
            block = call("eth_getBlockByNumber", tag, False)
            assert all(block[k] == snap[tag][k] for k in ("number", "hash", "stateRoot")), tag
        for i in range(first_list, pivot + 1):
            bal = call("debug_getRawBlockAccessList", hex(i))
            assert bal and bal != "0x", i
        txs = gas = 0
        for i in range(pivot, n + 1):
            block = call("eth_getBlockByNumber", hex(i), False)
            assert block["parentHash"] == rows[i - 1][1]
            assert rows[i] == [str(int(block["number"], 16)), block["hash"],
                               str(len(block["transactions"])), str(int(block["gasUsed"], 16)),
                               block["stateRoot"]], i
            if i == pivot:
                continue
            receipts = call("eth_getBlockReceipts", hex(i))
            assert [r["transactionHash"] for r in receipts] == block["transactions"], i
            # Bogota header gas is max(execution gas, state gas). Receipts
            # accumulate the per-transaction charge in a separate counter.
            running = 0
            for receipt in receipts:
                running += int(receipt["gasUsed"], 16)
                assert int(receipt["cumulativeGasUsed"], 16) == running, i
            txs += len(receipts)
            gas += int(rows[i][3])
    # Compare all retained pre-pivot BALs and every executed receipt byte
    # for byte against the unpruned full node, including typed envelopes.
    def readonly(path):
        return closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True))

    with readonly(directory / "chain.sqlite") as replica, readonly(args.full_db) as full:
        for i in range(first_list, n + 1):
            for prefix in (b"a",) if i <= pivot else (b"a", b"r"):
                key = prefix + bytes.fromhex(rows[i][1][2:])
                observed, expected = (db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
                                      for db in (replica, full))
                assert observed and observed == expected, (i, prefix)
    tail = "\n".join(" ".join(row) for row in rows[pivot:]) + "\n"
    return dict(network=args.network, chainId=chain_id, genesis=anchor, genesisSha256=spec_hash,
                initialTarget=initial, head=n, headHash=rows[n][1],
                **({"provider": "loopback"} if provider is not None else {}),
                **({"stagedDuringAudit": True} if args.during_audit else {}),
                pivot=pivot, pivotStateRoot=rows[pivot][4], retainedAccessLists=pivot - first_list + 1,
                interruptedTargets=interrupts,
                executedBlocks=n - pivot, transactions=txs, gasUsed=gas,
                pivotThroughHeadSha256=hashlib.sha256(tail.encode("ascii")).hexdigest(),
                verifiedRowsSha256=snap["matchingImportRowsSha256"],
                clientSha256=hashlib.sha256(args.client.read_bytes()).hexdigest(),
                **({"recoveredPages": repairs} if repairs else {}))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--network", choices=("orb-devnet-1", "orb-devnet-2"), default=orbit_sync.DEFAULT_NETWORK)
    p.add_argument("--verified", type=Path, default=Path(".cache/orbit-node"))
    p.add_argument("--full-db", type=Path, default=Path(".cache/orbit-node/chain.sqlite"))
    p.add_argument("--genesis", type=Path, default=Path(".cache/orbit-node/genesis.json"))
    sources = p.add_mutually_exclusive_group()
    sources.add_argument("--peers", type=Path, default=Path(".cache/orbit-node/peers.txt"))
    sources.add_argument("--loopback", action="store_true",
                         help="serve the stopped full node's data directory as the only peer")
    p.add_argument("--during-audit", type=Path, help="stage from orbit_sync.py --stage-snap FILE")
    p.add_argument("--transport", type=Path, default=Path("build/eth-rlpx"))
    p.add_argument("--advance", type=int, default=0, help="advance fork choice by N blocks mid-download")
    p.add_argument("--restart-every", type=int, default=0,
                   help="restart at each N-block advance instead of changing a running download")
    p.add_argument("--repair-pages", action="store_true",
                   help="damage one staged account and storage page between two interruptions")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--timeout", type=int, default=1200)
    args = p.parse_args()
    if not 0 <= args.advance <= 32 or not 1 <= args.jobs <= 64 or args.timeout < 1:
        p.error("expected 0..32 blocks of advancement, 1..64 jobs and a positive timeout")
    if args.restart_every and not 1 <= args.restart_every <= args.advance <= 31:
        p.error("--restart-every requires a step in 1..advance and at most 31 blocks of advancement")
    if args.repair_pages and not 0 < args.restart_every < args.advance:
        p.error("--repair-pages requires at least two staged interruptions")
    if args.during_audit and (args.loopback or not args.restart_every):
        p.error("--during-audit requires public peers and --restart-every")
    if not __debug__:
        p.error("this integration test requires Python assertions")
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as provider:
        if args.loopback:
            db = args.full_db.resolve(strict=True)
            if db.name != "chain.sqlite" or not db.is_file():
                p.error("--loopback requires a full node's chain.sqlite")
            snap, _ = inputs(args.verified, args.advance, args.network)
            if hashlib.sha256(args.genesis.read_bytes()).hexdigest() != orbit_sync.pins(args.network)[3]:
                p.error("incorrect Orbit genesis")
            flags = ["--devnet", args.network, "--p2p-port", "0", "--transport", args.transport,
                     "--jobs", str(args.jobs)]
            call = provider.enter_context(start(db.parent, args.client, args.genesis, flags))
            assert call("eth_getBlockByNumber", "latest", False)["hash"] == snap["latest"]["hash"]
            enode = call("admin_nodeInfo")["enode"]
            assert "@127.0.0.1:" in enode
            args.peers = Path(tmp) / "local-peer"
            args.peers.write_text(enode + "\n")
        print(json.dumps(check(args, Path(tmp), provider if args.loopback else None), indent=2))
