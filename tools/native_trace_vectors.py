#!/usr/bin/env python3
"""Compare raw outputs of eth-cpp and pinned Geth/Erigon native tracer runs."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from besu_tests import diff
from trace_vectors import ROOTS, TRACERS, configure
from typed_trace_vectors import driver, exchange


def capture(repo, tests, dest):
    """Overlay just a result writer. The upstream tests keep all their assertions."""
    pins = dict(line.split() for line in Path("references.lock").read_text().splitlines()
                if line and not line.startswith("#"))
    pin = next(value for key, value in pins.items() if key.endswith("/" + repo.name))
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    if head != pin or subprocess.check_output(["git", "status", "--porcelain"], cwd=repo):
        raise ValueError(f"{repo} must be clean and pinned to {pin}")
    for group in TRACERS:
        (dest / group).mkdir(parents=True)
    overlay = {}
    for name in ("calltrace", "flat_calltrace", "prestate"):
        path = tests / f"{name}_test.go"
        source = path.read_text()
        prefix = "res, err := tracer.GetResult()"
        group, filename = "dirPath", "file.Name()"
        if name == "flat_calltrace":
            if repo.name == "go-ethereum":
                filename = "filename"
            else:
                prefix, group = "_, res, _ := traceFixtureTx(", '"call_tracer_flat"'
        elif name == "calltrace" and repo.name == "erigon":
            prefix = "tracer, res, vmRet := traceFixtureTx("
        at = source.index("\n", source.index(prefix))
        out = f'filepath.Join(os.Getenv("ETHCPP_TRACE_OUT"), {group}, {filename})'
        save = f"\nif e := os.WriteFile({out}, res, 0600); e != nil {{ t.Fatal(e) }}"
        copy = dest / path.name
        copy.write_text(source[:at] + save + source[at:])
        overlay[str(path)] = str(copy)
    config = dest / "overlay.json"
    config.write_text(json.dumps({"Replace": overlay}))
    names = ("CallTracerNative|CallTracerNativeWithLog|PrestateTracer|PrestateWithDiffModeTracer|"
             "FlatCallTracerNative|FlatCallTracerGethFixtures")
    subprocess.run(["go", "test", "-mod=readonly", "-count=1", "-p", "4", "-parallel", "4",
                    "-overlay", config, "-run", f"^Test({names})$", "./" + str(tests.relative_to(repo))],
                   env=dict(os.environ, ETHCPP_TRACE_OUT=str(dest)), cwd=repo, check=True,
                   stdout=sys.stderr)
    return pin


def compare(client, tests, dest, mux):
    counts = {"passed": 0, "failed": 0}
    for group, tracer in TRACERS.items():
        cases = sorted((tests / "testdata" / group).glob("*.json"))
        if not cases or {p.name for p in cases} != {p.name for p in (dest / group).glob("*.json")}:
            raise ValueError(f"missing or unexpected native output for {group}")
        for path in cases:
            case = json.loads(path.read_bytes())
            configure(case)
            del case["result"]
            case["tracer"] = tracer
            if mux:
                config = {name: {} for name in TRACERS.values()}
                config[tracer] = case.get("tracerConfig", {})
                case.update(tracer="muxTracer", tracerConfig=config)
            native = json.loads((dest / group / path.name).read_bytes())
            reply = exchange(client, case)
            mismatch = reply.get("error")
            if mismatch is None:
                actual = reply["result"][tracer] if mux else reply["result"]
                mismatch = diff(actual, native)
                if not mismatch and json.dumps(actual, sort_keys=True) != json.dumps(native, sort_keys=True):
                    mismatch = "JSON scalar type differs"
            if mismatch:
                print(path, mismatch, file=sys.stderr)
            counts["failed" if mismatch else "passed"] += 1
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver", help="path to the trace-vectors executable")
    parser.add_argument("--client", choices=ROOTS, action="append")
    parser.add_argument("--mux", action="store_true", help="compare the same child in a four-tracer request")
    args = parser.parse_args()
    results = {}
    with tempfile.TemporaryDirectory() as directory, driver(args.driver) as client:
        for name in args.client or ROOTS:
            repo = (Path(".cache/refs") / name).resolve()
            tests = repo / ROOTS[name] / "tracers/internal/tracetest"
            dest = Path(directory).resolve() / name
            pin = capture(repo, tests, dest)
            results[name] = dict(pin=pin, mux=args.mux, **compare(client, tests, dest, args.mux))
        client.stdin.close()
        if client.wait():
            raise RuntimeError("trace driver failed")
    print(json.dumps(results, indent=2))
    return int(any(check["failed"] for check in results.values()))


if __name__ == "__main__":
    sys.exit(main())
