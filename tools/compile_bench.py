#!/usr/bin/env python3
"""Compare an uncached object rebuild with sccache restores in a trusted Ninja build."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shlex
import statistics
import subprocess
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if min(args.jobs, args.rounds) < 1:
        parser.error("positive --jobs and --rounds required")
    directory = args.build.resolve()
    lines = subprocess.check_output(["ninja", "-t", "commands", "eth-cpp"],
                                    text=True, cwd=directory).splitlines()
    commands = [shlex.split(line) for line in lines
                if "CMakeFiles/execution.dir/src/" in line and " -c " in line and line.endswith(".cpp")]
    if not commands or any(Path(cmd[0]).name != "sccache" or "-o" not in cmd for cmd in commands):
        parser.error("build eth-cpp with Ninja and -DETHCPP_SCCACHE=ON first")
    launcher = commands[0][0]
    originals = [directory / cmd[cmd.index("-o") + 1] for cmd in commands]
    if not all(p.is_file() for p in originals) or len({p.name for p in originals}) != len(originals):
        parser.error("need all original execution object files with unique names")

    def hits():
        counters = json.loads(subprocess.check_output([launcher, "--show-stats", "--stats-format=json"]))
        return sum(counters["stats"]["cache_hits"]["counts"].values())

    def measure(cached):
        # Leave Ninja outputs untouched and give every run an empty output directory.
        with tempfile.TemporaryDirectory() as folder:
            def rebuild(pair):
                original, template = pair
                cmd = list(template if cached else template[1:])
                dest = str(Path(folder) / original.name)
                for option, output in [("-o", dest), ("-MF", dest + ".d"), ("-MT", dest)]:
                    if option in cmd:
                        cmd[cmd.index(option) + 1] = output
                subprocess.run(cmd, cwd=directory, check=True, stdout=subprocess.DEVNULL)
                if Path(dest).read_bytes() != original.read_bytes():
                    raise ValueError(f"object differs from the existing build: {original.name}")

            start = time.perf_counter()
            with ThreadPoolExecutor(args.jobs) as pool:
                list(pool.map(rebuild, zip(originals, commands)))
            return time.perf_counter() - start

    baseline = measure(False)
    before = hits()
    samples = [measure(True) for _ in range(args.rounds)]
    delta = hits() - before
    expected = len(commands) * args.rounds
    if delta != expected:
        raise ValueError(f"expected {expected} hits, saw {delta}. Warm the cache and isolate other builds.")
    print(json.dumps(dict(objects=len(commands), jobs=args.jobs, hits=delta, uncached_seconds=baseline,
                          cached_seconds=samples, ratio=baseline / statistics.median(samples)), indent=2))


if __name__ == "__main__":
    main()
