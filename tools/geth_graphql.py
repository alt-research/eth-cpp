#!/usr/bin/env python3
"""Replay requests from pinned Geth GraphQL tests on their original RLP chains."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from upstream_vectors import read_blob, reference_pins

SUITES = {"TestGraphQLBlockSerialization": 14,
          "TestGraphQLBlockSerializationEIP2718": 1,
          "TestGraphQLConcurrentResolvers": 7,
          "TestWithdrawals": 2}
SOURCE = "graphql/graphql_test.go"


def capture(repo, pin, out):
    # The overlay writes Geth's generated test chains and assertions to a private
    # directory. All original tests still run and must pass before replay.
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", ETHCPP_GQL_DIR=str(out), GOWORK="off")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, env=env)
    if head.strip() != pin:
        raise ValueError(f"expected Geth {pin}")
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=repo, env=env, check=True)
    source = read_blob(repo, pin, SOURCE)
    source = source.replace('import (', 'import (\n "os"\n "github.com/ethereum/go-ethereum/rlp"', 1)
    insert = '\t_, err = ethBackend.BlockChain().InsertChain(chain)'
    source = source.replace(insert, r"""
    prefix := os.Getenv("ETHCPP_GQL_DIR") + "/" + t.Name()
    genesis, err := json.Marshal(gspec)
    if err != nil { t.Fatal(err) }
    if err := os.WriteFile(prefix+".json", genesis, 0600); err != nil { t.Fatal(err) }
    file, err := os.Create(prefix+".rlp")
    if err != nil { t.Fatal(err) }
    for _, b := range chain {
        if err := rlp.Encode(file, b); err != nil { t.Fatal(err) }
    }
    if err := file.Close(); err != nil { t.Fatal(err) }
""" + insert)
    for marker, status in [('resp, err := http.Post(fmt.Sprintf("%s/graphql", stack.HTTPEndpoint()), '
                            '"application/json", strings.NewReader(tt.body))', "tt.code"),
                           ('res := handler.Schema.Exec(context.Background(), tt.body, "", '
                            'map[string]interface{}{})', "200")]:
        source = source.replace(marker, f'exportCase(t, i, tt.body, tt.want, {status})\n' + marker)
    source += r"""
func exportCase(t *testing.T, i int, query, want string, status int) {
    name := fmt.Sprintf("%s/%s-%d.json", os.Getenv("ETHCPP_GQL_DIR"), t.Name(), i)
    data, err := json.Marshal([]any{query, want, status})
    if err != nil { t.Fatal(err) }
    if err := os.WriteFile(name, data, 0600); err != nil { t.Fatal(err) }
}
"""
    target = out / "graphql_test.go"
    target.write_text(source)
    overlay = out / "overlay.json"
    overlay.write_text(json.dumps({"Replace": {str(repo / SOURCE): str(target)}}))
    subprocess.run(["go", "test", "-mod=readonly", "-count=1", "-overlay", str(overlay),
                    "-run", "^(" + "|".join(SUITES) + ")$", "./graphql"],
                   cwd=repo, env=env, check=True, timeout=300, stdout=sys.stderr)


def replay(client, out, name, count):
    if len(list(out.glob(name + "-*.json"))) != count:
        raise ValueError(f"{name} expected exactly {count} cases")
    queries, expected = [], []
    for i in range(count):
        body, want, status = json.loads((out / f"{name}-{i}.json").read_text())
        if name in ("TestWithdrawals", "TestGraphQLConcurrentResolvers"):
            body, want = json.dumps({"query": body}), {"data": json.loads(want)}
        else:
            want = json.loads(want)
        queries.append(body)
        expected.append({"body": want, "status": status})
    # Geth serializes optional header fields as null. The fixture reader
    # expects absent fields and an explicit map for an empty allocation.
    path = out / (name + ".json")
    genesis = {k: v for k, v in json.loads(path.read_text()).items() if v is not None}
    genesis.setdefault("alloc", {})
    path = out / (name + ".genesis.json")
    path.write_text(json.dumps(genesis))
    result = subprocess.run([client, "rpc-fixtures", path, out / (name + ".rlp")],
                            input="\n".join(queries) + "\n", capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f"{name}: {result.stderr}")
    got = list(map(json.loads, result.stdout.splitlines()))
    if len(got) != count:
        raise ValueError(f"{name} expected {count} responses, got {len(got)}")
    return {str(i): {"expected": want, "actual": actual}
            for i, (want, actual) in enumerate(zip(expected, got)) if want != actual}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    args = parser.parse_args()
    pin = reference_pins()["ethereum/go-ethereum"]
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder).resolve()
        capture(args.geth.resolve(), pin, out)
        failed = {name: replay(args.client.resolve(), out, name, count) for name, count in SUITES.items()}
    total = sum(SUITES.values())
    count = sum(map(len, failed.values()))
    print(json.dumps(dict(geth=pin, passed=total - count, failed=count, differences=failed), indent=2))
    return int(count > 0)


if __name__ == "__main__":
    raise SystemExit(main())
