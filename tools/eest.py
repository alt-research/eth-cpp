#!/usr/bin/env python3
"""Run all seven execution fixture suites or a selection with release-specific counts."""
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path, nargs="?")
    parser.add_argument("fixtures", type=Path, nargs="?")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--hegota", action="store_true", help="tests-hegota-devnet@v1.0.0")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--suite", metavar="NAME", action="append", choices=tuple(CASES),
                       help="run only this suite, repeat for more (see --list-suites)")
    group.add_argument("--engine-rpc", action="store_true",
                       help="run Engine and Engine X through JSON-RPC, including exact error codes")
    group.add_argument("--engine-sync", action="store_true",
                       help="check Engine X via RPC and recover announced tips from peer blocks")
    group.add_argument("--list-suites", action="store_true",
                       help="list suite names and expected case counts without running the client")
    args = parser.parse_intermixed_args(argv)
    cases = HEGOTA if args.hegota else CASES
    if args.list_suites:
        for name, count in cases.items():
            print(f"{name}\t{count}")
        return
    if args.client is None or args.fixtures is None:
        parser.error("client and fixtures are required to run tests")

    if args.engine_rpc:
        args.suite = ("blockchain_tests_engine", "blockchain_tests_engine_x")
    if args.engine_sync:
        args.suite = ("blockchain_tests_engine_x",)
    selected = {name: cases[name] for name in args.suite} if args.suite else cases
    partial = len(selected) < len(cases)
    if partial:
        print(f"Running {len(selected)} of {len(cases)} suites "
              f"({sum(selected.values())} of {sum(cases.values())} cases).", flush=True)
    failed = []
    for suite, count in selected.items():
        print(suite, flush=True)
        command = [str(args.client.resolve()), "fixtures", "--jobs", str(args.jobs)]
        if args.engine_rpc:
            command.append("--engine-rpc")
        if args.engine_sync:
            command.append("--engine-sync")
        run = subprocess.run([*command, str(args.fixtures / suite)], stdout=subprocess.PIPE, text=True)
        print(run.stdout.strip(), flush=True)
        expected = rf"{count} passed, 0 failed, 0 skipped in [1-9]\d* files"
        if args.engine_sync:
            targets = (114691, 11505, 91, 6434) if args.hegota else (72550, 7584, 60, 3532)
            valid, invalid, unavailable, rpc_only = targets
            expected = (f"Sync targets: {valid} valid, {invalid} invalid, "
                        f"{unavailable} unavailable, {rpc_only} RPC-only graphs\n"
                        + expected)
        if run.returncode != 0 or not re.fullmatch(expected, run.stdout.strip()):
            failed.append(suite)
    if failed:
        sys.exit("Coverage or execution failure in " + ", ".join(failed))
    if partial:
        print(f"All {sum(selected.values())} selected cases passed "
              f"({len(selected)} of {len(cases)} suites).")
    else:
        print(f"All {sum(cases.values())} cases passed.")


if __name__ == "__main__":
    main()
