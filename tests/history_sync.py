"""Resume a mainnet import using pinned Nethermind samples, without HTTP."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

SAMPLES = Path(".cache/refs/nethermind/src/Nethermind/Nethermind.Era1.Test/testdata/mainnet")


def check(client, tmp):
    db = tmp / "db"

    (tmp / "local-client").symlink_to(Path(client).resolve(strict=True))

    def sync(end, *flags, source=SAMPLES, error=None):
        cmd = [sys.executable, Path("tools/history_sync.py").resolve(), "./local-client",
               "--data", db, "--through", str(end), "--offline", source.resolve(),
               "--min-free-gib", "0", *flags]
        result = subprocess.run(cmd, cwd=tmp, text=True, capture_output=True)
        if error is not None:
            assert result.returncode and error in result.stderr, result
            return
        assert result.returncode == 0, result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    sync(15_537_394, error="--through")
    for value in ("0", "513"):
        sync(1, "--commit-interval", value, error="--commit-interval")
    sync(1, "--min-free-gib", "1000000000", error="free on history volume")
    bad = tmp / "mainnet-00000-5ec1ffb8.era1"
    bad.write_bytes(b"damaged")
    sync(1, source=tmp, error="SHA-256 mismatch")
    assert not (db / "chain.sqlite").exists()
    first, = sync(127, "--commit-interval", "512")
    assert first["first"] == 1 and first["number"] == first["imported"] == 127
    sync(130, source=tmp, error="SHA-256 mismatch")
    resume, tip = sync(130, "--commit-interval", "1")
    assert resume["resumed"] and resume["hash"] == first["hash"]
    assert tip["first"] == 128 and tip["number"] == 130 and tip["imported"] == 3
    assert tip["hash"] == "0x2807e7d5796039fa4040c5db859dc599b7ac73de38978af8ee01667fb04ec5c0"
    again, = sync(130, source=tmp)
    for key in ("number", "hash", "totalDifficulty", "stateRoot"):
        assert again[key] == tip[key]
    assert not any(db.rglob("*.rlp"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(sys.argv[1], Path(directory))
    print("Pinned Era1 checksums, disk guard, resume and completed-target checks passed")
