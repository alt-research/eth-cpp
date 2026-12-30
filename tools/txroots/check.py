"""Recompute paired statistics from run.py output or docs/tx-roots.json."""
import argparse
from collections import Counter
from itertools import permutations
import json
from pathlib import Path
import re
from statistics import median

CLIENTS = ("cpp", "erigon", "geth")
INPUT = ("first", "last", "head", "rlp_sha256", "input_sha256", "blocks",
         "txs", "empty", "biggest", "bytes")


def check(samples, reference=None):
    if not samples:
        raise ValueError("missing sessions")
    first = samples[0]
    for field, names, size in (("pins", CLIENTS[1:], 40), ("binary_sha256", CLIENTS, 64)):
        values = first.get(field)
        if not isinstance(values, dict) or set(values) != set(names) or any(
            not isinstance(h, str) or len(h) != size or not re.fullmatch("[0-9a-f]+", h)
            for h in values.values()
        ):
            raise ValueError(f"missing or malformed {field}")
    if reference is None:
        reference = first
    if first["pins"] != reference["pins"]:
        raise ValueError("different reference client revisions")
    total = 0
    for run in samples:
        if any(run.get(k) != first[k] for k in ("pins", "binary_sha256", "warmups")):
            raise ValueError("changed client or warmup count")
        data = run["measurements"]
        if set(data) != set(first["measurements"]) or set(data) not in ({"geth"}, {"geth", "mainnet"}):
            raise ValueError("incorrect corpus set")
        for label, entry in data.items():
            for field in ("head", "rlp_sha256", "input_sha256"):
                value = entry.get(field)
                prefix = "0x" if field == "head" else ""
                if not isinstance(value, str) or not re.fullmatch(prefix + "[0-9a-f]{64}", value):
                    raise ValueError(f"missing or malformed {label} {field}")
            known = reference["measurements"].get(label)
            if known is None or any(entry[k] != known[k] for k in INPUT):
                raise ValueError(f"changed corpus {label}")
            rows = entry["rounds"]
            orders = Counter(tuple(row["order"]) for row in rows)
            if not rows or orders != Counter({p: len(rows) // 6 for p in permutations(CLIENTS)}):
                raise ValueError("unbalanced or missing rounds")
            passes = entry["passes"]
            if any(type(n) is not int or n < 1 for n in (passes, run["warmups"])):
                raise ValueError("invalid pass counts")
            for row in rows:
                if set(row["ns"]) != set(CLIENTS) or any(
                    type(ns) is not int or ns <= 0 for ns in row["ns"].values()
                ):
                    raise ValueError("invalid timing sample")
            ns = {name: [r["ns"][name] for r in rows] for name in CLIENTS}
            times = {name: median(seq) / 1e6 / passes for name, seq in ns.items()}
            if times != entry["median_ms_per_pass"]:
                raise ValueError("incorrect time per pass")
            for name in CLIENTS[1:]:
                ratios = [ref / cpp for ref, cpp in zip(ns[name], ns["cpp"])]
                if entry["paired"][name] != dict(reference_over_cpp=median(ratios),
                                                 cpp_wins=sum(r > 1 for r in ratios)):
                    raise ValueError(f"incorrect comparison with {name}")
            total += len(rows)
    return total


def read(path):
    doc = json.loads(path.read_bytes())
    return doc.get("sessions", [doc])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", nargs="+", type=Path)
    parser.add_argument("--reference", type=Path, help="match client pins and corpus metadata against this result")
    args = parser.parse_args()
    samples = [s for path in args.results for s in read(path)]
    reference = None
    if args.reference:
        previous = read(args.reference)
        check(previous)
        reference = previous[0]
    print(f"Verified {check(samples, reference)} paired rounds across {len(samples)} sessions")
