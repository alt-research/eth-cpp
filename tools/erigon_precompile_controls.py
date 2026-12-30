#!/usr/bin/env python3
"""Run active Ethereum precompile gas boundaries from the pinned Erigon tests.

This supplements tools/client_vectors.py. It never edits an upstream gas value
or removes an earlier mismatch from that adapter's results.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

REV = "017fe428379f516820e72f8b92bd13dee4929737"
ROOT = Path("erigon/execution/vm/testdata/precompiles")
# Git blob IDs allow an exported fixture tree on a VM without a .git directory.
# Erigon execution/vm/contracts_test.go:350-356,393-396. The test-only
# selector a100 chooses the implementation deployed at 0x100 in Osaka.
ACTIVE = {
    "blsG1Add": (11, "08d943bd60181791ee2cb6bae47a0bed6a4f32e1"),
    "blsG1MultiExp": (12, "f78669ed50729f5e489ffa44e270663b1378fcc5"),
    "blsG2Add": (13, "b8e1e98c2497162bc3d9670001cc7f4c7b53a8fd"),
    "blsG2MultiExp": (14, "8f49f91e525d7981eb7bab6d5cadfa1e90642bf9"),
    "blsPairing": (15, "9302fa00fa6988de7d3e713dcf43e5d8704071ac"),
    "blsMapG1": (16, "07903a3125d97a12b1a36b026da87492427e0040"),
    "blsMapG2": (17, "2da1609f8ba67485bbfa9010d510305201c4f6c0"),
    "p256Verify-EIP-7951": (256, "864f940c98498cd311abd62e426692a7db251d68"),
}
# Separate inputs for indexing the archived discrepancies. None of these
# files supplies a replacement expectation to the live control.
HISTORICAL = {
    "blsG1Add-eip": (11, "b3112c4c19c8d88b2690b565a633ac46c9c1faad"),
    "blsG1MultiExp-eip": (12, "0a1373782f577555119ef2ba9f70acf88eb42f91"),
    "blsG2Add-eip": (13, "36a7614d3c6ff9af85edceda1ddf97779c2ec438"),
    "blsG2Mul-eip": (14, "1d41f3da52d7a5c939e9f04b6d130731d12352e5"),
    "blsG2MultiExp-eip": (14, "fdf50e0fce44c77864bfdd470f3defc527871ab0"),
    "blsMapG2-eip": (17, "fa96b288dfeb5b577bd3df092ba59f325eb4eda7"),
    "blsPairing-eip": (15, "a74d848920a859c2b24964ee914e82a7a7c9aff1"),
    "p256Verify": (256, "54723147a51f7a62dc03a1c63856faa570230028"),
}


def read_rows(refs, files):
    for name, (address, expected_id) in files.items():
        path = ROOT / (name + ".json")
        data = (refs / path).read_bytes()
        blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
        if blob != expected_id:
            raise ValueError(f"wrong blob for {path} at {REV}: {blob}")
        rows = json.loads(data)
        if not rows or not isinstance(rows, list):
            raise ValueError(f"missing rows in {path}")
        for i, row in enumerate(rows):
            identifier = f"{path.as_posix()}:{i}"
            gas = row["Gas"]
            if type(gas) is not int or gas <= 0 or "ExpectedError" in row:
                raise ValueError(f"review row {identifier}")
            raw = bytes.fromhex(row["Input"].removeprefix("0x"))
            output = bytes.fromhex(row["Expected"].removeprefix("0x"))
            yield identifier, address, raw, output, gas


def archived_price(address, length):
    # Independent diagnostic on historical results only. Erigon
    # execution/protocol/params/protocol.go:177-184,207-208,295-297 and
    # execution/vm/contracts.go:1150-1165,1268-1283,1345-1346,1617-1621.
    # The archived inputs never require a discount beyond the seventh term.
    if address == 12:
        count = length // 160
        discount = (0, 1000, 949, 848, 797, 764, 750, 738)[count]
        return count * 12000 * discount // 1000
    if address == 14:
        count = length // 288
        discount = (0, 1000, 1000, 923, 884, 855, 832, 812)[count]
        return count * 22500 * discount // 1000
    if address == 15:
        return 37700 + (length // 384) * 32600
    return {11: 375, 13: 600, 17: 23800, 256: 6900}[address]


def historical(refs, report, by_input):
    archive = json.loads(report.read_text())
    if archive["inputs"]["erigon"]["source"] != REV:
        raise ValueError("wrong archived Erigon revision")
    recorded = {}
    for line in archive["gasDifferences"]:
        match = re.fullmatch(r"(\S+) gas (\d+) expected (\d+)", line)
        if not match or match[1] in recorded:
            raise ValueError(f"unexpected archived discrepancy: {line}")
        recorded[match[1]] = (int(match[2]), int(match[3]))
    if len(recorded) != 68:
        raise ValueError("expected all 68 original discrepancies")
    comparisons = []
    for identifier, address, raw, expected, gas in read_rows(refs, HISTORICAL):
        actual, original = recorded.pop(identifier)
        if gas != original or actual == original:
            raise ValueError(f"archived discrepancy changed: {identifier}")
        matches = by_input.get((address, raw), [])
        if any(output != expected or cost != actual for _, output, cost in matches):
            raise ValueError(f"active fixture disagrees at {identifier}")
        price = archived_price(address, len(raw))
        comparisons.append(dict(id=identifier, originalGas=original, recordedGas=actual,
                                ethereumGas=price, activeInputMatches=[m[0] for m in matches]))
    if recorded:
        raise ValueError(f"unaccounted differences: {list(recorded)}")
    return comparisons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runner", type=Path, help="el-vectors executable")
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    parser.add_argument("--report", type=Path, default=Path("docs/linux-client-vectors-e85f089.json"))
    args = parser.parse_args()
    by_input = defaultdict(list)
    tasks = []
    cases = Counter()
    # Gas comes directly from Erigon. The additional one-less probe is
    # a separate generated call. el-vectors requires OOG, no output and
    # zero gas left for every such probe.
    for identifier, address, raw, output, gas in read_rows(args.refs, ACTIVE):
        by_input[address, raw].append((identifier, output, gas))
        for fork in (("osaka",) if address == 256 else ("prague", "osaka")):
            case = dict(address=address, input=raw.hex(), fork=fork)
            key = f"{identifier}/{fork}"
            tasks.append(dict(case, id=key + "/exact", output=output.hex(), gas=gas, gas_limit=gas))
            tasks.append(dict(case, id=key + "/short", output=None, gas_limit=gas - 1,
                              exceeds_gas=True))
            cases[fork] += 1
    comparisons = historical(args.refs, args.report, by_input)
    contradictions = [c["id"] for c in comparisons if c["recordedGas"] != c["ethereumGas"]]
    rows = "".join(json.dumps(t, sort_keys=True) + "\n" for t in tasks)
    runner = args.runner.resolve(strict=True)
    result = subprocess.run([runner], input=rows, text=True, stdout=subprocess.PIPE, timeout=120)
    failures = result.stdout.splitlines()
    if result.returncode != int(bool(failures)):
        raise RuntimeError(f"unexpected runner exit {result.returncode} with {len(failures)} messages")
    print(json.dumps(dict(
        erigon=REV, runnerSHA256=hashlib.sha256(runner.read_bytes()).hexdigest(),
        inputSHA256=hashlib.sha256(rows.encode()).hexdigest(), exactGasCases=cases,
        oneLessCases=cases, attempted=len(tasks), failed=len(failures), failures=failures,
        historicalFailures=len(comparisons), historicalGasContradictions=contradictions,
        historicalRowsAlsoInActiveFiles=sum(bool(c["activeInputMatches"]) for c in comparisons),
        historicalComparisons=comparisons), indent=2))
    return int(bool(failures or contradictions))


if __name__ == "__main__":
    sys.exit(main())
