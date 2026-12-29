#!/usr/bin/env python3
"""Compare Bogota KECCAK256 inputs with the pinned Geth EVM using local Go modules."""
import argparse
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.dont_write_bytecode = True
from upstream_vectors import reference_pins

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from bogota_tracing import install
from engine import LOG_CONTRACT, SENDER, start
from inclusion import attrs, genesis
from tracing import PREIMAGE


def programs():
    rng = random.Random(8141)

    def push(value):
        return f"61{value:04x}"

    for i in range(160):
        code, inputs = [], set()
        # Every read ends below byte 370. Pre-zeroing the model includes
        # the padding a KECCAK256 reads when it expands EVM memory.
        memory = bytearray(384)

        def read(offset, size):
            code.append(push(size) + push(offset) + "2050")  # KECCAK256, POP
            inputs.add("0x" + memory[offset:offset + size].hex())

        def store(offset, size):
            data = bytes(rng.getrandbits(8) for _ in range(size))
            memory[offset:offset + size] = data
            prefix, op = ("7f", "52") if size == 32 else ("60", "53")
            code.append(prefix + data.hex() + push(offset) + op)

        read(i % 80, i % 2)
        store(i % 65, 32)
        for j in range(8):
            if j % 2:
                store(rng.randrange(200), rng.choice((1, 32)))
            else:
                # MCOPY reads its input before any overlapping write.
                src, dest, size = rng.randrange(128), rng.randrange(128), rng.randrange(96)
                memory[dest:dest + size] = memory[src:src + size]
                code.append(push(size) + push(src) + push(dest) + "5e")
            offset = rng.randrange(230)
            size = rng.choice((0, 1, 31, 32, 33, 64, 97, 140))
            read(offset, size)
            if j == 4:
                read(offset, size)
        revert = bool(i % 2)
        code.append("5f5ffd" if revert else "00")
        yield "0x" + "".join(code), inputs, revert


def reference(repo, work, cases, modcache):
    pin = reference_pins()["ethereum/go-ethereum"]
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_NO_REPLACE_OBJECTS="1")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()

    if (Path(git("rev-parse", "--show-toplevel")).resolve() != repo or git("rev-parse", "HEAD") != pin
            or git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")):
        raise ValueError(f"expected a clean Geth checkout at {pin}")
    downloads = modcache / "cache/download"
    if not downloads.is_dir():
        raise ValueError(f"missing Go module archives at {downloads}")

    # Build only the pinned files. A file-only Go proxy lets the isolated
    # module cache read local archives without writing to the caller's cache.
    source = work / "geth"
    source.mkdir()
    archive = work / "geth.tar"
    git("archive", "--format=tar", "-o", archive, pin)
    subprocess.run(["tar", "-xf", archive, "-C", source], check=True)
    archive.unlink()
    env.update(HOME=str(work), TMPDIR=str(work), GOTMPDIR=str(work), GOENV="off", GOWORK="off",
               GOTOOLCHAIN="local", GOCACHE=str(work / "cache"), GOPATH=str(work / "go"),
               GOMODCACHE=str(work / "modules"), GOPROXY=downloads.as_uri(), GOSUMDB="off",
               GONOPROXY="none", GOVCS="*:off", GOPRIVATE="", GOTELEMETRY="off", GOMAXPROCS="3",
               GOFLAGS="-mod=readonly -modcacherw -buildvcs=false -p=3")
    helper = ROOT / "tools/geth/preimages/main.go"
    result = subprocess.run(["go", "run", helper], cwd=source, env=env, text=True,
                            input="".join(code + "\n" for code, _, _ in cases),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    if result.returncode:
        raise RuntimeError(f"offline Geth runner failed\n{result.stderr}")
    rows = result.stdout.splitlines()
    if len(rows) != len(cases):
        raise RuntimeError(f"Geth returned {len(rows)} results for {len(cases)} programs")
    expected = []
    for i, line in enumerate(rows):
        index, reverted, inputs = json.loads(line)
        _, values, revert = cases[i]
        if index != i or reverted != revert or set(inputs.values()) != values or len(inputs) != len(values):
            raise RuntimeError(f"Geth program {i} disagrees with the memory model or execution status")
        expected.append(inputs)
    return expected


def compare(client, folder, cases, expected):
    folder.mkdir()
    call = {"from": SENDER, "to": LOG_CONTRACT}
    with patch.dict(os.environ, ETHCPP_NATIVE_BOGOTA="1"), \
            start(folder, client, genesis(), keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)
        install(rpc, parent["hash"], attrs(1, []))
        for i, (code, _, revert) in enumerate(cases):
            overrides = {LOG_CONTRACT: dict(code=code)}
            direct = dict(tracer=PREIMAGE, stateOverrides=overrides)
            mux = dict(tracer="muxTracer", tracerConfig={PREIMAGE: {}, "callTracer": {}},
                       stateOverrides=overrides)
            single = rpc("debug_traceCall", call, "latest", direct)
            combined = rpc("debug_traceCall", call, "latest", mux)
            if single != expected[i] or combined[PREIMAGE] != expected[i]:
                raise RuntimeError(f"{client} program {i} disagrees with Geth for {code}")
            if combined["callTracer"].get("error") != ("execution reverted" if revert else None):
                raise RuntimeError(f"{client} program {i} execution status disagrees with Geth")
    print(f"{client} matched Geth on {len(cases)} programs and {sum(map(len, expected))} entries "
          "in standalone and mux traces")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path, nargs="+", help="one or more eth-cpp executables")
    parser.add_argument("--geth", type=Path, default=ROOT / ".cache/refs/go-ethereum")
    gopath = Path(os.environ.get("GOPATH", str(Path.home() / "go")).split(os.pathsep)[0])
    parser.add_argument("--modcache", type=Path, default=os.environ.get("GOMODCACHE", gopath / "pkg/mod"),
                        help="local Go module cache containing cache/download")
    args = parser.parse_args()
    cases = list(programs())
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        expected = reference(args.geth.resolve(), work, cases, args.modcache.resolve())
        for i, client in enumerate(args.client):
            compare(client.resolve(), work / f"client-{i}", cases, expected)


if __name__ == "__main__":
    main()
