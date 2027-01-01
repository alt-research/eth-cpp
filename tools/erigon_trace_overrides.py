#!/usr/bin/env python3
"""Run Erigon's pinned TestTraceCallOverrideForms tables over the fixture RPC."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile

from erigon_vm_trace import BANK, SOURCE, extract
from geth_chain import check
from upstream_vectors import read_blob, reference_pins


def cases(source):
    body = extract(r"func TestTraceCallOverrideForms\(.*?\{(.*?)\n\}", source)
    check("fork", extract(r"fundedBankGenesis\(t, chain\.(\w+)", body), "TestChainOsakaConfig")
    target = extract(r'const target = "(0x[0-9a-f]{40})"', body)
    reader = extract(r'const numberTarget = "(0x[0-9a-f]{40})"', body)
    number = extract(r'blockOverrides := map\[string\]any\{"number": "(0x[0-9a-f]+)"', body)
    check("opcode", extract(r"runtimeReturningOpcode\(byte\(vm\.(\w+)\)", body), "NUMBER")
    literal = int(extract(r"returningByte\((\d+)\)", body))
    # PUSH1 literal or NUMBER, followed by MSTORE and RETURN of one word.
    suffix = "60005260206000f3"
    code = "0x43" + suffix
    state = {target: {"code": f"0x60{literal:02x}" + suffix}}
    env = {"number": number}
    base = {"from": BANK, "gas": "0x10000"}
    calls = {"call": dict(base, to=target), "numberCall": dict(base, to=reader),
             "numberCreate": dict(base, data=code)}
    outputs = dict(re.findall(r'const (want\w+) = "(0x[0-9a-f]{64})"', body))
    # Only translate the named literals and shallow maps in this table.
    values = {"stateMap": state, "numberStateMap": {reader: {"code": code}},
              "blockOverrides": env, "unknownBlockOverrides": dict(env, foo=1),
              "stateMap[target]": state[target], "1": 1, None: None}

    def overrides(expr):
        if expr in values:
            return values[expr]
        fields = extract(r"^map\[string\]any\{([^{}]+)\}$", expr)
        result = {}
        for pair in fields.split(", "):
            key, name = pair.split(": ")
            result[target if key == "target" else json.loads(key)] = values[name]
        return result

    for row in re.findall(r"^\s*\{name: (.*)\},$", body, re.M):
        match = re.fullmatch(
            r'"([^"]+)"(?:, call: (\w+))?(?:, overrides: (.*?))?'
            r'(?:, blockOverrides: (\w+))?, (want|wantErr): (.*)', row)
        if not match:
            raise ValueError(f"unrecognized Erigon case {row}")
        name, call, config, block, kind, expected = match.groups()
        error = kind == "wantErr"
        want = expected[1:-1] if error else outputs[expected]
        entry = [calls[call or "call"], ["trace"]]
        for method, args in (("trace_call", entry), ("trace_callMany", [[entry]])):
            yield name, method, [*args, "latest", overrides(config), values[block]], error, want


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--erigon", type=Path, default=Path(".cache/refs/erigon"))
    args = parser.parse_args()
    pin = reference_pins()["erigontech/erigon"]
    tests = list(cases(read_blob(args.erigon, pin, SOURCE)))
    check("table sizes", (len(tests), sum(t[3] for t in tests)), (26, 12))
    messages = [json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params))
                for i, (_, method, params, _, _) in enumerate(tests)]
    with tempfile.TemporaryDirectory() as tmp:
        genesis, chain = Path(tmp) / "genesis.json", Path(tmp) / "chain.rlp"
        config = dict(chainId=1337, terminalTotalDifficulty=0, shanghaiTime=0,
                      cancunTime=0, pragueTime=0, osakaTime=0)
        genesis.write_text(json.dumps(dict(config=config, alloc={BANK: dict(balance=str(10**20))},
                                           gasLimit=30000000)))
        chain.write_bytes(b"")
        lines = subprocess.check_output([args.client.resolve(), "rpc-fixtures", genesis, chain],
                                        input="\n".join(messages) + "\n", text=True, timeout=30).splitlines()
    check("response count", len(lines), len(tests))
    for i, (name, method, _, error, want) in enumerate(tests):
        reply = json.loads(lines[i])
        label = f"{method} {name}"
        check(label, (reply["id"], reply["jsonrpc"]), (i, "2.0"))
        if ("error" in reply) != error or ("result" in reply) == error:
            raise ValueError(f"{label} expected {'error' if error else 'success'}, got {str(reply)[:240]}")
        if error:
            check(label, reply["error"]["code"], -32602)
            if want not in reply["error"]["message"]:
                raise ValueError(f"{label} expected {want!r}, got {reply}")
        else:
            result = reply["result"]
            if method == "trace_callMany":
                result, = result
            check(label, result["output"], want)
    print(f"Erigon {pin} trace overrides matched all {len(tests)} calls")


if __name__ == "__main__":
    main()
