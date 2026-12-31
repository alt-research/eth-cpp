#!/usr/bin/env python3
"""Compare fresh SQLite layouts on the pinned Geth devp2p chain."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from statistics import median
import subprocess
import tempfile

from geth_chain import SOURCE, check
from upstream_vectors import read_blob, reference_pins


PAGES = (4096, 1024, 8192, 2048)
FIXTURES = {
    "genesis.json": "3791e3ccd92c76b6ee273cc3243a69d93bd609a8d0a7695f9cbdc6a63dcb1d7f",
    "newpayload.json": "87f1ec9e77cdedf205837f11fcc7f7d9cc6a7f23b506869e927743a2aacbe105",
}


def audit(path, page):
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        check("page size", conn.execute("PRAGMA page_size").fetchone(), (page,))
        check("integrity", conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        count = 0
        for count, row in enumerate(conn.execute("SELECT k,v FROM kv ORDER BY k"), 1):
            for field in row:
                digest.update(len(field).to_bytes(8, "big"))
                digest.update(field)
        check("row count", count, 16961)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("helper", type=Path)
    parser.add_argument("--work-dir", type=Path, default=Path.cwd())
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    source.add_argument("--fixtures", type=Path, help="directory containing the two pinned JSON files")
    args = parser.parse_args()
    pin = reference_pins()["ethereum/go-ethereum"]
    rows = []
    expected = None
    with tempfile.TemporaryDirectory(dir=args.work_dir.resolve()) as folder:
        root = Path(folder)
        for name, checksum in FIXTURES.items():
            data = ((args.fixtures / name).read_bytes() if args.fixtures else
                    read_blob(args.geth, pin, f"{SOURCE}/{name}", text=False))
            check(name, hashlib.sha256(data).hexdigest(), checksum)
            (root / name).write_bytes(data)
        calls = json.loads((root / "newpayload.json").read_bytes())
        for i in range(-1, 8):
            # One warmup, four rotations, then the same four in reverse order.
            order = PAGES[i % 4:] + PAGES[:i % 4]
            for page in (reversed(order) if i >= 4 else order):
                with tempfile.TemporaryDirectory(dir=root) as trial:
                    target = Path(trial) / "db"
                    cmd = [args.helper.resolve(), root / "genesis.json", root / "newpayload.json",
                           target, "3", str(page)]
                    result = json.loads(subprocess.check_output(cmd, timeout=180))
                    check("blocks", result["blocks"], 600)
                    check("transactions", result["transactions"], 612)
                    check("head", result["head"], calls[-1]["params"][0]["blockHash"])
                    file = target / "chain.sqlite"
                    digest = audit(file, page)
                    if expected is None:
                        expected = digest
                    check("ordered rows", digest, expected)
                    rows.append(dict(i=i, page=page, size=file.stat().st_size, **result))
    summary = {}
    for page in PAGES:
        timed = [row for row in rows if row["i"] >= 0 and row["page"] == page]
        summary[page] = {key: median(row["total"][key] for row in timed) for key in ("wall", "cpu")}
        summary[page]["bytes"] = median(row["size"] for row in timed)
    print(json.dumps(dict(geth=pin, jobs=3, kvRows=16961, digest=expected, medians=summary,
                          helperSHA256=hashlib.sha256(args.helper.read_bytes()).hexdigest(),
                          rows=rows), indent=2))


if __name__ == "__main__":
    main()
