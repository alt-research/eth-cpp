#!/usr/bin/env python3
"""Sync a pinned public devnet from RLPx peers, anchored by fork choice."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import time
import urllib.request

import orbit

DEFAULT_NETWORK = "orb-devnet-1"
RECEIPT_PROGRESS_INTERVAL = 32
DORA = "https://dora.orb-devnet-1.ethpandaops.io/clients/execution"
BEACON = "https://beacon.orb-devnet-1.ethpandaops.io/eth/v1/beacon/execution_payload_envelopes/"
BOOTNODES = orbit.GENESIS.rsplit("/", 2)[0] + "/bootnodes.yaml"
BOOTNODES_SHA256 = "41f37e52d8fee3f99d1e6e1c527e88814aa080c05259c0e751e862fe399cbd6f"
GETH = Path(__file__).resolve().parents[1] / ".cache/refs/go-ethereum"


def networks():
    from public_devnet import NETWORKS
    return (DEFAULT_NETWORK, *NETWORKS)


def pins(network):
    if network == DEFAULT_NETWORK:
        return 708091751, orbit.ANCHOR, orbit.GENESIS, orbit.SPEC_SHA256
    from public_devnet import NETWORKS, REVISION
    name, chain, digest, anchor = NETWORKS[network]
    url = (f"https://raw.githubusercontent.com/ethpandaops/ethereum-devnets/{REVISION}/"
           f"networks/{name}/config/network-config/genesis.json")
    return chain, anchor, url, digest


def network_flags(network):
    return [] if network == DEFAULT_NETWORK else ["--network", network]


def rpc_batch(network, calls):
    if network == DEFAULT_NETWORK:
        return orbit.batch(calls)
    # orbit.batch is synchronous and uses a module-level endpoint. Restore
    # it before returning any rows to a caller, including generator consumers.
    previous = orbit.RPC
    try:
        orbit.RPC = f"https://rpc.{network}.ethpandaops.io/"
        return orbit.batch(calls)
    finally:
        orbit.RPC = previous


@contextmanager
def receipt_batches(network, keep_alive):
    """Keep a single HTTPS connection for sequential public receipt queries."""
    if not keep_alive or urllib.request.getproxies().get("https"):
        yield lambda calls: rpc_batch(network, calls)
        return
    if network not in networks():
        raise ValueError("unknown public devnet")
    conn = http.client.HTTPSConnection(f"rpc.{network}.ethpandaops.io", timeout=60)
    headers = {"Content-Type": "application/json", "Accept-Encoding": "gzip",
               "User-Agent": "eth-cpp-orbit-check/1"}

    def request(data):
        conn.request("POST", "/", body=data, headers=headers)
        return conn.getresponse()

    def post(data):
        # A previously used connection may have expired between batches.
        # Retry a read-only request once, only before receiving a response.
        reused = conn.sock is not None
        try:
            response = request(data)
        except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
            if not reused:
                raise
            conn.close()
            response = request(data)
        with response:
            if response.status != 200:
                raise ValueError(f"public RPC returned HTTP {response.status}")
            return orbit.rpc_body(response)

    try:
        yield lambda calls: orbit.batch(calls, post=post)
    except http.client.HTTPException as exc:
        raise ValueError(f"incomplete public RPC exchange: {exc}") from exc
    finally:
        conn.close()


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


def snapshot(network=DEFAULT_NETWORK):
    chain_id, anchor, _, _ = pins(network)
    method = "eth_getBlockByNumber"
    chain, origin, final, safe, head = rpc_batch(network, [("eth_chainId", [])] +
        [(method, [tag, False]) for tag in ("0x0", "finalized", "safe", "latest")])
    if int(chain, 16) != chain_id or origin["hash"] != anchor or origin["number"] != "0x0":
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
    if network != DEFAULT_NETWORK:
        by_height[0] = summary(origin)
    by_hash = {anchor: 0}
    for height, block in zip(heights, checkpoints):
        if (by_height.setdefault(height, block) != block or
                by_hash.setdefault(block["hash"], height) != height or
                (height == 0 and block["hash"] != anchor)):
            raise ValueError("inconsistent forkchoice checkpoints")
    snap = dict(observed=datetime.now(timezone.utc).isoformat(), genesis=anchor,
                finalized=checkpoints[0], safe=checkpoints[1], latest=checkpoints[2])
    if network != DEFAULT_NETWORK:
        snap.update(network=network, chainId=chain_id)
    return snap


class BeaconPending(ValueError):
    """A matching envelope still lacks non-optimistic finalization."""


def check_beacon(checkpoint, network=DEFAULT_NETWORK):
    slot = int(checkpoint["slotNumber"], 16)
    if network != DEFAULT_NETWORK and checkpoint["number"] == "0x0":
        if slot or checkpoint["hash"] != pins(network)[1]:
            raise ValueError("invalid genesis checkpoint")
        # The configured genesis allocation has no consensus payload envelope.
        print("Using pinned genesis, no beacon payload at slot zero", file=sys.stderr)
        return "genesis"
    endpoint = BEACON if network == DEFAULT_NETWORK else (
        f"https://beacon.{network}.ethpandaops.io/eth/v1/beacon/execution_payload_envelopes/")
    envelope = json.loads(orbit.download(endpoint + str(slot)))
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


def confirm_or_retry(snap, attempt, rounds):
    checkpoint = snap["finalized"]
    try:
        if "network" in snap:
            status = check_beacon(checkpoint, snap["network"])
            snap["beaconFinality"] = {"status": status or "confirmed"}
        else:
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
    network = snap.get("network", DEFAULT_NETWORK)
    tip = snap["latest"]
    tags = [tip["number"]]
    if latest:
        tags.append("latest")
    try:
        current = rpc_batch(network, [("eth_getBlockByNumber", [tag, False]) for tag in tags])
    except orbit.MissingHeight as exc:
        # A shorter chain can temporarily have no block at our old tip.
        # Never treat a hole below the current head as a successful check.
        finalized = int(snap["finalized"]["number"], 16)
        if exc.height <= finalized:
            raise
        head, = rpc_batch(network, [("eth_getBlockByNumber", ["latest", False])])
        if finalized <= int(head["number"], 16) < exc.height:
            return False
        raise
    return all(block["hash"] == tip["hash"] for block in current)


def prepare(args):
    _, _, genesis, digest = pins(args.network)
    args.data.mkdir(parents=True, exist_ok=True)
    spec = args.data / "genesis.json"
    raw = spec.read_bytes() if spec.exists() else orbit.download(genesis)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"incorrect {args.network} genesis file")
    if not spec.exists():
        orbit.save(spec, raw)
    return spec


def prepare_peers(args):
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
        available = discover(args.transport) if args.discv4 and args.network == DEFAULT_NETWORK else []
        dora = DORA if args.network == DEFAULT_NETWORK else (
            f"https://dora.{args.network}.ethpandaops.io/clients/execution")
        try:
            directory = peers(orbit.download(dora))
            available.extend(node for node in directory if node not in available)
        except OSError:
            if not available:
                raise
        if not available:
            raise ValueError("no public EL listeners, supply --peers FILE")
        orbit.save(args.peers, ("\n".join(available) + "\n").encode())


def separate_databases(primary, replay):
    first, second = (folder.resolve() / "chain.sqlite" for folder in (primary, replay))
    if first == second or (first.exists() and second.exists() and first.samefile(second)):
        raise ValueError("the verification database must be separate from the peer database")


def audit_command(client, data, jobs, network=DEFAULT_NETWORK):
    command = [client.resolve(), "audit", data / "chain.sqlite", data / "genesis.json",
               *network_flags(network)]
    if jobs > 1:
        command.extend(["--jobs", str(jobs)])
    return command


@contextmanager
def receipt_reader(client, data, network):
    """Reopen an audited DB with only an authenticated ephemeral loopback listener."""
    from geth_rpc_bench import Endpoint

    if not (data / "chain.sqlite").is_file():
        raise ValueError("missing audited database")
    with tempfile.TemporaryDirectory() as tmp:
        secret = Path(tmp) / "jwt.hex"
        key = os.urandom(32)
        orbit.save(secret, ("0x" + key.hex()).encode())
        flags = ["--orbit"] if network == DEFAULT_NETWORK else ["--devnet", network]
        cmd = [client.resolve(), "serve", "--data", data, "--genesis", data / "genesis.json",
               "--port", "0", "--jwt", secret, *flags]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as proc:
            try:
                if not select.select([proc.stdout], [], [], 60)[0]:
                    raise ValueError("receipt reader startup timed out")
                match = re.fullmatch(r"listening 127\.0\.0\.1:(\d+)", proc.stdout.readline().strip())
                if not match:
                    raise ValueError("receipt reader did not start")
                endpoint = Endpoint(int(match[1]), key)
                # Public queries between local reads can outlast the
                # server's one-second idle timeout. Avoid stale sockets.
                endpoint.headers["Connection"] = "close"
                try:
                    yield endpoint.call
                finally:
                    endpoint.conn.close()
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, cmd)


def receipt_prefix(args, snap, databases):
    rows, checkpoint, _ = _receipt_checkpoint(args, snap, databases)
    return rows, checkpoint


def _receipt_checkpoint(args, snap, databases):
    """Read a trusted exhaustive audit. A recent, partial window is never a prefix."""
    raw = Path(args.receipt_checkpoint).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    expected = getattr(args, "receipt_checkpoint_sha256", None)
    if expected is not None and digest != expected:
        raise ValueError("receipt checkpoint SHA256 mismatch")
    report = json.loads(raw)
    if isinstance(report, dict) and "partial" in report and (report["partial"] is not True or not expected):
        raise ValueError("partial receipt checkpoint requires a trusted SHA256")
    chain, genesis, _, _ = pins(args.network)
    for source in (report, snap):
        if (not isinstance(source, dict) or source.get("network", DEFAULT_NETWORK) != args.network or
                type(source.get("chainId")) is not int or source["chainId"] != chain or
                source.get("genesis") != genesis):
            raise ValueError("receipt checkpoint network, chain ID or genesis mismatch")

    def sha(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)

    def natural(value):
        return type(value) is int and value >= 0

    def check_row(row, number):
        if (not isinstance(row, dict) or row.get("number") != hex(number) or
                row.get("matchedExecution") is not True or not sha(row.get("sha256")) or
                any(not isinstance(row.get(k), str) or not re.fullmatch(r"0x[0-9a-f]{64}", row[k])
                    for k in ("hash", "receiptsRoot")) or
                any(not natural(row.get(k)) for k in ("count", "logs", "cumulativeGasUsed")) or
                (not row["count"] and (row["logs"] or row["cumulativeGasUsed"] or
                                       row["sha256"] != hashlib.sha256(b"[]").hexdigest()))):
            raise ValueError(f"invalid receipt checkpoint row at height {number}")

    # synced.json contains header checkpoints and a nested receiptChecks.
    # A standalone receipt audit instead carries its source digest and totals.
    nested = "receiptChecks" in report
    checks = report.get("receiptChecks", report)
    if (not isinstance(checks, dict) or type(checks.get("databases")) is not int or
            checks["databases"] != databases or not isinstance(checks.get("window"), list) or
            not checks["window"] or not isinstance(report.get("rechecked"), str) or
            datetime.fromisoformat(report["rechecked"]).tzinfo is None or
            (not nested and (not sha(report.get("sourceSHA256")) or "logs" not in report))):
        raise ValueError("incomplete receipt checkpoint evidence")
    rows = checks["window"]
    height = len(rows)
    current = int(snap["latest"]["number"], 16)
    if (height > current or (nested and (not natural(report.get("blocksAfterGenesis")) or
                                         report["blocksAfterGenesis"] != height)) or
            ("rpcVerifiedThrough" in report and report["rpcVerifiedThrough"] != height) or
            snap.get("blocksAfterGenesis", current) != current):
        raise ValueError("receipt checkpoint height mismatch")
    for number, row in enumerate(rows, 1):
        check_row(row, number)
    for field, key in (("transactions", "count"), ("logs", "logs")):
        if field == "logs" and field not in report:
            continue
        if not natural(report.get(field)) or report[field] != sum(row[key] for row in rows):
            raise ValueError(f"receipt checkpoint {field} total mismatch")
    for tag in ("latest", "finalized"):
        row = checks.get(tag)
        header = report.get(tag)
        if not isinstance(row, dict) or not isinstance(header, dict) or not isinstance(row.get("number"), str):
            raise ValueError(f"missing receipt checkpoint {tag}")
        n = int(row["number"], 16)
        check_row(row, n)
        if (not 0 <= n <= height or (tag == "latest" and n != height) or
                (tag == "finalized" and n > int(snap["finalized"]["number"], 16)) or
                any(row[k] != header.get(k) for k in ("number", "hash")) or
                (n and row != rows[n - 1]) or (not n and (row["hash"] != genesis or row["count"]))):
            raise ValueError(f"receipt checkpoint {tag} disagrees with window")
    return rows, dict(sha256=digest, through=height, hash=rows[-1]["hash"]), checks["finalized"]


def save_receipt_progress(directory, snap, databases, checkpoint, rows, finalized):
    """Publish only a contiguous prefix. Never replace an earlier checkpoint."""
    if not tip_matches(snap):
        raise ValueError("canonical head changed during receipt comparison")
    report = dict(partial=True, sourceSHA256=checkpoint["sha256"], checkpoint=checkpoint,
                  network=snap.get("network", DEFAULT_NETWORK), chainId=snap["chainId"],
                  genesis=snap["genesis"], rechecked=datetime.now(timezone.utc).isoformat(),
                  databases=databases, window=rows, latest=rows[-1], finalized=finalized,
                  transactions=sum(r["count"] for r in rows), logs=sum(r["logs"] for r in rows))
    raw = (json.dumps(report, separators=(",", ":")) + "\n").encode()
    digest = hashlib.sha256(raw).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (digest + ".json")
    with tempfile.NamedTemporaryFile(dir=directory) as out:
        out.write(raw)
        out.flush()
        os.fchmod(out.fileno(), 0o400)
        os.fsync(out.fileno())
        os.link(out.name, path)
    print(f"Receipt prefix through {len(rows)} SHA256 {digest} {path}", file=sys.stderr, flush=True)
    return path, digest


def verify_receipts(args, snap, *, on_progress=None):
    from contextlib import ExitStack
    from public_devnet import compare_receipts, identity

    nodes = [(args.client, args.data)]
    if args.verify_with:
        nodes.append((args.verify_with, args.verify_data))
    evidence = {"databases": len(nodes)}
    prefix = []
    progress = getattr(args, "receipt_progress_dir", None)
    if progress is not None and not (getattr(args, "receipt_checkpoint", None) and
                                     getattr(args, "receipt_checkpoint_sha256", None)):
        raise ValueError("receipt progress requires a SHA256-pinned checkpoint")
    if getattr(args, "receipt_checkpoint", None) is not None:
        prefix, evidence["checkpoint"], prior_final = _receipt_checkpoint(args, snap, len(nodes))

    def queries(number, key):
        return [("eth_getBlockByNumber", [number, False]), ("eth_getBlockByHash", [key, True]),
                ("eth_getBlockReceipts", [key]), ("eth_getBlockReceipts", [number])]

    def check(tag, number, key, checkpoint=None, replies=None, first=None):
        # Match both public lookup forms to a single block. A provider
        # can omit frame fields for just one of the two receipt queries.
        if replies is None:
            replies = fetch(queries(number, key))
        header, body, hashed, numbered = replies
        txs = body["transactions"]
        if (header["hash"] != key or header["number"] != number or
                (checkpoint and any(header[k] != checkpoint[k] for k in ("stateRoot", "slotNumber"))) or
                identity(header) != identity(body) or
                any(header[k] != body[k] for k in ("receiptsRoot", "logsBloom", "gasUsed")) or
                header["transactions"] != [tx["hash"] for tx in txs]):
            raise ValueError(f"{tag} receipt block disagrees with audit or canonical RPC")
        if (not isinstance(hashed, list) or len(hashed) != len(txs) or
                not isinstance(numbered, list) or len(numbered) != len(txs)):
            raise ValueError(f"{tag} receipts unavailable or incomplete")

        def lookups():
            for i, call in enumerate(readers):
                local = first if i == 0 and first is not None else call("eth_getBlockByNumber", tag, False)
                if (not local or identity(local) != identity(header) or
                        any(local[k] != header[k] for k in ("receiptsRoot", "logsBloom", "gasUsed", "transactions"))):
                    raise ValueError(f"reopened {tag} block differs from pinned RPC")
                yield call("eth_getBlockReceipts", key)
                yield call("eth_getBlockReceipts", number)
            yield numbered

        # Each local lookup must match the public hash lookup byte for byte
        # after sorting object keys. Consume one local response at a time.
        sources = lookups()
        result = compare_receipts(header, txs, next(sources), hashed, other_lookups=sources)
        for tx, row in zip(txs, hashed):
            if tx["type"] == "0x6":
                frames = row["frameReceipts"]
                fields = {"status", "executionGasUsed", "stateGasUsed", "gasUsed", "logs"}
                if (not re.fullmatch(r"0x[0-9a-f]{40}", row["payer"]) or not frames or
                        len(frames) != len(tx["frames"]) or
                        any(not isinstance(f, dict) or not fields <= f.keys() or
                            not isinstance(f["logs"], list) for f in frames)):
                    raise ValueError("incomplete frame receipts")
        return result, header["parentHash"]

    def check_prefix():
        # The receipt summaries omit parentHash. Bind every reused row to
        # the audited local histories and fetch the public boundary afresh.
        parent = snap["genesis"]
        for row in prefix:
            number = row["number"]
            headers = [call("eth_getBlockByNumber", number, False) for call in readers]
            if row is prefix[-1]:
                headers.extend(fetch([("eth_getBlockByNumber", [number, False])]))
                if len(headers) != len(readers) + 1:
                    raise ValueError("missing public receipt checkpoint boundary")
            for header in headers:
                if (not header or header["parentHash"] != parent or
                        any(header[k] != row[k] for k in ("number", "hash", "receiptsRoot")) or
                        not isinstance(header["transactions"], list) or
                        len(header["transactions"]) != row["count"]):
                    raise ValueError(f"receipt checkpoint disagrees with canonical block {number}")
            parent = row["hash"]

    def window_rows(numbers, batch):
        # Both directions use the same bounded lookups. Do not fetch
        # finalized receipts twice when the walk crosses that checkpoint.
        while numbers:
            if hex(numbers[0]) == final["number"]:
                yield evidence["finalized"], final_parent
                numbers = numbers[1:]
                continue
            pending, calls = [], []
            while numbers and len(pending) < batch and hex(numbers[0]) != final["number"]:
                tag = hex(numbers[0])
                local = readers[0]("eth_getBlockByNumber", tag, False)
                if not local or local["number"] != tag:
                    raise ValueError(f"missing local receipt block {tag}")
                pending.append((tag, local))
                calls.extend(queries(tag, local["hash"]))
                numbers = numbers[1:]
            replies = fetch(calls)
            if len(replies) != len(calls):
                raise ValueError("incomplete receipt batch")
            for i, (tag, local) in enumerate(pending):
                yield check(tag, tag, local["hash"], replies=replies[4 * i:4 * i + 4], first=local)

    with ExitStack() as stack:
        fetch = stack.enter_context(receipt_batches(args.network, getattr(args, "receipt_keep_alive", False)))
        readers = [stack.enter_context(receipt_reader(client, data, args.network)) for client, data in nodes]
        if any(call("eth_chainId") != hex(snap["chainId"]) for call in readers):
            raise ValueError("receipt reader chain ID mismatch")
        if prefix:
            check_prefix()
        head, final = snap["latest"], snap["finalized"]
        evidence["latest"], parent = check("latest", head["number"], head["hash"], head)
        if head["hash"] == final["hash"]:
            if any(head[k] != final[k] for k in ("number", "stateRoot", "slotNumber")):
                raise ValueError("receipt checkpoints disagree")
            for call in readers:
                if call("eth_getBlockByNumber", "finalized", False) != call("eth_getBlockByNumber", "latest", False):
                    raise ValueError("reopened finalized block differs from latest")
            evidence["finalized"], final_parent = evidence["latest"], parent
        else:
            evidence["finalized"], final_parent = check("finalized", final["number"], final["hash"], final)

        # Check reopened tags even when they also occur inside the window.
        window = getattr(args, "receipt_window", 0)
        if window or prefix:
            height = int(head["number"], 16)
            stop = len(prefix) if prefix else max(0, height - window)
            if prefix:
                for tag, previous in (("latest", parent), ("finalized", final_parent)):
                    row = evidence[tag]
                    n = int(row["number"], 16)
                    if n == 0 and row["hash"] != snap["genesis"]:
                        raise ValueError(f"receipt checkpoint disagrees with {tag} genesis")
                    if 0 < n <= stop and (row != prefix[n - 1] or
                            previous != (prefix[n - 2]["hash"] if n > 1 else snap["genesis"])):
                        raise ValueError(f"receipt checkpoint disagrees with rechecked {tag}")
            batch = getattr(args, "receipt_batch", 1)
            if not 1 <= batch <= 4:
                raise ValueError("expected 1 to 4 receipt blocks per batch")
            if progress is not None:
                safe = snap["safe"]
                finalized = int(final["number"], 16)
                if not finalized <= int(safe["number"], 16) <= height:
                    raise ValueError("inconsistent safe receipt height")
                public, = fetch([("eth_getBlockByNumber", [safe["number"], False])])
                for block in [public, *(call("eth_getBlockByNumber", "safe", False) for call in readers)]:
                    if not block or any(block[k] != safe[k] for k in ("number", "hash", "slotNumber", "stateRoot")):
                        raise ValueError("safe block differs from checkpoint")
                rows = list(prefix)
                for row, previous in window_rows(range(stop + 1, height), batch):
                    if previous != rows[-1]["hash"]:
                        raise ValueError(f"receipt window disagrees with parent at {row['number']}")
                    rows.append(row)
                    if ((len(rows) == height - 1 and row["hash"] != parent) or
                            (len(rows) == finalized - 1 and row["hash"] != final_parent)):
                        raise ValueError("receipt window disagrees with checkpoint parent")
                    if (len(rows) - stop) % RECEIPT_PROGRESS_INTERVAL == 0:
                        covered = evidence["finalized"] if finalized <= len(rows) else prior_final
                        saved = save_receipt_progress(progress, snap, len(nodes), evidence["checkpoint"],
                                                      rows, covered)
                        if on_progress is not None:
                            on_progress(*saved)
                if height > stop:
                    if parent != rows[-1]["hash"]:
                        raise ValueError("receipt window disagrees with latest parent")
                    rows.append(evidence["latest"])
                evidence["window"] = rows
            else:
                rows = [evidence["latest"]] if height > stop else []
                for row, previous in window_rows(range(height - 1, stop, -1), batch):
                    if row["hash"] != parent:
                        raise ValueError(f"receipt window disagrees with parent at {row['number']}")
                    rows.append(row)
                    parent = previous
                if len(rows) == height and height and parent != snap["genesis"]:
                    raise ValueError("receipt window disagrees with genesis")
                if prefix and height > stop and parent != prefix[-1]["hash"]:
                    raise ValueError("receipt window parent disagrees with checkpoint boundary")
                evidence["window"] = prefix + rows[::-1]
            if prefix and (len(evidence["window"]) != height or
                           sum(row["count"] for row in evidence["window"]) != snap["transactions"]):
                raise ValueError("receipt window disagrees with audited totals")
    if not tip_matches(snap):
        raise ValueError("canonical head changed during receipt comparison")
    return evidence


def verify_replay(args, snap, spec):
    """Replay the downloaded branch on a second client and check both canonical histories."""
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
    command = [args.verify_with.resolve(), "sync", *network_flags(args.network), "--db", replay / "chain.sqlite",
               "--genesis", replay_spec, "--cache", args.cache or args.data / "blocks",
               "--height", str(int(tip["number"], 16)), "--hash", tip["hash"],
               "--safe", snap["safe"]["hash"], "--finalized", snap["finalized"]["hash"],
               "--jobs", str(args.jobs), "--commit-interval", str(args.commit_interval)]
    # No peer or RPC connection participates in the second execution.
    subprocess.run(command, stdout=subprocess.DEVNULL, check=True)
    return check_rpc_history(args, snap)


def check_rpc_history(args, snap):
    """Compare each reopened database to the captured canonical RPC chain."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext, redirect_stdout
    import compare_orbit

    def audit(client, data, output):
        with output.open("wb") as rows:
            result = subprocess.run([*audit_command(client, data, args.audit_jobs, args.network), "--rows"],
                                    check=True, stdout=rows, stderr=subprocess.PIPE)
        report = json.loads(result.stderr)
        if report["chainId"] != pins(args.network)[0]:
            raise ValueError(f"{data} disagrees with chain ID")
        for name in ("genesis", "finalized", "safe", "latest"):
            if snap[name] != report[name]:
                raise ValueError(f"{data} disagrees with {name}")
        return report

    with tempfile.TemporaryDirectory(dir=args.data) as work:
        first, second = (Path(work) / name for name in ("peer", "replay"))
        if args.verify_with:
            with ThreadPoolExecutor(2) as pool:
                left = pool.submit(audit, args.client, args.data, first)
                right = pool.submit(audit, args.verify_with, args.verify_data, second)
                report = left.result()
                if report != right.result():
                    raise ValueError("independent audit reports disagree")
        else:
            report = audit(args.client, args.data, first)
        # A reorg can replace the tip between the Engine checkpoint and
        # the end of the second execution. Only that case is retryable.
        if not tip_matches(snap):
            return False
        with first.open() as a, (second.open() if args.verify_with else nullcontext()) as b, redirect_stdout(sys.stderr):
            try:
                fingerprint = compare_orbit.compare_rpc(report, a, b, args.rpc_cache,
                                                        save=args.rpc_cache is not None, network=args.network,
                                                        jobs=args.audit_jobs)
            except (compare_orbit.RpcMismatch, orbit.MissingHeight) as exc:
                if isinstance(exc, orbit.MissingHeight) and exc.height <= int(snap["finalized"]["number"], 16):
                    raise
                if not tip_matches(snap):
                    return False
                raise
        if not tip_matches(snap):
            return False
        if args.check_receipts:
            snap["receiptChecks"] = verify_receipts(args, snap | report)
        first.replace(args.data / "verified.rows")
        snap.update(report)
        if args.verify_with:
            snap["matchingImportRowsSha256"] = fingerprint
        else:
            snap["auditRowsSha256"] = fingerprint
            snap["rpcAuditDatabases"] = 1
        snap["rpcVerifiedThrough"] = report["blocksAfterGenesis"]
        return True


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--network", choices=networks(), default=DEFAULT_NETWORK)
    p.add_argument("--data", type=Path, help="database directory, defaults to a network-specific path")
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
    p.add_argument("--check-rpc", action="store_true",
                   help="compare all audited blocks and ordered transaction hashes with RPC")
    p.add_argument("--check-receipts", action="store_true",
                   help="compare reopened latest and finalized receipts with public RPC after audit")
    coverage = p.add_mutually_exclusive_group()
    coverage.add_argument("--receipt-window", type=int, default=0,
                          help="also compare the last N non-genesis blocks, including the head")
    coverage.add_argument("--receipt-checkpoint", type=Path,
                          help="extend a trusted exhaustive receipt report through the selected head")
    p.add_argument("--receipt-checkpoint-sha256", help="pin the exact bytes of --receipt-checkpoint")
    p.add_argument("--receipt-progress-dir", type=Path,
                   help="save resumable SHA256-pinned receipt prefixes every 32 new blocks")
    p.add_argument("--receipt-keep-alive", action="store_true",
                   help="reuse a direct HTTPS connection between public receipt batches")
    p.add_argument("--receipt-batch", type=int, choices=range(1, 5), default=1,
                   help="group up to four window blocks per public RPC request")
    p.add_argument("--verify-with", type=Path, help="independent replay client, plus per-height RPC checks")
    p.add_argument("--verify-data", type=Path, help="separate replay database directory")
    p.add_argument("--rpc-cache", type=Path, help="reuse and save checked finalized RPC blocks")
    p.add_argument("--stage-snap", type=Path,
                   help="publish a provisional Snap target while the second execution runs")
    p.add_argument("--rounds", type=int, default=6, help="bounded catch-up attempts")
    args = p.parse_args()
    if args.data is None:
        args.data = Path(".cache/orbit-node" if args.network == DEFAULT_NETWORK else f".cache/{args.network}-node")
    if args.discv4 and args.network != DEFAULT_NETWORK:
        p.error("--discv4 has pinned bootnodes only for orb-devnet-1")
    if not 1 <= args.audit_jobs <= 64:
        p.error("expected 1 to 64 audit jobs")
    if not 1 <= args.jobs <= 64 or args.rounds < 1:
        p.error("expected positive rounds and 1 to 64 jobs")
    if not 1 <= args.connections <= 8 or not 1 <= args.commit_interval <= 256:
        p.error("expected 1 to 8 connections and 1 to 256 blocks per commit")
    if bool(args.verify_with) != bool(args.verify_data):
        p.error("--verify-with and --verify-data must be set together")
    if args.receipt_window < 0:
        p.error("--receipt-window must be nonnegative")
    if args.receipt_checkpoint_sha256 is not None and (not args.receipt_checkpoint or
            not re.fullmatch(r"[0-9a-f]{64}", args.receipt_checkpoint_sha256)):
        p.error("--receipt-checkpoint-sha256 requires --receipt-checkpoint and a lowercase SHA256")
    if args.receipt_batch > 1 and not (args.receipt_window or args.receipt_checkpoint):
        p.error("--receipt-batch requires --receipt-window or --receipt-checkpoint")
    if args.receipt_progress_dir and not args.receipt_checkpoint_sha256:
        p.error("--receipt-progress-dir requires --receipt-checkpoint and --receipt-checkpoint-sha256")
    if args.receipt_window or args.receipt_checkpoint:
        args.check_receipts = True
    if args.receipt_keep_alive and not args.check_receipts:
        p.error("--receipt-keep-alive requires a receipt check")
    if args.check_receipts and not (args.audit or args.verify_with):
        p.error("--check-receipts requires --audit or --verify-with")
    if args.check_rpc and not (args.audit or args.verify_with):
        p.error("--check-rpc requires --audit or --verify-with")
    if args.rpc_cache and not (args.verify_with or args.check_rpc):
        p.error("--rpc-cache requires --check-rpc or --verify-with")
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
        snap = snapshot(args.network)
        tip = snap["latest"]
        number = int(tip["number"], 16)
        print(f"{snap['observed']} targeting {number} {tip['hash']}", file=sys.stderr)
        # sync commits the finalized label even when no blocks need importing
        # or the live head moves before we can recheck it.
        if not confirm_or_retry(snap, attempt, args.rounds):
            continue
        cmd = [args.client.resolve(), "sync", *network_flags(args.network), "--genesis", spec,
               "--cache", args.cache or args.data / "blocks", "--db", args.data / "chain.sqlite",
               "--connections", str(args.connections), "--commit-interval", str(args.commit_interval),
               "--jobs", str(args.jobs), "--height", str(number), "--hash", tip["hash"],
               "--safe", snap["safe"]["hash"], "--finalized", snap["finalized"]["hash"]]
        if number or args.network == DEFAULT_NETWORK:
            prepare_peers(args)
            cmd.extend(["--transport", args.transport, "--peers", args.peers])
        subprocess.run(cmd, check=True)
        if tip_matches(snap, latest=True):
            snap["rechecked"] = datetime.now(timezone.utc).isoformat()
            if not confirm_or_retry(snap, attempt, args.rounds):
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
            elif args.check_rpc:
                if not check_rpc_history(args, snap):
                    print(f"reorg at {number} during audit, refreshing fork choice", file=sys.stderr)
                    continue
            elif args.audit:
                result = json.loads(subprocess.check_output(
                    audit_command(args.client, args.data, args.audit_jobs, args.network)))
                if result["chainId"] != pins(args.network)[0]:
                    raise ValueError("database disagrees with chain ID")
                for name in ("genesis", "finalized", "safe", "latest"):
                    if snap[name] != result[name]:
                        raise ValueError("database disagrees with " + name)
                snap.update(result)
                if args.check_receipts:
                    snap["receiptChecks"] = verify_receipts(args, snap)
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
