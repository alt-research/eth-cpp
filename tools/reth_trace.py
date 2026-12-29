#!/usr/bin/env python3
"""Replay Reth trace_callMany scenarios using the locked Rust fixtures."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from geth_chain import check
from upstream_vectors import read_blob, reference_pins

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from engine import ZERO, extended_genesis, start
from prune import head, proposal, submit

PATH = "crates/rpc/rpc/src/trace.rs"


def extract(pattern, source):
    match = re.search(pattern, source)
    if not match:
        raise ValueError(f"unrecognized Reth fixture at {pattern}")
    return match.group(1)


def address(case, name):
    tail = extract(rf"let {name} = Address::with_last_byte\((0x[0-9a-f]+)\)", case)
    return f"0x{int(tail, 16):040x}"


def word(value):
    return f"0x{value:064x}"


@contextmanager
def node(client, alloc, cap=32 << 20):
    spec = extended_genesis()
    spec["alloc"].update(alloc)
    with TemporaryDirectory() as temp, patch.dict(os.environ, ETHCPP_TRACE_BYTES=str(cap)):
        with start(Path(temp), client, spec, keep_alive=True) as rpc:
            parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
            head(rpc, submit(rpc, proposal(rpc, parent, 1, amount=0)))
            yield rpc


def run(client, source):
    def case(name):
        text = source.split(f"async fn trace_call_many_{name}() {{", 1)[1].split("\n    }", 1)[0]
        if "number: 1, gas_limit: 30_000_000" not in text:
            raise ValueError(f"unexpected header in {name}")
        return text

    default = case("defaults_to_latest")
    overrides = case("applies_overrides")
    deploy = case("created_account_ignores_seeded_storage")
    limit = case("shares_byte_limit")
    number = address(default, "target")
    check("number reader", address(overrides, "number"), number)
    code = "0x" + extract(r'bytecode\(bytes!\("([0-9a-f]+)"\)', default)
    check("reader code", "0x" + extract(r'bytecode\(bytes!\("([0-9a-f]+)"\)', overrides), code)
    sender = address(deploy, "sender")
    exponent = int(extract(r"10u128\.pow\((\d+)\)", deploy))
    alloc = {number: {"code": code, "balance": "0x0"}, sender: {"balance": hex(10**exponent)}}
    with node(client, alloc) as rpc:
        def outputs(calls, *args):
            result = rpc("trace_callMany", [[tx, []] for tx in calls], *args)
            return [int(row["output"], 16) for row in result]

        calls = [{"to": number}]
        check("default", outputs(calls), [1])
        check("latest", outputs(calls, "latest"), [1])
        check("pending", outputs(calls, "pending"), [2])
        n = extract(r'"number": "(0x[0-9a-f]+)"', overrides)
        check("block override", outputs(calls * 2, "latest", None, {"number": n}), [int(n, 16)] * 2)
        counter = address(overrides, "counter")
        seed = int(extract(r"B256::with_last_byte\((\d+)\)", overrides))
        initial = {counter: {"code": extract(r'"code": "(0x[0-9a-f]+)"', overrides),
                             "stateDiff": {ZERO: word(seed)}}}
        expected = extract(r"\[(U256::from\(\d+\), U256::from\(\d+\))\]", overrides)
        check("state override", outputs([{"to": counter}] * 2, "latest", initial),
              [int(x) for x in re.findall(r"from\((\d+)\)", expected)])
        check("created nonce", extract(r"sender.create\((\d+)\)", deploy), "0")
        target = "0x" + rpc("web3_sha3", "0xd694" + sender[2:] + "80")[-40:]
        init = "0x" + extract(r'input\(bytes!\("([0-9a-f]+)"\)', deploy)
        seed = int(extract(r"B256::with_last_byte\((\d+)\)", deploy))
        pair = [{"from": sender, "input": init}, {"from": sender, "to": target}]
        values = outputs(pair, None, {target: {"stateDiff": {ZERO: word(seed)}}})
        check("storage after deployment", values[1], 0)

    # Reth looks for the smallest power of two that permits a single
    # recording. Our client limits both recording and serialized bytes.
    loop = address(limit, "target")
    alloc = {loop: {"code": "0x" + extract(r'bytecode\(bytes!\("([0-9a-f]+)"\)', limit),
                    "balance": "0x0"}}
    gas = int(extract(r"\.gas_limit\(([\d_]+)\)", limit))
    one = [[{"to": loop, "gas": hex(gas)}, ["vmTrace"]]]
    cap = 1 << 12
    while cap <= 32 << 20:
        with node(client, alloc, cap) as rpc:
            try:
                result = rpc("trace_callMany", one)
            except AssertionError as exc:
                if not exc.args or not isinstance(exc.args[0], dict):
                    raise
                error = exc.args[0].get("error", {})
                if error.get("code") != -32000 or "response budget" not in error.get("message", ""):
                    raise
                cap *= 2
                continue
            if not result[0]["vmTrace"]["ops"]:
                raise ValueError("missing instruction trace")
            size = len(json.dumps(result, separators=(",", ":")).encode())
            error = rpc("trace_callMany", one * 2, error=-32000)
            if "response budget" not in error["message"]:
                raise ValueError(error)
            check("fresh budget", rpc("trace_callMany", one), result)
            break
    else:
        raise ValueError("no trace limit fits a single call")
    return dict(defaults=True, overrides=True, deployment=True, sharedBudget=True,
                singleTraceBytes=size, sharedLimit=cap)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--reth", type=Path, default=ROOT / ".cache/refs/reth")
    args = parser.parse_args()
    pin = reference_pins()["paradigmxyz/reth"]
    report = run(args.client, read_blob(args.reth, pin, PATH))
    print(json.dumps(dict(reth=pin, source=PATH, **report), indent=2))
