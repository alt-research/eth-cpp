# Engine X sync over loopback ETH

[The WireX adapter](../tools/wirex.py) tests the running C++ network downloader with original Engine X sync targets. The default selection includes **every graph with multiple announced targets** in [v21.0.3](https://github.com/ethereum/execution-specs/releases/tag/tests%40v21.0.3) and [Hegotá devnet 1](https://github.com/ethereum/execution-specs/releases/tag/tests-hegota-devnet%40v1.0.0). A smaller set of single-target controls covers header rejection, fork transitions and longer BPO chains. The results count paths. They exclude fixtures without `syncPayloads` and most single-target fixtures.

## Reproduce

Use each release’s extracted `fixtures/blockchain_tests_engine_x` directory with its original `pre_alloc` groups. Use a clean Geth checkout at [the pinned revision](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5) with locally cached Go dependencies. The adapter builds both temporary Go executables against that checkout, disables module downloads and opens one loopback connection per path. Use `--jobs N` for up to 16 isolated paths at a time. The default is one.

```sh
python3 tools/wirex.py build/eth-cpp "$V21/fixtures/blockchain_tests_engine_x" \
  --geth .cache/refs/go-ethereum >wirex-v21.jsonl
python3 tools/wirex.py build/eth-cpp "$HEGOTA/fixtures/blockchain_tests_engine_x" \
  --geth .cache/refs/go-ethereum >wirex-hegota.jsonl
```

For a build configured with `BOGOTA=OFF`, set `ETHCPP_NATIVE_BOGOTA=1` for the Hegotá command to use the experimental native execution path. The Hegotá release uses `newPayloadV5` at Bogota in these fixtures. The adapter enables the existing `--legacy-engine` only for those 22 targets. The other 69 run under the standard Engine rules. The default commands use the fixture Engine versions. The [Bogota sweep](#bogota-eip-suites) also offers an explicit V6 adaptation.

Each command emits a JSON object per target in fixture order followed by a summary. **Both releases currently return exit code 1** because three headers are rejected before their bodies are requested. Inspect `missingBodies` for the block hashes. Unexpected Engine results, missing raw blocks and invalid fixture reconstructions fail immediately.

## What runs

The [upstream path resolver](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/cli/pytest_commands/plugins/consume/simulators/wirex/sync_targets.py) selects an authored leaf by the target’s parent hash. The adapter follows parent hashes to the allocation group’s genesis. It rejects duplicate hashes, cycles and missing parents. A sibling’s invalidity cannot determine this path’s expected outcome.

The [Go fixture peer](../tools/geth/wirex/main.go) reconstructs the header and body from the original payload bytes using Geth RLP, trie and header libraries. It checks each declared block hash, following the [WireX reconstruction rules](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/devp2p/chain.py). It also compares raw block RLP with Geth’s Engine converter for envelopes the pinned converter supports. The 18 Hegotá block occurrences carrying type 6 transactions use the original typed bytes for the transaction trie and body. Geth’s converter lacks this envelope type. The peer uses Geth’s RLPx server and ETH packet codecs with a fixture-specific responder. Geth does not execute this chain.

Each target starts a fresh C++ `serve --sync full` database. The harness checks the genesis hash and state root, then submits only the target via the fixture’s Engine versions. The node must return `SYNCING`, fetch the authored ancestors through ETH/71 or ETH/72, and validate them. On resubmission, both `newPayload` and fork choice must return the expected verdict and exact `latestValidHash`. An invalid path must leave the canonical head at genesis. The adapter checks the RLP of every stored block against the peer, the original block access list where present, and the absence of rejected descendants.

## Default results on both local builds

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

## Bogota EIP suites

`--bogota` runs every sync target in the six Bogota EIP directories
in Hegotá devnet 1. This selection includes 36 targets across the
Amsterdam transition. It overlaps the default selection and excludes
other forks’ suites. The two commands below exercise the same paths.

```sh
python3 tools/wirex.py build/eth-cpp "$HEGOTA/fixtures/blockchain_tests_engine_x" \
  --bogota --jobs 3 >bogota-v5.jsonl
python3 tools/wirex.py build/eth-cpp "$HEGOTA/fixtures/blockchain_tests_engine_x" \
  --bogota --v6 --jobs 3 >bogota-v6.jsonl
```

The first command uses the authored V5 targets with the legacy Engine
setting. The second adapts only the final empty target to
[`newPayloadV6` and `forkchoiceUpdatedV5`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/bogota.md).
It supplies null custody columns and an inclusion list containing
`0xc0`, an RLP list that cannot decode as a transaction. This exercises
the rule for ignoring malformed entries. The block commitments stay
unchanged. The adapter checks for a null inclusion result during sync,
then true for valid targets or null for invalid targets. It queries
fork choice before and after resubmission. [Separate controls](../tests/inclusion.py)
cover omitted valid transactions and false inclusion results.

Each path has its own temporary database. For allocation groups over
1 MiB, a stopped node supplies the genesis database. The adapter
checkpoints the WAL and checks SQLite integrity before copying it.
Every replica must still return the expected genesis hash and state root.

Both macOS builds at [4f74fd3](https://github.com/alt-research/eth-cpp/commit/4f74fd3efa7413bd586ced08ceb6559fa04e4e41)
agreed on all 6,404 targets from 6,396 graphs in both modes.
All verdicts and latest valid hashes matched. The two runs per build
differed only in the recorded Engine mode.

| EIP | Valid | Invalid | Paths meeting WireX coverage |
| --- | ---: | ---: | ---: |
| 4758 | 67 | 1 | 68 / 68 |
| 7851 | 1,157 | 112 | 1,269 / 1,269 |
| 8141 | 2,099 | 707 | 2,804 / 2,806 |
| 8151 | 1,676 | 3 | 1,679 / 1,679 |
| 8483 | 187 | 5 | 192 / 192 |
| 8565 | 389 | 1 | 390 / 390 |
| Total | 5,575 | 829 | 6,402 / 6,404 |

In each run the Geth peer reconstructed 13,003 block occurrences,
including 4,181 with frame transactions. It served 6,599 headers and
6,597 bodies over ETH/72. All 11,345 stored raw blocks matched.

**Both commands exit 1** for two body coverage failures. In the
`above_limit` variants of `test_frame_and_blob_txs_against_the_block_blob_limit`,
either transaction type can come last. Both headers advertise 22 blobs
(2,883,584 blob gas) against a maximum of 21. The client rejects the
header before fetching its body. WireX requires the body for the
fixture’s transaction error. The adapter reports both failures.

The SHA-256 digests below cover the complete JSONL output including the
summary, with identical bytes from the two builds.

| Mode | SHA-256 |
| --- | --- |
| V5 | `3d9878cb6fd7272306b18a5e7a3793b9da664532832eda17e152e87c0818a17a` |
| V6 | `a96efdb370e0c11482ea5afbc9f62b6a3b045835fc1a4fb619effa498856a859` |
