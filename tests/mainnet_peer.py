"""Import a pinned mainnet prefix over Geth RLPx, including failure and restart."""
import argparse
from contextlib import closing, contextmanager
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

LAST = 275
GENESIS = "0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3"


def check(client, refs, work):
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
    def peer(mode, head, segment=None):
        source = ["-from-head", segment] if segment else [chain]
        with subprocess.Popen([work / "mainnet_peer", "-head", str(head), "-mode", mode, *source],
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

    def run(*argv, error=None, progress=None):
        flags = ["--progress"] if progress is not None else []
        result = subprocess.run([client, *argv, "--genesis", genesis, *flags], capture_output=True,
                                text=True, timeout=40)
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

    def sync(n, target, *extra, error=None, online=False, interval=128, progress=None):
        network = ["--transport", work / "rlpx", "--peers", work / "peers"] if online else []
        return run("sync", "--mainnet", "--db", data / "chain.sqlite", "--cache", cache,
                   "--height", str(n), "--hash", target, "--commit-interval", str(interval),
                   "--jobs", "2", *network, *extra, error=error, progress=progress)

    run("sync", "--db", data / "chain.sqlite", "--cache", cache, "--height", "0", "--hash", GENESIS,
        "--progress", error="--progress requires --mainnet")
    sync(0, GENESIS, "--progress", "--progress", error="duplicate mainnet")
    run("sync", "--db", data / "chain.sqlite", "--cache", cache, "--height", "0", "--hash", GENESIS,
        "--min-free-gib", "1", error="--min-free-gib requires --mainnet")
    sync(0, GENESIS, "--min-free-gib", "-1", error="bad decimal value")
    sync(0, GENESIS, "--min-free-gib", "0", "--min-free-gib", "1", error="duplicate mainnet")
    sync(0, GENESIS, "--min-free-gib", "9223372036854775807", error="GiB free on history volume")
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
        prefix = sync(193, hashes[193], online=True)
    assert prefix["number"] == prefix["imported"] == 193 and prefix["hash"] == hashes[193]
    assert status()["hash"] == hashes[193]
    stored = rows(data)
    sync(193, hashes[-1], error="disagrees with archive head")
    sync(192, hashes[192], error="within 1024")
    sync(LAST, hashes[-1], error="no remaining peers")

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
    with closing(sqlite3.connect(database)) as db:
        db.execute("DROP TRIGGER abort_publish")
        db.commit()
    sync(LAST, invalid[-1], interval=32, error="Ethash seal", progress=commits)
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
    with peer("normal", 257, segment) as correct:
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
    cached.write_bytes((cache / (hashes[193] + ".rlp")).read_bytes())
    sync(LAST, hashes[-1], error="wrong cached header")
    assert rows(data) == origin
    cached.write_bytes(good)
    assert sync(LAST, hashes[-1]) == reference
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
    print(f"Mainnet multi-window seal failure, resume and {count}-block cache replay matched file import")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--refs", type=Path, default=ROOT / ".cache/refs")
    args = parser.parse_args()
    if not __debug__:
        parser.error("checks require assertions")
    os.environ.update(GOPROXY="off", GOWORK="off", GOMAXPROCS="3", GIT_ALLOW_PROTOCOL="",
                      GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    with tempfile.TemporaryDirectory() as tmp:
        check(args.client.resolve(), args.refs.resolve(), Path(tmp))
