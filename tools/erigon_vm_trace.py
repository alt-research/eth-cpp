#!/usr/bin/env python3
"""Run Erigon's vmTrace instruction tables against the local fixture RPC."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import tempfile

from geth_chain import check
from upstream_vectors import read_blob, reference_pins

BANK = "0x71562b71999873db5b286df957af199ec94617f7"
SOURCE = "rpc/jsonrpc/trace_adhoc_test.go"


def extract(pattern, text):
    match = re.search(pattern, text, re.S)
    if not match:
        raise ValueError(f"unrecognized Erigon fixture at {pattern}")
    return match[1]


def account(code=b"", nonce=0):
    return dict(balance="0x0", code="0x" + code.hex(), nonce=hex(nonce))


def cases(source):
    # Expand only byte literals, opcode names and byte-slice appends used
    # by the pinned table. No Go code from the checkout is executed.
    ops = {"STOP": 0x00, "ADD": 0x01, "POP": 0x50, "SSTORE": 0x55, "JUMP": 0x56,
           "GAS": 0x5a, "JUMPDEST": 0x5b, "PUSH0": 0x5f, "PUSH1": 0x60, "PUSH2": 0x61,
           "PUSH20": 0x73, "DUPN": 0xe6, "SWAPN": 0xe7, "EXCHANGE": 0xe8, "CREATE": 0xf0,
           "CALL": 0xf1, "STATICCALL": 0xfa, "REVERT": 0xfd, "INVALID": 0xfe, "SELFDESTRUCT": 0xff}
    body = extract(r"func TestTraceCallVmTraceExecutedOps\(.*?\{(.*?)\n\}", source)
    check("executed ops fork", extract(r"fundedBankGenesis\(t, chain\.(\w+)", body),
          "TestChainOsakaConfig")
    body = re.sub(r"//[^\n]*", "", body)
    target, child = re.findall(r'HexToAddress\("(0x[0-9a-f]+)"\)', body)
    names = {"child": bytes.fromhex(child[2:])}

    def program(expr):
        expr = re.sub(r"byte\(vm\.(\w+)\)", lambda m: str(ops[m[1]]), expr)
        expr = expr.replace("[]byte", "").replace("append(", "").replace("[:]...", "")
        expr = expr.replace("...", "").replace("hexutil.Bytes", "")
        result = bytearray()
        for item in re.split(r"[\s,{}()]+", expr.strip()):
            if item in names:
                result.extend(names[item])
            elif item:
                result.append(int(item, 0))
        return bytes(result)

    for name, expr in re.findall(r"\n\t(\w+) := (append\(.*?\))(?=\n)", body, re.S):
        names[name] = program(expr)
    check("helper programs", set(names), {"child", "pushChild", "callChild", "staticCallChild"})
    prefix = extract(r"steps := \[\]string\{(.*?)\}", body)
    prefix = re.sub(r'" \+ strings.Repeat\("00", (\d+)\)', lambda m: "00" * int(m[1]) + '"', prefix)
    static = re.findall(r'"([^"]*)"', prefix)
    suffix = extract(r'return append\(steps, "([^"]*)"\)', body)
    table = re.findall(r"\n\t\t\{\n(.*?)\n\t\t\},", body, re.S)
    check("instruction cases", len(table), 13)
    for row in table:
        name = extract(r'name:\s*"([^"]*)"', row)
        inputs, expected = row.split("want:")
        code = extract(r"code:\s*(.*?),\s*(?:childCode:|$)", inputs)
        overrides = {target: account(program(code))}
        if "childCode:" in inputs:
            overrides[child] = account(program(inputs.split("childCode:")[1]))
        want = re.findall(r'"([^"]*)"', expected)
        if "staticCallSteps(" in expected:
            want = static + ["  " + s for s in want] + [suffix]
        yield "osaka", name, overrides, want

    # The overflow case compares the step count and only the last two entries.
    overflow = body.split('t.Run("stack overflow"', 1)[1]
    code = program(extract(r"code := hexutil.Bytes\{(.*?)\}", overflow))
    tail = re.findall(r'"([^"]*)"', extract(r"require.Equal\(t, \[\]string\{(.*?)\}", overflow))
    check("overflow count", extract(r"require.Len\(t, steps, ([^)]*)\)", overflow), "1023*4+2")
    yield "osaka", "stack overflow", {target: account(code)}, (1023 * 4 + 2, tail)

    body = extract(r"func TestTraceCallVmTraceImmediateOpsHalt\(.*?\{(.*?)\n\}", source)
    check("immediate ops fork", extract(r"fundedBankGenesis\(t, chain\.(\w+)", body),
          "AllProtocolChanges")
    target = extract(r'HexToAddress\("(0x[0-9a-f]+)"\)', body)
    pattern = extract(r"require.Equal\(t, \[\]string\{(.*?)\},", body)
    check("immediate template", pattern, '"0 " + op.String() + " halted"')
    for op in re.findall(r"vm\.(\w+)", extract(r"\[\]vm.OpCode\{([^}]+)\}", body)):
        for label, imm in re.findall(r'name: "([^"]+)", immediate: (0x\w+)', body):
            code = bytes((ops[op], int(imm, 0)))
            yield "amsterdam", f"{op} {label}", {target: account(code)}, [f"0 {op} halted"]

    body = extract(r"func TestTraceCallVmTraceSubs\(.*?\{(.*?)\n\}", source)
    check("case fork", extract(r"fundedBankGenesis\(t, chain\.(\w+)", body), "TestChainOsakaConfig")
    target = extract(r'HexToAddress\("(0x[0-9a-f]+)"\)', body)
    check("subcall target", target, "0x" + "00" * 16 + "cafe0004")
    for row in re.findall(r"\n\t\t\{\n(.*?)\n\t\t\},", body, re.S):
        name = extract(r'name:\s*"([^"]*)"', row)
        code = program(extract(r"code:\s*\[\]byte\{(.*?)\}", row))
        nonce = 2**64 - 1 if "math.MaxUint64" in row else 0
        overrides = {target: account(code, nonce)}
        if "extra:" in row:
            # types.CreateAddress(target, 0), the last 20 bytes of Keccak(RLP([target, 0])).
            check("collision recipient", "types.CreateAddress(target, 0)" in row, True)
            overrides["0xbae3575fe4a9596e7a95b816ebaa02645f37f6d1"] = account(nonce=1)
        frame = extract(r"frame:\s*(\w+)", row).lower()
        pc = int(extract(r"pc:\s*(\d+)", row))
        sub = bool(re.search(r"hasSub:\s*true", row))
        yield "osaka", name, overrides, dict(frames=2, kind=frame, pc=pc, sub=sub)

    body = extract(r"func TestTraceCallVmTraceOperationMembers\(.*?\{(.*?)\n\}", source)
    check("case fork", extract(r"fundedBankGenesis\(t, chain\.(\w+)", body), "TestChainOsakaConfig")
    target, child = re.findall(r'HexToAddress\("(0x[0-9a-f]+)"\)', body)
    names["child"] = bytes.fromhex(child[2:])
    parent = program(extract(r"code := (append\(.*?\))\n", body))
    nested = program(extract(r"childCode := hexutil.Bytes\{(.*?)\}", body))
    fields = extract(r"require.ElementsMatch\(t, \[\]string\{(.*?)\}, members", body)
    members = sorted(re.findall(r'"([^"]*)"', fields))
    count = int(extract(r"require.Equal\(t, (\d+), countOps", body))
    yield "osaka", "operation members", {target: account(parent), child: account(nested)}, {
        "members": [members] * count}


def operation_keys(trace):
    for op in trace["ops"]:
        yield sorted(op)
        if op["sub"] is not None:
            yield from operation_keys(op["sub"])


def steps(trace):
    # Erigon vmTraceSteps includes every reported side effect and child.
    for op in trace["ops"]:
        line = f"{op['pc']} {op['op']}"
        ex, sub = op["ex"], op["sub"]
        if ex is None:
            line += " halted"
        else:
            line += " [" + " ".join(ex["push"]) + "]"
            if ex["mem"] is not None:
                line += f" mem {ex['mem']['off']}:{ex['mem']['data']}"
            if ex["store"] is not None:
                line += f" store {ex['store']['key']}={ex['store']['val']}"
        yield line + (" sub{}" if sub is not None and not sub["ops"] else "")
        if sub is not None:
            for inner in steps(sub):
                yield "  " + inner


def run(client, root, fork, overrides, want):
    # Put each fixture's override code in a fresh genesis. The trace RPC
    # executes against this isolated post-state over stdin/stdout.
    config = dict(chainId=1337, terminalTotalDifficulty=0, shanghaiTime=0, cancunTime=0,
                  pragueTime=0, osakaTime=0)
    if fork in ("amsterdam", "bogota"):
        config.update(bpo1Time=0, bpo2Time=0, amsterdamTime=0)
    if fork == "bogota":
        config["bogotaTime"] = 0
    alloc = overrides.copy()
    alloc[BANK] = dict(balance=str(10**20))
    genesis, chain = root / "genesis.json", root / "chain.rlp"
    genesis.write_text(json.dumps(dict(config=config, alloc=alloc, gasLimit=30000000)))
    chain.write_bytes(b"")
    subcheck = isinstance(want, dict) and "pc" in want
    flags = ["trace", "vmTrace"] if subcheck else ["vmTrace"]
    request = dict(jsonrpc="2.0", id=1, method="trace_call",
                   params=[{"from": BANK, "to": next(iter(overrides))}, flags])
    result = subprocess.run([client, "rpc-fixtures", genesis, chain], input=json.dumps(request) + "\n",
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError(result.stderr)
    response = json.loads(result.stdout)
    check("response", (response["id"], response["jsonrpc"]), (1, "2.0"))
    if "error" in response:
        raise RuntimeError(response["error"])
    result = response["result"]
    vm = result["vmTrace"]
    if subcheck:
        frames = result["trace"]
        op = next((o for o in vm["ops"] if o["pc"] == want["pc"]), {})
        return dict(frames=len(frames), kind=frames[1]["type"] if len(frames) > 1 else None,
                    pc=op.get("pc"), sub=op.get("sub") is not None)
    if isinstance(want, dict):
        return dict(members=list(operation_keys(vm)))
    return list(steps(vm))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--erigon", type=Path, default=Path(".cache/refs/erigon"))
    parser.add_argument("--bogota", action="store_true", help="repeat the same inputs on native Bogota")
    args = parser.parse_args()
    pin = reference_pins()["erigontech/erigon"]
    inputs = list(cases(read_blob(args.erigon, pin, SOURCE)))
    check("total cases", len(inputs), 27)
    print("Erigon", pin)
    total, failed = Counter(), Counter()
    with tempfile.TemporaryDirectory() as root:
        for fork, name, overrides, want in inputs:
            fork = "bogota" if args.bogota else fork
            total[fork] += 1
            actual = run(args.client.resolve(), Path(root), fork, overrides, want)
            if isinstance(want, tuple):
                actual = (len(actual), actual[-2:])
            if actual != want:
                failed[fork] += 1
                print(fork, name, "got", actual, "expected", want)
    for fork, count in total.items():
        print(fork, f"{count-failed[fork]}/{count}")
    print("Total", f"{len(inputs)-sum(failed.values())}/{len(inputs)}")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
