"""Offline integration checks using the first ten blocks captured by tools/orbit.py."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--cache", type=Path, default=Path(".cache/orbit"))
    args = parser.parse_args()
    exe = str(args.client.resolve())
    spec = args.cache / "genesis-spec.json"
    blocks = [args.cache / "blocks" / f"{i:06d}.json" for i in range(11)]

    def run(cmd):
        return subprocess.run([exe] + list(map(str, cmd)), capture_output=True, text=True, timeout=60)

    def replay(data, jobs=6):
        return run(["orbit", "--jobs", jobs, "--genesis", spec] + data)

    serial, parallel = replay(blocks, 1), replay(blocks)
    if (serial.returncode != 0 or parallel.returncode != 0 or serial.stdout != parallel.stdout or
            len(serial.stdout.splitlines()) != len(blocks)):
        raise RuntimeError((serial.stderr, parallel.stderr))
    for n, line in enumerate(serial.stdout.splitlines()):
        header = json.loads(blocks[n].read_text())
        expected = f"{n} {header['hash']} matched, {len(header['transactions'])} transactions, {int(header['gasUsed'], 16)} gas"
        if line != expected:
            raise RuntimeError(line)

    with tempfile.TemporaryDirectory() as folder:
        changed = Path(folder) / "changed.json"

        def reject(field, value, expected, transaction=False, **overrides):
            block = json.loads(blocks[-1].read_text())
            target = block["transactions"][-1] if transaction else block
            target.update(overrides)
            target[field] = value
            changed.write_text(json.dumps(block))
            result = replay(blocks[:-1] + [changed])
            if result.returncode != 1 or expected not in result.stderr or len(result.stdout.splitlines()) != 10:
                raise RuntimeError((field, result.returncode, result.stderr))

        reject("stateRoot", "0x" + "ff" * 32, "header hash mismatch")
        reject("input", "0xdeadbeef", "signed transaction hash mismatch", True)
        reject("from", "0x" + "00" * 20, "recovered sender mismatch", True)
        reject("blockNumber", "0x9", "wrong transaction position", True)
        # Block ten ends in a blob transaction. These malformed RPC fields
        # can leave the signed envelope unchanged if silently ignored.
        last = json.loads(blocks[-1].read_bytes())["transactions"][-1]
        assert last["type"] == "0x3" and last["blobVersionedHashes"]
        parity = last.get("yParity", last.get("v"))
        reject("v", hex(1 - int(parity, 16)), "conflicting signature parity", True, yParity=parity)
        mapped = {f"{i:04}": h for i, h in enumerate(last["blobVersionedHashes"])}
        reject("blobVersionedHashes", mapped, "invalid blob hash list", True)
        reject("blobVersionedHashes", {}, "invalid blob hash list", True, type="0x6", frames=[])
        reject("authorizationList", {}, "invalid authorization list", True, type="0x4")
        reject("type", "0x7f", "unsupported Orbit transaction type", True)
        reject("accessList", {}, "invalid transaction access list", True)
        reject("accessList", [{"address": "0x" + "01" * 20, "storageKeys": None}],
               "invalid access list storage keys", True)
        reject("accessList", [{"address": "0x" + "01" * 20, "storageKeys": ["0x" + "bb" * 32]}],
               "signed transaction hash mismatch", True)
        reject("nonceKeys", ["0x1"], "nonempty or malformed frame nonce keys", True, type="0x6")
        gap = replay(blocks[:3] + blocks[4:5])
        if gap.returncode != 1 or "wrong parent" not in gap.stderr:
            raise RuntimeError("missing parent accepted")
        genesis = json.loads(spec.read_text())
        genesis["gasLimit"] = "0xbebc201"
        changed.write_text(json.dumps(genesis))
        wrong = run(["orbit", "--genesis", changed] + blocks[:2])
        if wrong.returncode == 0 or "allocation mismatch" not in wrong.stderr:
            raise RuntimeError("unrecognized genesis accepted")
        node = run(["serve", "--genesis", spec, "--data", folder, "--port", "0"])
        errors = {"use --orbit to verify the Orbit allocation", "Bogota requires -DBOGOTA=ON"}
        if node.returncode != 2 or node.stderr.strip() not in errors:
            raise RuntimeError(("expected Orbit guard", node.returncode, node.stderr))
    print("Orbit serial/parallel comparison and sixteen rejection checks passed")


if __name__ == "__main__":
    main()
