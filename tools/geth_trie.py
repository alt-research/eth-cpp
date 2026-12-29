#!/usr/bin/env python3
"""Compare raw trie roots with pinned Geth and key neighbors with a sorted map."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import random
import subprocess

from upstream_vectors import reference_pins

SEED = 0xCEA59D28312
SIZES = (1, 1, 1, 2, 3, 8, 16, 24, 27, 28, 29, 30, 31, 32, 33, 54, 55, 56, 57, 64, 96, 128, 255, 256)


def histories():
    """Eight families exercise all key lengths from zero to 32 bytes."""
    rng = random.Random(SEED)
    raw = rng.randbytes

    def value():
        return raw(rng.choice(SIZES))

    # Branches at both nibble offsets. A byte-aligned branch also holds a
    # value at its shared prefix, before or after the children are inserted.
    for group in ("fanout", "odd"):
        for i in range(256):
            prefix, nibble = raw(i * 7 % 31), rng.randrange(16)
            keys = [prefix + bytes([nibble * 16 + j if group == "odd" else j * 16 + nibble])
                    for j in range(16)]
            rng.shuffle(keys)
            edits = [(k, value()) for k in keys]
            edits.insert(0 if i % 2 else len(keys), (prefix, value()))
            if i % 3 == 0:
                edits += [(prefix, b""), (prefix, value())]
            edits += [(k, value()) for k in keys[::5]]
            if i % 4 >= 2:
                edits += [(k, b"") for k in keys[:i % 16]]
            if i % 4 == 3:
                edits.append((prefix, b""))
            yield group, i, edits

    # Every prefix of one key, inserted forward, backward or shuffled.
    for i in range(256):
        key, lengths = raw(32), list(range(33))
        if i % 3 == 1:
            lengths.reverse()
        elif i % 3 == 2:
            rng.shuffle(lengths)
        edits = [(key[:n], value()) for n in lengths]
        rng.shuffle(lengths)
        edits += [(key[:n], b"") for n in lengths[:i % 29]]
        edits += [(key[:n], value()) for n in lengths[:i % 7]]
        yield "chain", i, edits

    # Delete down to zero, one or two survivors. Repeat deletes of absent keys.
    for i in range(256):
        key = raw(i % 31)
        child = key + bytes([i])
        keys = [key, child, child + b"\x00", child + b"\xff",
                key + bytes([i ^ 1]), key + bytes([i ^ 16])]
        if key:
            keys.append(b"")
        rng.shuffle(keys)
        edits = [(k, value()) for k in keys]
        rng.shuffle(keys)
        for k in keys[i % 3:]:
            edits += [(k, b""), (k, b"")]
        if i % 2 == 0:
            edits.append((key, value()))
        yield "collapse", i, edits

    for i in range(256):
        edits = [(b"", b""), (b"", value()), (b"", value())]
        for k in [b"\x00", b"\xff", b"\x00\x00", b"\xff\x00", raw(i % 32 + 1)]:
            edits += [(k, value()), (b"", b""), (b"", value()), (k, value()), (k, b"")]
        if i % 2:
            edits += [(b"", b""), (b"", b"")]
        yield "empty", i, edits

    # Cover single-byte RLP strings, inline vs hashed children and long lengths.
    for i in range(256):
        key = raw(i % 31)
        values = [bytes([n]) for n in (0, 1, 127, 128, 255)]
        values.extend(raw(n) for n in (27, 28, 29, 31, 32, 33, 55, 56, 256))
        rng.shuffle(values)
        edits = [(key, values[0]), (key + b"\x07", values[1]), (key + b"\x08", values[2])]
        for j, v in enumerate(values[3:]):
            k = key + rng.choice([b"", b"\x07", b"\x08"])
            edits += [(k, v), (k, v)]
            if j % 3 == 0:
                edits.append((key + b"\x07", b""))
        yield "boundary", i, edits

    for i in range(256):
        keys, edits = [b"", raw(1), raw(32)], []
        for _ in range(32):
            k = rng.choice(keys)
            kind = rng.randrange(5)
            if kind == 0:
                k = raw(rng.randrange(33))
            elif kind == 1:
                k = k[:rng.randrange(len(k) + 1)]
            elif kind == 2:
                k = (k + raw(rng.randrange(1, 10)))[:32]
            elif kind == 4:
                k = (k + raw(1))[:32]
            edits.append((k, b"" if rng.randrange(5) == 0 else value()))
            if k not in keys:
                keys.append(k)
        yield "random", i, edits

    for i in range(256):
        key = raw(i % 31)
        keys = [key + bytes([x]) for x in (0, 1, 2, 15, 16, 17, 127, 128, 129, 254, 255)]
        keys += [k + b"\xff" for k in keys]
        keys += [key, b""]
        rng.shuffle(keys)
        edits = [(k, value()) for k in keys]
        if i % 2:
            edits += [(k, b"") for k in keys[:i % len(keys)]]
        yield "siblings", i, edits


def cases(checkpoints):
    for group, i, edits in histories():
        name = f"{group}-{i:03d}"
        entries = [["0x" + k.hex(), "0x" + v.hex()] for k, v in edits]
        yield dict(id=name, secure=False, trie=entries)
        if checkpoints and i % 32 == 0:
            for n in range(1, len(entries)):
                yield dict(id=f"{name}-step{n}", secure=False, trie=entries[:n])


def lines(tests):
    return "".join(json.dumps(t, separators=(",", ":")) + "\n" for t in tests)


def add_roots(geth, pin, tests):
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GOWORK="off")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=geth, env=env, text=True)
    dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=geth, env=env)
    if head.strip() != pin or dirty:
        raise ValueError(f"expected a clean Geth checkout at {pin}")
    oracle = Path(__file__).resolve().parent / "geth/trie/main.go"
    result = subprocess.run(["go", "run", "-mod=readonly", oracle], cwd=geth, env=env, text=True,
                            input=lines(tests), stdout=subprocess.PIPE, timeout=300, check=True)
    answers = result.stdout.splitlines()
    if len(answers) != len(tests):
        raise RuntimeError("missing or extra Geth roots")
    for test, line in zip(tests, answers):
        name, root = json.loads(line)
        if name != test["id"] or not root.startswith("0x") or len(bytes.fromhex(root[2:])) != 32:
            raise RuntimeError(f"unexpected Geth result for {test['id']}")
        test["root"] = root


def check_neighbors(runner):
    # An empty key is a real predecessor of 0x00. A missing successor after
    # the last key must instead be null. Require both incorrect variants to fail.
    probe = dict(id="control", keys=["0x", "0x01"], probe="0x00", previous="0x", next="0x01")
    last = dict(probe, id="last", probe="0x01", next=None)
    checks = [probe, last, dict(probe, id="missing", previous=None), dict(last, id="empty", next="0x")]
    result = subprocess.run([runner], input=lines(checks), stdout=subprocess.PIPE, text=True, timeout=30)
    if result.returncode != 1 or result.stdout.splitlines() != ["missing raw previous", "empty raw next"]:
        raise RuntimeError("el-vectors failed the empty-key and missing-neighbor controls")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runner", type=Path, help="path to el-vectors")
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    parser.add_argument("--checkpoints", action="store_true",
                        help="also compare 1,714 intermediate roots")
    parser.add_argument("--case", help="replay one case by ID, including intermediate checkpoints")
    args = parser.parse_args()
    pin = reference_pins()["ethereum/go-ethereum"]
    checkpoints = args.checkpoints or args.case is not None
    tests = [test for test in cases(checkpoints) if args.case is None or test["id"] == args.case]
    if not tests:
        parser.error("unknown case ID")
    expected = 1 if args.case else (3762 if args.checkpoints else 2048)
    remaining = {test["id"] for test in tests}
    if len(tests) != expected or len(remaining) != expected:
        raise RuntimeError(f"generated {len(tests)} cases, expected {expected}")
    add_roots(args.geth.resolve(), pin, tests)
    # A successful el-vectors run prints nothing. Verify the runner actually
    # checks roots before interpreting a silent exit as a pass.
    altered = dict(tests[0], id="control", root=f'0x{int(tests[0]["root"], 16) ^ 1:064x}')
    check = subprocess.run([args.runner.resolve()], input=lines([altered]), stdout=subprocess.PIPE,
                           text=True, timeout=30)
    if check.returncode != 1 or check.stdout.strip() != "control raw trie root":
        raise RuntimeError("el-vectors failed the altered root control")
    check_neighbors(args.runner.resolve())
    result = subprocess.run([args.runner.resolve()], input=lines(tests), stdout=subprocess.PIPE,
                            text=True, timeout=180)
    failed = {}
    for line in result.stdout.splitlines():
        name, _, reason = line.partition(" ")
        if name not in remaining or not reason:
            raise RuntimeError(f"unexpected runner output {line!r}")
        remaining.remove(name)
        failed[name] = reason
    if result.returncode != int(bool(failed)):
        raise RuntimeError(f"unexpected el-vectors exit {result.returncode}")
    # One strict neighbor pair per edit, per distinct final probe (including
    # deleted keys), and at the three fixed boundaries in the vector runner.
    probes = sum(len(t["trie"]) + len({k for k, _ in t["trie"]}) + 3
                 for t in tests if t["id"] in remaining)
    print(json.dumps(dict(geth=pin, seed=hex(SEED), passed=len(remaining), failed=failed,
                          neighbor_pairs_on_passing_histories=probes,
                          edits=sum(len(t["trie"]) for t in tests),
                          groups=Counter(t["id"].split("-")[0] for t in tests)), indent=2))
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
