#!/usr/bin/env python3
"""Run checked-in EVM vectors from the reference clients against eth-c++."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys

OPS = dict(add=1, mul=2, sub=3, div=4, sdiv=5, mod=6, smod=7, exp=10, signext=11,
           lt=16, gt=17, slt=18, sgt=19, eq=20, **{"and": 22, "or": 23}, xor=24,
           byte=26, shl=27, shr=28, sar=29)
PRE = {
    "ecrecover": 1, "sha256": 2, "ripemd160": 3, "identity": 4, "modexp": 5, "bn256add": 6,
    "bn256scalarmul": 7, "bn256mul": 7, "bn256pairing": 8, "pairing": 8, "blake2f": 9,
    "pointevaluation": 10, "blsg1add": 11, "blsg1mul": 12, "blsg1multiexp": 12,
    "blsg2add": 13, "blsg2mul": 14, "blsg2multiexp": 14, "blspairing": 15, "blsmapg1": 16,
    "blsmapg2": 17, "p256verify": 256, "add_g1": 11, "mul_g1": 12, "multiexp_g1": 12,
    "msm_g1": 12, "add_g2": 13, "mul_g2": 14, "multiexp_g2": 14, "msm_g2": 14,
    "pairing_check": 15, "map_fp_to_g1": 16, "map_fp2_to_g2": 17,
}
SUITES = ["go-ethereum/core/vm/testdata", "erigon/execution/vm/testdata",
          "nethermind/src/Nethermind/Nethermind.Evm.Test/PrecompileVectors/Bls",
          "ethereumjs-monorepo/packages/evm/test/precompiles/bls",
          "nimbus-eth1/tests/fixtures/PrecompileTests", "eth2030/pkg/core/vm/testdata"]


def testcases(p):
    text = p.read_text()
    if p.name == "P256Verify.json" and p.parent.name == "eest":
        # The Nimbus fixture has a trailing comma after the last object.
        text = re.sub(r"}[,]\s*]", "}]", text)
    obj = json.loads(text)
    name = p.stem.lower()
    if name.startswith("testcases_"):
        opcode = OPS[name[10:]]
        for row in obj:
            code = "7f" + row["X"].zfill(64) + "7f" + row["Y"].zfill(64) + f"{opcode:02x}60005260206000f3"
            yield dict(input=code, output=row["Expected"].zfill(64), address=0, fork="osaka")
        return
    if name.startswith("modexp") or name.startswith("fail-modexp"):
        rev = "osaka" if "7883" in name or "7823" in name else "berlin" if "2565" in name else "byzantium"
        name = "modexp"
    else:
        rev = "osaka"
    name = name.removeprefix("fail-").split("-eip")[0].removesuffix("_bls").replace("bn254", "bn256")
    name = name.removesuffix("_istanbul")
    address = PRE[name]
    if isinstance(obj, dict):
        rev = obj["fork"].lower()
        obj = obj["data"]
    for row in obj:
        vector = dict(input=row["Input"], output=None if "ExpectedError" in row else row["Expected"],
                      address=address, fork=rev)
        if "Gas" in row:
            vector["gas"] = row["Gas"]
        yield vector


def normalized(value):
    if isinstance(value, list):
        return [normalized(entry) for entry in value]
    if isinstance(value, str) and value.startswith("#"):
        value = int(value[1:])
    if isinstance(value, int):
        return "0x" + value.to_bytes((value.bit_length()+7)//8, "big").hex()
    return "0x" + value.encode().hex()


def quoted_hex(text):
    return "".join(re.findall(r'"([0-9a-fA-F]*)"', text))


def historical(refs):
    path = refs / "aleth/test/unittests/libethcore/PrecompiledTest.cpp"
    cases = []
    for case in path.read_text().split("BOOST_AUTO_TEST_CASE(")[1:]:
        if not case.startswith("modexp") or case.startswith("modexpCost"):
            continue
        data = re.search(r"bytes in = fromHex\((.*?)\);", case, re.S)
        expected = re.search(r"bytes expected = fromHex\((.*?)\);", case, re.S)
        if data and expected:
            cases.append(dict(input=quoted_hex(data[1]), output=quoted_hex(expected[1]),
                              address=5, fork="byzantium"))
    if not cases:
        raise ValueError("review Aleth test layout")
    yield path, cases
    path = refs / "silkworm/silkworm/core/execution/precompile_test.cpp"
    cases = []
    for case in path.read_text().split('TEST_CASE("')[1:]:
        op = case.split('"')[0]
        if op not in ("Ecrecover", "SHA256", "RIPEMD160"):
            continue
        inputs = re.findall(r"from_hex\((.*?)\)", case, re.S)
        outputs = re.findall(r'CHECK\(to_hex\(\*out\) == "([a-f0-9]+)"', case)
        if "out->empty()" in case:
            outputs.append("")
        if len(inputs) != len(outputs):
            raise ValueError(f"review Silkworm test {op}")
        for data, output in zip(inputs, outputs):
            cases.append(dict(input=quoted_hex(data), output=output, address=PRE[op.lower()],
                              fork="byzantium"))
    if len(cases) != 4:
        raise ValueError("review Silkworm test layout")
    yield path, cases
    path = refs / "py-evm/tests/core/vm/fixtures/modexp_precompile_test_vectors.json"
    cases = []
    for row in json.loads(path.read_text()):
        for rev, price in (("byzantium", "eip_198_gas"), ("berlin", "eip_2565_gas")):
            gas = row[price]
            # The third EIP example has a 256-bit modulus length. A real
            # EVM call can only check that it exhausts the supplied gas.
            if gas > 100_000_000:
                cases.append(dict(input=row["input"], output=None, address=5, fork=rev, exceeds_gas=True))
            else:
                cases.append(dict(input=row["input"], output=row["expected"], address=5, fork=rev, gas=gas))
    yield path, cases
    path = refs / "py-evm/tests/rlp-fixtures/ropston_epoch_headers.rlp"
    headers = [line for line in path.read_text().splitlines() if line.startswith("0x")]
    yield path, [dict(header=h, number=i * 30000 + 1) for i, h in enumerate(headers)]
    folder = refs / "openethereum/crates/ethcore/res/local_tests/block_en_de"
    for path in sorted(folder.glob("*.json")):
        cases = []
        for block in json.loads(path.read_text()).values():
            header = block["header"]
            n = int(header["number"], 16)
            cases.append(dict(chain=block["rlp"], count=1, first=n, fork="berlin",
                              transactions=len(block["transactions"]), hashes={str(n): header["hash"]}))
        yield path, cases
    folder = refs / "trinity/tests/integration/fixtures/mainnet_blocks"
    for file, first, count in [("block_1", 1, 1), ("block_2", 2, 1), ("block_1_2", 1, 2)]:
        path = folder / (file + ".rlp")
        yield path, [dict(chain=path.read_bytes().hex(), count=count, first=first, fork="frontier", hashes={})]
    # EthereumJ TrieTest's two balance assertions against its historical,
    # non-secure trie with raw address keys and an empty storage field.
    path = refs / "ethereumj/ethereumj-core/src/test/resources/dbdump/dbdump.json"
    yield path, [dict(dump=json.loads(path.read_text()),
                      root="bb690805d24882bc7ccae6fc0f80ac146274d5b81c6a6e9c882cd9b0a649c9c7",
                      accounts=[dict(key="51ba59315b3a95761d0863b05ccc7a7f54703d99", balance=normalized(2**200)),
                                dict(key="a39c2067eb45bc878818946d0f05a836b3da44fa", balance=normalized(1500000000000000000))])]


def external(refs):
    yield from historical(refs)
    # Port of the assertions in ethrex/test/tests/cmd/decode_tests.rs.
    folder = refs / "ethrex"
    path = folder / "fixtures/blockchain/chain.rlp"
    hashes = re.findall(r'H256::from_str\("(0x[0-9a-f]{64})"\)',
                        (folder / "test/tests/cmd/decode_tests.rs").read_text())
    if len(hashes) != 3:
        raise ValueError("review changed Ethrex decode assertions")
    yield path, [dict(chain=path.read_bytes().hex(), count=20, hashes=dict(zip(["1","2","20"],hashes)))]
    for path in sorted((refs / "tests/RLPTests").rglob("*.json")):
        cases = []
        for case in json.loads(path.read_text()).values():
            vector = dict(rlp=case["out"], invalid=case["in"] == "INVALID")
            if case["in"] not in ("VALID", "INVALID"):
                vector["value"] = normalized(case["in"])
            cases.append(vector)
        yield path, cases
    for path in sorted((refs / "tests/TrieTests").glob("*secure*json")):
        cases = []
        for case in json.loads(path.read_text()).values():
            entries = case["in"]
            if isinstance(entries,dict):
                entries = entries.items()
            def as_hex(text):
                return text if text and text.startswith("0x") else normalized(text or "")
            cases.append(dict(trie=[[as_hex(k),as_hex(v)] for k,v in entries],root=case["root"]))
        yield path, cases


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("runner", type=Path)
    p.add_argument("--refs", type=Path, default=Path(".cache/refs"))
    args = p.parse_args()
    total = Counter()
    files = Counter()
    rows = []
    for suite in SUITES:
        base = args.refs / suite
        source = suite.split("/")[0]
        paths = sorted(base.glob("testcases_*.json")) + sorted((base / "precompiles").glob("*.json"))
        if not paths:
            paths = sorted(base.rglob("*.json"))
        if not paths:
            raise ValueError(f"missing {suite}")
        for path in paths:
            name = str(path.relative_to(args.refs))
            if path.is_symlink() and source == "eth2030":
                # ETH2030's copies link to a nested Geth checkout. Use the
                # pinned Geth files and report the duplicated coverage.
                path = args.refs / "go-ethereum/core/vm/testdata" / path.relative_to(base)
            for i, row in enumerate(testcases(path)):
                for field in ["input", "output"]:
                    if row[field] is not None:
                        row[field] = row[field].removeprefix("0x")
                rows.append(json.dumps(dict(row, id=f"{name}:{i}")))
                total[source] += 1
            files[source] += 1
    for path, cases in external(args.refs):
        name = str(path.relative_to(args.refs))
        source = name.split("/")[0]
        for i, row in enumerate(cases):
            rows.append(json.dumps(dict(row, id=f"{name}:{i}")))
            total[source] += 1
        files[source] += 1
    result = subprocess.run([args.runner.resolve()], input="\n".join(rows) + "\n", text=True,
                            stdout=subprocess.PIPE)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"runner exited {result.returncode}")
    failures = result.stdout.splitlines()
    failed = Counter(line.split("/")[0] for line in failures)
    print(json.dumps({k: dict(files=files[k], passed=v-failed[k], failed=failed[k])
                      for k, v in total.items()}, indent=2))
    if failures:
        print("\n".join(failures), file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
