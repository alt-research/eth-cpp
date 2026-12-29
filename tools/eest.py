#!/usr/bin/env python3
"""Run the seven execution fixture suites and enforce release-specific counts."""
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
    "blockchain_tests_engine_x": 83694,
    "blockchain_tests": 104901,
}


HEGOTA = {
    "transaction_tests": 960,
    "blockchain_tests_sync": 27,
    "blockchain_tests_engine_reorg": 512,
    "state_tests": 135241,
    "blockchain_tests_engine": 132679,
    "blockchain_tests_engine_x": 132679,
    "blockchain_tests": 166861,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--hegota", action="store_true", help="tests-hegota-devnet@v1.0.0")
    args = parser.parse_args()
    cases = HEGOTA if args.hegota else CASES
    failed = []
    for suite, count in cases.items():
        print(suite, flush=True)
        run = subprocess.run([str(args.client.resolve()), "fixtures", "--jobs", str(args.jobs),
                              str(args.fixtures / suite)], stdout=subprocess.PIPE, text=True)
        print(run.stdout.strip(), flush=True)
        if run.returncode != 0 or not re.fullmatch(
                rf"{count} passed, 0 failed, 0 skipped in [1-9]\d* files", run.stdout.strip()):
            failed.append(suite)
    if failed:
        sys.exit("Coverage or execution failure in " + ", ".join(failed))
    print(f"All {sum(cases.values())} cases passed.")


if __name__ == "__main__":
    main()
