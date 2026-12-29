# orb-devnet-1 execution and peer sync

The [recorded run](orbit-run.json) reached the live execution head at **block 7,424** on December 29, 2026 at 16:11:20 UTC. The node computed genesis from the allocation and executed all 7,424 descendants in order, including **2,247,180 transactions** and **136,699,306,523 block gas**. The beacon API confirmed the finalized execution block at 7,350. Head and safe blocks can reorganize. The report captures one instant on a moving chain.

| Checkpoint | Execution block | Hash |
| --- | ---: | --- |
| Genesis | 0 | `0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6` |
| Finalized | 7,350 | `0xfab8fe49825524935aa0b7564fde2fc6b1301009ca9bddf445a99e3a00329f81` |
| Safe | 7,381 | `0x1e5db9b50845cc36f2ef0f5c1639fa3c7069d41377c81b58340e195b25b27b5f` |
| Head | 7,424 | `0x03289134c925b735fc48e59a326d897c0374f60fa485a87e2891d8146a074768` |

## Run the client

Use the C++ build dependencies in the [README](../README.md), a current Rust toolchain with Cargo and Go. The macOS run used Rust 1.100.1 and Go 1.27.4. The first build downloads the pinned source trees and Cargo dependencies. Allow space for the build, raw blocks and several GiB per unpruned node database.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DNATIVE=ON -DBOGOTA=ON
cmake --build build -j 6
ctest --test-dir build --output-on-failure
python3 tools/orbit_sync.py build/eth-cpp --jobs 6 --audit > imports.txt
```

The helper checks the [published genesis](https://github.com/ethpandaops/ethereum-devnets/blob/e6e9b85df258ad1d7903bd76199bbf8cf2eba274/networks/orb/devnet-1/config/network-config/genesis.json) by SHA-256. It builds the small Go transport in the pinned Geth checkout. It obtains EL listeners from the [Dora peer directory](https://dora.orb-devnet-1.ethpandaops.io/clients/execution). Add `--discv4` to try candidates from the [published bootnodes](https://github.com/ethpandaops/ethereum-devnets/blob/e6e9b85df258ad1d7903bd76199bbf8cf2eba274/networks/orb/devnet-1/config/bootnodes.yaml) first. The live discovery run returned an unreachable candidate and then connected to a directory peer. Supply `--peers FILE` for a fixed list of complete TCP enodes or ENRs, one per line. Use `--transport build/eth-rlpx` to reuse the binary.

The default directory is `.cache/orbit-node`. Rerun to resume. The cache contains hash-named RLP files, and SQLite retains successfully executed blocks even before a complete path can become canonical. Each stdout row records a newly executed height, block hash, transaction count, gas used and state root. A resumed run prints only new rows. `synced.json` records the last successful head check. Stop any server using this directory before a CLI sync or audit. Only one writer can own the database.

To serve a local consensus driver after sync, use the same data directory. The server binds to loopback and generates `jwt.hex` there. An authenticated fork-choice update for a missing head returns `SYNCING` and queues peer retrieval. The client validates missing ancestors and applies the requested head only if that fork choice still stands.

```sh
d=.cache/orbit-node
build/eth-cpp serve --orbit --data "$d" --genesis "$d/genesis.json" --jobs 6 \
    --peers "$d/peers.txt" --transport build/eth-rlpx
```

## What the run checks

1. The [public EL RPC](https://rpc.orb-devnet-1.ethpandaops.io/) supplies chain ID 708091751, genesis identity and the finalized, safe and latest anchors. The wrapper rechecks the selected height and latest hash after import. It retries a moving tip for up to six rounds. It also checks the finalized slot, height, hash, state root and finalized/non-optimistic flags in the [beacon payload envelope](https://beacon.orb-devnet-1.ethpandaops.io/eth/v1/beacon/execution_payload_envelopes/7775).
2. [The C++ downloader](../src/sync.cpp) verifies [ETH/69–71](https://github.com/ethereum/network-specs/blob/master/execution/eth.md) status, network, fork ID and genesis. It follows the requested hash backward to a known ancestor and validates the headers in forward order. It checks transaction and withdrawal roots before caching bodies. The [transport](../tools/geth/rlpx/main.go) uses Geth libraries for RLPx authentication, encryption, compression, devp2p Hello and optional discovery. Neither a Geth node nor a state snapshot is needed.
3. The client re-executes from the parent trie. It checks header fields, parent links, signatures or frame authorization, transactions, withdrawals, gas and blob gas, receipt root, bloom, execution requests, block access list and state root. Failed imports cannot become canonical. The public RPC supplies no bodies, receipts, post-state or witnesses to the peer import path.
4. The optional read-only audit walks all canonical entries, verifies the stored headers, bodies, receipt roots, sender counts, access list hashes, root trie objects and fork-choice labels. It reports Keccak-256 of the concatenated 32-byte block hashes in height order, including genesis. This storage check complements execution. It does not traverse every stored trie node.
5. An independent per-height RPC check matched genesis and every imported block hash, parent link, state root, gas total and transaction count through 7,424. It reused a finalized RPC capture through 7,259 and queried each subsequent block by number. The [signed frame test](../tests/bogota_tracing.py) separately covers EIP-8141.

## Repeat the comparison

Run the live integration test with temporary storage. It covers missing ancestors, safe and latest labels, call simulation, gas estimation, receipts, building and resubmitting a V6/V5 payload, bad input, restart, offline recovery and detection of corrupted cache or receipts.

```sh
python3 tests/sync.py build/eth-cpp --genesis .cache/orbit-node/genesis.json \
    --peers .cache/orbit-node/peers.txt --transport build/eth-rlpx
build/eth-cpp audit .cache/orbit-node/chain.sqlite .cache/orbit-node/genesis.json
```

For an offline replay of the recorded prefix, use a complete block cache from the same branch. Start with two empty output databases. The second build selects the experimental C++ evmone path. The two VMs share the C++ header, trie, storage and commitment code.

```sh
cmake -S . -B build-native -DBOGOTA=OFF -DCMAKE_BUILD_TYPE=Release
cmake --build build-native -j 6
d=.cache/orbit-node
for b in build build-native
do
    "$b/eth-cpp" sync --genesis "$d/genesis.json" --cache "$d/blocks" \
        --db "$d/$b-replay.sqlite" --jobs 6 --height 7424 \
        --hash 0x03289134c925b735fc48e59a326d897c0374f60fa485a87e2891d8146a074768 \
        > "$b.rows" || exit 1
done
python3 tools/compare_orbit.py docs/orbit-run.json build.rows build-native.rows
# Optional public RPC comparison, reusing finalized captures from tools/orbit.py.
python3 tools/compare_orbit.py docs/orbit-run.json build.rows build-native.rows \
    --check-rpc --rpc-cache .cache/orbit
```

The two import logs matched at every height from 1 through 7,424. The SHA-256 digest of the matching rows was `1eae572b9097f4490f12d47d0581d173f713a042c8e047829d9f9b0f64286bd8`. Each line uses a single space between fields and a final LF. The database report separately commits to the sequence of binary block hashes.

A separate x86-64 Linux dev VM started with a fresh database and an empty block cache. A development build preceding `5886ce0` fetched the chain with three outbound connections over ETH/71. The peer import and database audit covered 7,409 descendants at 16:08:07 UTC, including 2,242,445 transactions and 136,423,166,675 gas. All 7,409 rows matched both local paths. The [Linux report](conformance.json) stores its binary digest, independent database audit and import digest.

## Fork coverage and limits

The [Orbit configuration](https://notes.ethereum.org/@ethpandaops/orb-devnet-1) activates Bogota at genesis. The implementation targets the [Hegotá devnet 1 rules](https://notes.ethereum.org/@ethpandaops/hegota-devnet-1) and [execution tests v1.0.0](https://github.com/ethereum/execution-specs/releases/tag/tests-hegota-devnet%40v1.0.0). Use the `fixtures_hegota-devnet.tar.gz` asset, SHA-256 `f463fc01d9b76d38de35dab0b23e88bbe6d153947b07b301d1d036c98207aadf`. The runner checks counts and fails on skipped tests.

```sh
python3 tools/eest.py build/eth-cpp path/to/hegota/fixtures --hegota --jobs 12
python3 tools/eest.py build/eth-cpp path/to/v21/fixtures --jobs 10
```

| Linux x86-64 suite | Hegotá v1.0.0 | v21.0.3 |
| --- | ---: | ---: |
| Transaction | 960 | 750 |
| Sync | 27 | 18 |
| Engine reorg | 512 | 416 |
| State | 135,241 | 83,559 |
| Engine | 132,679 | 83,694 |
| Engine X | 132,679 | 83,694 |
| Blockchain | 166,861 | 104,901 |
| **Passed** | **568,959** | **357,032** |

Both releases completed with zero failures and zero skips. Their coverage overlaps. [Engine X](conformance.md#execution-specifications) replays the payload graphs with shared genesis allocations and separate state overlays. The fixture peer uses supplied blocks. The live test exercises actual network retrieval.

The Bogota build embeds [Ethrex LEVM](https://github.com/lambdaclass/ethrex/tree/4ee3793b10c305a519d10958c0822286b0fba4cd) through a [synchronous interface](../bogota/src/lib.rs). It reads the C++ parent state and returns changes for independent trie application. This covers frame transactions, protocol verifiers, post-quantum verification, system requests and the fork's EVM changes. The C++ client indexes type-6 transactions by their proof-aware identifier, exposes per-frame receipt data and uses LEVM for admission checks, calls and estimates. The comparison with eth-rattle used revision `b4d95b1b028085e20501f8908f556bcd1f804ec1`, especially its frame handling, call journal, execution tests and `crates/p2p/src/eth.rs`.

The standalone C++ path includes the Orbit registration queues, ECRECOVER account checks, SENDALL, VOUCH and delegation handling. Blocks 10, 201, 2,390 and 3,122 exposed differences during development. The standalone path lacks complete frame and verifier execution. Serving Orbit requires the Bogota build and an explicit `--orbit`.

The client depends on external fork choice. It does not independently verify beacon consensus, finality proofs or blob availability. The recorded replay uses full sync with up to three outbound connections. The [peer service](peers.md) also supports ETH/69–71, transaction gossip and a separate Snap bootstrap mode. The proposal builder can trim a stale pool prefix. Production pruning, complete JSON-RPC compatibility and wider network testing remain open. Keep funded validators disconnected.
