"""Offline transaction-root comparison. See docs/tx-roots.md for build commands."""
import argparse
import hashlib
from itertools import permutations
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from upstream_vectors import reference_pins

ENV = dict(os.environ, GOMAXPROCS="1", GOWORK="off", GOPROXY="off", GOTOOLCHAIN="local",
           GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_ALLOW_PROTOCOL="")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def replay_blocks(source):
    """Use either the original 115 replay witnesses or their concatenated block RLP."""
    if source.is_dir():
        hashes = hashlib.sha256()
        chunks = []
        for number in range(26687151, 26687266):
            witness = (source / f"{number}.json").read_bytes()
            hashes.update(hashlib.sha256(witness).digest())
            chunks.append(bytes.fromhex(json.loads(witness)["block"][2:]))
        report = json.loads((HERE.parents[1] / "docs/replay-fa2f34a.json").read_bytes())
        if {row["inputs_sha256"] for row in report["measurements"]} != {hashes.hexdigest()}:
            raise ValueError("different replay witness set")
        raw = b"".join(chunks)
    else:
        raw = source.read_bytes()
    if sha(raw) != "5e311216efacca7db181dda24770dd8be0a232fbd54c5ae63f1c443685aa996f":
        raise ValueError("different RLP stream for blocks 26687151–26687265")
    return raw


def corpus(cpp, source, raw, first, count, expected=None):
    decoded = subprocess.check_output([cpp, "--extract", source], input=raw, env=ENV)
    blocks = [json.loads(line) for line in decoded.splitlines()]
    if len(blocks) != count or expected is not None and len(expected) != count + 1:
        raise ValueError("wrong chain length")
    for i, row in enumerate(blocks):
        if row["number"] != first + i or (i and row["parent"] != blocks[i-1]["hash"]):
            raise ValueError("broken chain")
        if expected is not None:
            payload = expected[i + 1]["params"][0]
            if row["hash"] != payload["blockHash"] or row["txs"] != payload["transactions"]:
                raise ValueError("Geth payload disagreement")
    sizes = [len(row["txs"]) for row in blocks]
    inputs = [dict(root=row["root"], txs=row["txs"]) for row in blocks]
    payload = json.dumps(inputs, separators=(",", ":")).encode()
    return payload, dict(first=first, last=blocks[-1]["number"], head=blocks[-1]["hash"],
                         rlp_sha256=sha(raw), input_sha256=sha(payload), blocks=count,
                         txs=sum(sizes), empty=sizes.count(0), biggest=max(sizes),
                         bytes=sum(len(t)//2-1 for row in blocks for t in row["txs"]))


def run(args):
    pins = reference_pins()
    refs = {}
    programs = {"cpp": args.cpp.resolve()}
    for label, project in (("erigon", "erigontech/erigon"), ("geth", "ethereum/go-ethereum")):
        repo = args.refs / project.split("/")[1]
        def git(*cmd):
            return subprocess.check_output(["git", *cmd], cwd=repo, env=ENV, text=True).strip()
        if git("rev-parse", "HEAD") != pins[project] or git("status", "--porcelain"):
            raise ValueError(f"expected clean {project} at {pins[project]}")
        refs[label] = pins[project]
        programs[label] = (args.bin_dir / label).resolve()
    data = args.refs / "go-ethereum/cmd/devp2p/internal/ethtest/testdata"
    corpora = {"geth": corpus(programs["cpp"], data / "genesis.json",
                              (data / "chain.rlp").read_bytes(), 1, 600,
                              json.loads((data / "newpayload.json").read_bytes()))}
    if args.blocks:
        manifest = json.loads((HERE.parents[1] / "docs/native-trie.json").read_bytes())["witness"]
        chunks = []
        for number in range(26687119, 26687123):
            witness = (args.blocks / f"{number}.json").read_bytes()
            if sha(witness) != manifest["inputSHA256"][str(number)]:
                raise ValueError(f"unexpected witness at {number}")
            chunks.append(bytes.fromhex(json.loads(witness)["block"][2:]))
        corpora["mainnet"] = corpus(programs["cpp"], "mainnet", b"".join(chunks), 26687119, 4)
    elif args.replay:
        corpora["mainnet"] = corpus(programs["cpp"], "mainnet", replay_blocks(args.replay),
                                    26687151, 115)
    # Exercise an actual nonempty leaf in each negative control.
    for label, (payload, _) in corpora.items():
        wrong = next(row for row in json.loads(payload) if row["txs"])
        wrong["root"] = "0x" + "ff" * 32
        for name, program in programs.items():
            failed = subprocess.run([program, "1", "1"], input=json.dumps([wrong]).encode(),
                                    capture_output=True, env=ENV)
            if not failed.returncode or b"root mismatch" not in failed.stderr:
                raise ValueError(f"{name} failed the {label} negative control")
    results = dict(pins=refs, binary_sha256={k: sha(v.read_bytes()) for k, v in programs.items()},
                   warmups=args.warmup, measurements={})
    for label, (payload, info) in corpora.items():
        passes = args.small if label == "geth" else args.large
        rows = []
        for order in list(permutations(programs)) * args.cycles:
            sample = {}
            for name in order:
                command = [programs[name], str(args.warmup), str(passes)]
                ns = int(subprocess.check_output(command, input=payload, env=ENV))
                if ns <= 0:
                    raise ValueError("bad clock")
                sample[name] = ns
            rows.append(dict(order=order, ns=sample))
        info["passes"] = passes
        info["median_ms_per_pass"] = {name: median(r["ns"][name] for r in rows)/1e6/passes
                                      for name in programs}
        info["paired"] = {name: dict(reference_over_cpp=median(r["ns"][name]/r["ns"]["cpp"] for r in rows),
                                     cpp_wins=sum(r["ns"]["cpp"] < r["ns"][name] for r in rows))
                          for name in refs}
        info["rounds"] = rows
        results["measurements"][label] = info
    return results


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("cpp", type=Path)
    p.add_argument("bin_dir", type=Path, help="directory containing erigon and geth helpers")
    p.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    extra = p.add_mutually_exclusive_group()
    extra.add_argument("--blocks", type=Path, help="directory of four mainnet witness files")
    extra.add_argument("--replay", type=Path, help="115 replay witnesses or their concatenated block RLP")
    p.add_argument("--cycles", type=int, default=3)
    p.add_argument("--warmup", type=int, default=8)
    p.add_argument("--small", type=int, default=150)
    p.add_argument("--large", type=int, default=40)
    args = p.parse_args()
    if min(args.small, args.large, args.warmup, args.cycles) < 1:
        p.error("counts must be positive")
    print(json.dumps(run(args), indent=2))
