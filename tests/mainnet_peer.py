"""Import a pinned mainnet prefix over Geth RLPx, including failure and restart."""
import argparse
from contextlib import ExitStack, closing, contextmanager
import gzip
from itertools import permutations
import json
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import era1
from peer_packets import group, take

LAST = 275
GENESIS = "0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3"


def wrong_body(raw):
    # Keep the exact header and ommers. Insert an empty legacy transaction
    # into this Frontier fixture's empty list to change the transaction root.
    _, fields, tail = take(raw)
    header, _, body = take(fields)
    _, transactions, ommers = take(body)
    assert not tail and not transactions
    return group(header, group(group()), ommers)


def check(client, refs, work, *, all_header_orders=False):
    chain, genesis = work / "chain.rlp", work / "genesis.json"
    geth = era1.checkout(refs, "ethereum/go-ethereum")
    args = era1.parse_args(["--refs", str(refs), "--chain", str(chain), "--genesis", str(genesis),
                            "--end", str(LAST)])
    converter = era1.build(geth, work, timeout=180)
    era1.export(args, converter, timeout=60)
    for name in ("rlpx", "mainnet_peer"):
        sources = sorted(p for p in (ROOT / "tools/geth" / name).glob("*.go")
                         if not p.name.endswith("_test.go"))
        subprocess.run(["go", "build", "-mod=readonly", "-p", "3", "-o", work / name, *sources],
                       cwd=geth, check=True, timeout=180)

    @contextmanager
    def peer(mode, head, segment=None, extra=()):
        source = ["-from-head", segment] if segment else [chain]
        with subprocess.Popen([work / "mainnet_peer", "-head", str(head), "-mode", mode, *extra, *source],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                assert select.select([proc.stdout], [], [], 10)[0], "Geth test peer failed to start"
                packet = json.loads(proc.stdout.readline())
                assert "@127.0.0.1:" in packet["enode"]
                if not segment:
                    assert packet["hashes"][0] == GENESIS
                (work / "peers").write_text(packet["enode"] + "\n")
                yield packet["hashes"]
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise
                assert proc.returncode == 0

    @contextmanager
    def providers(label, *ranges):
        logs, endpoints = [], []
        with ExitStack() as stack:
            for i, (first, last, mode, *flags) in enumerate(ranges):
                log = work / f"{label}-{i}.jsonl"
                options = ["-earliest", str(first), "-latest", str(last), "-limit", "17",
                           "-requests", log, *flags]
                stack.enter_context(peer(mode, 0, extra=options))
                logs.append(log)
                endpoints.append((work / "peers").read_text())
            (work / "peers").write_text("".join(endpoints))
            yield logs

    def supplied(log, first, last, announced=None):
        next_height = first
        for req, sent in map(json.loads, log.read_text().splitlines()):
            end = announced if next_height == first and announced else last
            assert req == list(range(next_height, next_height + len(req))) and req[-1] <= end, req
            assert sent == req[:17], (req, sent)
            next_height += len(sent)
        assert next_height == last + 1, (log, next_height)

    def sessions(log):
        return list(map(json.loads, Path(str(log) + ".sessions").read_text().splitlines()))

    def run(*argv, error=None, progress=None, diagnostic=None):
        flags = ["--progress"] if progress is not None else []
        result = subprocess.run([client, *argv, "--genesis", genesis, *flags], capture_output=True,
                                text=True, timeout=40)
        if diagnostic:
            assert diagnostic in result.stderr, result
        for line in result.stderr.splitlines():
            if line.startswith("{"):
                update = json.loads(line)
                assert progress is not None and update.pop("committed") is True, line
                progress.append(update)
        if error:
            assert result.returncode and error in result.stderr and not result.stdout, (error, result)
            return
        assert result.returncode == 0, result
        return json.loads(result.stdout)

    def rows(directory):
        with closing(sqlite3.connect(directory / "chain.sqlite")) as db:
            assert db.execute("pragma integrity_check").fetchone() == ("ok",)
            return db.execute("select k,v from kv order by k").fetchall()

    cache, data, baseline = work / "cache", work / "archive", work / "file"
    data.mkdir()
    reference = run("history", "--data", baseline, "--chain", chain, "--jobs", "2")
    assert reference["number"] == LAST and reference["ommers"] > 0

    def status():
        return run("history", "--data", data, "--status")

    def sync(n, target, *extra, error=None, online=False, interval=128, progress=None, diagnostic=None):
        network = ["--transport", work / "rlpx", "--peers", work / "peers"] if online else []
        return run("sync", "--mainnet", "--db", data / "chain.sqlite", "--cache", cache,
                   "--height", str(n), "--hash", target, "--commit-interval", str(interval),
                   "--jobs", "2", *network, *extra, error=error, progress=progress,
                   diagnostic=diagnostic)

    run("sync", "--db", data / "chain.sqlite", "--cache", cache, "--height", "0", "--hash", GENESIS,
        "--progress", error="--progress requires --mainnet")
    sync(0, GENESIS, "--progress", "--progress", error="duplicate mainnet")
    run("sync", "--db", data / "chain.sqlite", "--cache", cache, "--height", "0", "--hash", GENESIS,
        "--cache-mib", "1", error="--cache-mib requires --mainnet")
    for value in ("0", "-1", "2m", "16385", "4294967296"):
        sync(0, GENESIS, "--cache-mib", value, error="--cache-mib must be 1..16384")
    sync(0, GENESIS, "--cache-mib", "1", "--cache-mib", "8", error="duplicate mainnet")
    run("sync", "--db", data / "chain.sqlite", "--cache", cache, "--height", "0", "--hash", GENESIS,
        "--min-free-gib", "1", error="--min-free-gib requires --mainnet")
    sync(0, GENESIS, "--min-free-gib", "-1", error="bad decimal value")
    sync(0, GENESIS, "--min-free-gib", "0", "--min-free-gib", "1", error="duplicate mainnet")
    sync(0, GENESIS, "--min-free-gib", "9223372036854775807", error="GiB free on history volume")
    sync(0, GENESIS, "--checkpoint-id", GENESIS, error="checkpoint database missing")
    assert not cache.exists() and not list(data.iterdir())
    assert sync(0, GENESIS, "--min-free-gib", "0")["alreadyPresent"] == 1
    origin = rows(data)
    sync(1025, GENESIS, error="within 1024")
    sync(0, GENESIS, "--hash", GENESIS, error="duplicate mainnet")
    sync(0, GENESIS, "--safe", "0x" + "00" * 32, error="forkchoice labels")
    for mode, error in (("network", "incompatible peer chain"), ("genesis", "incompatible peer chain"),
                        ("fork", "incompatible peer fork ID")):
        with peer(mode, 0) as hashes:
            sync(LAST, hashes[-1], error=error, online=True)
    assert rows(data) == origin and not list(cache.iterdir())

    # ETH/69, compatible future EIP-2124 ID, a different announced tip and
    # two reverse header batches. Only the external target may be selected.
    with peer("future", 0) as hashes:
        assert hashes[-1] == reference["hash"]
        sync(LAST - 1, hashes[-1], online=True, error="disconnected header")
        assert rows(data) == origin and not list(cache.iterdir())
        prefix = sync(193, hashes[193], "--cache-mib", "1", online=True)
    assert prefix["number"] == prefix["imported"] == 193 and prefix["hash"] == hashes[193]
    assert status()["hash"] == hashes[193]
    stored = rows(data)
    sync(193, hashes[-1], error="disagrees with archive head")
    sync(192, hashes[192], error="within 1024")
    sync(LAST, hashes[-1], error="no remaining peers")

    # The exported base and the new peer target are independent pins.
    # Use a separate empty cache to require both header and body requests.
    full, full_cache = data, cache
    data, cache = work / "checkpoint", work / "checkpoint-cache"
    base = run("history", "--data", full, "--export-checkpoint", data)
    pin = ("--checkpoint-id", base["checkpointId"])
    assert base["hash"] == prefix["hash"]
    sync(LAST, hashes[-1], error="requires --checkpoint-id")
    sync(LAST, hashes[-1], "--checkpoint-id", GENESIS, error="wrong mainnet checkpoint")
    # A damaged anchor must fail locally before the downloader advertises it.
    receipt_key = b"r" + bytes.fromhex(hashes[193][2:])
    with closing(sqlite3.connect(data / "chain.sqlite")) as db:
        original, = db.execute("SELECT v FROM kv WHERE k=?", (receipt_key,)).fetchone()
        db.execute("UPDATE kv SET v=? WHERE k=?", (group(group()), receipt_key))
        db.commit()
    sync(LAST, hashes[-1], *pin, online=True, error="stored receipts")
    with closing(sqlite3.connect(data / "chain.sqlite")) as db:
        db.execute("UPDATE kv SET v=? WHERE k=?", (original, receipt_key))
        db.commit()
    with peer("normal", 193, extra=("-probe-tip",)):
        part = sync(LAST, hashes[-1], *pin, online=True)
    assert part["imported"] == LAST - 193 and part["hash"] == reference["hash"]
    assert run("history", "--data", data, "--audit", *pin) == run(
        "history", "--data", baseline, "--audit", "--from", "194")
    assert sync(LAST, hashes[-1], *pin)["alreadyPresent"] == 1
    portable = data
    data, cache = work / "overlay", work / "overlay-cache"
    overlay = run("history", "--data", full, "--export-overlay", data)
    assert overlay["checkpointId"] == pin[1] and overlay["requiresStateSource"]
    attached = (*pin, "--state-source", full)
    sync(LAST, hashes[-1], *pin, error="requires --state-source")
    sync(LAST, hashes[-1], "--state-source", full, error="requires --checkpoint-id")
    sync(LAST, hashes[-1], *pin, "--state-source", baseline, error="wrong history overlay source")
    sync(LAST, hashes[-1], *attached, "--state-source", full, error="duplicate mainnet")
    with peer("normal", 193, extra=("-probe-tip",)):
        assert sync(LAST, hashes[-1], *attached, online=True) == part
    assert sync(LAST, hashes[-1], *attached)["alreadyPresent"] == 1
    for check in (("--audit",), ("--audit-state", "latest")):
        assert run("history", "--data", data, *attached, *check) == run(
            "history", "--data", portable, *pin, *check)
    # Exercise the same peer extension with a read-only portable base.
    # A checkpoint already advanced to LAST must not serve as that base.
    frozen = work / "frozen"
    assert run("history", "--data", full, "--export-checkpoint", frozen)["checkpointId"] == pin[1]
    initial = rows(frozen)
    data, cache = work / "layer", work / "layer-cache"
    assert run("history", "--data", frozen, *pin, "--export-overlay", data)["requiresStateSource"]
    sync(LAST, hashes[-1], *pin, "--state-source", portable, error="wrong history overlay source")
    attached = (*pin, "--state-source", frozen)
    with peer("normal", 193, extra=("-probe-tip",)):
        assert sync(LAST, hashes[-1], *attached, online=True) == part
    assert sync(LAST, hashes[-1], *attached)["alreadyPresent"] == 1
    for check in (("--audit",), ("--audit-state", "latest")):
        assert run("history", "--data", data, *attached, *check) == run(
            "history", "--data", portable, *pin, *check)
    assert rows(frozen) == initial
    data, cache = full, full_cache
    assert rows(data) == stored

    # ETH/71. Even a supplied hash agreeing with a bad peer cannot bypass
    # the exact ancestor check, ommers commitment or proof-of-work seal.
    for mode, error in (("parent", "does not extend archive head"), ("body", "ommers hash")):
        with peer(mode, 193) as altered:
            sync(LAST, altered[-1], online=True, error=error)
        assert rows(data) == stored

    with peer("seal", 193) as invalid:
        sync(LAST, invalid[-1], online=True, error="Ethash seal")
    assert rows(data) == stored

    # The invalid seal left a complete cache. Only verified groups before
    # the failing one may be published, even with asynchronous lookahead.
    # Abort partway through publishing the first group, then retry from
    # exactly the same database. No checkpoint may escape the rollback.
    database = data / "chain.sqlite"
    with closing(sqlite3.connect(database)) as db:
        db.execute("""CREATE TRIGGER abort_publish BEFORE INSERT ON kv
                      WHEN NEW.k=CAST('n224' AS BLOB)
                      BEGIN SELECT RAISE(ABORT,'test publication failure'); END""")
        db.commit()
    commits = []
    sync(LAST, invalid[-1], interval=32, error="test publication failure", progress=commits)
    assert not commits and rows(data) == stored
    # A replacement passing the header commitments must still survive the
    # group transaction. Repairs can be pending in both lookahead groups.
    damaged = [cache / (invalid[i] + ".rlp") for i in (204, 234, LAST)]
    originals = [p.read_bytes() for p in damaged]
    broken = [wrong_body(raw) for raw in originals]
    for p, raw in zip(damaged, broken):
        p.write_bytes(raw)
    sync(LAST, invalid[-1], interval=32, error="transactions root")
    # Stage the second bad body as a compressed entry. Failed publication
    # keeps the only copy, successful repair shadows it with raw bytes.
    archived = damaged[1].with_suffix(".rlp.gz")
    preserved = gzip.compress(broken[1])
    archived.write_bytes(preserved)
    damaged[1].unlink()
    with peer("seal", 193):
        sync(LAST, invalid[-1], interval=32, online=True, error="test publication failure",
             progress=commits)
    assert not commits and rows(data) == stored
    assert not damaged[1].exists() and archived.read_bytes() == preserved
    assert [p.read_bytes() for p in damaged[::2]] == broken[::2]
    with closing(sqlite3.connect(database)) as db:
        db.execute("DROP TRIGGER abort_publish")
        db.commit()
    with peer("seal", 193):
        sync(LAST, invalid[-1], interval=32, online=True, error="Ethash seal", progress=commits)
    # The third replacement belongs to the rejected seal's group.
    assert [p.read_bytes() for p in damaged] == [*originals[:2], broken[-1]]
    assert archived.read_bytes() == preserved
    assert not list(cache.glob("*.repair"))
    assert [(r["number"], r["hash"], r["imported"]) for r in commits] == [
        (225, hashes[225], 32), (257, hashes[257], 64)]
    assert status()["hash"] == hashes[257]
    # This provider has only the committed head and its successors. Its
    # status still needs the absolute height and the mainnet fork ID.
    segment = work / "suffix.rlp"
    raw = chain.read_bytes()
    anchor = (cache / (hashes[257] + ".rlp")).read_bytes()
    segment.write_bytes(raw[raw.index(anchor):])
    wrong = subprocess.run([work / "mainnet_peer", "-head", "256", "-from-head", segment],
                           capture_output=True, input=b"", timeout=10)
    assert wrong.returncode and b"invalid mainnet range anchor" in wrong.stderr
    with peer("normal", 257, segment, extra=("-probe-tip",)) as correct:
        assert correct == hashes[257:]
        result = sync(LAST, hashes[-1], online=True)
    assert result["imported"] == LAST - 257 and result["hash"] == reference["hash"]
    assert sync(LAST, hashes[-1])["alreadyPresent"] == 1
    assert rows(data) == rows(baseline)

    # Reimport offline from the checked cache into a fresh archive.
    data = work / "replayed"
    data.mkdir()
    cached = cache / (hashes[-1] + ".rlp")
    good = cached.read_bytes()
    packed = cached.with_suffix(".rlp.gz")
    member = gzip.compress(good)
    packed.write_bytes(member)
    # Raw wins even when a good compressed sibling exists.
    cached.write_bytes((cache / (hashes[193] + ".rlp")).read_bytes())
    sync(LAST, hashes[-1], error="wrong cached header")
    assert rows(data) == origin
    cached.unlink()
    crc = bytearray(member)
    crc[-8] ^= 1
    oversized = gzip.compress(bytes((8 << 20) + 1))
    for bad in (good, crc, member[:-1], member + b"\x00", member + member, oversized,
                oversized[:-4] + member[-4:]):
        packed.write_bytes(bad)
        sync(LAST, hashes[-1], error="cached gzip block")
        assert packed.read_bytes() == bad and not cached.exists() and rows(data) == origin
    with packed.open("wb") as out:
        out.truncate((8 << 20) + 1)
    sync(LAST, hashes[-1], error="oversized cached block")
    assert packed.stat().st_size == (8 << 20) + 1
    packed.write_bytes(member)
    assert sync(LAST, hashes[-1]) == reference
    assert packed.read_bytes() == member and not cached.exists()
    assert rows(data) == rows(baseline)

    # A bad header at the tip forces an anchored reverse walk. A bad body
    # without a header error must also be recovered. Reject a corrupt provider
    # first, then allow failover in the same invocation.
    data = work / "repair"
    data.mkdir()
    first = cache / (hashes[1] + ".rlp")
    saved = first.read_bytes()
    wrong = wrong_body(saved)
    first.write_bytes(wrong)
    cached.write_bytes(saved)
    untouched = cache / (hashes[2] + ".rlp")
    stable = untouched.stat().st_ino
    with peer("body", 0):
        sync(LAST, hashes[-1], online=True, error="ommers hash")
        assert rows(data) == origin and first.read_bytes() == wrong and cached.read_bytes() == saved
    with peer("body", 0):
        rejected = (work / "peers").read_text()
        with peer("normal", 0):
            peers = work / "peers"
            peers.write_text(rejected + peers.read_text())
            assert sync(LAST, hashes[-1], "--connections", "1", online=True,
                        diagnostic="switching peer (ommers hash)") == reference
    assert first.read_bytes() == saved and cached.read_bytes() == good
    assert untouched.stat().st_ino == stable and rows(data) == rows(baseline)

    # A blocked cache publication cannot unwind the durable prefix or
    # truncate an unrelated file. Restart from that prefix using the cache.
    data = work / "blocked"
    data.mkdir()
    first.write_bytes(wrong)
    obstacle = Path(str(first) + ".repair")
    obstacle.write_bytes(b"busy")
    commits = []
    with peer("normal", 0):
        sync(LAST, hashes[-1], online=True, progress=commits,
             error="archive committed through 128, cannot replace cached block")
    assert [r["number"] for r in commits] == [128] and status()["hash"] == hashes[128]
    assert first.read_bytes() == wrong and obstacle.read_bytes() == b"busy"
    assert sync(LAST, hashes[-1])["imported"] == LAST - 128
    assert rows(data) == rows(baseline)

    # A damaged archive cannot silently restart at genesis or use unchecked TD.
    for key, error in ((b"td" + hashes[-1].encode(), "missing historical difficulty"),
                       (b"config", "uninitialized mainnet archive")):
        with closing(sqlite3.connect(data / "chain.sqlite")) as db:
            assert db.execute("DELETE FROM kv WHERE k=?", (key,)).rowcount == 1
            db.commit()
        damaged = rows(data)
        sync(LAST, hashes[-1], error=error)
        assert rows(data) == damaged
    print(f"Mainnet ETH/69+71 matched file import for {LAST} blocks and {reference['ommers']} ommers",
          reference["hash"], reference["totalDifficulty"])

    # A shorter archive cannot send the target header. Its valid empty
    # header reply must not eliminate the only source of the older bodies.
    data, cache = work / "split", work / "split-cache"
    data.mkdir()
    with providers("split", (0, 136, "normal"), (137, LAST, "normal")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "1", online=True,
                    diagnostic="empty header reply") == reference
    supplied(logs[0], 1, 136)
    supplied(logs[1], 137, LAST)
    assert rows(data) == rows(baseline)

    # Geth walks by parent hash until the first unavailable header. A
    # provider that lacked the target can have the newly proven parent.
    # Try the same three stores with the lower two in both orders.
    lower = (0, 100, "normal", "-headers", "1")
    middle = (101, 200, "normal", "-headers", "101", "-eth72")
    upper = (201, LAST, "future", "-headers", "201")
    for i, older in enumerate(((lower, middle), (middle, lower))):
        label = f"header-handoff-{i}"
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        with providers(label, *older, upper) as logs:
            assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
        for log, first, last, origins in ((logs[i], 1, 100, [LAST, 100]),
                                          (logs[1 - i], 101, 200, [LAST, 200, 100]),
                                          (logs[2], 201, LAST, [LAST, 200])):
            assert [h for _, code, h in sessions(log) if code == 3] == origins
            supplied(log, first, last)
        assert rows(data) == rows(baseline)

    # The peer with 61–189 misses 230 after the peer holding 1–60
    # already missed 275. Do not spend the latter's only retry at 189.
    stores = [(0, 60, "normal", "-headers", "1"),
              (190, 230, "normal", "-headers", "190", "-eth72"),
              (231, LAST, "normal", "-headers", "231"),
              (61, 189, "normal", "-headers", "61", "-eth72")]
    origins = ([LAST, 60], [LAST, 230, 189], [LAST, 230], [230, 189, 60])
    requests = connections = 0
    orders = permutations(stores) if all_header_orders else [stores]
    for i, order in enumerate(orders):
        label = f"header-handoff-four-{i}"
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        with providers(label, *order) as logs:
            assert sync(LAST, hashes[-1], "--connections", str(i % 2 + 1), online=True) == reference
        for log, (first, last, *_), expected in zip(logs, order, origins):
            headers = [(s, h) for s, code, h in sessions(log) if code == 3]
            heights = [h for _, h in headers]
            count = len({s for s, _ in headers})
            assert 1 <= count <= 2 and len(set(heights)) == len(heights), (i, log, headers)
            if i == 0:
                assert heights == expected
            requests += len(heights)
            connections += count
            supplied(log, max(1, first), last)
        assert rows(data) == rows(baseline)
    if all_header_orders:
        assert i + 1 == 24
        print(f"All 24 archive orders passed with {requests} header requests in {connections} sessions")

    # No one has header 101, or the shorter peer changes its fork ID.
    # Never retry a second miss, accept a stale Status or request bodies.
    for name, mode, start, why in (("gap", "normal", 102, "empty header reply"),
                                    ("fork", "redial-fork", 101, "incompatible peer fork ID")):
        label = "header-handoff-" + name
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        with providers(label, (0, 100, mode, "-headers", "1"),
                       (start, LAST, "normal", "-headers", str(start), "-eth72")) as logs:
            sync(LAST, hashes[-1], online=True, error="no remaining peers", diagnostic=why)
        assert sessions(logs[0]) == [[1, 0, 100], [1, 3, LAST], [2, 0, 100]] + (
            [[2, 3, 101]] if name == "gap" else [])
        assert [h for _, code, h in sessions(logs[1]) if code == 3] == [LAST, start - 1]
        assert all(not log.read_bytes() for log in logs)
        assert rows(data) == origin and not list(cache.iterdir())
    print("Geth ETH/69, 71 and 72 header handoff, missing parent and changed fork checks passed")

    # Each of two providers drops the socket after 17 bodies. A fresh
    # Status on the older provider shrinks its range. Never replay the
    # checked prefix or ask the new session for the stale interval.
    data, cache = work / "redial", work / "redial-cache"
    data.mkdir()
    with providers("redial", (137, LAST, "normal", "-drop-at", "4"),
                   (0, 136, "redial-rewind", "-drop-at", "2", "-rewind", "72"),
                   (73, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
    supplied(logs[0], 137, LAST)
    supplied(logs[1], 1, 72, announced=136)
    supplied(logs[2], 73, 136)
    assert sessions(logs[0])[:7] == [[1, 0, LAST], [1, 3, LAST], [1, 3, 83], [1, 5, 137],
                                     [1, 5, 154], [2, 0, LAST], [2, 5, 154]]
    assert sessions(logs[1])[:5] == [[1, 0, 136], [1, 5, 1], [1, 5, 18], [2, 0, 72], [2, 5, 18]]
    assert rows(data) == rows(baseline)

    # The transport can also close while a verified reply is being cached.
    data, cache = work / "drop-after", work / "drop-after-cache"
    data.mkdir()
    with providers("drop-after", (137, LAST, "drop-after", "-drop-at", "3"),
                   (0, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
    assert sessions(logs[0])[3:6] == [[1, 5, 137], [2, 0, LAST], [2, 5, 154]]
    supplied(logs[0], 137, LAST)
    supplied(logs[1], 1, 136)
    assert rows(data) == rows(baseline)

    # An interrupted reverse walk resumes at the unserved parent hash.
    data, cache = work / "redial-header", work / "redial-header-cache"
    data.mkdir()
    with providers("redial-header", (0, LAST, "normal", "-drop-at", "2")) as logs:
        assert sync(LAST, hashes[-1], online=True) == reference
    assert sessions(logs[0])[:5] == [[1, 0, LAST], [1, 3, LAST], [1, 3, 83],
                                     [2, 0, LAST], [2, 3, 83]]
    supplied(logs[0], 1, LAST)
    assert rows(data) == rows(baseline)

    # Reject a changed fork on redial. An explicit Disconnect must never
    # be treated as a transport loss, even after verified header progress.
    for mode, visits, why in (("redial-fork", 2, "incompatible peer fork ID"),
                              ("refuse", 1, "peer disconnected")):
        data, cache = work / mode, work / (mode + "-cache")
        data.mkdir()
        with providers(mode, (0, LAST, mode, "-drop-at", "2")) as logs:
            sync(LAST, hashes[-1], online=True, error="no remaining peers", diagnostic=why)
        assert sum(code == 0 for _, code, _ in sessions(logs[0])) == visits
        assert rows(data) == origin and not list(cache.iterdir())

    # A second outage exhausts the retry allowance. No checkpoint escapes.
    # A provider covering just the outstanding gap completes the restart.
    data, cache = work / "repeat-drop", work / "repeat-drop-cache"
    data.mkdir()
    with providers("repeat-drop", (137, LAST, "normal"),
                   (0, 136, "repeat-drop", "-drop-at", "2")) as logs:
        sync(LAST, hashes[-1], "--connections", "1", online=True, error="no remaining peers")
    assert sessions(logs[1]) == [[1, 0, 136], [1, 5, 1], [1, 5, 18],
                                 [2, 0, 136], [2, 5, 18], [2, 5, 35]]
    assert rows(data) == origin
    with providers("repeat-retry", (35, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], online=True) == reference
    supplied(logs[0], 35, 136)
    assert rows(data) == rows(baseline)
    print("Mainnet ETH/71 redial, new range, fork rejection, explicit disconnect and restart passed")

    # An ETH/72-only provider with a later compatible fork serves historical
    # bodies to a genesis-height downloader. It requests cells on both
    # sessions. A separate ETH/71 peer supplies the earlier interval.
    data, cache = work / "archive72", work / "archive72-cache"
    data.mkdir()
    with providers("archive72", (137, LAST, "future", "-eth72", "-drop-at", "4"),
                   (0, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "1", online=True,
                    diagnostic="eth/72 snap/0 peer") == reference
    assert sessions(logs[0])[:9] == [[1, 0, 30_000_000], [1, 3, LAST], [1, 21, 72], [1, 3, 83],
                                     [1, 5, 137], [1, 5, 154], [2, 0, 30_000_000],
                                     [2, 5, 154], [2, 21, 72]]
    supplied(logs[0], 137, LAST)
    supplied(logs[1], 1, 136)
    assert rows(data) == rows(baseline)

    for mode, visits, why in (("redial-fork", 2, "incompatible peer fork ID"),
                              ("bad-cells", 1, "invalid GetCells mask")):
        label = "archive72-" + mode
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        with providers(label, (0, LAST, mode, "-eth72", "-drop-at", "2")) as logs:
            sync(LAST, hashes[-1], online=True, error="no remaining peers", diagnostic=why)
        assert sum(code == 0 for _, code, _ in sessions(logs[0])) == visits
        assert rows(data) == origin and not list(cache.iterdir())
    print("Mainnet ETH/72 archive redial, empty Cells, fork and mask checks passed")

    # Stage a lone provider's available history even when the rest of
    # the window is absent. A different archive can complete just the gap.
    for label, source, first, last in (
        ("solo-floor", (137, LAST, "normal", "-headers", "1"), 1, 136),
        ("solo-hole", (0, LAST, "normal", "-missing", "136"), 136, 136),
        ("solo-compact", (0, LAST, "normal", "-omit", "190"), 190, 190),
    ):
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        commits = []
        with providers(label, source) as logs:
            sync(LAST, hashes[-1], online=True, error="no remaining peers", progress=commits)
        expected = [i for i in range(1, LAST + 1) if not first <= i <= last]
        records = list(map(json.loads, logs[0].read_text().splitlines()))
        assert [i for req, sent in records for i in sent] == expected
        assert not commits and rows(data) == origin
        assert {p.stem for p in cache.glob("*.rlp")} == {hashes[i] for i in expected}
        if first == 1:
            supplied(logs[0], last + 1, LAST)
        with providers(label + "-fill", (first, last, "normal", "-headers", "1")) as logs:
            assert sync(LAST, hashes[-1], online=True) == reference
        supplied(logs[0], first, last)
        assert rows(data) == rows(baseline)

    # A corrupt compacted reply must not publish its shifted suffix.
    data, cache = work / "solo-bad", work / "solo-bad-cache"
    data.mkdir()
    with providers("solo-bad", (0, LAST, "malformed", "-omit", "190")):
        sync(LAST, hashes[-1], online=True, error="no remaining peers")
    assert rows(data) == origin
    assert {p.stem for p in cache.glob("*.rlp")} == set(hashes[1:190])

    # A Geth provider backfills older bodies while the first reply is
    # in flight. Its existing connection must serve the new interval.
    for floor in (1, 73):
        label = f"backfill-{floor}"
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        ranges = [(137, LAST, "normal", "-headers", "1", "-extend", str(floor), "-eth72")]
        if floor > 1:
            ranges.append((0, floor - 1, "normal", "-headers", "1"))
        with providers(label, *ranges) as logs:
            assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
        records = list(map(json.loads, logs[0].read_text().splitlines()))
        assert [i for req, sent in records for i in sent] == [*range(137, LAST + 1), *range(floor, 137)]
        assert [v for v, code, _ in sessions(logs[0]) if code == 0] == [1]
        if floor > 1:
            supplied(logs[1], 1, floor - 1)
        assert rows(data) == rows(baseline)

    # A secondary provider can also announce a newer tip in flight.
    data, cache = work / "advance", work / "advance-cache"
    data.mkdir()
    with providers("advance", (137, LAST, "normal", "-headers", "1"),
                   (0, 72, "normal", "-headers", "1", "-extend", "136", "-eth72")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "2", online=True) == reference
    supplied(logs[0], 137, LAST)
    supplied(logs[1], 1, 136)
    assert [v for v, code, _ in sessions(logs[1]) if code == 0] == [1]
    assert rows(data) == rows(baseline)
    print("Mainnet single-provider restart and live Geth range extensions across ETH/71 and 72 passed")

    # The last archive has already advanced beyond Status, without an
    # update. Its actual Geth header and body stores both extend to 136.
    # Test the inclusive slack bound and the first height outside it.
    for lag in (1, 64, 65):
        label, announced = f"stale-tip-{lag}", 136 - lag
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        secondary = (0, 136, "normal", "-headers", "1", "-advertise-head", str(announced), "-eth72")
        with providers(label, (137, LAST, "normal"), secondary) as logs:
            if lag <= 64:
                assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
            else:
                sync(LAST, hashes[-1], "--connections", "1", online=True, error="no remaining peers")
        supplied(logs[0], 137, LAST)
        supplied(logs[1], 1, 136 if lag <= 64 else announced)
        events = sessions(logs[1])
        assert [event for event in events if event[1] == 0] == [[1, 0, announced]]
        assert [event for event in events if event[1] == 3] == ([[1, 3, 136]] if lag <= 64 else [])
        assert rows(data) == (rows(baseline) if lag <= 64 else origin)

    # A matching tip header cannot excuse a bad body. Conversely, an
    # explicit rewind to 72 rules out even a 64-block stale-tip probe.
    for label, secondary, probe in (
        ("stale-bad", (0, 136, "body", "-advertise-head", "135"), True),
        ("stale-rewind", (0, 136, "normal", "-rewind", "72"), False),
    ):
        data, cache = work / label, work / (label + "-cache")
        data.mkdir()
        with providers(label, (137, LAST, "normal"), secondary) as logs:
            sync(LAST, hashes[-1], "--connections", "1", online=True, error="no remaining peers",
                 diagnostic="switching peer (ommers hash)" if probe else None)
        assert [e for e in sessions(logs[1]) if e[1] == 3] == ([[1, 3, 136]] if probe else [])
        if probe:
            supplied(logs[1], 1, 136)
        else:
            supplied(logs[1], 1, 72, announced=136)
        assert rows(data) == origin and not (cache / (hashes[136] + ".rlp")).exists()
    print("Mainnet secondary archive lag, explicit rewind and invalid tail checks passed")

    # Geth truncates a reply at the first missing body. Its next reply
    # starting at that hash is empty, even though it has the entire suffix.
    # A second peer has only that block. Never request the suffix from it.
    sparse = (0, LAST, "normal", "-missing", "136")
    data, cache = work / "sparse", work / "sparse-cache"
    data.mkdir()
    with providers("sparse", sparse, (136, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
    records = list(map(json.loads, logs[0].read_text().splitlines()))
    assert [req[0] for req, sent in records if not sent] == [136]
    assert [i for req, sent in records for i in sent] == [i for i in range(1, LAST + 1) if i != 136]
    supplied(logs[1], 136, 136)
    assert rows(data) == rows(baseline)

    # An invalid replacement must leave both sides of the hole reusable
    # and publish no part of this window. A retry needs just one body.
    data, cache = work / "sparse-bad", work / "sparse-bad-cache"
    data.mkdir()
    with providers("sparse-bad", sparse, (136, 136, "body")) as logs:
        sync(LAST, hashes[-1], "--connections", "1", online=True, error="no remaining peers",
             diagnostic="switching peer (ommers hash)")
    supplied(logs[1], 136, 136)
    assert rows(data) == origin and not (cache / (hashes[136] + ".rlp")).exists()
    with providers("sparse-retry", (136, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], online=True) == reference
    supplied(logs[0], 136, 136)
    assert rows(data) == rows(baseline)

    # Chunk workers can exhaust their individual providers. The serial
    # recovery pass must preserve their checked files and close the gap.
    data, cache = work / "sparse-parallel", work / "sparse-parallel-cache"
    data.mkdir()
    with providers("sparse-parallel", sparse, (136, 136, "normal")):
        assert sync(LAST, hashes[-1], "--connections", "2", online=True) == reference
    assert rows(data) == rows(baseline)

    # The default connection budget still uses one worker for 64 blocks.
    data, cache = work / "sparse-short", work / "sparse-short-cache"
    data.mkdir()
    with providers("sparse-short", (0, 64, "normal", "-missing", "32"), (32, 32, "normal")) as logs:
        assert sync(64, hashes[64], online=True)["hash"] == hashes[64]
    supplied(logs[1], 32, 32)
    assert run("history", "--data", data, "--audit") == run(
        "history", "--data", baseline, "--audit", "--through", "64")

    # Ethrex, Besu and Nethermind can continue after a missing hash.
    # Two separate gaps, one of them consecutive, fall in one reply.
    data, cache = work / "compact", work / "compact-cache"
    data.mkdir()
    compact = (0, LAST, "normal", "-omit", "132", "-omit", "135", "-omit", "136")
    with providers("compact", compact, (132, 132, "normal"), (135, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
    records = list(map(json.loads, logs[0].read_text().splitlines()))
    assert [i for req, sent in records for i in sent] == [
        i for i in range(1, LAST + 1) if i not in (132, 135, 136)]
    supplied(logs[1], 132, 132)
    supplied(logs[2], 135, 136)
    assert rows(data) == rows(baseline)

    # The identical empty bodies at 137–140 cannot identify which hash
    # was skipped. Query the remaining hash by itself before handing off.
    for omitted in (138, 140):
        name = f"identical-{omitted}"
        data, cache = work / name, work / (name + "-cache")
        data.mkdir()
        with providers(name, (0, LAST, "normal", "-omit", str(omitted)), (140, 140, "normal")) as logs:
            assert sync(LAST, hashes[-1], "--connections", "1", online=True) == reference
        records = list(map(json.loads, logs[0].read_text().splitlines()))
        assert [(q, s or []) for q, s in records if len(q) == 1] == [
            ([140], [140] if omitted == 138 else [])]
        if omitted == 138:
            assert not logs[1].read_text()
        else:
            supplied(logs[1], 140, 140)
        assert rows(data) == rows(baseline)

    # 191 and 192 have distinct ommers. Reject a reordered or duplicated
    # tail, and a malformed body following a valid shifted one. Cache only
    # the verified prefix until a well-formed ordered reply can be proved.
    for mode in ("reordered", "duplicate", "malformed", "wrong-txs", "early-withdrawals"):
        data, cache = work / mode, work / (mode + "-cache")
        data.mkdir()
        with providers(mode, (0, LAST, mode, "-omit", "190"), (190, 190, "normal")) as logs:
            sync(LAST, hashes[-1], "--connections", "1", online=True, error="no remaining peers")
        supplied(logs[1], 190, 190)
        assert rows(data) == origin
        assert {p.stem for p in cache.glob("*.rlp")} == set(hashes[1:191])
        with providers(mode + "-retry", (191, LAST, "normal")) as logs:
            assert sync(LAST, hashes[-1], online=True) == reference
        supplied(logs[0], 191, LAST)
        assert rows(data) == rows(baseline)
    print("ETH/71 compacted replies, identical bodies, malformed suffix rejection and retry passed")

    # A range update accompanying a short reply removes part of the
    # advertised prefix. A malformed fallback cannot fill that gap.
    data, cache = work / "moving", work / "moving-cache"
    data.mkdir()
    with providers("moving", (137, LAST, "normal"), (0, 136, "normal", "-rewind", "72"),
                   (73, 136, "body"), (73, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], "--connections", "2", online=True,
                    diagnostic="switching peer (ommers hash)") == reference
    supplied(logs[0], 137, LAST)
    supplied(logs[1], 1, 72, announced=136)
    assert len(logs[2].read_text().splitlines()) == 1
    supplied(logs[3], 73, 136)
    assert rows(data) == rows(baseline)

    # A genuine one-block gap must not publish this window. A later peer
    # with just that block can finish without retransmitting any checked body.
    data, cache = work / "gap", work / "gap-cache"
    data.mkdir()
    with providers("gap", (137, LAST, "normal"), (0, 135, "normal")) as logs:
        sync(LAST, hashes[-1], online=True, error="no remaining peers")
    supplied(logs[0], 137, LAST)
    supplied(logs[1], 1, 135)
    assert rows(data) == origin and not (cache / (hashes[136] + ".rlp")).exists()
    with providers("missing", (136, 136, "normal")) as logs:
        assert sync(LAST, hashes[-1], online=True) == reference
    supplied(logs[0], 136, 136)
    assert rows(data) == rows(baseline)
    print("Mainnet ETH/71 split ranges, sparse Geth, update, malformed fallback and single-hole restart passed")

    # Two complete windows and an uneven prefix. The bad terminal seal
    # must roll back the final commit, including after restoring headers.
    count = LAST + 2 * 1024
    args.end = count
    era1.export(args, converter, timeout=60)
    expected = []
    reference = run("history", "--data", work / "long-file", "--chain", chain, "--jobs", "2",
                    "--commit-interval", "128", progress=expected)
    assert [row["number"] for row in expected] == [*range(128, count, 128), count]
    assert expected[-1] == reference
    data, cache = work / "long-sync", work / "long-cache"
    data.mkdir()
    limit = ("--max-blocks", str(count))
    sync(count, reference["hash"], "--max-blocks", "0", error="positive limit")
    sync(count, reference["hash"], *limit, *limit, error="duplicate mainnet")
    sync(count, reference["hash"], "--max-blocks", str(count - 1), error=f"within {count - 1}")
    assert rows(data) == origin and not list(cache.iterdir())
    # Neither body-window boundaries nor an uncommitted lookahead may
    # duplicate or advance the file importer's cumulative checkpoints.
    commits = []
    with peer("seal", 0) as altered:
        sync(count, altered[-1], *limit, online=True, error="Ethash seal", progress=commits)
    assert commits == expected[:-1]
    durable = count - count % 128
    assert status()["number"] == durable and status()["hash"] == altered[durable]
    tail = []
    with peer("normal", durable) as canonical:
        assert canonical[-1] == reference["hash"]
        resumed = sync(count, canonical[-1], online=True, progress=tail)
    assert resumed == dict(reference, imported=count - durable,
                           transactions=reference["transactions"] - commits[-1]["transactions"],
                           ommers=reference["ommers"] - commits[-1]["ommers"])
    assert sync(count, canonical[-1], progress=tail)["alreadyPresent"] == 1
    assert tail == [resumed]
    assert rows(data) == rows(work / "long-file")
    data = work / "long-replay"
    data.mkdir()
    replay = []
    assert sync(count, canonical[-1], *limit, progress=replay) == reference
    assert replay == expected
    assert rows(data) == rows(work / "long-file")

    # The ommer check at 515 consults the retained body at 512. Both
    # adjacent bodies decode, but only the matching one belongs here.
    data = work / "prefix-512"
    data.mkdir()
    assert sync(512, canonical[512])["imported"] == 512
    compact = work / "base-512"
    base = run("history", "--data", data, "--export-checkpoint", compact)
    pin = ("--checkpoint-id", base["checkpointId"])
    data = compact
    key = b"b" + bytes.fromhex(canonical[512][2:])

    def install_body(height):
        raw = (cache / (canonical[height] + ".rlp")).read_bytes()
        with closing(sqlite3.connect(data / "chain.sqlite")) as db:
            assert db.execute("UPDATE kv SET v=? WHERE k=?", (raw, key)).rowcount == 1
            db.commit()

    install_body(511)
    reports = []
    sync(515, canonical[515], *pin, error="damaged stored block", progress=reports)
    assert not reports and run("history", "--data", data, "--status", *pin)["number"] == 512
    install_body(512)
    assert sync(515, canonical[515], *pin)["imported"] == 3
    assert run("history", "--data", data, "--audit", *pin) == run(
        "history", "--data", work / "long-file", "--audit", "--from", "513", "--through", "515")

    # No single peer covers this import. Redialing across the three
    # staged windows must not duplicate requests or reset progress.
    data, cache = work / "long-split", work / "long-split-cache"
    data.mkdir()
    ranges = [(0, 400, "normal"), (401, 2199, "normal"), (2200, count, "normal")]
    updates = []
    with providers("windows", *ranges) as logs:
        assert sync(count, canonical[-1], *limit, "--connections", "1",
                    online=True, progress=updates) == reference
    for log, (first, last, _) in zip(logs, ranges):
        supplied(log, max(first, 1), last)
    assert updates == expected and rows(data) == rows(work / "long-file")

    # Both restored windows may encounter previously cached but corrupt
    # entries. A damaged header must not make a sibling branch selectable.
    data = work / "long-repair"
    data.mkdir()
    staged = [cache / (canonical[i] + ".rlp") for i in (276, 2050, 2300)]
    good = [p.read_bytes() for p in staged]
    staged[0].write_bytes(wrong_body(good[0]))
    staged[1].write_bytes(good[1][:-1])
    staged[2].write_bytes(good[0])
    updates = []
    with providers("staged", *ranges) as logs:
        assert sync(count, canonical[-1], *limit, "--cache-mib", "128",
                    online=True, progress=updates) == reference
    for log, height in zip(logs, (276, 2050, 2300)):
        supplied(log, height, height)
    assert updates == expected and [p.read_bytes() for p in staged] == good
    assert rows(data) == rows(work / "long-file")
    print(f"Mainnet multi-window seal failure, resume, replay and {count}-block cache repair matched file import")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--refs", type=Path, default=ROOT / ".cache/refs")
    parser.add_argument("--all-header-orders", action="store_true",
                        help="try all 24 orderings of four Geth archives with disjoint header ranges")
    args = parser.parse_args()
    if not __debug__:
        parser.error("checks require assertions")
    os.environ.update(GOPROXY="off", GOWORK="off", GOMAXPROCS="3", GIT_ALLOW_PROTOCOL="",
                      GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    with tempfile.TemporaryDirectory() as tmp:
        check(args.client.resolve(), args.refs.resolve(), Path(tmp), all_header_orders=args.all_header_orders)
