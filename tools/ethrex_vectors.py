#!/usr/bin/env python3
"""Execute the pinned Ethrex guest vectors and Hoodi RPC prover cache offline."""
import argparse
from copy import deepcopy
from itertools import permutations
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from client_vectors import OPS, testcases
from upstream_vectors import read_blob, reference_pins

GUEST = "crates/guest-program-v2/crates"
STATE_FILES = {"executed.json": 36, "state-tests.json": 2, "post-states.json": 2}
# Independent assertion in test/tests/l2/storage/prover_input_compat_tests.rs.
HOODI_HASH = "0xac77c202b2b33da757f785a4c240333c7d148bc2558f19c483e42fe3ca1ce6db"
OPCODES = {**OPS, "addmod": 0x08, "mulmod": 0x09, "signextend": OPS["signext"],
           "iszero": 0x15, "not": 0x19, "clz": 0x1e}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def opcode_cases(doc):
    # primitives/tests/u256_vectors.rs lists operands from the top of the EVM
    # stack down. Push in reverse order, then MSTORE and RETURN the full word.
    require(len(doc["vectors"]) == doc["count"] == 5320, "unexpected u256 vector count")
    for index, (op, *operands, result) in enumerate(doc["vectors"]):
        count = 3 if op in ("addmod", "mulmod") else 1 if op in ("clz", "iszero", "not") else 2
        require(len(operands) == count, f"{op}: wrong operand count")
        require(all(re.fullmatch(r"[0-9a-f]{1,64}", word) for word in (*operands, result)),
                f"{op}: invalid 256-bit word")
        pushes = "".join("7f" + word.zfill(64) for word in reversed(operands))
        yield dict(id=f"{index}:{op}", fork="osaka", address=0,
                   input=pushes + f"{OPCODES[op]:02x}60005260206000f3", output=result.zfill(64))


def previous_programs(refs, root):
    pins = reference_pins()
    prior = set()
    for repo, subdir in (("ethereum/go-ethereum", "core"), ("erigontech/erigon", "execution")):
        for name in OPS:
            path = root / f"testcases_{name}.json"
            path.write_text(read_blob(refs / repo.split("/")[1], pins[repo], f"{subdir}/vm/testdata/{path.name}"))
            prior.update(bytes.fromhex(row["input"]) for row in testcases(path))
    return prior


def state_case(encoded, output):
    """Decode evm/src/test_vector.rs::encode_state_test without re-signing."""
    raw = bytes.fromhex(encoded)
    pos = 0

    def take(n):
        nonlocal pos
        require(pos + n <= len(raw), "truncated EVMT record")
        pos += n
        return raw[pos - n:pos]

    def pad(n):
        require(take(n) == bytes(n), "nonzero EVMT padding")

    def count():
        return int.from_bytes(take(4), "little")

    def data(size):
        return "0x" + take(size).hex()

    require(take(6) == b"evmt\x01\x01", "expected EVMT v1 state record")
    fork = {0x12: "Osaka", 0x15: "Amsterdam"}[take(1)[0]]
    pad(1)
    env = {"currentCoinbase": data(20)}
    pad(4)
    chain = data(32)
    for field in ("currentGasLimit", "currentNumber", "currentTimestamp", "currentRandom",
                  "currentDifficulty", "currentBaseFee", "currentExcessBlobGas", "slotNumber"):
        env[field] = data(32)
    schedule = {k: data(32) for k in ("target", "max", "baseFeeUpdateFraction")}
    accounts = count()
    pad(4)
    pre = {}
    last = ""
    for _ in range(accounts):
        address, code_size, slots = data(20), count(), count()
        require(address > last, "unordered EVMT accounts")
        last = address
        pad(4)
        nonce, balance, code = data(32), data(32), data(code_size)
        pad(-code_size % 8)
        storage = {}
        last_key = ""
        for _ in range(slots):
            key, value = data(32), data(32)
            require(key > last_key, "unordered EVMT storage")
            last_key = key
            storage[key] = value
        pre[address] = dict(nonce=nonce, balance=balance, code=code, storage=storage)
    tx_size = count()
    pad(4)
    tx = data(tx_size)
    pad(-tx_size % 8)
    require(pos == len(raw), "trailing EVMT input")
    expected = bytes.fromhex(output)
    require(len(expected) == 66 and expected[0] == 0 and expected[65] in (0, 1),
            "expected executed EVMT result")
    post = dict(txbytes=tx, hash="0x" + expected[1:33].hex(), logs="0x" + expected[33:65].hex())
    if expected[65]:
        post["expectException"] = "rejected"
    return dict(config=dict(chainid=chain, blobSchedule={fork: schedule}), env=env, pre=pre,
                post={fork: [post]})


def state_cases(read):
    cases = {}
    for name, count in STATE_FILES.items():
        doc = read(f"{GUEST}/evm/tests/data/{name}")
        require(len(doc["vectors"]) == doc["count"] == count, f"{name}: vector count")
        for label, _, encoded, output in doc["vectors"]:
            require(label not in cases, f"duplicate case {label}")
            require(output.endswith("00" if name == "executed.json" else "01"), f"{label}: rejection flag")
            cases[label] = state_case(encoded, output)
    return cases


def trie_cases(doc):
    require(len(doc["vectors"]) == doc["count"] == 71, "unexpected trie vector count")
    for name, root, *pairs in doc["vectors"]:
        require(len(pairs) % 2 == 0, f"{name}: truncated key/value list")
        entries = [["0x" + k, "0x" + v] for k, v in zip(pairs[::2], pairs[1::2])]
        yield dict(id=name, secure=False, trie=entries, root="0x" + root)


def ethereum_roots(refs, pin):
    def encoded(s):
        if s is None:  # deletion
            return "0x"
        return s if s.startswith("0x") else "0x" + s.encode("ascii").hex()

    for filename, count in (("trieanyorder.json", 7), ("trietest.json", 5)):
        doc = json.loads(read_blob(refs / "tests", pin, f"TrieTests/{filename}"))
        require(len(doc) == count, f"{filename}: vector count")
        for label, case in doc.items():
            # The seven unordered maps have at most four entries each.
            # Lists include deletes and repeated writes. Preserve their order.
            entries = case["in"]
            if filename == "trieanyorder.json":
                require(isinstance(entries, dict) and len(entries) <= 4, "unexpected unordered trie")
                orders = permutations(entries.items())
            else:
                require(isinstance(entries, list), "expected ordered trie operations")
                orders = [entries]
            for i, order in enumerate(orders):
                yield dict(id=f"{filename}:{label}:{i}", secure=False, root=case["root"],
                           trie=[[encoded(k), encoded(v)] for k, v in order])


def ethereum_neighbors(refs, pin):
    filename = "trietestnextprev.json"
    doc = json.loads(read_blob(refs / "tests", pin, f"TrieTests/{filename}"))
    require(set(doc) == {"basic"}, f"{filename}: expected basic fixture")
    case = doc["basic"]
    require(len(case["in"]) == 3 and len(case["tests"]) == 12, f"{filename}: vector count")

    def encoded(key):
        return "0x" + key.encode("ascii").hex()

    # Only the two result columns use "" to mean absent. The first probe
    # really is the empty key, which the vector runner represents as "0x".
    require("" not in case["in"], f"{filename}: ambiguous missing neighbor")
    keys = [encoded(k) for k in case["in"]]
    for i, (probe, previous, following) in enumerate(case["tests"]):
        yield dict(id=f"{filename}:basic:{i}", keys=keys, probe=encoded(probe),
                   previous=encoded(previous) if previous else None,
                   next=encoded(following) if following else None)


def check_vectors(runner, rows):
    remaining = {row["id"] for row in rows}
    require(len(remaining) == len(rows) > 0, "empty or duplicate vector IDs")
    result = subprocess.run([runner], input="".join(json.dumps(row) + "\n" for row in rows),
                            text=True, stdout=subprocess.PIPE)
    for failure in result.stdout.splitlines():
        remaining.remove(failure.split(" ", 1)[0])
        print(failure, file=sys.stderr)
    failed = len(rows) - len(remaining)
    require(result.returncode == int(bool(failed)), f"unexpected vector runner exit {result.returncode}")
    return dict(passed=len(remaining), failed=failed)


def rlp(value):
    if isinstance(value, list):
        raw, base = b"".join(rlp(x) for x in value), 192
    else:
        if isinstance(value, int):
            value = value.to_bytes((value.bit_length() + 7) // 8, "big")
        if len(value) == 1 and value[0] < 128:
            return value
        raw, base = value, 128
    if len(raw) < 56:
        return bytes([base + len(raw)]) + raw
    length = len(raw).to_bytes((len(raw).bit_length() + 7) // 8, "big")
    return bytes([base + 55 + len(length)]) + length + raw


def data(value):
    require(value.startswith("0x"), "expected 0x-prefixed bytes")
    return bytes.fromhex(value[2:])


def transaction(tx):
    # The cache carries all signature fields. A type-3 transaction in the
    # block has its versioned hashes but no network sidecar.
    kind = int(tx["type"], 16)
    require(kind in (2, 3) and tx["v"] == tx["yParity"], "unexpected Hoodi transaction")
    values = [int(tx[k], 16) for k in ("chainId", "nonce", "maxPriorityFeePerGas", "maxFeePerGas", "gas")]
    access = [[data(e["address"]), list(map(data, e["storageKeys"]))] for e in tx["accessList"]]
    values.extend([data(tx["to"]) if tx["to"] else b"", int(tx["value"], 16), data(tx["input"]), access])
    if kind == 3:
        values.extend([int(tx["maxFeePerBlobGas"], 16), list(map(data, tx["blobVersionedHashes"]))])
    values.extend(int(tx[k], 16) for k in ("yParity", "r", "s"))
    return bytes([kind]) + rlp(values)


def hoodi(doc):
    require(doc["network"] == {"PublicNetwork": "Hoodi"}, "unexpected network")
    block, = doc["blocks"]
    header, body = block["header"], block["body"]
    require(not body["uncles"] and len(body["transactions"]) == 11, "unexpected Hoodi body")
    fields = ("parentHash sha3Uncles miner stateRoot transactionsRoot receiptsRoot logsBloom difficulty "
              "number gasLimit gasUsed timestamp extraData mixHash nonce baseFeePerGas withdrawalsRoot "
              "blobGasUsed excessBlobGas parentBeaconBlockRoot requestsHash").split()
    quantities = {"difficulty", "number", "gasLimit", "gasUsed", "timestamp", "baseFeePerGas",
                  "blobGasUsed", "excessBlobGas"}
    require(set(header) == set(fields), "expected Prague header fields")
    encoded = [int(header[k], 16) if k in quantities else data(header[k]) for k in fields]
    txs = list(map(transaction, body["transactions"]))
    withdrawals = [[int(w["index"], 16), int(w["validatorIndex"], 16), data(w["address"]), int(w["amount"], 16)]
                   for w in body["withdrawals"]]
    return dict(block="0x" + rlp([encoded, txs, [], withdrawals]).hex(), witness=doc["witness"])


def negative_controls(client, runner, path, op, trie, states, replay):
    # Distort only temporary copies. Each rejection must name the mismatch.
    wrong = dict(op, id="control", output=f'{int(op["output"], 16) ^ 1:064x}')
    result = subprocess.run([runner], input=json.dumps(wrong) + "\n", text=True, capture_output=True)
    require(result.returncode == 1 and result.stdout.strip() == "control output", "opcode control failed")
    wrong = dict(trie, id="control", root=f'0x{int(trie["root"], 16) ^ 1:064x}')
    result = subprocess.run([runner], input=json.dumps(wrong) + "\n", text=True, capture_output=True)
    require(result.returncode == 1 and result.stdout.strip() == "control raw trie root", "trie control failed")
    bad = deepcopy(next(iter(states.values())))
    row = next(iter(bad["post"].values()))[0]
    row["hash"] = f'0x{int(row["hash"], 16) ^ 1:064x}'
    path.write_text(json.dumps({"control": bad}))
    result = subprocess.run([client, "fixtures", path], text=True, capture_output=True)
    require(result.returncode == 1 and "state test root mismatch" in result.stderr, "state control failed")
    path.write_text(json.dumps(dict(replay, witness=dict(replay["witness"], state=[]))))
    result = subprocess.run([client, "replay", "--network", "hoodi", path], text=True, capture_output=True)
    require(result.returncode == 1 and "missing node or code" in result.stderr, "witness control failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--vectors", type=Path, help="el-vectors binary (default beside the client)")
    parser.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    parser.add_argument("--overlap", action="store_true",
                        help="compare opcode inputs to the pinned Geth and Erigon checks")
    parser.add_argument("--all-roots", action="store_true", help=argparse.SUPPRESS)  # Now the default.
    parser.add_argument("--ethereum", action="store_true",
                        help="also check ethereum/tests raw trie roots and key neighbors")
    args = parser.parse_args()
    client = args.client.resolve()
    runner = args.vectors.resolve() if args.vectors else client.with_name("el-vectors")
    pin = reference_pins()["lambdaClass/ethrex"]

    def read(path):
        return json.loads(read_blob(args.refs / "ethrex", pin, path))

    ops = list(opcode_cases(read(f"{GUEST}/primitives/tests/data/u256.json")))
    roots = list(trie_cases(read(f"{GUEST}/trie/tests/data/roots.json")))
    states = state_cases(read)
    cache = read("fixtures/cache/rpc_prover/cache_hoodi_1265656.json")
    replay = hoodi(cache)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        path = root / "states.json"
        path.write_text(json.dumps(states))
        result = subprocess.run([client, "fixtures", path], text=True, stdout=subprocess.PIPE)
        count = f"{len(states)} passed, 0 failed, 0 skipped in 1 files"
        require(result.returncode == 0 and result.stdout.strip() == count, result.stdout)
        path = root / "hoodi.json"
        path.write_text(json.dumps(replay))
        result = subprocess.run([client, "replay", "--network", "hoodi", path], text=True,
                                stdout=subprocess.PIPE, check=True)
        gas = int(cache["blocks"][0]["header"]["gasUsed"], 16)
        require(result.stdout.strip() == f"1265656 {HOODI_HASH} is valid, with {gas} gas", result.stdout)
        prefix = next(row for row in roots if row["id"] == "prefix-chain")
        negative_controls(client, runner, root / "control.json", ops[0], prefix, states, replay)
        op_results = check_vectors(runner, ops)
        programs = {bytes.fromhex(row["input"]) for row in ops}
        op_results["distinct_inputs"] = len(programs)
        if args.overlap:
            prior = previous_programs(args.refs, root)
            op_results["also_in_geth_or_erigon"] = len(programs & prior)
            op_results["absent_from_geth_and_erigon"] = len(programs - prior)
        trie_results = check_vectors(runner, roots)
    summary = dict(pin=pin, arithmetic=op_results, states=STATE_FILES, trie=trie_results,
                   negative_controls=4, hoodi=dict(number=1265656, hash=HOODI_HASH, gas=gas, transactions=11))
    failed = op_results["failed"] + trie_results["failed"]
    if args.ethereum:
        revision = reference_pins()["ethereum/tests"]
        attempts = list(ethereum_roots(args.refs, revision))
        require(len(attempts) == 48, "unexpected Ethereum trie permutation count")
        results = check_vectors(runner, attempts)
        neighbors = check_vectors(runner, list(ethereum_neighbors(args.refs, revision)))
        summary["ethereum_trie"] = dict(pin=revision, fixtures=13, orders=results,
                                        neighbor_pairs=neighbors)
        failed += results["failed"] + neighbors["failed"]
    print(json.dumps(summary, indent=2))
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
