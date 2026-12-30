#!/usr/bin/env python3
"""Export mainnet genesis and checked RLP from Era1 and ERE archives for eth-cpp history."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from upstream_vectors import reference_pins

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = Path("src/Nethermind/Nethermind.Era1.Test/testdata/mainnet")
ARCHIVES = ["mainnet-00000-5ec1ffb8.era1", "mainnet-00001-a5364e9a.era1",
            "mainnet-00002-98cbd8a9.era1"]
CHECKSUMS = Path("internal/era/eradl/checksums_mainnet.txt")
# The same source pin applies on hosts that do not have the Geth checkout.
CHECKSUMS_SHA256 = "c9855ad8932fc561a06c4d33a58b83ac2e73c8dc4d0a73b3f35e15bd2c93ae01"


def read_checksums(path):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != CHECKSUMS_SHA256:
        raise ValueError("pinned Geth mainnet manifest SHA-256 mismatch")
    return data


def checkout(refs, name, path="."):
    repo = refs / name.split("/")[-1].lower()
    pin = reference_pins()[name]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    if head != pin or subprocess.check_output(["git", "status", "--porcelain", "--", path], cwd=repo):
        raise ValueError(f"need a clean {name} checkout at {pin}")
    return repo


def build(geth, work, *, timeout=None):
    # Compile the helper at Geth's own cmd/era path to access internal/era.
    # The temporary overlay leaves every file in the checkout untouched.
    virtual = geth / "cmd/era"
    source = ROOT / "tools/geth/era1"
    overlay = work / "overlay.json"
    files = {str(virtual / path.name): str(path) for path in source.glob("*.go")}
    overlay.write_text(json.dumps({"Replace": files}))
    binary = work / "ethcpp-era1"
    subprocess.run(["go", "build", "-mod=readonly", f"-overlay={overlay}", "-o", binary,
                    "./cmd/era"], cwd=geth, check=True, timeout=timeout)
    return binary


def export(args, binary, *, stderr=None, timeout=None):
    refs = args.refs.resolve()
    archives = [path.resolve(strict=True) for path in args.eras]
    if args.chain and not archives:
        sample = checkout(refs, "NethermindEth/nethermind", SAMPLE) / SAMPLE
        archives = [sample / name for name in ARCHIVES]

    with ExitStack() as stack:
        outputs = {}
        for path in (args.genesis, args.chain):
            if not path:
                continue
            if path.resolve() in archives or path.resolve() in outputs:
                raise ValueError(f"input/output path collision at {path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            work = stack.enter_context(tempfile.TemporaryDirectory(dir=path.parent))
            outputs[path.resolve()] = Path(work) / path.name
        if args.genesis:
            genesis = json.loads(subprocess.check_output([binary, "-genesis"], timeout=timeout))
            cfg = genesis["config"]
            # Keep the TTD exact in JSON readers with 64-bit integer limits.
            cfg["terminalTotalDifficulty"] = hex(cfg["terminalTotalDifficulty"])
            outputs[args.genesis.resolve()].write_text(json.dumps(genesis, separators=(",", ":")) + "\n")
        if args.chain:
            with outputs[args.chain.resolve()].open("wb") as out:
                command = [binary, "-start", str(args.start), "-end", str(args.end)]
                if args.archive_head is not None:
                    command.extend(["-archive-head", args.archive_head])
                if args.allow_no_receipts:
                    command.append("-allow-no-receipts")
                subprocess.run([*command, *archives], stdout=out, stderr=stderr, check=True, timeout=timeout)
        # Publish only after checking every input, including the last accumulator.
        for dest, temp in outputs.items():
            temp.replace(dest)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refs", type=Path, default=ROOT / ".cache/refs")
    parser.add_argument("--build-helper", type=Path, metavar="DIR",
                        help="save the converter and pinned Era1 manifest in a new directory")
    parser.add_argument("--genesis", type=Path, help="write pinned Geth mainnet genesis JSON")
    parser.add_argument("--chain", type=Path, help="write RLP blocks, excluding genesis")
    parser.add_argument("--start", type=int, default=0, help="first child to export, inclusive")
    parser.add_argument("--end", type=int, default=0, help="last child to export, inclusive")
    parser.add_argument("--archive-head", help="trusted NUMBER:0xHASH of the last input block, even with --end")
    parser.add_argument("--allow-no-receipts", action="store_true",
                        help="permit ERE profiles omitting receipts, still checked during C++ execution")
    parser.add_argument("eras", nargs="*", type=Path,
                        help="consecutive .era1 or .ere files in order, default to 3 pinned Nethermind samples")
    args = parser.parse_args(argv)
    if args.build_helper and (args.genesis or args.chain):
        parser.error("--build-helper cannot be combined with --genesis or --chain")
    if not (args.genesis or args.chain or args.build_helper):
        parser.error("specify --genesis, --chain or --build-helper")
    if args.archive_head == "":
        parser.error("empty --archive-head")
    if not args.chain and (args.eras or args.start or args.end or args.allow_no_receipts or args.archive_head):
        parser.error("archives and ranges need --chain")
    if min(args.start, args.end) < 0 or (args.end and args.end < args.start):
        parser.error("invalid block range")
    return args


if __name__ == "__main__":
    args = parse_args()
    try:
        geth = checkout(args.refs.resolve(), "ethereum/go-ethereum")
        with tempfile.TemporaryDirectory() as work:
            binary = build(geth, Path(work))
            if args.build_helper:
                data = read_checksums(geth / CHECKSUMS)
                digest = hashlib.sha256(binary.read_bytes()).hexdigest()
                args.build_helper.mkdir(mode=0o700, parents=True)
                (args.build_helper / CHECKSUMS.name).write_bytes(data)
                shutil.copy(binary, args.build_helper / binary.name)
                print(digest)
            else:
                export(args, binary)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"archive export failed: {exc}") from None
