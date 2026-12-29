#!/usr/bin/env bash
# Usage: bash tools/hive/run.sh HIVE_CHECKOUT LINUX_CLIENT STATIC_RLPX [SUITE ...]
# Each invocation uses its own archive, images and output directory.
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
ref=${1:?Hive checkout}
client=${2:?eth-cpp ELF executable}
transport=${3:?eth-rlpx static executable}
shift 3
hive=$(awk '$1=="ethereum/hive" {print $2}' "$repo/references.lock")
api=$(awk '$1=="ethereum/execution-apis" {print $2}' "$repo/references.lock")
root="$repo/.cache/hive-runs"
mkdir -p "$root"
out=$(mktemp -d "$root/run-XXXXXXXX")
printf 'Hive results %s\n' "$out"
git -C "$ref" archive "$hive" | tar xf - -C "$out"
bash "$repo/tools/hive/stage.sh" "$out" "$client" "$transport"
name="eth-cpp-$(sha256sum "$client" "$out/clients/eth-cpp/rootfs/hive-launch" "$transport" | cut -c1-64 | sha256sum | cut -c1-16)"
mv "$out/clients/eth-cpp" "$out/clients/$name"
cd "$out"
go build -mod=readonly -o hive .
if (($# == 0)); then
    set -- rpc-compat graphql engine-api engine-auth engine-exchange-capabilities engine-withdrawals engine-cancun
fi
printf '%s %s %s\n' "$hive" "$api" "$name" >pins.txt
sha256sum clients/"$name"/rootfs/{eth-cpp,eth-rlpx,hive-launch} >>pins.txt
pids=()
suites=()
for suite in "$@"; do
    workers=${HIVE_WORKERS:-4}
    args=()
    case "$suite" in
        rpc-compat) sim=$suite; args+=(--sim.buildarg "branch=$api") ;;
        graphql) sim=$suite; workers=1 ;;
        engine-api|engine-auth|engine-exchange-capabilities|engine-withdrawals|engine-cancun)
            sim=engine
            args+=(--sim.limit "^$suite$") ;;
        *) echo "Unknown suite $suite" >&2; exit 2 ;;
    esac
    ./hive --client "$name" --sim "^ethereum/$sim$" --sim.parallelism "$workers" \
        --results-root "$out/results-$suite" --client.checktimelimit 45s \
        --sim.timelimit "${HIVE_TIMEOUT:-20m}" "${args[@]}" >"$suite.log" 2>&1 &
    pids+=("$!")
    suites+=("$suite")
done
status=0
for ((i=0; i<${#pids[@]}; ++i)); do
    if ! wait "${pids[i]}"; then status=1; fi
    echo "${suites[i]}"
    tail -n 2 "${suites[i]}.log"
done
exit "$status"
