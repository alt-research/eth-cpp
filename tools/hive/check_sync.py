#!/usr/bin/env python3
"""Check a complete Hive peer matrix, including clients skipped at build time."""
import argparse
import collections
import json
from pathlib import Path


def check(report, suite, clients):
    if report["name"] != suite or suite not in ("sync", "snapsync"):
        raise ValueError("unexpected Hive suite")
    if not clients or len(set(clients)) != len(clients):
        raise ValueError("expected distinct client names")
    role = "snap-sync" if suite == "snapsync" else "sync"
    expected = [f"{source} as {role} server" for source in clients]
    expected += [f"sync {sink} from {source}" for source in clients for sink in clients]
    tests = list(report["testCases"].values())
    names = collections.Counter(case["name"] for case in tests)
    missing = [name for name in expected if names[name] != 1]
    errors = []
    if missing:
        errors.append(f"missing or duplicate {suite} cases: {missing}")
    failures = [case["name"] for case in tests if case["summaryResult"]["pass"] is not True]
    if failures:
        errors.append(f"failed {suite} cases: {failures}")
    if unexpected := sorted(set(names) - set(expected)):
        errors.append(f"unexpected {suite} cases: {unexpected}")
    if errors:
        raise ValueError(" / ".join(errors))
    return len(tests)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("suite", choices=("sync", "snapsync"))
    p.add_argument("clients", help="comma-separated client names")
    args = p.parse_args()
    files = list(args.directory.glob("[0-9]*.json"))
    if len(files) != 1:
        p.error("expected one completed Hive result")
    report = json.loads(files[0].read_bytes())
    clients = args.clients.split(",")
    try:
        n = check(report, args.suite, clients)
    except (KeyError, TypeError, ValueError) as exc:
        p.error(str(exc))
    print(f"{args.suite} passed {n} cases including {len(clients)**2} peer pairings")
    print(json.dumps(report.get("clientVersions", {}), sort_keys=True))


if __name__ == "__main__":
    main()
