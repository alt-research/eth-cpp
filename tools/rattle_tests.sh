#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
export ETH_CPP=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
export CLIENT="$root/tools/rattle_client.py"
export CARGO_TARGET_DIR="$root/.cache/rattle-tests"
cd "$root/.cache/refs/eth-rattle"
cargo test --locked -j4 -p client --test engine -- --test-threads=1 --exact only_with_the_secret makes_blocks_and_takes_them makes_blocks_with_the_rules_of_devnet_1 switches_between_forks waits_for_missing_blocks refuses_what_comes_after_an_invalid_block refuses_what_is_wrong answers_users
