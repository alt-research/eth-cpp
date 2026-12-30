#!/usr/bin/env python3
"""Replay Engine X sibling paths and controls over loopback RLPx, ETH and Engine."""
import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

from upstream_vectors import reference_pins

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from engine import fc, start

FORKS = ("Paris", "Shanghai", "Cancun", "Prague", "Osaka", "BPO1", "BPO2", "Amsterdam", "Bogota")
HEADER_ERROR = "BlockException.INCORRECT_EXCESS_BLOB_GAS"
# These files contain every graph with multiple syncPayloads in the two
# pinned releases. Always announce every target of each selected graph.
SIBLINGS = {
    "PragueToOsakaAtTime15k": (
        "osaka/eip7594_peerdas/max_blob_per_tx/max_blobs_per_tx_fork_transition.json",
    ),
    "BPO2ToAmsterdamAtTime15k": (
        "amsterdam/eip2780_reduce_intrinsic_tx_gas/fork_transition/intrinsic_validity_across_amsterdam_transition.json",
        "amsterdam/eip7954_increase_max_contract_size/fork_transition/max_code_size_with_max_initcode_fork_transition.json",
        "amsterdam/eip7954_increase_max_contract_size/fork_transition/max_initcode_size_fork_transition.json",
        "amsterdam/eip7981_increase_access_list_cost/fork_transition/access_list_validity_across_amsterdam_transition.json",
        "amsterdam/eip8037_state_creation_gas_cost_increase/state_gas_fork_transition/tx_gas_above_cap_at_transition.json",
        "amsterdam/eip8037_state_creation_gas_cost_increase/state_gas_fork_transition/tx_total_gas_limit_cap_at_transition.json",
        "amsterdam/eip8038_state_access_gas_cost_increase/fork_transition/access_list_intrinsic_straddles_validity.json",
        "amsterdam/eip8038_state_access_gas_cost_increase/fork_transition/auth_intrinsic_at_transition.json",
    ),
    "AmsterdamToBogotaAtTime15k": (
        "bogota/eip8483_pq_material_registration/pq_registrations_during_fork/bal_item_allowance_starts_at_fork.json",
    ),
    "Bogota": (
        "bogota/eip8141_frame_transactions/proof_accounts/self_destructed_sender_cannot_replay_sponsored_transaction.json",
    ),
}
STATIC = ("Paris", "Shanghai", "Cancun", "Prague", "Osaka", "Amsterdam", "Bogota")


def payload(block):
    return block["params"][0]


def paths(entry, genesis):
    """Resolve authored ancestry from each target's parent, never by position."""
    authored = {payload(row)["blockHash"]: row for row in entry["engineNewPayloads"]}
    assert len(authored) == len(entry["engineNewPayloads"]), "ambiguous authored hash"
    for target in entry["syncPayloads"]:
        seen, path = set(), []
        parent = payload(target)["parentHash"]
        while parent != genesis:
            assert parent in authored and parent not in seen, ("broken ancestry", parent)
            seen.add(parent)
            path.append(authored[parent])
            parent = payload(path[-1])["parentHash"]
        assert path, "sync target has no authored ancestry"
        yield [*reversed(path), target]


def genesis_spec(entry, group):
    cfg = entry["config"]
    assert entry["network"] == cfg["network"] == group["network"]
    assert entry["preHash"] == group["groupHash"] and cfg["chainid"] == group["chainId"]
    chain = dict(chainId=int(group["chainId"], 16), terminalTotalDifficulty=0, londonBlock=0)
    start_fork, _, transition = entry["network"].partition("To")
    for fork in FORKS[1:FORKS.index(start_fork) + 1]:
        chain[fork.lower() + "Time"] = 0
    active = [start_fork]
    if transition:
        successor = FORKS[FORKS.index(start_fork) + 1]
        assert transition == successor + "AtTime15k"
        chain[successor.lower() + "Time"] = 15000
        active.append(successor)
    # Only the final schedule at a given timestamp takes effect. Preserve
    # the fixture values so the production client checks them at startup.
    chain["blobSchedule"] = {fork.lower(): cfg["blobSchedule"][fork] for fork in active
                             if FORKS.index(fork) >= FORKS.index("Cancun")}
    return dict(group["genesis"], config=chain, alloc=group["pre"])


@contextmanager
def serve(peer, folder, plan):
    graph = folder / "path.json"
    graph.write_text(json.dumps(plan))
    with subprocess.Popen([peer, graph], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert select.select([proc.stdout], [], [], 10)[0], "peer startup timeout"
            first = proc.stdout.readline()
            assert first, "Geth could not reconstruct the selected chain"
            setup = json.loads(first)
            assert urlsplit(setup["enode"]).hostname == "127.0.0.1"
            events = []
            yield setup, events
            rows, _ = proc.communicate("q", timeout=5)
            assert proc.returncode == 0
            events.extend(json.loads(row) for row in rows.splitlines())
        finally:
            if proc.poll() is None:
                proc.kill()


def run_path(client, helper, peer, spec, path, base=None, v6=False):
    genesis = spec["hash"]
    target = path[-1]
    head = payload(target)["blockHash"]
    assert not any("errorCode" in block for block in path)
    bad = next((i for i, block in enumerate(path) if block.get("validationError")), None)
    valid = bad is None
    expected = "VALID" if valid else "INVALID"
    latest = head if valid else payload(path[bad])["parentHash"]
    if v6:
        # Hegota devnet 1 predates V6. The final sync envelope contains
        # no transactions. Its block commitments are unchanged. An invalid
        # RLP transaction in a well-formed DATA list must be ignored.
        assert int(target["newPayloadVersion"]) == 5 and len(target["params"]) == 4
        assert int(target["forkchoiceUpdatedVersion"]) == 4 and not payload(target)["transactions"]
        target = dict(target, newPayloadVersion=6, forkchoiceUpdatedVersion=5,
                      params=[*target["params"], ["0xc0"]])
        path = [*path[:-1], target]
    version = int(target["newPayloadVersion"])
    submit = f"engine_newPayloadV{version}"
    choose = "engine_forkchoiceUpdatedV" + str(target["forkchoiceUpdatedVersion"])
    choice_args = (fc(head, genesis), None, None) if v6 else (fc(head, genesis), None)
    cfg = spec["config"]
    legacy = version == 5 and "bogotaTime" in cfg and int(payload(target)["timestamp"], 16) >= cfg["bogotaTime"]
    times = [v for k, v in cfg.items() if k.endswith("Time") and v]
    assert len(times) <= 1
    plan = dict(genesis=genesis, network=cfg["chainId"], path=[r["params"] for r in path],
                transition=times[0] if times else 0)
    raw_checked = 0
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        data = folder / "replica"
        data.mkdir()
        source = spec
        if base:
            # Every path gets an independent, writable genesis-only database.
            # Request copy-on-write where available for the 26k-account group.
            source = base / "test-genesis.json"
            src, dst = base / "chain.sqlite", data / "chain.sqlite"
            if sys.platform != "darwin" or subprocess.run(
                    ["cp", "-c", src, dst], stderr=subprocess.DEVNULL).returncode:
                shutil.copyfile(src, dst)
        with serve(peer, folder, plan) as (server, events):
            peers = folder / "peers"
            peers.write_text(server["enode"] + "\n")
            flags = ["--sync", "full", "--peers", peers, "--transport", helper, "--connections", "1"]
            if legacy:
                flags.append("--legacy-engine")
            with start(data, client, source, flags, keep_alive=True) as rpc:
                initial = rpc("eth_getBlockByNumber", "latest", False)
                assert initial["hash"] == genesis and initial["stateRoot"] == spec["stateRoot"], initial
                submitted = rpc(submit, *target["params"])
                assert submitted["status"] == "SYNCING", submitted
                choice = rpc(choose, *choice_args)["payloadStatus"]
                assert choice["status"] == "SYNCING", choice
                if v6:
                    assert submitted["inclusionListSatisfied"] is choice["inclusionListSatisfied"] is None
                deadline = time.monotonic() + 12
                while rpc("eth_syncing") is not False:
                    assert time.monotonic() < deadline, ("sync stalled", head)
                    time.sleep(0.03)
                if v6:
                    # Check retained results before a new submission can overwrite them.
                    before = rpc(choose, *choice_args)["payloadStatus"]
                for verdict in (rpc(submit, *target["params"]), rpc(choose, *choice_args)["payloadStatus"]):
                    assert verdict["status"] == expected and verdict["latestValidHash"] == latest, (
                        expected, latest, verdict)
                    if v6:
                        assert before["status"] == expected and before["latestValidHash"] == latest
                        assert verdict["inclusionListSatisfied"] is before["inclusionListSatisfied"]
                        assert verdict["inclusionListSatisfied"] is (True if valid else None)
                assert rpc("eth_getBlockByNumber", "latest", False)["hash"] == (head if valid else genesis)
                for i, block in enumerate(path):
                    item = payload(block)
                    h = item["blockHash"]
                    if not valid and i >= bad:
                        assert rpc("eth_getBlockByHash", h, False) is None
                        continue
                    assert rpc("debug_getRawBlock", h) == server["blocks"][i], ("raw mismatch", h)
                    raw_checked += 1
                    if "blockAccessList" in item:
                        assert rpc("debug_getRawBlockAccessList", h) == item["blockAccessList"]
    ancestors = [payload(r)["blockHash"] for r in path[:-1]]
    versions = [e["version"] for e in events if "version" in e]
    headers = [h for e in events for h in e.get("headers", [])]
    bodies = [h for e in events for h in e.get("bodies", [])]
    assert versions == [72 if cfg.get("osakaTime") == 0 else 71], events
    assert headers == ancestors[::-1], events
    assert bodies == ancestors[:len(bodies)], events
    # Preserve the pinned simulator's narrow rule. A fixture can have a
    # correct INVALID verdict but fail the required body coverage check.
    header_only = any(HEADER_ERROR in (block.get("validationError") or []) for block in path)
    required = [] if header_only else [
        payload(r)["blockHash"] for r in path[:-1]
        if payload(r)["transactions"] or payload(r).get("withdrawals")
    ]
    missing = [h for h in required if h not in bodies]
    return dict(status=expected, version=versions[0], legacy=legacy, headers=len(headers),
                bodies=len(bodies), missingBodies=missing, rawChecked=raw_checked, head=head,
                latestValidHash=latest, frameBlocks=server["frames"], reconstructed=len(path))


def selected(root, hegota):
    def cases(network, file):
        path = root / ("for_" + network.lower()) / file
        for name, entry in sorted(json.loads(path.read_bytes()).items()):
            assert entry["network"] == network
            yield name, entry

    files = [(n, "frontier/validation/transaction/tx_invalid_first_in_block.json") for n in STATIC]
    files += [(n, f) for n, group in SIBLINGS.items() for f in group]
    for network, file in files:
        if hegota or "Bogota" not in network:
            for name, entry in cases(network, file):
                if len(entry.get("syncPayloads") or []) > 1:
                    yield name, entry

    # Include header-judgeable invalidities, simple transitions and longer
    # BPO paths. These independent controls only have one target each.
    for network in ("Cancun", "Amsterdam", "Bogota"):
        if hegota or network != "Bogota":
            file = "cancun/eip4844_blobs/excess_blob_gas/invalid_excess_blob_gas_above_target_change.json"
            yield from cases(network, file)
    for network in ("ParisToShanghaiAtTime15k", "ShanghaiToCancunAtTime15k", "PragueToOsakaAtTime15k",
                    "AmsterdamToBogotaAtTime15k"):
        if hegota or "Bogota" not in network:
            file = "berlin/eip2929_gas_cost_increases/precompile_warming/precompile_warming.json"
            case, = (pair for pair in cases(network, file) if "address_0x0000000000000000000000000000000000000001-" in pair[0])
            yield case
    file = "prague/eip2935_historical_block_hashes_from_state/contract_deployment/system_contract_deployment.json"
    case, = (pair for pair in cases("CancunToPragueAtTime15k", file) if "-deploy_after_fork-nonzero_balance]" in pair[0])
    yield case
    file = "cancun/eip4844_blobs/excess_blob_gas_fork_transition/fork_transition_excess_blob_gas_post_blob_genesis.json"
    for network in ("OsakaToBPO1AtTime15k", "BPO1ToBPO2AtTime15k"):
        case, = (pair for pair in cases(network, file) if "-reserve_active-max_blobs_before_and_after-" in pair[0])
        yield case


def bogota_cases(fixtures):
    # Restrict the sweep to tests authored for the six Bogota EIPs,
    # including activation at time 15000. Keep all siblings in each graph.
    for file in sorted(fixtures.glob("for_*/bogota/eip*/**/*.json")):
        for name, entry in sorted(json.loads(file.read_bytes()).items()):
            assert entry["network"] in ("Bogota", "AmsterdamToBogotaAtTime15k")
            if entry.get("syncPayloads"):
                yield name, entry


def prepare_base(client, spec, base):
    base.mkdir()
    with start(base, client, spec, keep_alive=True) as rpc:
        block = rpc("eth_getBlockByNumber", "latest", False)
        assert block["hash"] == spec["hash"] and block["stateRoot"] == spec["stateRoot"]
    # A stopped node may still have committed pages in its WAL.
    db = sqlite3.connect(base / "chain.sqlite")
    try:
        assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        db.close()


def jobs_for(client, fixtures, cases, tmp):
    cached = {}
    for name, entry in cases:
        key = entry["preHash"]
        if key in cached:
            original, spec, base = cached[key]
            assert entry["config"] == original and entry["network"] == original["network"]
        else:
            file = fixtures / "pre_alloc" / (key + ".json")
            group = json.loads(file.read_bytes())
            spec = genesis_spec(entry, group)
            base = None
            if file.stat().st_size > 1 << 20:
                base = tmp / str(len(cached))
                prepare_base(client, spec, base)
                cached[key] = entry["config"], spec, base
        total = len(entry["syncPayloads"])
        for i, path in enumerate(paths(entry, spec["hash"])):
            yield name, i + 1, total, spec, path, base


def ordered_results(pool, jobs, count, run_one):
    # Limit resident fixture data and emit rows in fixture order.
    pending = deque()
    for job in jobs:
        pending.append(pool.submit(run_one, job))
        if len(pending) >= 2 * count:
            yield pending.popleft().result()
    while pending:
        yield pending.popleft().result()


def run(client, fixtures, helper, peer, bogota=False, jobs=1, v6=False):
    counts = Counter()
    hegota = (fixtures / "for_bogota").is_dir()
    assert hegota == (fixtures / "for_amsterdamtobogotaattime15k").is_dir()
    assert not bogota or hegota, "expected Hegota devnet 1 Engine X fixtures"
    cases = bogota_cases(fixtures) if bogota else selected(fixtures, hegota)

    def run_one(job):
        name, i, total, spec, path, base = job
        print(f"{name} target {i}/{total}", file=sys.stderr, flush=True)
        try:
            result = run_path(client, helper, peer, spec, path, base, v6)
        except Exception as exc:
            raise RuntimeError(f"{name} target {i}/{total}") from exc
        return name, i, total, result

    with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=jobs) as pool:
        work = jobs_for(client, fixtures, cases, Path(tmp))
        for name, i, total, result in ordered_results(pool, work, jobs, run_one):
            if v6:
                result["adaptedV6"] = True
                counts["adaptedV6"] += 1
            counts["graphs"] += i == 1
            counts["multiGraphs"] += i == 1 and total > 1
            print(json.dumps(dict(result, fixture=name, target=i)), flush=True)
            counts[result["status"]] += 1
            counts[f"eth{result['version']}"] += 1
            counts["verdicts"] += 1
            counts["wireCoverage"] += not result["missingBodies"]
            counts["multiTargets"] += total > 1
            for key in ("legacy", "headers", "bodies", "rawChecked", "frameBlocks", "reconstructed"):
                counts[key] += result[key]
    if bogota:
        assert (counts["graphs"], counts["multiTargets"], counts["verdicts"]) == (6396, 15, 6404), counts
    else:
        assert counts["multiTargets"] == (78 if hegota else 59), counts
        assert counts["verdicts"] == (91 if hegota else 69), counts
    print(json.dumps(counts, sort_keys=True))
    if counts["wireCoverage"] != counts["verdicts"]:
        raise SystemExit("WireX coverage mismatch. See missingBodies in the affected rows.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("fixtures", type=Path, help="blockchain_tests_engine_x with its pre_alloc groups")
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    parser.add_argument("--bogota", action="store_true",
                        help="all sync targets from the six Bogota EIP suites in Hegota devnet 1")
    parser.add_argument("--v6", action="store_true",
                        help="adapt Bogota targets to newPayloadV6 and forkchoiceUpdatedV5")
    parser.add_argument("--jobs", type=int, default=1, help="number of isolated paths in parallel")
    args = parser.parse_args()
    if args.v6 and not args.bogota:
        parser.error("--v6 requires --bogota")
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    if not __debug__:
        parser.error("checks require Python assertions")
    pin = reference_pins()["ethereum/go-ethereum"]
    repo = args.geth.resolve()
    env = dict(os.environ, GOPROXY="off", GOWORK="off", GOMAXPROCS="3", GIT_ALLOW_PROTOCOL="",
               GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")

    def git(*commands):
        return subprocess.check_output(["git", *commands], cwd=repo, env=env, text=True, timeout=20).strip()

    assert git("rev-parse", "HEAD") == pin and not git("status", "--porcelain"), "expected clean pinned Geth"
    with tempfile.TemporaryDirectory() as tmp:
        helper, peer = Path(tmp) / "eth-rlpx", Path(tmp) / "wirex"
        for name, binary in (("rlpx", helper), ("wirex", peer)):
            sources = sorted((ROOT / "tools/geth" / name).glob("*.go"))
            subprocess.run(["go", "build", "-mod=readonly", "-p", "3", "-o", binary, *sources],
                           cwd=repo, env=env, check=True, timeout=120)
        run(args.client.resolve(), args.fixtures, helper, peer, args.bogota, args.jobs, args.v6)


if __name__ == "__main__":
    main()
