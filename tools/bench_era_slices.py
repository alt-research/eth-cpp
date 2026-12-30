"""Compare offline Era1 conversion with and without reuse against a closed range audit."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import tempfile
import time

import history_sync as history


def measure(args):
    audit = json.loads(args.report.read_bytes())
    if audit["helperSHA256"] != args.helper_sha256:
        raise ValueError("use the same trusted converter that produced the report")
    entries = history.parse_manifest(history.era1.read_checksums(
        args.helper_dir / history.era1.CHECKSUMS.name))
    full = audit["audit"]
    entry = entries[full["first"] // history.SPAN]
    if entry != (audit["sha256OfArchive"], audit["era1"]):
        raise ValueError("unexpected source archive")
    windows = [row["audit"] for row in audit["ranges"]]
    cursor = full["first"]
    for part in windows:
        if part["first"] != cursor or part["number"] < cursor:
            raise ValueError("gap in audited windows")
        cursor = part["number"] + 1
    if len(windows) < 2 or cursor != full["number"] + 1:
        raise ValueError("need two or more contiguous windows covering the audit")

    def trial(reuse):
        cache = history.EraSlices() if reuse else None
        started = time.monotonic_ns()
        # Count the independent closing conversion on both sides. Each window
        # uses a fresh private helper copy and freshly hashed archive.
        for part in [*windows, full]:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                if shutil.disk_usage(root).free < (args.min_free_gib << 30) + history.EraSlices.limit:
                    raise OSError("insufficient space for the next export")
                helper = root / "ethcpp-era1"
                shutil.copyfile(args.helper_dir / helper.name, helper)
                if history.file_sha256(helper) != args.helper_sha256:
                    raise ValueError("converter digest mismatch")
                helper.chmod(0o700)
                path = history.verified_file(entry, root, args.offline, lambda: 300)
                chain = root / "chain.rlp"
                first, last = part["first"], part["number"]
                if reuse and part is not full:
                    if not cache.write(chain, first, last, helper, args.helper_sha256, path, entry,
                                       lambda: 300, None):
                        raise ValueError("this archive cannot use the bounded cache")
                else:
                    export = history.era1.parse_args(["--chain", str(chain), "--start", str(first),
                                                      "--end", str(last), str(path)])
                    history.era1.export(export, helper, timeout=300)
                if "0x" + history.file_sha256(chain) != part["sha256OfBlocks"]:
                    raise ValueError(f"conversion differs from audited blocks {first}-{last}")
        return time.monotonic_ns() - started

    pairs = []
    for i in range(args.pairs):
        order = [False, True] if i % 2 == 0 else [True, False]
        pair = {"reuse" if reuse else "fresh": trial(reuse) for reuse in order}
        pairs.append(pair)
    ratios = [p["fresh"] / p["reuse"] for p in pairs]
    return dict(platform=platform.system() + " " + platform.machine(),
                cpus=sorted(os.sched_getaffinity(0)), report=args.report.name,
                reportSHA256=history.file_sha256(args.report), helperSHA256=args.helper_sha256,
                driverSHA256=history.file_sha256(Path(history.__file__)),
                benchmarkSHA256=history.file_sha256(Path(__file__)),
                archiveSHA256=entry[0], first=full["first"], last=full["number"],
                windows=len(windows), independentClosingExport=True, pairsNs=pairs,
                medianPairedSpeedup=median(ratios), wins=sum(v > 1 for v in ratios))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--helper-dir", type=Path, required=True)
    parser.add_argument("--helper-sha256", required=True)
    parser.add_argument("--offline", type=Path, required=True)
    parser.add_argument("--min-free-gib", type=int, default=20)
    parser.add_argument("--pairs", type=int, default=4)
    args = parser.parse_args()
    if args.pairs < 2 or args.pairs % 2 or args.min_free_gib < 0:
        parser.error("use an even positive pair count and a nonnegative reserve")
    print(json.dumps(measure(args), indent=2))
