"""Recompute paired statistics from run.py output or docs/tx-roots.json."""
from collections import Counter
from itertools import permutations
import json
from pathlib import Path
from statistics import median
import sys

CLIENTS = ("cpp", "erigon", "geth")
INPUT = ("first", "last", "head", "rlp_sha256", "input_sha256", "blocks",
         "txs", "empty", "biggest", "bytes")


def check(samples):
    first = samples[0]
    total = 0
    for run in samples:
        if any(run[k] != first[k] for k in ("pins", "binary_sha256", "warmups")):
            raise ValueError("changed client or warmup count")
        if set(run["binary_sha256"]) != set(CLIENTS) or set(run["pins"]) != set(CLIENTS[1:]):
            raise ValueError("incorrect client set")
        data = run["measurements"]
        if set(data) != set(first["measurements"]) or set(data) not in ({"geth"}, {"geth", "mainnet"}):
            raise ValueError("incorrect corpus set")
        for label, entry in data.items():
            if any(entry[k] != first["measurements"][label][k] for k in INPUT):
                raise ValueError(f"changed corpus {label}")
            rows = entry["rounds"]
            orders = Counter(tuple(row["order"]) for row in rows)
            if not rows or orders != Counter({p: len(rows) // 6 for p in permutations(CLIENTS)}):
                raise ValueError("unbalanced or missing rounds")
            passes = entry["passes"]
            if passes < 1 or run["warmups"] < 1:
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


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: check.py RESULTS.json ...")
    samples = []
    for arg in sys.argv[1:]:
        doc = json.loads(Path(arg).read_bytes())
        samples.extend(doc.get("sessions", [doc]))
    print(f"Verified {check(samples)} paired rounds across {len(samples)} sessions")
