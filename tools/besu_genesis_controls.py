#!/usr/bin/env python3
"""Check complete Besu genesis responses with valid selectors, outside the original replay."""
import argparse
import json
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--besu", type=Path, default=Path(".cache/refs/besu"))
    parser.add_argument("--project", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if not __debug__:
        parser.error("HTTP checks require Python assertions")
    sys.path[:0] = [str(args.project / part) for part in ("tools", "tests")]
    from besu_engine import driver, fixtures, reference_pins
    from besu_tests import diff

    pin = reference_pins()["besu-eth/besu"]
    outcomes = []
    for suite, name in (("prague", "00_get_genesis_block_info.json"),
                        ("osaka", "01_get_genesis_block_info.json")):
        spec, (rows,) = fixtures(args.besu, pin, suite)
        row = dict(rows)[name]
        original, expected = row["request"], row["response"]
        if (original["method"] != "eth_getBlockByNumber" or original["params"] != ["0x00", True]
                or expected["result"]["number"] != "0x0" or row["statusCode"] != 200):
            raise ValueError(f"review genesis case {name} at {pin}")
        anchor = expected["result"]["hash"]
        # Three extra requests. Do not alter the upstream request, response
        # or the independent pass/fail status of tools/besu_engine.py.
        with driver(args.client.resolve(strict=True), spec, ["--builder-gas-limit", "60000000"],
                    jwt=True) as call:
            for method, selector in (("eth_getBlockByNumber", "0x0"),
                                     ("eth_getBlockByNumber", "earliest"),
                                     ("eth_getBlockByHash", anchor)):
                actual = call(dict(original, method=method, params=[selector, True]))
                match = json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
                outcomes.append(dict(suite=suite, fixture=name, method=method,
                                     selector=selector, match=match))
                if not match:
                    outcomes[-1]["difference"] = diff(actual, expected) or "different JSON types"
    failures = sum(not o["match"] for o in outcomes)
    print(json.dumps(dict(besu=pin, controls=outcomes, failed=failures), indent=2))
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
