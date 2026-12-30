"""Pair the Ethrex OrderedTrie adapter with tx-root-bench on both known corpora."""
import argparse
import json
from pathlib import Path
import re
from statistics import median
import subprocess

from check import INPUT
from run import ENV, HERE, corpus, reference_pins, replay_blocks, sha

ENV = dict(ENV, RAYON_NUM_THREADS="1")
PROGRAMS = ("cpp", "ethrex")
PASSES = {"geth": 500, "mainnet": 4}
PAIRS = 16
WARMUPS = 2
REFERENCE = json.loads((HERE.parents[1] / "docs/tx-roots-replay.json").read_bytes())["sessions"][0]
PINS = {label: reference_pins()[project] for label, project in
        (("geth", "ethereum/go-ethereum"), ("ethrex", "lambdaClass/ethrex"))}


def order(index):
    return list(PROGRAMS if index % 2 == 0 else reversed(PROGRAMS))


def summary(rows, passes):
    if len(rows) != PAIRS:
        raise ValueError("missing rounds")
    ratios = []
    for i, row in enumerate(rows):
        ns = row["ns"]
        if row["order"] != order(i) or set(ns) != set(PROGRAMS):
            raise ValueError("incorrect order or programs")
        if any(type(value) is not int or value <= 0 for value in ns.values()):
            raise ValueError("invalid time")
        ratios.append(ns["ethrex"] / ns["cpp"])
    return dict(median_ms_per_pass={k: median(r["ns"][k] for r in rows) / passes / 1e6
                                    for k in PROGRAMS},
                paired_ethrex_over_cpp=median(ratios), cpp_wins=sum(r > 1 for r in ratios),
                by_first={name: median(ratios[i::2]) for i, name in enumerate(PROGRAMS)})


def check(data):
    if data["pins"] != PINS or data["warmups"] != WARMUPS or set(data["measurements"]) != set(PASSES):
        raise ValueError("different reference, warmup count or data sets")
    if set(data["binary_sha256"]) != set(PROGRAMS) or any(
            not re.fullmatch("[0-9a-f]{64}", d) for d in data["binary_sha256"].values()):
        raise ValueError("invalid executable digests")
    for label, record in data["measurements"].items():
        expected = REFERENCE["measurements"][label]
        if any(record[k] != expected[k] for k in INPUT) or record["passes"] != PASSES[label]:
            raise ValueError(f"unexpected corpus or pass count for {label}")
        if summary(record["rounds"], PASSES[label]) != record["summary"]:
            raise ValueError(f"incorrect statistics for {label}")


def negative_controls(payload, programs):
    row = next(block for block in json.loads(payload) if block["txs"])
    signed = row["txs"][0]
    changed = signed[:-2] + f"{int(signed[-2:], 16)^1:02x}"
    controls = (dict(row, root="0x" + "ff"*32), dict(row, txs=[changed, *row["txs"][1:]]))
    for block in controls:
        for name, path in programs.items():
            outcome = subprocess.run([path, "1", "1"], input=json.dumps([block]).encode(),
                                     capture_output=True, env=ENV, timeout=30)
            if outcome.returncode == 0 or b"transaction root mismatch" not in outcome.stderr:
                raise ValueError(f"negative control failed for {name}")


def check_lock(upstream, adapter):
    # Compare package identities, registry sources and checksums. The standalone
    # adapter can omit workspace dependencies unused by the trie.
    def identities(path):
        sections = path.read_text().split("[[package]]")[1:]
        return {tuple(re.findall(r'^(name|version|source|checksum) = "([^"]+)"', section,
                                 flags=re.MULTILINE)) for section in sections}

    packages = identities(adapter)
    added = packages - identities(upstream)
    if added != {(("name", "ethrex-tx-root"), ("version", "0.1.0"))}:
        raise ValueError("unexpected dependencies in adapter lock")
    names = {dict(package)["name"] for package in packages}
    if not {"ethrex-trie", "ethrex-crypto", "ethrex-rlp"} <= names:
        raise ValueError("missing Ethrex packages")


def compare(args):
    programs = dict(zip(PROGRAMS, map(Path.resolve, args.run)))
    if programs["cpp"].samefile(programs["ethrex"]):
        raise ValueError("supply two different executables")
    for name, folder in (("geth", "go-ethereum"), ("ethrex", "ethrex")):
        def git(*cmd):
            return subprocess.check_output(["git", *cmd], cwd=args.refs / folder, env=ENV, text=True).strip()
        if git("rev-parse", "HEAD") != PINS[name] or git("status", "--porcelain"):
            raise ValueError(f"expected clean {folder} at {PINS[name]}")
    check_lock(args.refs / "ethrex/Cargo.lock", args.lock)
    batch = subprocess.check_output([programs["ethrex"], "--batch"], env=ENV).strip()
    if batch not in (b"true", b"false"):
        raise ValueError("invalid Ethrex batch flag")
    digests = {k: sha(v.read_bytes()) for k, v in programs.items()}
    result = dict(pins=PINS, binary_sha256=digests, ethrex_batch=batch == b"true",
                  adapter_lock_sha256=sha(args.lock.read_bytes()),
                  warmups=WARMUPS, measurements={})
    data = args.refs / "go-ethereum/cmd/devp2p/internal/ethtest/testdata"
    inputs = {
        "geth": corpus(programs["cpp"], data / "genesis.json", (data / "chain.rlp").read_bytes(),
                       1, 600, json.loads((data / "newpayload.json").read_bytes())),
        "mainnet": corpus(programs["cpp"], "mainnet", replay_blocks(args.replay), 26687151, 115),
    }
    for label, (payload, meta) in inputs.items():
        if any(meta[k] != REFERENCE["measurements"][label][k] for k in INPUT):
            raise ValueError(f"unrecognized {label} corpus")
        negative_controls(payload, programs)
    for label, (payload, meta) in inputs.items():
        passes = PASSES[label]
        rows = []
        for i in range(PAIRS):
            ns = {}
            for name in order(i):
                cmd = [programs[name], str(WARMUPS), str(passes)]
                ns[name] = int(subprocess.check_output(cmd, input=payload, env=ENV, timeout=60))
            rows.append(dict(order=order(i), ns=ns))
        result["measurements"][label] = dict(**meta, passes=passes, rounds=rows,
                                             summary=summary(rows, passes))
    if digests != {k: sha(v.read_bytes()) for k, v in programs.items()}:
        raise ValueError("executable changed during run")
    check(result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", type=Path, nargs=2, metavar=("CPP", "ETHREX"))
    mode.add_argument("--check", type=Path)
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--lock", type=Path, help="standalone adapter Cargo.lock")
    args = parser.parse_args()
    if args.check:
        check(json.loads(args.check.read_bytes()))
        print(f"Verified {2*PAIRS} paired rounds across both corpora")
    elif not args.replay or not args.lock:
        parser.error("--run requires --replay and --lock")
    else:
        print(json.dumps(compare(args), indent=2))
