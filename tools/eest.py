#!/usr/bin/env python3
"""Run the six tests@v21.0.3 execution fixture suites, enforcing full coverage."""
import argparse
from pathlib import Path
import re
import subprocess
import sys

CASES = {
    "transaction_tests": 750,
    "blockchain_tests_sync": 18,
    "blockchain_tests_engine_reorg": 416,
    "state_tests": 83559,
    "blockchain_tests_engine": 83694,
    "blockchain_tests": 104901,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    failed = []
    for suite, count in CASES.items():
        print(suite, flush=True)
        run = subprocess.run([str(args.client.resolve()), "fixtures", "--jobs", str(args.jobs),
                              str(args.fixtures / suite)], stdout=subprocess.PIPE, text=True)
        print(run.stdout.strip(), flush=True)
        if run.returncode != 0 or not re.fullmatch(
                rf"{count} passed, 0 failed, 0 skipped in [1-9]\d* files", run.stdout.strip()):
            failed.append(suite)
    if failed:
        sys.exit("Coverage or execution failure in " + ", ".join(failed))
    print(f"All {sum(CASES.values())} cases passed.")


if __name__ == "__main__":
    main()
