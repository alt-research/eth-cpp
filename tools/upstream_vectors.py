#!/usr/bin/env python3
"""Run pinned Besu and Nethermind precompile fixtures through el-vectors offline."""
import argparse
from collections import Counter
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys

BESU = "evm/src/test/resources/org/hyperledger/besu/evm/precompile"
NETHERMIND = "src/Nethermind/Nethermind.Evm.Test/PrecompileVectors"
# EIP-2537 addresses. Single-point multiplication is a one-term MSM.
BLS = {
    "fp2_to_g2": (17, 102), "fp_to_g1": (16, 102),
    "g1_add": (11, 104), "g1_mul": (12, 104), "g1_multiexp": (12, 107),
    "g2_add": (13, 104), "g2_mul": (14, 104), "g2_multiexp": (14, 107),
    "invalid_subgroup_for_pairing": (15, 121), "pairing": (15, 113),
}
MODEXP = {
    "modexp.json": ("byzantium", 17),
    "modexp_eip2565.json": ("prague", 47),
    "modexp_eip7883.json": ("osaka", 45),
}


def reference_pins():
    lock = Path(__file__).resolve().parents[1] / "references.lock"
    return dict(line.split() for line in lock.read_text().splitlines() if line.strip())


def read_blob(repo, revision, path, *, text=True):
    # Read the pinned objects, including in a checkout with unrelated edits.
    # Do not fetch missing objects from a partial clone.
    return subprocess.check_output(
        ["git", "-C", repo, "cat-file", "blob", f"{revision}:{path}"],
        text=text, env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL=""))


def vectors(refs, pins):
    def besu(file):
        return read_blob(refs / "besu", pins["besu"], f"{BESU}/{file}")

    for stem, (address, count) in BLS.items():
        file = stem + ".csv"
        rows = []
        for row in csv.DictReader(io.StringIO(besu(file))):
            # A missing result denotes exceptional halt. Check that all gas
            # was consumed via el-vectors, even for rows with old price hints.
            result = row["result"] or None
            test = dict(input=row["input"], address=address, output=result, fork="prague")
            if result is not None:
                test["gas"] = int(row["gas"])
            rows.append(test)
        yield "besu/" + file, count, rows

    file = "p256verify_test_vectors.json"
    # As in Besu's P256VerifyPrecompiledContractTest, use the Expected
    # field for output and its separate 6,900 gas assertion for Osaka.
    yield "besu/" + file, 778, [
        dict(input=r["Input"], output=r["Expected"], address=256, fork="osaka", gas=6900)
        for r in json.loads(besu(file))]

    file = "pointEvaluationPrecompile.json"
    kzg = json.loads(besu(file))
    yield "besu/" + file, 4, [
        dict(input=r["Input"], output=kzg["PrecompileReturnValue"] if r["Valid"] else None,
             address=10, fork="cancun") for r in kzg["TestCases"]]

    for file, (fork, count) in MODEXP.items():
        data = read_blob(refs / "nethermind", pins["nethermind"], f"{NETHERMIND}/{file}")
        yield "nethermind/" + file, count, [
            dict(input=r["Input"], output=r["Expected"], address=5, fork=fork, gas=r["Gas"])
            for r in json.loads(data)]


def key(row):
    return row["address"], bytes.fromhex(row["input"].removeprefix("0x"))


def previous_inputs(refs):
    """Count overlap with the earlier adapter, ignoring prices and forks."""
    from client_vectors import SUITES, historical, testcases

    seen = set()
    for suite in SUITES:
        base = refs / suite
        files = sorted((base / "precompiles").glob("*.json")) or sorted(base.rglob("*.json"))
        if not files:
            raise ValueError(f"missing previous fixture set {suite}")
        for path in files:
            if suite.startswith("eth2030/") and path.is_symlink():
                continue  # symlinks to Geth
            seen.update(key(row) for row in testcases(path) if row["address"])
    for _, rows in historical(refs):
        seen.update(key(row) for row in rows if row.get("address"))
    return seen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runner", type=Path)
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    parser.add_argument("--overlap", action="store_true", help="compare with client_vectors.py inputs")
    args = parser.parse_args()
    versions = reference_pins()
    pins = {"besu": versions["besu-eth/besu"], "nethermind": versions["NethermindEth/nethermind"]}
    tests = {}
    totals = {}
    for name, count, rows in vectors(args.refs, pins):
        if len(rows) != count:
            raise ValueError(f"expected {count} fixtures in {name}, got {len(rows)}")
        totals[name] = count
        for index, row in enumerate(rows, 1):
            for field in ("input", "output"):
                if row[field] is not None:
                    row[field] = row[field].removeprefix("0x")
                    bytes.fromhex(row[field])
            tests[f"{name}:{index}"] = row
    data = "".join(json.dumps(dict(id=k, **v)) + "\n" for k, v in tests.items())
    run = subprocess.run([args.runner.resolve()], input=data, stdout=subprocess.PIPE, text=True)
    failures = Counter()
    failed = set()
    for line in run.stdout.splitlines():
        case = line.split(" ", 1)[0]
        if case not in tests or case in failed:
            raise RuntimeError(f"unexpected runner output {line!r}")
        print(line, file=sys.stderr)
        failures[case.split(":")[0]] += 1
        failed.add(case)
    if run.returncode != int(bool(failed)):
        raise RuntimeError(f"unexpected runner exit {run.returncode}")
    unique = {key(row) for row in tests.values()}
    report = dict(pins=pins, passed=len(tests) - len(failed), failed=len(failed),
                  distinct_inputs=len(unique),
                  files={k: dict(passed=v-failures[k], failed=failures[k]) for k, v in totals.items()})
    if args.overlap:
        report["inputs_absent_from_client_vectors"] = len(unique - previous_inputs(args.refs))
    print(json.dumps(report, indent=2))
    return run.returncode


if __name__ == "__main__":
    sys.exit(main())
