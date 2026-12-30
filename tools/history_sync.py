#!/usr/bin/env python3
"""Resume mainnet execution from Geth-pinned Era1 files and trusted ERE checkpoints."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import fcntl
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import NamedTuple

import era1

SOURCE = "https://data.ethpandaops.io/era1/mainnet/"
SPAN = 8192
TERMINAL = 15_537_393
GIB = 1024**3


class Checkpoint(NamedTuple):
    last: int
    block_hash: str
    digest: str
    name: str


def ere_manifest(path, through):
    """Local, operator-trusted ERE tail. Each file ends at its own checkpoint."""
    if path is None:
        return {}
    entries = {}
    previous = None
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) != 4 or not re.fullmatch(r"[1-9][0-9]{0,8}", fields[0]):
            raise ValueError("expected LAST HASH SHA256 NAME in ERE manifest")
        entry = Checkpoint(int(fields[0]), *fields[1:])
        epoch = entry.last // SPAN
        if not (re.fullmatch(r"0x[0-9a-f]{64}", entry.block_hash)
                and re.fullmatch(r"[0-9a-f]{64}", entry.digest)
                and re.fullmatch(rf"mainnet-{epoch:05d}-{entry.block_hash[2:10]}(?:-noproofs)?\.ere",
                                 entry.name)):
            raise ValueError("invalid ERE checkpoint or filename")
        if previous is not None and previous + 1 != epoch * SPAN:
            raise ValueError("nonconsecutive ERE manifest")
        entries[epoch] = entry
        previous = entry.last
    if previous is None or previous < through:
        raise ValueError("ERE manifest does not cover --through")
    return entries


def manifest(geth):
    result = []
    for line in (geth / "internal/era/eradl/checksums_mainnet.txt").read_text().splitlines():
        digest, name = line.split()
        if not (re.fullmatch(r"[0-9a-f]{64}", digest) and
                re.fullmatch(rf"mainnet-{len(result):05d}-[0-9a-f]{{8}}\.era1", name)):
            raise ValueError("invalid or nonconsecutive pinned Era1 manifest")
        result.append((digest, name))
    if len(result) != TERMINAL // SPAN + 1:
        raise ValueError("incomplete pinned Era1 manifest")
    return result


def verified_file(entry, folder, offline, timeout):
    digest, name = entry
    path = (offline or folder) / name
    if not offline:
        subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", "--retry", "3",
                        "--connect-timeout", "20", "--max-time", "600", "--max-filesize",
                        str(2 * GIB), "-o", path, SOURCE + name], check=True, timeout=timeout())
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    if hasher.hexdigest() != digest:
        raise ValueError(f"SHA-256 mismatch in {name}")
    return path


def sync(args):
    # Path("./client") loses its leading ./, which would make subprocess
    # search PATH instead of executing the supplied local binary.
    client = args.client.resolve(strict=True)
    checkpoints = ere_manifest(args.ere_manifest, args.through)
    cutover = min(checkpoints) * SPAN if checkpoints else TERMINAL + 1
    interval = [] if args.commit_interval is None else ["--commit-interval", str(args.commit_interval)]
    if args.min_free_gib:
        interval.extend(["--min-free-gib", str(args.min_free_gib)])
    if args.progress:
        interval.append("--progress")
    deadline = time.monotonic() + args.max_seconds if args.max_seconds else None

    def remaining():
        if deadline is None:
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("history sync time limit reached")
        return left

    def space():
        if shutil.disk_usage(args.data).free < args.min_free_gib * GIB:
            raise OSError(f"less than {args.min_free_gib} GiB free on history volume")

    def run(*options):
        base = ["--checkpoint-id", args.checkpoint_id] if args.checkpoint_id else []
        if args.state_source:
            base.extend(["--state-source", args.state_source])
        return json.loads(subprocess.check_output(
            [client, "history", "--genesis", genesis, "--data", args.data, *base, *options],
            timeout=remaining()))

    if args.checkpoint_id and not (args.data / "chain.sqlite").is_file():
        raise ValueError("mainnet checkpoint database missing")
    args.data.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        lock = stack.enter_context((args.data / "history.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.state_source:
            # Share an existing driver's lock without creating files in a
            # read-only source. The client rechecks the pin on every open.
            source_lock = args.state_source / "history.lock"
            if source_lock.exists():
                shared = stack.enter_context(source_lock.open("rb"))
                fcntl.flock(shared, fcntl.LOCK_SH | fcntl.LOCK_NB)
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=args.data))).resolve()
        geth = era1.checkout(args.refs.resolve(), "ethereum/go-ethereum")
        entries = manifest(geth)
        helper = era1.build(geth, work, timeout=remaining())
        genesis = work / "genesis.json"
        era1.export(era1.parse_args(["--genesis", str(genesis)]), helper, timeout=remaining())
        head = 0
        if (args.data / "chain.sqlite").exists():
            status = run("--status")
            if args.checkpoint_id and status.get("checkpointId") != args.checkpoint_id:
                raise ValueError("stored history checkpoint differs from --checkpoint-id")
            head = status["number"]
            entry = checkpoints.get(head // SPAN)
            if entry and head == entry.last and status["hash"] != entry.block_hash:
                raise ValueError("stored head differs from trusted ERE checkpoint")
            print(json.dumps(dict(status, resumed=True)), flush=True)
        if head < args.through and min(args.through, cutover - 1) > max(head, TERMINAL):
            raise ValueError("gap between available mainnet history and ERE manifest")
        while head < args.through:
            first = (head + 1) // SPAN
            anchor = []
            source = args.offline
            if head + 1 >= cutover:
                # Keep each ERE's checkpoint independent, even for a partial
                # import. The helper validates the whole file before publication.
                entry = checkpoints[first]
                end = min(args.through, entry.last)
                files = [(entry.digest, entry.name)]
                source = args.ere_manifest.parent
                anchor = ["--archive-head", f"{entry.last}:{entry.block_hash}"]
            else:
                end = min(args.through, cutover - 1, (first + args.batch_eras) * SPAN - 1)
                files = entries[first:end // SPAN + 1]
            space()
            start_time = time.monotonic()
            with tempfile.TemporaryDirectory(dir=work) as batch:
                batch = Path(batch)
                with ThreadPoolExecutor(min(4, len(files))) as pool:
                    paths = list(pool.map(lambda e: verified_file(e, batch, source, remaining), files))
                space()
                chain = batch / "chain.rlp"
                export = era1.parse_args(["--chain", str(chain), "--start", str(head + 1), "--end",
                                          str(end), *anchor, *map(str, paths)])
                era1.export(export, helper, timeout=remaining())
                space()
                result = run("--chain", chain, "--jobs", str(args.jobs), *interval)
                if (result["number"] != end or result["imported"] != end - head
                        or result["alreadyPresent"] != 0):
                    raise ValueError(f"unexpected import result {result}")
                status = run("--status")
                if any(status[k] != result[k] for k in ("number", "hash", "stateRoot", "totalDifficulty")):
                    raise ValueError(f"reopened archive disagrees at {end}")
                print(json.dumps(dict(result, first=head + 1, seconds=round(time.monotonic() - start_time, 3))),
                      flush=True)
                head = end


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--checkpoint-id", help="trusted ID from history --export-checkpoint or --export-overlay")
    p.add_argument("--state-source", type=Path, help="read-only full archive behind an overlay")
    p.add_argument("--refs", type=Path, default=era1.ROOT / ".cache/refs")
    p.add_argument("--through", type=int, required=True, help="last block to verify, inclusive")
    p.add_argument("--offline", type=Path, help="read existing .era1 files from this directory only")
    p.add_argument("--ere-manifest", type=Path, help="trusted LAST HASH SHA256 NAME list beside local ERE files")
    p.add_argument("--batch-eras", type=int, default=1, help="combine up to 16 eras per import")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--commit-interval", type=int, help="maximum new blocks per durable commit (1..512)")
    p.add_argument("--progress", action="store_true", help="log each durable commit as JSON to stderr")
    p.add_argument("--min-free-gib", type=int, default=20,
                   help="check space before each stage and each durable block group")
    p.add_argument("--max-seconds", type=int, default=0, help="limit child processes, 0 for unlimited")
    args = p.parse_args()
    if args.checkpoint_id is not None and not re.fullmatch(r"0x[0-9a-f]{64}", args.checkpoint_id):
        p.error("invalid --checkpoint-id")
    if args.state_source and not args.checkpoint_id:
        p.error("--state-source requires --checkpoint-id")
    if args.through < 1 or (args.through > TERMINAL and not args.ere_manifest):
        p.error(f"--through must be positive and needs --ere-manifest above {TERMINAL}")
    if not 1 <= args.batch_eras <= 16 or not 1 <= args.jobs <= 64:
        p.error("use 1..16 eras and 1..64 jobs")
    if args.commit_interval is not None and not 1 <= args.commit_interval <= 512:
        p.error("--commit-interval must be in 1..512")
    if args.min_free_gib < 0 or args.max_seconds < 0:
        p.error("negative disk or time limit")
    return args


if __name__ == "__main__":
    try:
        sync(parse_args())
    except subprocess.TimeoutExpired:
        raise SystemExit("history sync time limit reached, rerun to resume") from None
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"history sync failed: {exc}") from None
