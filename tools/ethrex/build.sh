#!/usr/bin/env bash
# Build against the same pinned source distribution as the Bogota backend.
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
build=$(cd "${1:-build}" && pwd)
src=$(cd "${2:-$build/_deps/ethrex-src}" && pwd)
out="$build/ethrex-replay"
mkdir -p "$out/src"
cp "$root/tools/ethrex/main.rs" "$out/src/main.rs"
cp "$src/cmd/ethrex/networks/mainnet/genesis.json" "$out/src/genesis.json"
cp "$src/Cargo.lock" "$out/Cargo.lock"
cat >"$out/Cargo.toml" <<EOF
[package]
name = "ethrex-replay-check"
version = "0.1.0"
edition = "2024"
[dependencies]
ethrex-common = { path = "$src/crates/common", default-features = false }
ethrex-crypto = { path = "$src/crates/common/crypto", default-features = false, features = ["std","secp256k1","blst","c-kzg","leansphincs"] }
ethrex-rlp = { path = "$src/crates/common/rlp" }
ethrex-vm = { path = "$src/crates/vm", default-features = false, features = ["leansphincs","secp256k1","c-kzg"] }
ethrex-guest-program = { path = "$src/crates/guest-program" }
serde = { version = "1", features = ["derive"] }
serde_json = "1"
bytes = "1"
hex = "0.4"
EOF
cargo build --release --manifest-path "$out/Cargo.toml" --target-dir "$out/target" -j 8
cp "$out/target/release/ethrex-replay-check" "$build/ethrex-replay-check"
