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
from urllib.parse import urlsplit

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
    """Local, operator-trusted manifest. Each file ends at its own checkpoint."""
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


def parse_manifest(data):
    result = []
    for line in data.decode("ascii").splitlines():
        digest, name = line.split()
        if not (re.fullmatch(r"[0-9a-f]{64}", digest) and
                re.fullmatch(rf"mainnet-{len(result):05d}-[0-9a-f]{{8}}\.era1", name)):
            raise ValueError("invalid or nonconsecutive pinned Era1 manifest")
        result.append((digest, name))
    if len(result) != TERMINAL // SPAN + 1:
        raise ValueError("incomplete pinned Era1 manifest")
    return result


def manifest(geth):
    return parse_manifest(era1.read_checksums(geth / era1.CHECKSUMS))


def file_sha256(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def ere_url(value):
    """Accept an HTTPS directory. Only the pinned manifest supplies filenames."""
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.port == 0 or "?" in value or "#" in value or "\\" in value
            or any(ord(char) <= 32 or ord(char) == 127 for char in value)):
        raise argparse.ArgumentTypeError("expected an HTTPS directory without credentials, query or fragment")
    return value.rstrip("/") + "/"


def verified_file(entry, folder, source, timeout):
    digest, name = entry
    if isinstance(source, Path):
        path = source / name
    else:
        path = folder / name
        subprocess.run(["curl", "-q", "-fsSL", "--globoff", "--proto", "=https",
                        "--proto-redir", "=https", "--retry", "3",
                        "--connect-timeout", "20", "--max-time", "600", "--max-filesize",
                        str(2 * GIB), "-o", path, source + name], check=True, timeout=timeout())
    if file_sha256(path) != digest:
        raise ValueError(f"SHA-256 mismatch in {name}")
    return path


def check_audit(audit, chain, first, last, parent, tip, imported):
    # The reopened database must reconstruct the exact canonical RLP stream.
    # Include ommers in the count of proof-of-work seals up to the Merge.
    expected = dict(first=first, number=last, blocks=last - first + 1,
                    seals=max(0, min(last, TERMINAL) - first + 1) + audit["ommers"],
                    sha256OfBlocks="0x" + file_sha256(chain))
    if parent is not None:
        expected["parentHash"] = parent
    if last == tip["number"]:
        expected.update({k: tip[k] for k in ("hash", "stateRoot", "totalDifficulty")})
    if imported is not None:
        expected.update({k: imported[k] for k in ("transactions", "ommers")})
    for key, value in expected.items():
        if audit.get(key) != value:
            raise ValueError(f"archive audit disagrees on {key} at {first}-{last}")


class EraSlices:
    """One verified Era1 or anchored ERE for sequential offline calls."""
    limit = 128 << 20

    def __init__(self):
        self.key = self.raw = self.offsets = None

    @staticmethod
    def index(raw, count):
        # Match the client's bounded canonical outer RLP list framing.
        # The converter and client still decode and verify the blocks.
        offsets = [0]
        for _ in range(count):
            pos = offsets[-1]
            if pos >= len(raw) or not 0xf8 <= raw[pos] <= 0xfb:
                raise ValueError("missing block in verified Era1 stream")
            start = pos + 1
            body = start + raw[pos] - 0xf7
            if body > len(raw) or not raw[start]:
                raise ValueError("invalid block length in verified Era1 stream")
            size = int.from_bytes(raw[start:body], "big")
            if not 56 <= size <= 32 << 20 or body + size > len(raw):
                raise ValueError("invalid block size in verified Era1 stream")
            offsets.append(body + size)
        if offsets[-1] != len(raw):
            raise ValueError("trailing bytes in verified Era1 stream")
        return offsets

    def convert(self, helper, path, first, last, remaining, stderr, checkpoint=None):
        # Do not stage a whole era on the history volume. Retain no output
        # until the helper has verified the final accumulator and exited.
        command = [helper, "-start", str(first), "-end", str(last)]
        if checkpoint is not None:
            command.extend(["-archive-head", f"{checkpoint.last}:{checkpoint.block_hash}"])
        command.append(path)
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=stderr) as proc, \
                ThreadPoolExecutor(1) as pool:
            try:
                raw = pool.submit(proc.stdout.read, self.limit + 1).result(timeout=remaining())
                if len(raw) > self.limit:
                    proc.kill()
                    return None  # Use the ordinary verified range exporter.
                if proc.wait(timeout=remaining()):
                    raise subprocess.CalledProcessError(proc.returncode, command)
                return raw
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                raise

    def write(self, dest, begin, end, helper, helper_sha, path, entry, remaining, stderr, checkpoint=None):
        epoch = begin // SPAN
        first, last = max(1, epoch * SPAN), min(TERMINAL, (epoch + 1) * SPAN - 1)
        if checkpoint is not None:
            last = checkpoint.last
        if not first <= begin <= end <= last:
            return False
        # The caller checked the pinned manifest, private executable copy
        # and current source bytes again before every use, including hits.
        key = (entry, helper_sha, first, last, checkpoint)
        reused = self.key == key
        if not reused:
            self.key = self.raw = self.offsets = None
            raw = self.convert(helper, path, first, last, remaining, stderr, checkpoint)
            if raw is not None:
                if file_sha256(path) != entry[0]:
                    raise ValueError("archive changed during conversion")
                self.offsets = self.index(raw, last - first + 1)
                self.raw = raw
                self.fingerprint = hashlib.sha256(raw).hexdigest()
            self.key = key
        if self.raw is None:
            return False
        lo, hi = self.offsets[begin - first], self.offsets[end - first + 1]
        window = memoryview(self.raw)[lo:hi]
        with dest.open("xb") as out:
            out.write(window)
        digest = hashlib.sha256(window).hexdigest()
        if file_sha256(dest) != digest:
            raise ValueError("Era1 window differs from verified conversion")
        if stderr is not None:
            kind = "ERE" if checkpoint is not None else "Era1"
            stderr.write((f"{kind} {entry[1]} sha256={entry[0]} helper={helper_sha} "
                          f"RLP={self.fingerprint} range={begin}-{end} sha256={digest} "
                          f"reused={reused}\n").encode())
            stderr.flush()
        return True


def sync(args, *, slices=None, stderr=None):
    # Path("./client") loses its leading ./, which would make subprocess
    # search PATH instead of executing the supplied local binary.
    client = args.client.resolve(strict=True)
    cache = slices
    checkpoints = ere_manifest(args.ere_manifest, args.through)
    cutover = min(checkpoints) * SPAN if checkpoints else TERMINAL + 1
    interval = [] if args.commit_interval is None else ["--commit-interval", str(args.commit_interval)]
    if args.cache_mib is not None:
        interval.extend(["--cache-mib", str(args.cache_mib)])
    if args.min_free_gib:
        interval.extend(["--min-free-gib", str(args.min_free_gib)])
    if args.audit_import:
        interval.append("--audit-import")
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

    # Reuse only the operator's explicit pins and paths for every cold open.
    base = ["--checkpoint-id", args.checkpoint_id] if args.checkpoint_id else []
    if args.state_source:
        base.extend(["--state-source", args.state_source])
    if args.state_parent:
        base.extend(["--state-parent", args.state_parent, "--state-parent-id", args.state_parent_id])

    def run(*options):
        # If the driver dies during import, the client can still be committing.
        # Keep its locks until the last copy closes. Only history clients need
        # these descriptors, not the converter or download processes.
        return json.loads(subprocess.check_output(
            [client, "history", "--genesis", genesis, "--data", args.data, *base, *options],
            timeout=remaining(), stderr=stderr, pass_fds=lock_fds))

    def read_status():
        status = run("--status")
        if status.get("checkpointId") != args.checkpoint_id:
            raise ValueError("stored history checkpoint differs from --checkpoint-id")
        if status.get("requiresStateSource", False) is not bool(args.state_source):
            raise ValueError("stored history overlay differs from --state-source")
        if (status.get("requiresStateParent", False) is not bool(args.state_parent)
                or status.get("stateParentId") != args.state_parent_id):
            raise ValueError("stored history overlay parent differs from --state-parent or --state-parent-id")
        return status

    if args.checkpoint_id and not (args.data / "chain.sqlite").is_file():
        raise ValueError("mainnet checkpoint database missing")
    args.data.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        lock = stack.enter_context((args.data / "history.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_fds = (lock.fileno(),)
        # Share each existing driver's lock without creating files in a
        # read-only source. The client rechecks both pins on every open.
        for directory in (args.state_source, args.state_parent):
            if directory is None:
                continue
            source_lock = directory / "history.lock"
            if source_lock.exists():
                shared = stack.enter_context(source_lock.open("rb"))
                fcntl.flock(shared, fcntl.LOCK_SH | fcntl.LOCK_NB)
                lock_fds += (shared.fileno(),)
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=args.data))).resolve()
        if args.helper_dir:
            entries = parse_manifest(era1.read_checksums(args.helper_dir / era1.CHECKSUMS.name))
            # Run only the private copy whose bytes were checked against the
            # operator's build digest. The transfer directory may be reused.
            helper = work / "ethcpp-era1"
            shutil.copyfile(args.helper_dir / helper.name, helper)
            if file_sha256(helper) != args.helper_sha256:
                raise ValueError("Era1 helper SHA-256 mismatch")
            helper.chmod(0o700)
        else:
            geth = era1.checkout(args.refs.resolve(), "ethereum/go-ethereum")
            entries = manifest(geth)
            helper = era1.build(geth, work, timeout=remaining())
        genesis = work / "genesis.json"
        era1.export(era1.parse_args(["--genesis", str(genesis)]), helper, timeout=remaining())
        status = None
        head = 0
        if (args.data / "chain.sqlite").exists():
            status = read_status()
            head = status["number"]
            entry = checkpoints.get(head // SPAN)
            if entry and head == entry.last and status["hash"] != entry.block_hash:
                raise ValueError("stored head differs from trusted ERE checkpoint")
            print(json.dumps(dict(status, resumed=True)), flush=True)
        # A previous run may have committed part of an era before reporting
        # its audit. Recheck the requested prefix before extending that tip.
        cursor = head if args.audit_from is None else args.audit_from - 1
        if cursor > head or (status and cursor < status.get("checkpointNumber", 0)):
            raise ValueError("--audit-from must follow the checkpoint and leave no gap before new blocks")
        parent = status["hash"] if status and cursor == head else None
        if cursor < args.through and min(args.through, cutover - 1) > max(cursor, TERMINAL):
            raise ValueError("gap between available mainnet history and ERE manifest")
        while cursor < args.through:
            first = (cursor + 1) // SPAN
            anchor = []
            source = args.offline or SOURCE
            if cursor + 1 >= cutover:
                # Keep each ERE's checkpoint independent, even for a partial
                # import. The helper validates the whole file before publication.
                entry = checkpoints[first]
                end = min(args.through, entry.last)
                files = [(entry.digest, entry.name)]
                source = args.ere_url or args.ere_manifest.parent
                anchor = ["--archive-head", f"{entry.last}:{entry.block_hash}"]
            else:
                end = min(args.through, cutover - 1, (first + args.batch_eras) * SPAN - 1)
                files = entries[first:end // SPAN + 1]
            batch_end = end
            if args.window_blocks:
                end = min(batch_end, cursor + args.window_blocks)
            # An interrupted import can need two slices even without a
            # window limit. A single export should bypass the memory cache,
            # especially when a full era would overflow it and restart.
            local = args.offline and args.helper_dir and len(files) == 1
            if local and cache is None and (end < batch_end or cursor < head < end):
                cache = EraSlices()
            current = cache
            if end == batch_end:
                cache = slices  # Retain only a caller-supplied cache across archives.
            space()
            start_time = time.monotonic()
            with tempfile.TemporaryDirectory(dir=work) as batch:
                batch = Path(batch)
                with ThreadPoolExecutor(min(4, len(files))) as pool:
                    paths = list(pool.map(lambda e: verified_file(e, batch, source, remaining), files))
                space()

                def export_range(begin, last):
                    chain = batch / "chain.rlp"
                    if (local and current is not None and current.write(
                                chain, begin, last, helper, args.helper_sha256, paths[0], files[0],
                                remaining, stderr, checkpoints.get(first))):
                        return chain
                    export = era1.parse_args(["--chain", str(chain), "--start", str(begin), "--end",
                                              str(last), *anchor, *map(str, paths)])
                    era1.export(export, helper, timeout=remaining(), stderr=stderr)
                    # A split resume can overflow the slice cache even
                    # without explicit windows. Recheck each fallback read.
                    if (local and (current is not None or args.window_blocks)
                            and file_sha256(paths[0]) != files[0][0]):
                        raise ValueError("archive changed during conversion")
                    return chain

                def audit_range(begin, last, chain, imported=None):
                    audit = run("--audit", "--from", str(begin), "--through", str(last),
                                "--jobs", str(args.jobs))
                    check_audit(audit, chain, begin, last, parent, status, imported)
                    return audit

                if cursor < head:
                    old_end = min(head, end)
                    chain = export_range(cursor + 1, old_end)
                    audit = audit_range(cursor + 1, old_end, chain)
                    print(json.dumps(dict(audit=audit, imported=0)), flush=True)
                    parent = audit["hash"]
                    cursor = old_end
                    if cursor == end:
                        continue
                    # Reuse the checked input files for the remainder of this batch.
                    chain.unlink()
                    space()
                chain = export_range(head + 1, end)
                space()
                result = run("--chain", chain, "--jobs", str(args.jobs), *interval)
                if (result["number"] != end or result["imported"] != end - head
                        or result["alreadyPresent"] != 0):
                    raise ValueError(f"unexpected import result {result}")
                status = read_status()
                if any(status[k] != result[k] for k in ("number", "hash", "stateRoot", "totalDifficulty")):
                    raise ValueError(f"reopened archive disagrees at {end}")
                if args.audit_from is not None:
                    if args.audit_import:
                        check_audit(result["audit"], chain, head + 1, end, parent, status, result)
                    else:
                        result["audit"] = audit_range(head + 1, end, chain, result)
                    parent = result["hash"]
                print(json.dumps(dict(result, first=head + 1, seconds=round(time.monotonic() - start_time, 3))),
                      flush=True)
                cursor = head = end


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--checkpoint-id", help="trusted ID from history --export-checkpoint or --export-overlay")
    p.add_argument("--state-source", type=Path,
                   help="read-only full archive, portable checkpoint or pinned overlay at the base")
    p.add_argument("--state-parent", type=Path,
                   help="read-only full archive or portable checkpoint backing the source overlay")
    p.add_argument("--state-parent-id", help="trusted original checkpoint ID of the source overlay")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--refs", type=Path, default=era1.ROOT / ".cache/refs")
    source.add_argument("--helper-dir", type=Path, help="directory from era1.py --build-helper")
    p.add_argument("--helper-sha256", help="trusted converter digest from the build host")
    p.add_argument("--through", type=int, required=True, help="last block to verify, inclusive")
    p.add_argument("--audit-import", action="store_true",
                   help="reopen and audit new blocks in the import process (requires --audit-from)")
    p.add_argument("--audit-from", type=int,
                   help="check stored blocks against archive RLP from this height through the target")
    p.add_argument("--offline", type=Path, help="read existing .era1 files from this directory only")
    p.add_argument("--ere-manifest", type=Path, help="trusted local LAST HASH SHA256 NAME list")
    p.add_argument("--ere-url", type=ere_url,
                   help="fetch each pinned ERE from this HTTPS directory instead of beside the manifest")
    p.add_argument("--batch-eras", type=int, default=1, help="combine up to 16 eras per import")
    p.add_argument("--window-blocks", type=int,
                   help="reopen after at most this many offline Era1 or ERE blocks, reusing a verified conversion")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--commit-interval", type=int, help="maximum new blocks per durable commit (1..512)")
    p.add_argument("--cache-mib", type=int, help="SQLite writer page cache target in MiB (1..16384, default 64)")
    p.add_argument("--progress", action="store_true", help="log each durable commit as JSON to stderr")
    p.add_argument("--min-free-gib", type=int, default=20,
                   help="check space before each stage and each durable block group")
    p.add_argument("--max-seconds", type=int, default=0, help="limit child processes, 0 for unlimited")
    args = p.parse_args(argv)
    if (args.helper_dir is None) != (args.helper_sha256 is None):
        p.error("provide --helper-dir and --helper-sha256 together")
    if args.helper_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", args.helper_sha256):
        p.error("invalid --helper-sha256")
    if args.ere_url and (not args.ere_manifest or args.offline):
        p.error("--ere-url requires --ere-manifest and cannot be combined with --offline")
    if args.checkpoint_id is not None and not re.fullmatch(r"0x[0-9a-f]{64}", args.checkpoint_id):
        p.error("invalid --checkpoint-id")
    if args.state_source and not args.checkpoint_id:
        p.error("--state-source requires --checkpoint-id")
    if args.state_parent_id is not None and not re.fullmatch(r"0x[0-9a-f]{64}", args.state_parent_id):
        p.error("invalid --state-parent-id")
    if args.state_parent and not args.state_parent_id:
        p.error("--state-parent requires --state-parent-id")
    if args.state_parent_id and not args.state_parent:
        p.error("--state-parent-id requires --state-parent")
    if args.state_parent and not args.state_source:
        p.error("--state-parent requires --state-source")
    if args.state_parent and args.state_parent_id == args.checkpoint_id:
        p.error("--state-parent-id must differ from --checkpoint-id")
    if args.through < 1 or (args.through > TERMINAL and not args.ere_manifest):
        p.error(f"--through must be positive and needs --ere-manifest above {TERMINAL}")
    if args.audit_import and args.audit_from is None:
        p.error("--audit-import requires --audit-from")
    if args.audit_from is not None and not 1 <= args.audit_from <= args.through:
        p.error("--audit-from must be in 1..--through")
    if not 1 <= args.batch_eras <= 16 or not 1 <= args.jobs <= 64:
        p.error("use 1..16 eras and 1..64 jobs")
    if args.window_blocks is not None:
        if not 1 <= args.window_blocks <= SPAN:
            p.error(f"--window-blocks must be in 1..{SPAN}")
        if not args.offline or not args.helper_dir or args.batch_eras != 1:
            p.error("--window-blocks requires --offline, --helper-dir and a single era per batch")
    if args.commit_interval is not None and not 1 <= args.commit_interval <= 512:
        p.error("--commit-interval must be in 1..512")
    if args.cache_mib is not None and not 1 <= args.cache_mib <= 16384:
        p.error("--cache-mib must be in 1..16384")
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
