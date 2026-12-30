# Engine X sync over loopback ETH

[The WireX adapter](../tools/wirex.py) tests the running C++ network downloader with original Engine X sync targets. It includes **every graph with multiple announced targets** in [v21.0.3](https://github.com/ethereum/execution-specs/releases/tag/tests%40v21.0.3) and [Hegotá devnet 1](https://github.com/ethereum/execution-specs/releases/tag/tests-hegota-devnet%40v1.0.0). A smaller set of single-target controls covers header rejection, fork transitions and longer BPO chains. The results count paths. They exclude fixtures without `syncPayloads` and most single-target fixtures.

## Reproduce

Use each release’s extracted `fixtures/blockchain_tests_engine_x` directory with its original `pre_alloc` groups. Use a clean Geth checkout at [the pinned revision](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5) with locally cached Go dependencies. The adapter builds both temporary Go executables against that checkout, disables module downloads and runs one connection at a time on loopback.

```sh
python3 tools/wirex.py build/eth-cpp "$V21/fixtures/blockchain_tests_engine_x" \
  --geth .cache/refs/go-ethereum >wirex-v21.jsonl
python3 tools/wirex.py build/eth-cpp "$HEGOTA/fixtures/blockchain_tests_engine_x" \
  --geth .cache/refs/go-ethereum >wirex-hegota.jsonl
```

For a build configured with `BOGOTA=OFF`, set `ETHCPP_NATIVE_BOGOTA=1` for the Hegotá command to use the experimental native execution path. The Hegotá release uses `newPayloadV5` at Bogota in these fixtures. The adapter enables the existing `--legacy-engine` only for those 22 targets. The other 69 run under the standard Engine rules. This suite does not test Bogota V6 inclusion lists.

Each command emits a JSON object per target followed by a summary. **Both releases currently return exit code 1** because three headers are rejected before their bodies are requested. Inspect `missingBodies` for the block hashes. Unexpected Engine results, missing raw blocks and invalid fixture reconstructions fail immediately.

## What runs

The [upstream path resolver](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/cli/pytest_commands/plugins/consume/simulators/wirex/sync_targets.py) selects an authored leaf by the target’s parent hash. The adapter follows parent hashes to the allocation group’s genesis. It rejects duplicate hashes, cycles and missing parents. A sibling’s invalidity cannot determine this path’s expected outcome.

The [Go fixture peer](../tools/geth/wirex/main.go) reconstructs the header and body from the original payload bytes using Geth RLP, trie and header libraries. It checks each declared block hash, following the [WireX reconstruction rules](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/devp2p/chain.py). It also compares raw block RLP with Geth’s Engine converter for envelopes the pinned converter supports. The 18 Hegotá block occurrences carrying type 6 transactions use the original typed bytes for the transaction trie and body. Geth’s converter lacks this envelope type. The peer uses Geth’s RLPx server and ETH packet codecs with a fixture-specific responder. Geth does not execute this chain.

Each target starts a fresh C++ `serve --sync full` database. The harness checks the genesis hash and state root, then submits only the target via the fixture’s Engine versions. The node must return `SYNCING`, fetch the authored ancestors through ETH/71 or ETH/72, and validate them. On resubmission, both `newPayload` and fork choice must return the expected verdict and exact `latestValidHash`. An invalid path must leave the canonical head at genesis. The adapter checks the RLP of every stored block against the peer, the original block access list where present, and the absence of rejected descendants.

## Results on both local builds

| Per build | v21.0.3 | Hegotá devnet 1 |
| --- | ---: | ---: |
| Graphs with multiple targets | 27 | 36 |
| Announcements in those graphs | 59 | 78 |
| Additional single-target controls | 10 | 13 |
| Correct valid / invalid verdicts | 28 / 41 | 32 / 59 |
| Correct verdict and latest valid hash | 69/69 | 91/91 |
| Headers / bodies served | 131 / 124 | 161 / 152 |
| Stored raw blocks matched | 118/118 | 134/134 |
| Paths meeting WireX coverage | 66/69 | 88/91 |

These counts include repeated ancestors. The releases share 45 target hashes, yielding 115 distinct targets across the two runs. The C++ native and LEVM-enabled builds each ran the same set.

The [upstream coverage rule](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/cli/pytest_commands/plugins/consume/simulators/simulator_logic/test_via_wirex.py#L177-L213) requires ancestor headers and any bodies containing transactions or withdrawals. Its only header-only invalidity is `INCORRECT_EXCESS_BLOB_GAS`. Three Prague-to-Osaka siblings in `max_blobs_per_tx_fork_transition[blob_count_10]` instead declare `TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED`. Each header commits to 1,310,720 blob gas against a nine-blob block limit of 1,179,648. The [C++ header validator](../src/block.cpp) and [Geth EIP-4844 validator](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/consensus/misc/eip4844/eip4844.go#L107-L116) can reject this directly. The node returns the correct `INVALID` verdict and parent hash without downloading those bodies. The adapter preserves all three coverage failures.
