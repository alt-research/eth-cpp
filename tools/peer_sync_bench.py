"""Compare two clients fetching identical blocks through shared ETH/72 sessions."""
import argparse
from contextlib import redirect_stdout
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from body_ranges import HEIGHT, chain, check
from inclusion import genesis


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--pairs", type=int, default=8)
    args = parser.parse_args()
    if not __debug__ or args.pairs < 2 or args.pairs % 2:
        parser.error("enable assertions and specify an even number of pairs >= 2")
    clients = [c.resolve(strict=True) for c in (args.previous, args.candidate)]
    spec = genesis()
    del spec["config"]["bogotaTime"]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        blocks = chain(root, clients[0], spec)
        assert chain(root, clients[1], spec) == blocks
        result = dict(blocks=HEIGHT, head=blocks[0][HEIGHT], protocol="eth/72",
                      binarySHA256=[hashlib.sha256(c.read_bytes()).hexdigest() for c in clients])
        for mode in ("static", "fragmented"):
            trials = []
            for trial in range(-1, args.pairs):
                times = [None, None]
                for index in ((0, 1) if trial % 2 == 0 else (1, 0)):
                    with tempfile.TemporaryDirectory(dir=root) as job, redirect_stdout(sys.stderr):
                        start = perf_counter_ns()
                        check(Path(job) / "db", clients[index], spec, blocks, 72, mode)
                        times[index] = (perf_counter_ns() - start) / 1e6
                if trial >= 0:
                    trials.append(times)
            result[mode] = dict(milliseconds=trials,
                                pairedSpeedup=median(old / new for old, new in trials))
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
