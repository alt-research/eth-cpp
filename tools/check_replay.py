#!/usr/bin/env python3
"""Verify replay output against independently supplied block hashes and gas counts."""
import argparse
import csv
from pathlib import Path
import re
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("manifest", type=Path, help="CSV with number,hash,gas columns")
    parser.add_argument("directories", type=Path, nargs="+")
    parser.add_argument("--network", default="mainnet", choices=["mainnet", "hoodi", "sepolia"])
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    with args.manifest.open(newline="") as manifest:
        expected = [(str(int(row["number"])), row["hash"].lower(), str(int(row["gas"])))
                    for row in csv.DictReader(manifest)]
    if not expected or len(set(x[0] for x in expected)) != len(expected):
        parser.error("empty manifest or duplicate block height")
    files = []
    for number, block_hash, _ in expected:
        if not re.fullmatch("0x[0-9a-f]{64}", block_hash):
            parser.error(f"invalid block hash at {number}")
        choices = (folder / (number + suffix) for folder in args.directories for suffix in (".json", ".json.gz"))
        path = next((p for p in choices if p.is_file()), None)
        if not path:
            parser.error(f"missing witness for {number}")
        files.append(str(path))
    cmd = [str(args.client.resolve()), "replay", "--batch", "--jobs", str(args.jobs), "--network", args.network]
    for start in range(0, len(files), 1024):
        chunk = files[start:start + 1024]
        output = subprocess.run(cmd + chunk, check=True, text=True, stdout=subprocess.PIPE).stdout
        rows = re.findall(r"^(\d+) (0x[0-9a-f]{64}) is valid, with (\d+) gas$", output, re.M)
        if len(rows) != len(chunk):
            raise SystemExit("expected one successful result per input")
        for i, actual in enumerate(rows):
            reference = expected[start + i]
            if reference != actual:
                raise SystemExit(f"expected {reference}, got {actual}")
    print(f"{len(files)} block hashes and gas counts matched.")


if __name__ == "__main__":
    main()
