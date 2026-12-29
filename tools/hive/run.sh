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
    set -- engine-withdrawals engine-cancun engine-api engine-auth engine-exchange-capabilities sync snapsync rpc-compat graphql
fi
printf '%s %s %s\n' "$hive" "$api" "$name" >pins.txt
sha256sum clients/"$name"/rootfs/{eth-cpp,eth-rlpx,hive-launch} >>pins.txt
# Docker assigns a single tag per client and simulator. Concurrent builds
# of the same tag can fail with AlreadyExists. Serialize image setup while
# the simulators themselves run concurrently.
exec 9>"$root/images.lock"
peer_clients() {
    local selected=$name extra value=${!1-}
    local -a requested=()
    if [[ -n $value ]]; then
        if [[ ! $value =~ ^[a-z0-9][a-z0-9-]*(,[a-z0-9][a-z0-9-]*)*$ ]]; then
            echo "$1 expects comma-separated Hive client names" >&2
            return 2
        fi
        IFS=, read -ra requested <<<"$value"
        for extra in "${requested[@]}"; do
            if [[ ! -e clients/$extra/Dockerfile || ,$selected, == *",$extra,"* ]]; then
                echo "Unknown or duplicate Hive client $extra" >&2
                return 2
            fi
            selected+=",$extra"
        done
    fi
    printf '%s' "$selected"
}
sync_clients=$(peer_clients HIVE_SYNC_CLIENTS)
snap_clients=$sync_clients
if [[ ${HIVE_SNAP_CLIENTS+x} ]]; then
    snap_clients=$(peer_clients HIVE_SNAP_CLIENTS)
fi
pids=()
suites=()
suite_clients=()
for suite in "$@"; do
    selected=$name
    workers=${HIVE_WORKERS:-4}
    args=()
    case "$suite" in
        rpc-compat) sim=$suite; args+=(--sim.buildarg "branch=$api") ;;
        graphql) sim=$suite; workers=1 ;;
        sync|snapsync)
            sim=sync
            selected=$sync_clients
            if [[ $suite == snapsync ]]; then selected=$snap_clients; fi
            args+=(--sim.limit "^$suite$") ;;
        engine-api|engine-auth|engine-exchange-capabilities|engine-withdrawals|engine-cancun)
            sim=engine
            pattern="^$suite$"
            if [[ -n ${HIVE_ENGINE_CASE:-} ]]; then
                pattern+="/$HIVE_ENGINE_CASE"
                printf 'Filtered %s tests matching %s\n' "$suite" "$HIVE_ENGINE_CASE"
                printf '%s\n' "$pattern" >"$suite.pattern"
            fi
            args+=(--sim.limit "$pattern") ;;
        *) echo "Unknown suite $suite" >&2; exit 2 ;;
    esac
    flock 9
    ./hive --client "$selected" --sim "^ethereum/$sim$" --sim.parallelism "$workers" --sim.loglevel "${HIVE_LOGLEVEL:-3}" \
        --results-root "$out/results-$suite" --client.checktimelimit 45s \
        --sim.timelimit "${HIVE_TIMEOUT:-20m}" "${args[@]}" 9>&- >"$suite.log" 2>&1 &
    pid=$!
    pids+=("$pid")
    while kill -0 "$pid" 2>/dev/null && ! grep -q 'running simulation: ' "$suite.log" 2>/dev/null; do
        sleep 0.2
    done
    flock -u 9
    suites+=("$suite")
    suite_clients+=("$selected")
done
status=0
for ((i=0; i<${#pids[@]}; ++i)); do
    if ! wait "${pids[i]}"; then status=1; fi
    suite=${suites[i]}
    echo "$suite"
    tail -n 2 "$suite.log"
    # The pinned Engine simulator always runs one loader, even for a
    # filter matching no tests. Require a case beyond the loader.
    if [[ -f $suite.pattern ]] &&
       ! grep -Eq 'finished suites=1 tests=([2-9]|[1-9][0-9]+) failed=' "$suite.log"; then
        echo "Filtered $suite did not report a test beyond its loader" >&2
        status=1
    fi
    if [[ $suite == sync || $suite == snapsync ]]; then
        python3 "$repo/tools/hive/check_sync.py" "$out/results-$suite" "$suite" "${suite_clients[i]}" || status=1
    fi
done
exit "$status"
