#!/usr/bin/env python3
"""Compare C++ traces through the pinned client tests' own Go JSON types.

This is an additional diagnostic. tools/trace_vectors.py still checks raw JSON.
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from besu_tests import diff
from trace_vectors import ROOTS, TRACERS, configure


# Flat trace tests decode both sides. The native call tests decode the expected
# fixture into a typed callTrace and compare it with the actual JSON response.
# Keep everything else as RawMessage to preserve all integer values and fields.
GO = r'''
package main

import (
    "encoding/json"
    "io"
    "os"

    "MODULE/common"
    "MODULE/common/hexutil"
)

TYPES

type pair struct {
    Tracer string
    Actual, Expected json.RawMessage
}

func check(err error) {
    if err != nil { panic(err) }
}

func typed(raw json.RawMessage, dst any) json.RawMessage {
    check(json.Unmarshal(raw, dst))
    out, err := json.Marshal(dst)
    check(err)
    return out
}

func main() {
    in, out := json.NewDecoder(os.Stdin), json.NewEncoder(os.Stdout)
    for {
        var p pair
        err := in.Decode(&p)
        if err == io.EOF { return }
        check(err)
        switch p.Tracer {
        case "flatCallTracer":
            p.Actual = typed(p.Actual, new([]flatCallTrace))
            p.Expected = typed(p.Expected, new([]flatCallTrace))
        case "callTracer":
            p.Expected = typed(p.Expected, new(callTrace))
        }
        check(out.Encode(p))
    }
}
'''


def build_helper(repo, tests, directory):
    pins = dict(line.split() for line in Path("references.lock").read_text().splitlines()
                if line and not line.startswith("#"))
    module = next(key for key in pins if key.endswith("/" + repo.name))
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    if head != pins[module] or subprocess.check_output(["git", "status", "--porcelain"], cwd=repo):
        raise ValueError(f"{repo} must be clean and pinned to {pins[module]}")
    names = ["callLog", "callTrace", "flatCallTrace", "flatCallTraceAction", "flatCallTraceResult"]
    files = ["calltrace_test.go", "flat_calltrace_test.go"]
    source = "\n".join((tests / file).read_text() for file in files)
    structs = [re.search(rf"^type {name} struct \{{.*?^\}}", source, re.M | re.S).group()
               for name in names]
    program = directory / "tracetypes.go"
    program.write_text(GO.replace("MODULE", "github.com/" + module).replace("TYPES", "\n".join(structs)))
    exe = directory / repo.name
    subprocess.run(["go", "build", "-mod=readonly", "-o", exe, program], cwd=repo, check=True)
    return exe


def exchange(proc, request):
    print(json.dumps(request), file=proc.stdin, flush=True)
    return json.loads(proc.stdout.readline())


def driver(exe):
    return subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)


def main():
    results = {}
    with tempfile.TemporaryDirectory() as folder, driver(sys.argv[1]) as client:
        for name, subdir in ROOTS.items():
            repo = Path(".cache/refs") / name
            tests = repo / subdir / "tracers/internal/tracetest"
            counts = results[name] = {"passed": 0, "failed": 0}
            with driver(build_helper(repo, tests, Path(folder))) as helper:
                for group, tracer in TRACERS.items():
                    paths = sorted((tests / "testdata" / group).glob("*.json"))
                    if not paths:
                        raise ValueError(f"missing fixtures for {name}/{group}")
                    for path in paths:
                        case = json.loads(path.read_bytes())
                        configure(case)
                        expected = case.pop("result")
                        case["tracer"] = tracer
                        response = exchange(client, case)
                        mismatch = response.get("error")
                        if not mismatch:
                            pair = exchange(helper, dict(Tracer=tracer, Actual=response["result"],
                                                         Expected=expected))
                            mismatch = diff(pair["Actual"], pair["Expected"])
                        if mismatch:
                            print(path, mismatch, file=sys.stderr)
                        counts["failed" if mismatch else "passed"] += 1
                helper.stdin.close()
                if helper.wait():
                    raise RuntimeError("Go type conversion failed")
        client.stdin.close()
        if client.wait():
            raise RuntimeError("trace driver failed")
    print(json.dumps(results, indent=2))
    return int(any(row["failed"] for row in results.values()))


if __name__ == "__main__":
    sys.exit(main())
