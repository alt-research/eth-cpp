"""Alternate two tx-root-bench builds or audit the published comparison."""
import argparse
import json
from pathlib import Path
from statistics import median
import subprocess

from run import corpus, sha

DOCS = Path(__file__).resolve().parents[2] / "docs"
NAMES = ("old", "new")
PASSES = {"geth": 500, "mainnet": 120}


def order(i):
    return list(NAMES if i % 2 == 0 else reversed(NAMES))


def stats(rounds, passes):
    if len(rounds) != 24:
        raise ValueError("expected 24 pairs")
    for i, row in enumerate(rounds):
        ns = row["ns"]
        if row["order"] != order(i) or set(ns) != set(NAMES):
            raise ValueError("unexpected execution order or implementation")
        if any(type(v) is not int or v <= 0 for v in ns.values()):
            raise ValueError("invalid duration")
    times = {k: median(r["ns"][k] for r in rounds) / passes / 1e6 for k in NAMES}
    ratios = [r["ns"]["old"] / r["ns"]["new"] for r in rounds]
    return dict(median_ms_per_pass=times, paired_speed=median(ratios), wins=sum(x > 1 for x in ratios))


def validate(result, published):
    if result["warmups"] != 8 or set(result["measurements"]) != set(PASSES):
        raise ValueError("unexpected warmups or inputs")
    for k, file in zip(NAMES, ("tx-roots.json", "tx-roots-optimized.json")):
        reference = json.loads((DOCS / file).read_bytes())["sessions"][-1]
        if published and result["binary_sha256"][k] != reference["binary_sha256"]["cpp"]:
            raise ValueError(f"unexpected {k} executable")
        for label, m in result["measurements"].items():
            if m["input_sha256"] != reference["measurements"][label]["input_sha256"]:
                raise ValueError(f"unexpected {label} input")
    for label, n in PASSES.items():
        m = result["measurements"][label]
        if m["passes"] != n or any(m[k] != v for k, v in stats(m["rounds"], n).items()):
            raise ValueError(f"invalid {label} result")


def inputs_for(args, cpp):
    data = args.refs / "go-ethereum/cmd/devp2p/internal/ethtest/testdata"
    witnesses = json.loads((DOCS / "native-trie.json").read_bytes())["witness"]["inputSHA256"]
    chunks = []
    for n in range(26687119, 26687123):
        raw = (args.blocks / f"{n}.json").read_bytes()
        if sha(raw) != witnesses[str(n)]:
            raise ValueError(f"unexpected witness at {n}")
        chunks.append(bytes.fromhex(json.loads(raw)["block"][2:]))
    inputs = {
        "geth": corpus(cpp, data / "genesis.json", (data / "chain.rlp").read_bytes(), 1, 600,
                       json.loads((data / "newpayload.json").read_bytes()))[0],
        "mainnet": corpus(cpp, "mainnet", b"".join(chunks), 26687119, 4)[0],
    }
    expected = json.loads((DOCS / "tx-roots.json").read_bytes())["sessions"][-1]["measurements"]
    if any(sha(data) != expected[k]["input_sha256"] for k, data in inputs.items()):
        raise ValueError("unexpected benchmark inputs")
    return inputs


def run(args):
    programs = dict(zip(NAMES, (p.resolve() for p in args.run)))
    inputs = inputs_for(args, programs["old"])
    result = dict(binary_sha256={k: sha(p.read_bytes()) for k, p in programs.items()},
                  warmups=8, measurements={})
    for label, n in PASSES.items():
        rows = []
        for i in range(24):
            ns = {k: int(subprocess.check_output([programs[k], "8", str(n)], input=inputs[label],
                                                  timeout=10)) for k in order(i)}
            rows.append(dict(order=order(i), ns=ns))
        result["measurements"][label] = dict(input_sha256=sha(inputs[label]), passes=n,
                                             rounds=rows, **stats(rows, n))
    validate(result, published=False)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", type=Path, nargs=2, metavar=("OLD", "NEW"))
    mode.add_argument("--check", action="store_true", help="audit the archived pair timings and binary hashes")
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    parser.add_argument("--blocks", type=Path, default=Path(".cache/blocks"))
    args = parser.parse_args()
    if args.check:
        validate(json.loads((DOCS / "tx-roots-crossover.json").read_bytes()), published=True)
        print("Verified 48 alternating pairs and both original executable digests")
    else:
        print(json.dumps(run(args), indent=2))
