# Transaction roots with Ethrex and eth-c++

On 115 mainnet blocks, C++ built and checked transaction trie roots at **1.131× the rate of Ethrex’s serial trie path**. On the 600-block Geth fixture the ratio was **1.527×**. C++ led in all 16 paired rounds on each corpus.

| Corpus | Signed envelopes | Passes per sample | C++ ms | Ethrex ms | Ethrex time / C++ time | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mainnet 26,687,151–26,687,265 | 30,877 | 4 | 28.855979 | 32.607047 | 1.131× | 16 / 16 |
| Geth fixture, blocks 1–600 | 612 | 500 | 0.129753 | 0.197291 | 1.527× | 16 / 16 |

Each time is the median milliseconds per full pass through the corpus. The ratio is the median Ethrex time divided by C++ time within each pair. Values above one favor C++. [The raw data](ethrex-roots.json) include the execution order and elapsed nanoseconds. With C++ first and Ethrex first respectively, the paired ratios were 1.131× and 1.132× on mainnet and 1.527× and 1.527× on the fixture.

## Scope

The C++ [tx-root-bench](../tools/txroots/main.cpp) and [Rust adapter](../tools/txroots/ethrex.rs) both start with an ordered vector of byte vectors holding the signed transaction envelopes for each block. Both build a fresh trie for each nonempty block and check the root against the block header on every pass. Both use a constant for an empty list. Allocation of trie keys, leaves, scratch buffers and inner nodes is inside the timer. The clients read identical JSON and decode the hex before warmup. The monotonic clock covers the full measured loop, including the assertions.

The Rust adapter follows the serial branch of Ethrex’s [transaction-root calculation](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/types/block.rs#L380-L443) at `bf296277`. It calls the unmodified [OrderedTrie](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/trie/ordered.rs#L36-L243) and [NativeCrypto](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/crypto/native.rs#L17-L42). It packs 16 leaves at a time using the same 4,096-byte initial scratch capacity. The production entry point also serializes typed transactions, which would add work on one side. The adapter passes the signed bytes straight to `append_leaf_into`, followed by `hash_encoded_leaves` and `root`. NativeCrypto reported no vector batch support on this arm64 Mac. The adapter leaves that decision to the client library.

The comparison uses one thread per process. Ethrex can also distribute leaf work across Rayon workers for blocks with at least 16 transactions. That path is outside this test. These measurements exclude transaction decoding, signature verification, EVM execution, network and disk activity. They do not measure complete block import, mainnet synchronization or the clients’ default parallel performance.

## Inputs and controls

The [driver](../tools/txroots/ethrex.py) reuses the [existing corpus preparation](../tools/txroots/run.py) and checks the input metadata against [the earlier replay](tx-roots-replay.json). It verifies RLP round trips and parent links and compares all fixture block hashes and signed envelopes with Geth’s pinned payloads. Mainnet covers 26,687,151–26,687,265 with 26,781,569 bytes of envelopes and up to 548 transactions in one block. The Geth test chain at 3c308e7c contains 45 empty blocks, 553 singletons and two blocks with multiple transactions. For each corpus, both processes must reject a wrong root on a nonempty block and a change to one byte of a signed envelope with the original root.

Each process performs two warmups. The driver alternates the first executable in each of 16 process pairs per corpus. Each pair runs one executable at a time. The shared host was an Apple M3 Pro running macOS 27.2.1 arm64 without CPU affinity.

## Reproduction on a remote worker

Use the same CMake `tx-root-bench` Release target at `637f5f2` described in [the earlier comparison](tx-roots.md), with AppleClang 21, `NATIVE=ON` and `BOGOTA=ON`. The measured executable’s SHA-256 digest matches the earlier result. Use clean Ethrex and Geth checkouts at [the pins](../references.lock). Build with Rust 1.100.1, Cargo’s offline registry cache and the Ethrex release settings of optimization level 3, thin LTO and one code generation unit. Only the trie and crypto crates and their dependencies are needed from Ethrex. The crypto crate uses `std` and omits optional signature and proof backends unused here.

Set `CPP` to the C++ binary and `REPLAY` to the concatenated RLP file or the directory with all 115 replay witness files. The first Cargo command resolves only the selected adapter dependencies from the copied workspace lock. In this run all 157 retained packages matched the pinned workspace lock by name, version, source and checksum.

```sh
set -eu
out=$(mktemp -d)
src="$PWD/tools/txroots"
repo="$PWD/.cache/refs/ethrex"
cp "$src/ethrex.rs" "$repo/Cargo.lock" "$out/"
sed "s|@ETHREX@|$repo|g" "$src/ethrex.toml.in" > "$out/Cargo.toml"
export RUSTFLAGS="-C target-cpu=native" RUSTC_WRAPPER="$(command -v sccache)"
export CARGO_TARGET_DIR="$out/target"
cargo metadata --manifest-path "$out/Cargo.toml" --offline --format-version 1 \
    --filter-platform "$(rustc -vV | awk '/^host:/{print $2}')" > "$out/metadata.json"
cargo build --manifest-path "$out/Cargo.toml" --offline --locked --release -j2
python3 -B "$src/ethrex.py" --run "$CPP" "$out/target/release/ethrex-tx-root" \
    --lock "$out/Cargo.lock" --replay "$REPLAY" > "$out/roots.json"
python3 -B "$src/ethrex.py" --check "$out/roots.json"
python3 -B "$src/ethrex.py" --check docs/ethrex-roots.json
```
