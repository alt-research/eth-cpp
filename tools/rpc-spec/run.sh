#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
exe=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
api="${2:-$root/.cache/refs/execution-apis}"
out="$root/.cache/rpc-spec"
mkdir -p "$out"
(
  cd "$root/.cache/refs/go-ethereum"
  expected=$(awk '$1=="ethereum/go-ethereum"{print $2}' "$root/references.lock")
  test "$(git rev-parse HEAD)" = "$expected"
  go build -mod=readonly -o "$out/eth-rlpx" "$root/tools/geth/rlpx/main.go"
)
export ETHCPP_RLPX="$out/eth-rlpx"
cd "$api"
expected=$(awk '$1=="ethereum/execution-apis"{print $2}' "$root/references.lock")
test "$(git rev-parse HEAD)" = "$expected"
test -z "$(git status --porcelain -- src tools tests)"
(
  cd tools
  go build -mod=readonly -o "$out/specgen" ./cmd/specgen
  go build -mod=readonly -o "$out/check" "$root/tools/rpc-spec/main.go"
)
"$out/specgen" -o "$out/refs-openrpc.json" -schemas src/schemas -schemas src/engine/openrpc/schemas \
  -methods src/eth -methods src/debug -methods src/txpool -methods src/engine/openrpc/methods \
  -methods src/testing -error-groups src/error-groups >&2
"$out/check" "$exe" "$out/refs-openrpc.json" tests
