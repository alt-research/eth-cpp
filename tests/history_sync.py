"""Resume a mainnet import using pinned Nethermind and Nimbus samples, without HTTP."""
from contextlib import closing, ExitStack, redirect_stdout
import fcntl
import hashlib
import io
import json
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import history_sync
from history_sync import TERMINAL, check_audit

SAMPLES = Path(".cache/refs/nethermind/src/Nethermind/Nethermind.Era1.Test/testdata/mainnet")
ERE = Path(".cache/refs/nimbus-eth1/tests/replay/mainnet-00000-a6860fef.ere")


def check_comparison(tmp):
    chain = tmp / "source.rlp"
    chain.write_bytes(b"source bytes")
    tip = dict(number=TERMINAL + 2, hash="head", stateRoot="root", totalDifficulty="td")
    counts = dict(transactions=12, ommers=1)
    # The first two blocks and one ommer have seals. The two PoS blocks do not.
    row = dict(**tip, **counts, parentHash="parent", first=TERMINAL - 1, blocks=4, seals=3,
               sha256OfBlocks="0x" + hashlib.sha256(chain.read_bytes()).hexdigest())
    args = (chain, row["first"], tip["number"], "parent", tip, counts)
    check_audit(row, *args)
    for name, value in row.items():
        bad = {**row, name: value + 1 if isinstance(value, int) else "wrong"}
        if name == "ommers":
            bad["seals"] += 1
        try:
            check_audit(bad, *args)
        except ValueError as exc:
            assert f"on {name} at" in str(exc), exc
        else:
            raise AssertionError(f"accepted inconsistent {name}")
    chain.unlink()


def check_slices(client, tmp, options, first, extra):
    # The same process serves successive windows, but both SQLite and
    # the pinned archive are independently reopened on every call.
    db = tmp / "sliced"
    cache = history_sync.EraSlices()

    def run(begin, end, source=SAMPLES, helper=options, slices=cache):
        args = history_sync.parse_args(list(map(str, [client, "--data", db, "--through", end,
            "--offline", source, "--audit-from", begin, "--min-free-gib", 0, *helper])))
        out = io.StringIO()
        with redirect_stdout(out):
            history_sync.sync(args, slices=slices)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    with patch.object(cache, "convert", wraps=cache.convert) as convert:
        initial, = run(1, 127)
        assert initial["audit"] == first["audit"]
        for flags in ({"source": tmp}, {"helper": [*options[:-1], "0" * 64]}):
            try:
                run(128, 130, **flags)
            except ValueError as exc:
                assert "SHA-256 mismatch" in str(exc)
            else:
                raise AssertionError("slice cache bypassed input checks")
        resumed, prior, added = run(1, 130)
        assert resumed["number"] == 127 and prior["audit"] == first["audit"]
        assert added["audit"] == extra["audit"] and convert.call_count == 1
        full = cache.raw
        count = history_sync.SPAN - 1
        for bad in (full[:-1], full + b"\x00", b"\xf9\x00\x38" + full, b"\xf8\x37" + full):
            try:
                cache.index(bad, count)
            except ValueError:
                pass
            else:
                raise AssertionError("accepted invalid Era1 frame boundaries")
    # A bounded conversion that cannot fit must use the original helper
    # again, with the requested range and all archive checks intact.
    small = history_sync.EraSlices()
    small.limit = 1
    _, old = run(128, 130, slices=small)
    assert old["audit"] == extra["audit"] and small.raw is None
    # A failed accumulator check can come after stdout already contains
    # complete-looking RLP. Do not publish any of it on a nonzero exit.
    late = tmp / "late-failure"
    late.write_text(f"#!{sys.executable}\nimport sys\n"
                    "sys.stdout.buffer.write(b'\\xf8\\x38' + b'x' * 56)\nsys.exit(7)\n")
    late.chmod(0o700)
    try:
        cache.convert(late, SAMPLES, 1, 1, lambda: 10, None)
    except subprocess.CalledProcessError as exc:
        assert exc.returncode == 7
    else:
        raise AssertionError("failed converter published a slice")


def check_slice_boundary(tmp, bundle, sha):
    # A range ending just before the next era must not cause the first
    # block of the new era to reuse the previous conversion.
    converter = tmp / "boundary-helper"
    shutil.copyfile(bundle / "ethcpp-era1", converter)
    assert history_sync.file_sha256(converter) == sha
    converter.chmod(0o700)
    era1 = history_sync.era1
    entries = history_sync.parse_manifest(era1.read_checksums(bundle / era1.CHECKSUMS.name))
    cache = history_sync.EraSlices()
    paths, slices = [], []
    for height in (8191, 8192):
        entry = entries[height // history_sync.SPAN]
        path = history_sync.verified_file(entry, tmp, SAMPLES, lambda: 30)
        dest = tmp / f"{height}.rlp"
        assert cache.write(dest, height, height, converter, sha, path, entry, lambda: 30, None)
        paths.append(path)
        slices.append(dest.read_bytes())
    combined = tmp / "boundary.rlp"
    export = era1.parse_args(["--chain", str(combined), "--start", "8191", "--end", "8192",
                              *map(str, paths)])
    era1.export(export, converter, timeout=60)
    assert all(slices) and b"".join(slices) == combined.read_bytes()


def check_download(client, tmp, listing, tip):
    # Intercept only curl. The manifest, converter, importer and audits
    # all run against the original Nimbus archive.
    db = tmp / "download"
    url = "https://archive.example/mainnet"
    flags = ["history_sync.py", client, "--data", str(db), "--min-free-gib", "0",
             "--through", "130", "--audit-from", "1", "--ere-manifest", str(listing),
             "--ere-url", url]
    run = subprocess.run
    downloads = []

    def fetch(cmd, **kwargs):
        if cmd[0] != "curl":
            return run(cmd, **kwargs)
        assert cmd[-1] == url + "/" + ERE.name
        for flag in ("--proto", "--proto-redir"):
            assert cmd[cmd.index(flag) + 1] == "=https"
        path = Path(cmd[cmd.index("-o") + 1])
        assert path.name == ERE.name and db.resolve() in path.parents
        downloads.append(path)
        if len(downloads) == 1:
            path.write_bytes(b"damaged")
        else:
            shutil.copyfile(ERE, path)
        return subprocess.CompletedProcess(cmd, 0)

    out = io.StringIO()
    with patch.object(sys, "argv", flags), patch.object(subprocess, "run", fetch), redirect_stdout(out):
        args = history_sync.parse_args()
        try:
            history_sync.sync(args)
        except ValueError as exc:
            assert "SHA-256 mismatch" in str(exc), exc
        else:
            raise AssertionError("accepted a damaged ERE download")
        assert not (db / "chain.sqlite").exists()
        assert len(downloads) == 1 and not downloads[0].exists()
        history_sync.sync(args)
    assert len(downloads) == 2 and not downloads[1].exists()
    fresh = json.loads(out.getvalue())
    assert fresh["audit"]["blocks"] == 130 and fresh["audit"]["hash"] == tip["hash"]
    assert all(fresh[key] == tip[key] for key in ("number", "hash", "totalDifficulty", "stateRoot"))


def check_client_locks(client, layer, flags, through):
    # Use the real converter and --status. Interrupt only the driver's wait
    # for --chain, retaining ownership of the child so the test can reap it.
    class InterruptedDriver(Exception):
        pass

    client = Path(client).resolve()
    args = history_sync.parse_args(list(map(str, [client, "--data", layer, "--through", through,
        "--offline", SAMPLES, "--min-free-gib", 0, *flags])))
    check_output = subprocess.check_output
    child = None

    def interrupt(command, **kwargs):
        nonlocal child
        if command[0] != client or "--chain" not in command:
            return check_output(command, **kwargs)
        # Forward the actual spawn options, including pass_fds if present.
        kwargs.pop("timeout", None)
        wait = "import sys; print('ready', flush=True); sys.stdin.buffer.read(1)"
        child = children.enter_context(subprocess.Popen(
            [sys.executable, "-I", "-c", wait], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kwargs))
        raise InterruptedDriver

    destination = layer / "history.lock"
    sources = [path / "history.lock" for path in (args.state_source, args.state_parent) if path]
    with ExitStack() as children:
        with patch.object(subprocess, "check_output", interrupt), redirect_stdout(io.StringIO()):
            try:
                history_sync.sync(args)
            except InterruptedDriver:
                pass
        # The driver closed its copies. Wait until exec has dropped all
        # non-inherited descriptors before probing the two lock modes.
        assert child and select.select([child.stdout], [], [], 10)[0]
        assert child.stdout.readline() == b"ready\n"
        for path in (destination, *sources):
            mode = fcntl.LOCK_SH if path == destination else fcntl.LOCK_EX
            with path.open("rb") as probe:
                try:
                    fcntl.flock(probe, mode | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise AssertionError(f"lost history lock on {path} during import")
        for path in sources:
            with path.open("rb") as reader:
                fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
        child.stdin.close()
        assert child.wait(timeout=10) == 0
    for path in (destination, *sources):
        with path.open("rb") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)


def check_parent_reopen(client, layer, flags):
    # Change only the parent's ID reported by the cold reader after import.
    # Matching execution fields alone must not publish a successful batch.
    args = history_sync.parse_args(list(map(str, [client, "--data", layer, "--through", 136,
        "--offline", SAMPLES, "--min-free-gib", 0, *flags])))
    check_output = subprocess.check_output
    seen = []

    def change_pin(command, **kwargs):
        raw = check_output(command, **kwargs)
        if "--status" not in command:
            return raw
        status = json.loads(raw)
        seen.append(status["number"])
        assert status["stateParentId"] == args.state_parent_id
        if len(seen) == 2:
            status["stateParentId"] = args.checkpoint_id
            return json.dumps(status).encode()
        return raw

    with patch.object(subprocess, "check_output", change_pin), redirect_stdout(io.StringIO()) as out:
        try:
            history_sync.sync(args)
        except ValueError as exc:
            assert "--state-parent-id" in str(exc), exc
        else:
            raise AssertionError("accepted a changed parent ID after import")
    assert seen == [135, 136] and json.loads(out.getvalue())["resumed"]


def check(client, tmp):
    check_comparison(tmp)
    db = tmp / "db"

    (tmp / "local-client").symlink_to(Path(client).resolve(strict=True))

    def sync(end, *flags, source=SAMPLES, error=None, progress=None):
        cmd = [sys.executable, Path("tools/history_sync.py").resolve(), "./local-client",
               "--data", db, "--through", str(end), "--offline", source.resolve(),
               "--min-free-gib", "0", *flags]
        if progress is not None:
            cmd.append("--progress")
        result = subprocess.run(cmd, cwd=tmp, text=True, capture_output=True)
        updates = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
        if progress is not None:
            progress.extend(updates)
        else:
            assert not updates
        if error is not None:
            assert result.returncode and error in result.stderr, result
            return
        assert result.returncode == 0, result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    sync(15_537_394, error="--through")
    for invalid in ("0", "4"):
        sync(3, "--audit-from", invalid, error="--audit-from")
    sync(3, "--audit-from", "2", error="leave no gap")
    for value in ("0", "513"):
        sync(1, "--commit-interval", value, error="--commit-interval")
    for value in ("0", "-1", "16385", "one"):
        sync(1, "--cache-mib", value, error="--cache-mib")
    sync(1, "--min-free-gib", "1000000000", error="free on history volume")
    bad = tmp / "mainnet-00000-5ec1ffb8.era1"
    bad.write_bytes(b"damaged")
    sync(1, source=tmp, error="SHA-256 mismatch")
    assert not (db / "chain.sqlite").exists()
    first, = sync(127, "--commit-interval", "512", "--cache-mib", "128", "--audit-from", "1")
    assert first["first"] == 1 and first["number"] == first["imported"] == 127
    assert first["audit"]["first"] == 1 and first["audit"]["blocks"] == 127
    assert first["audit"]["seals"] == 127 + first["ommers"]
    assert first["audit"]["hash"] == first["hash"]
    # A completed target still requires the source file when rechecking.
    sync(127, "--audit-from", "1", source=tmp, error="SHA-256 mismatch")
    # A damaged earlier mapping must stop the driver before any new writes.
    with closing(sqlite3.connect(db / "chain.sqlite")) as conn, conn:
        original = conn.execute("SELECT v FROM kv WHERE k=?", (b"n23",)).fetchone()[0]
        conn.execute("UPDATE kv SET v=(SELECT v FROM kv WHERE k=?) WHERE k=?", (b"n22", b"n23"))
    sync(130, "--audit-from", "1", error="inconsistent canonical block")
    with closing(sqlite3.connect(db / "chain.sqlite")) as conn, conn:
        assert conn.execute("SELECT v FROM kv WHERE k=?", (b"latest",)).fetchone()[0].hex() == first["hash"][2:]
        conn.execute("UPDATE kv SET v=? WHERE k=?", (original, b"n23"))
    sync(130, source=tmp, error="SHA-256 mismatch")
    commits = []
    floor = "1" if shutil.disk_usage(db).free >= 2 * 1024**3 else "0"
    resume, tip = sync(130, "--commit-interval", "1", "--min-free-gib", floor, progress=commits)
    assert [row["number"] for row in commits] == [128, 129, 130]
    assert [row["imported"] for row in commits] == [1, 2, 3]
    assert all(row["committed"] is True for row in commits)
    assert all(tip[k] == v for k, v in commits[-1].items() if k != "committed")
    assert resume["resumed"] and resume["hash"] == first["hash"]
    assert tip["first"] == 128 and tip["number"] == 130 and tip["imported"] == 3
    assert tip["hash"] == "0x2807e7d5796039fa4040c5db859dc599b7ac73de38978af8ee01667fb04ec5c0"
    archive = db
    db = tmp / "standalone"
    bundle = tmp / "converter"
    build = [sys.executable, "tools/era1.py", "--build-helper", bundle]
    sha = subprocess.check_output(build, text=True).strip()
    executable = bundle / "ethcpp-era1"
    assert hashlib.sha256(executable.read_bytes()).hexdigest() == sha
    assert subprocess.run(build, capture_output=True).returncode != 0
    options = ["--helper-dir", bundle, "--helper-sha256", sha]
    sync(127, *options[:2], error="together")
    sync(127, *options[2:], error="together")
    sync(127, *options[:-1], "abc", error="invalid --helper-sha256")
    sync(127, *options[:-1], "0" * 64, error="helper SHA-256 mismatch")
    manifest = bundle / "checksums_mainnet.txt"
    saved = manifest.read_bytes()
    manifest.write_bytes(saved[:-1])
    sync(127, *options, error="manifest SHA-256 mismatch")
    manifest.write_bytes(saved)
    assert not (db / "chain.sqlite").exists()
    # A copy from the build host need not retain its executable bit.
    executable.chmod(0o600)
    copy, = sync(127, *options, "--audit-from", "1")
    assert copy["audit"] == first["audit"]
    # One ordinary offline batch straddles the durable tip. Authenticate
    # the archive once for the retained prefix and the missing suffix.
    def checked_batch(end, *extra_flags, source=SAMPLES):
        flags = [client, "--data", db, "--through", end, "--offline", source,
                 "--min-free-gib", 0, *options, "--audit-from", 1, *extra_flags]
        args = history_sync.parse_args(list(map(str, flags)))
        with redirect_stdout(io.StringIO()) as output:
            history_sync.sync(args)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    # Force the split resume down the streaming fallback. A change during
    # the second export must stop the import before block 128 is committed.
    changing = tmp / "changing"
    changing.mkdir()
    sample = changing / bad.name
    shutil.copyfile(SAMPLES / sample.name, sample)
    export = history_sync.era1.export

    def change_suffix(args, *pos, **kwargs):
        result = export(args, *pos, **kwargs)
        if args.start == 128:
            with sample.open("ab") as out:
                out.write(b"x")
        return result

    with patch.object(history_sync.EraSlices, "limit", 1), \
            patch.object(history_sync.era1, "export", change_suffix):
        try:
            checked_batch(130, source=changing)
        except ValueError as exc:
            assert "archive changed during conversion" in str(exc), exc
        else:
            raise AssertionError("accepted changed archive during split resume")
    convert = history_sync.EraSlices.convert
    with patch.object(history_sync.EraSlices, "convert", autospec=True, side_effect=convert) as calls:
        again, audited, extra = checked_batch(130)
        calls.assert_called_once()
    assert again["hash"] == first["hash"] and audited["audit"] == first["audit"]
    assert extra["hash"] == tip["hash"] and extra["audit"]["parentHash"] == first["hash"]
    # A single unsplit window needs no cache, even with a tiny memory cap.
    with patch.object(history_sync.EraSlices, "convert", side_effect=AssertionError("unused conversion")):
        _, full = checked_batch(130, "--window-blocks", 8192)
        assert full["audit"]["number"] == 130 and full["audit"]["hash"] == tip["hash"]
    check_slices(client, tmp, options, first, extra)
    check_slice_boundary(tmp, bundle, sha)
    db = tmp / "windows"
    for bad_window in ("0", "8193"):
        sync(130, *options, "--window-blocks", bad_window, error="--window-blocks")
    sync(130, "--window-blocks", "127", error="--helper-dir")
    sync(130, *options, "--window-blocks", "127", "--batch-eras", "2", error="single era")
    assert not db.exists()
    windows = [*options, "--window-blocks", "127", "--audit-from", "1"]
    initial, final = sync(130, *windows)
    assert initial["audit"] == first["audit"] and final["audit"] == extra["audit"]
    assert [initial["imported"], final["imported"]] == [127, 3]
    recovered, left, right = sync(130, *windows)
    assert recovered["resumed"] and recovered["hash"] == tip["hash"]
    assert left == dict(imported=0, audit=first["audit"])
    assert right == dict(imported=0, audit=extra["audit"])
    # Simulate a durable commit just short of the first reopen boundary.
    db = tmp / "combined-window"
    sync(130, *options, "--audit-import", error="requires --audit-from")
    prefix, = sync(125, *windows, "--audit-import")
    again, retained, suffix, end = sync(130, *windows, "--audit-import")
    assert again["resumed"] and retained == dict(imported=0, audit=prefix["audit"])
    assert suffix["audit"]["parentHash"] == prefix["hash"] and suffix["audit"]["number"] == 127
    assert end["audit"] == extra["audit"]
    # A crash after the last durable commit may leave no audit report.
    # A replay at the same target still checks every range, without writes.
    progress = []
    complete, left, right = sync(130, *windows, "--audit-import", progress=progress)
    assert not progress and complete["resumed"] and complete["hash"] == tip["hash"]
    assert left == dict(imported=0, audit=first["audit"])
    assert right == dict(imported=0, audit=extra["audit"])
    with closing(sqlite3.connect(db / "chain.sqlite")) as conn, conn:
        conn.execute("UPDATE kv SET v=(SELECT v FROM kv WHERE k=?) WHERE k=?", (b"n22", b"n23"))
    sync(130, *windows, "--audit-import", error="inconsistent canonical block")
    db = tmp / "interrupted-window"
    seed, = sync(125, *windows)
    with closing(sqlite3.connect(db / "chain.sqlite")) as conn, conn:
        saved = conn.execute("SELECT v FROM kv WHERE k=?", (b"n23",)).fetchone()[0]
        conn.execute("UPDATE kv SET v=(SELECT v FROM kv WHERE k=?) WHERE k=?", (b"n22", b"n23"))
    sync(130, *windows, error="inconsistent canonical block")
    with closing(sqlite3.connect(db / "chain.sqlite")) as conn, conn:
        assert conn.execute("SELECT v FROM kv WHERE k=?", (b"latest",)).fetchone()[0].hex() == seed["hash"][2:]
        conn.execute("UPDATE kv SET v=? WHERE k=?", (saved, b"n23"))
    resumed, retained, suffix, end = sync(130, *windows)
    assert resumed["hash"] == seed["hash"] and resumed["number"] == 125
    assert retained == dict(imported=0, audit=seed["audit"])
    assert suffix["first"] == 126 and suffix["imported"] == 2 and suffix["number"] == 127
    assert suffix["audit"]["parentHash"] == seed["hash"] and suffix["hash"] == first["hash"]
    assert end["imported"] == 3 and end["audit"] == extra["audit"]
    db = archive
    again, = sync(130, source=tmp)
    for key in ("number", "hash", "totalDifficulty", "stateRoot"):
        assert again[key] == tip[key]
    _, verified = sync(127, "--audit-from", "1")
    assert verified == dict(imported=0, audit=first["audit"])
    # The entire Nimbus ERE must match the trusted checkpoint, even when
    # importing only the first few blocks or resuming a partial Era1 import.
    listing = tmp / "checkpoints.txt"
    flags = ["--ere-manifest", str(listing)]
    (tmp / ERE.name).symlink_to(ERE.resolve(strict=True))
    digest = hashlib.sha256(ERE.read_bytes()).hexdigest()
    head = "0xa6860fefa339c963e1bb622526cc8dd4344eedd2a9b969e74de5cccc445fbed4"
    row = f"8191 {head} {digest} {ERE.name}\n"
    for invalid, error in [
        ("", "does not cover"),
        (row + row, "nonconsecutive"),
        (row.replace(ERE.name, "../" + ERE.name), "invalid ERE checkpoint"),
        (row.replace("00000-", "00001-"), "invalid ERE checkpoint"),
        (row.replace(digest, "0" * 64), "SHA-256 mismatch"),
        (row.replace(head, head[:-1] + "5"), "trusted checkpoint"),
        (row.replace("8191", "8190", 1), "trusted checkpoint"),
    ]:
        listing.write_text(invalid)
        sync(131, *flags, source=tmp, error=error)
    listing.write_text(row)
    sync(8192, *flags, error="does not cover")
    for url in ("http://example.org", "https://", "https://example.org/path?name=",
                "https://example.org/#fragment", "https://user@example.org", "https://example.org:0"):
        sync(131, *flags, "--ere-url", url, error="expected an HTTPS directory")
    sync(131, *flags, "--ere-url", "https://example.org", error="cannot be combined with --offline")
    check_download(client, tmp, listing, tip)
    resumed, prior, extended = sync(133, *flags, "--batch-eras", "4", "--audit-from", "128", source=tmp)
    assert resumed["hash"] == tip["hash"] and resumed["number"] == 130
    assert extended["first"] == 131 and extended["number"] == 133 and extended["imported"] == 3
    assert prior["imported"] == 0 and prior["audit"]["blocks"] == 3
    assert prior["audit"]["parentHash"] == first["hash"] and prior["audit"]["hash"] == tip["hash"]
    assert extended["audit"]["parentHash"] == tip["hash"]
    # Offline ERE windows still authenticate the complete archive, including
    # the suffix beyond --through. A different trusted head invalidates a hit.
    db = tmp / "ere-windows"
    initial, final = sync(130, *flags, *windows, "--audit-import", source=tmp)
    assert initial["audit"] == first["audit"] and final["audit"] == extra["audit"]
    cache = history_sync.EraSlices()
    args = history_sync.parse_args(list(map(str, [client, "--data", db, "--through", 130,
        "--offline", tmp, "--min-free-gib", 0, *flags, *windows])))
    with patch.object(cache, "convert", wraps=cache.convert) as convert:
        out = io.StringIO()
        with redirect_stdout(out):
            history_sync.sync(args, slices=cache)
        resumed, left, right = map(json.loads, out.getvalue().splitlines())
        assert resumed["hash"] == tip["hash"] and convert.call_count == 1
        assert left == dict(imported=0, audit=first["audit"])
        assert right == dict(imported=0, audit=extra["audit"])
        listing.write_text(row.replace(head, head[:-1] + "5"))
        try:
            with redirect_stdout(io.StringIO()):
                history_sync.sync(args, slices=cache)
        except subprocess.CalledProcessError as exc:
            assert "-archive-head" in exc.cmd and convert.call_count == 2
        else:
            raise AssertionError("reused an ERE under a different trusted head")
        finally:
            listing.write_text(row)
    cache.limit = 1
    with redirect_stdout(io.StringIO()) as out:
        history_sync.sync(args, slices=cache)
    assert cache.raw is None and list(map(json.loads, out.getvalue().splitlines())) == [resumed, left, right]
    db = tmp / "ere-db"
    (fresh,) = sync(130, *flags, source=tmp)
    for key in ("number", "hash", "totalDifficulty", "stateRoot"):
        assert fresh[key] == tip[key]

    # Rotate the checkpoint after three more blocks. Its seven-block
    # ommer window spans both the previous checkpoint and new imports.
    genesis = tmp / "genesis.json"
    subprocess.run([sys.executable, "tools/era1.py", "--genesis", genesis], check=True)

    def history(*args):
        return json.loads(subprocess.check_output(
            [client, "history", "--data", db, "--genesis", genesis, *args], timeout=45))

    first_base = tmp / "base-130"
    base = history("--export-checkpoint", first_base)
    pin = ["--checkpoint-id", base["checkpointId"]]
    assert base["hash"] == fresh["hash"]

    # Start with an immutable full archive, resume in a small independent
    # database, and materialize a portable copy after checking both stores.
    source = db
    original = hashlib.sha256((source / "chain.sqlite").read_bytes()).digest()
    layer = tmp / "layer"
    info = history("--export-overlay", layer)
    assert info["requiresStateSource"] and info["checkpointId"] == pin[1]
    db = layer
    attached = [*pin, "--state-source", source]
    check_client_locks(client, layer, [*attached, *options], 131)
    sync(133, "--state-source", source, error="requires --checkpoint-id")
    sync(133, *pin, error="requires --state-source")
    with (source / "history.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sync(133, *attached, error="history sync failed")
    assert history("--status", *attached)["number"] == 130
    sync(133, *attached, *flags, "--audit-from", "130", source=tmp, error="must follow the checkpoint")
    resumed_layer, from_layer = sync(133, *attached, *flags, "--audit-from", "131", source=tmp)
    assert resumed_layer["number"] == 130 and resumed_layer["requiresStateSource"]
    assert all(from_layer[k] == v for k, v in extended.items() if k != "seconds")
    again, = sync(133, *attached, source=tmp)
    assert again["hash"] == extended["hash"] and again["requiresStateSource"]
    layer_audit = history("--audit", *attached)
    assert layer_audit == extended["audit"]
    layer_state = history("--audit-state", "latest", *attached)
    portable = tmp / "exported-from-layer"
    packed = history("--export-checkpoint", portable, *attached)
    assert hashlib.sha256((source / "chain.sqlite").read_bytes()).digest() == original
    db = portable
    assert history("--audit-state", "latest", "--checkpoint-id", packed["checkpointId"]) == layer_state

    # Compare an ordinary standalone restart to a paired overlay at the
    # same tip. The latter must reopen all three databases for every slice.
    restart = ["--checkpoint-id", packed["checkpointId"]]
    _, reference = sync(135, *restart, *options, "--audit-from", "134")
    db = layer
    paired = tmp / "paired"
    exported = history(*attached, "--export-overlay", paired, "--extend-overlay")
    assert exported["checkpointId"] == restart[1] and exported["stateParentId"] == pin[1]
    saved = history_sync.file_sha256(layer / "chain.sqlite")
    db = paired
    prior = [*restart, "--state-source", layer]
    parent = ["--state-parent", source, "--state-parent-id", pin[1]]
    pair = [*prior, *parent]
    sync(134, *prior, *parent[:2], error="requires --state-parent-id")
    sync(134, *prior, *parent[2:], error="requires --state-parent")
    sync(134, *restart, *parent, error="requires --state-source")
    sync(134, *pair[:-1], "0x01", error="invalid --state-parent-id")
    sync(134, *pair[:-1], restart[1], error="must differ from --checkpoint-id")
    sync(134, *prior, *options, error="requires --state-source")
    sync(134, *pair[:-1], "0x" + "ab" * 32, *options, error="wrong mainnet checkpoint")
    sync(134, *pair, *options, "--audit-from", "133", error="must follow the checkpoint")
    for directory in (layer, source):
        with (directory / "history.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            sync(134, *pair, *options, error="history sync failed")
    check_client_locks(client, paired, [*pair, *options], 134)
    initial, left, right = sync(135, *pair, *options, "--audit-from", "134",
                                "--window-blocks", "1", "--audit-import")
    assert initial["number"] == initial["checkpointNumber"] == 133
    assert initial["requiresStateSource"] and initial["requiresStateParent"]
    assert initial["checkpointId"] == restart[1] and initial["stateParentId"] == pin[1]
    assert left["audit"]["parentHash"] == initial["hash"] and left["number"] == 134
    assert right["audit"]["parentHash"] == left["hash"] and right["number"] == 135
    assert all(right[k] == reference[k] for k in ("hash", "stateRoot", "totalDifficulty"))
    # A portable copy at the original pin needs no writable lock file.
    relocated = [*prior, "--state-parent", first_base, *parent[2:]]
    assert not (first_base / "history.lock").exists()
    resumed, verified = sync(135, *relocated, *options, *flags, "--audit-from", "134", source=tmp)
    assert resumed["hash"] == reference["hash"] and resumed["stateParentId"] == pin[1]
    assert verified == dict(imported=0, audit=reference["audit"])
    assert not (first_base / "history.lock").exists()
    check_parent_reopen(client, paired, [*pair, *options])
    recovered, last = sync(136, *pair, *options, "--audit-from", "136")
    assert recovered["number"] == 136 and last["imported"] == 0
    assert last["audit"]["parentHash"] == reference["hash"]
    assert history_sync.file_sha256(layer / "chain.sqlite") == saved
    assert hashlib.sha256((source / "chain.sqlite").read_bytes()).digest() == original

    db = first_base
    # Resume in an overlay pinned to the portable base. The input is
    # byte-identical after the driver reopens and audits the extension.
    original = hashlib.sha256((first_base / "chain.sqlite").read_bytes()).digest()
    overlay = tmp / "from-portable"
    assert history("--export-overlay", overlay, *pin)["checkpointId"] == pin[1]
    db = overlay
    compact = [*pin, "--state-source", first_base]
    at_base, imported = sync(133, *compact, *flags, "--audit-from", "131", source=tmp)
    assert at_base["checkpointNumber"] == 130 and at_base["requiresStateSource"]
    assert all(imported[k] == v for k, v in extended.items() if k != "seconds")
    assert history("--audit-state", "latest", *compact) == layer_state
    assert hashlib.sha256((first_base / "chain.sqlite").read_bytes()).digest() == original
    db = first_base
    sync(133, error="requires --checkpoint-id")
    sync(133, "--checkpoint-id", "0x" + "aa" * 32, error="wrong mainnet checkpoint")
    resume, resumed_tip = sync(133, *pin, *flags, "--audit-from", "131", source=tmp)
    assert resume["checkpointId"] == pin[1] and resume["checkpointNumber"] == 130
    assert all(resumed_tip[k] == v for k, v in extended.items() if k != "seconds")
    assert history("--audit", *pin) == json.loads(subprocess.check_output(
        [client, "history", "--data", tmp / "db", "--genesis", genesis, "--audit", "--from", "131"]))
    assert history("--audit", *pin) == layer_audit
    assert history("--audit-state", "latest", *pin) == layer_state
    second_base = tmp / "base-133"
    newer = history("--export-checkpoint", second_base, *pin)
    assert newer["hash"] == extended["hash"] and newer["checkpointId"] != pin[1]
    assert newer == packed
    db = second_base
    sync(133, *pin, error="wrong mainnet checkpoint")
    again, = sync(133, "--checkpoint-id", newer["checkpointId"])
    assert again["checkpointNumber"] == 133 and again["hash"] == extended["hash"]
    db = tmp / "absent-base"
    sync(133, *pin, error="checkpoint database missing")
    assert not (db / "chain.sqlite").exists()
    db = tmp / "gap"
    listing.write_text(f"15548415 {head} {digest} mainnet-01897-{head[2:10]}-noproofs.ere\n")
    sync(15_537_394, *flags, error="gap between available")
    assert not (db / "chain.sqlite").exists()
    assert not any(db.rglob("*.rlp"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(sys.argv[1], Path(directory))
    print("Era1 and ERE digests, checkpoints, disk guard, resume and completed-target checks passed")
