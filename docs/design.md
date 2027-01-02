# Design and implementation boundaries

## How a block becomes canonical

1. [block.cpp](../src/block.cpp) decodes header and body RLP or reconstructs the header from an Engine payload. It selects the revision and blob schedule, checks the parent, timestamp, gas, base fee and fork-specific fields.
2. [execute.cpp](../src/execute.cpp) reconstructs the signing preimage of each transaction and recovers senders with libsecp256k1. It checks ordered transaction and withdrawal commitments, versioned hashes when supplied, and the available gas budgets.
3. Block-start system calls, transaction transitions, finalization and request handling use the pinned evmone state library. Transactions execute in order. Each successful transition produces an overlay for later transactions. The block pipeline checks gas, receipt root, bloom, state root, requests and the Amsterdam block access list commitment as applicable.
4. [database.cpp](../src/database.cpp) persists only a validated block's new objects, encoded block, header, receipts, verified transaction senders and available access list in a SQLite WAL transaction. Validation alone leaves the head unchanged. An unknown parent yields `SYNCING`. A server configured with peers can recover missing ancestry after a fork-choice update. Other configurations require the caller to provide missing blocks.
5. Fork choice walks back to a canonical ancestor, checks branch membership of the supplied checkpoints and rejects forks that would replace the current finalized checkpoint. It updates canonical heights, transaction locations and latest, safe and finalized labels atomically. A stale head below finality on the existing branch cannot start a build. A valid update on the same branch can move the finalized label back. Detached transactions are considered for reinsertion into the local pool. A transaction index lookup rechecks canonical membership.

The live node supports post-Merge chains and a terminal genesis whose difficulty reaches the configured [Merge threshold](https://eips.ethereum.org/EIPS/eip-3675). It preserves the genesis difficulty and requires proof of stake for every child. The [history importer](era1.md) starts from the original mainnet allocation. Its configuration fingerprint prevents reopening the database under an accidentally changed genesis. The default retains historical and side-branch data. [Manual or automatic pruning](retention.md) is opt-in. State access is serialized. Receipt waits release the lock. The [transaction pool](../src/blobs.cpp) persists up to 4,096 entries subject to a byte limit. It accepts bounded future nonces, checks replacement fees and selects transactions in sender nonce order. It verifies blob wrappers using c-kzg, gossips transactions to connected peers and retains a bounded set of recent sidecars. Proposals are synchronous. Only the most recent eight proposals remain available.

A standalone build has experimental [native frame execution](frames.md). The optional [Bogota backend](../src/bogota.cpp) replaces the evmone transition for the Hegotá devnet 1 fork. Its pinned Rust VM supplies state changes, execution requests, gas, receipts, the access list and senders. The C++ code computes trie roots, validates commitments and controls persistence. A failed parent read or VM infrastructure error is a local failure. It must never mark a valid block invalid.

[Peer retrieval](../src/sync.cpp) starts from an explicit target or an authenticated fork-choice request. Full sync re-executes missing blocks. [Snap bootstrap](peers.md#initial-state-download) authenticates a pivot against the selected header and executes the suffix. The background worker takes the node lock for individual database operations and block imports. Network waits run outside the lock. A superseding fork choice cancels activation of the earlier request. See [Orbit](orbit.md) for usage and the trust model.

## State and replay

An ordinary writable node requests a SQLite WAL checkpoint after 4,096 pages or 16 MiB of page data, whichever comes first. This lets repeated index updates share a checkpoint. Every commit still uses `synchronous=FULL`. Allow space for WAL headers and transactions that cross the threshold. Less frequent checkpoints can increase shutdown and crash recovery time. Orbit and the [history importer](era1.md) retain their separate intervals.

[world.cpp](../src/world.cpp) adapts account, code and storage reads to an immutable root plus a block-local write set. A failed storage lookup in a nonthrowing EVM callback is recorded and rethrown at the next transition boundary. Missing proof data never counts as a valid absence. The first missing object makes the replay unchecked.

[trie.cpp](../src/trie.cpp) sorts edits by nibble path, partitions at modified branches and preserves opaque siblings. It checks the fixed encoding before indexing a full branch directly. Deletion can require an extra sibling to collapse a branch. A proof sufficient to read one key may therefore be insufficient to compute the next root. The persistent store rehashes objects loaded from disk. Witness stores index the supplied bytes by their computed Keccak hashes. A freshly generated witness includes the trie reads during final root calculation.

[interpreter.cpp](../src/interpreter.cpp) gives each execution thread a 256-entry cache for evmone's padded code and jump destination map. Each of 64 sets keeps four entries in recency order. Length and two bytes pick the set. A hit requires equality across the full bytecode. Shared ownership keeps a caller's analysis alive through nested calls that evict it. Creation and code outside 64–32,768 bytes use the ordinary interpreter path. A full cache can hold 8 MiB of raw code per thread plus jump bitmaps, padding and bookkeeping. Active calls can retain evicted entries. The cache holds no state, gas or execution results. Recheck the revision independence of the analysis when upgrading evmone.

The state overlay skips a write only when an existing account has the same nonce and balance, no code change and no storage edits. Earlier changes remain dirty. New accounts and explicit code deletions are handled separately. Transactions, receipts and withdrawals use the RLP ordering of integer indices to build a fresh trie. Each finished subtree becomes a short inline node or a hash. This avoids sorting or retaining the intermediate nodes. Starting at 64 receipts and three jobs, one worker hashes receipts concurrently with the rest of finalization.

Persistent execution starts with the parent and follows parent hashes only when `BLOCKHASH` needs more history. The database caches up to 512 verified headers by hash. Canonical heights and fork choice labels always come from the current database view. A witness contains a contiguous range from the oldest requested header through the parent. Stateless replay has no database fallback for missing ancestors.

The client reuses simdjson parsers, decodes hex with SSSE3 or ARM NEON when compiled for those targets, and has a scalar fallback. Ordered replay uses a one-item queue between witness preparation and execution. Parallel sender recovery and disjoint storage trie updates stay within a block. With at least 48 transactions and three execution jobs, ordered imports can recover signatures while the caller computes commitments and executes earlier transactions. Each group of eight has one writer and a promise that publishes the decoded transactions or the failure. Workers join on every exit. Builders and Engine inputs with a supplied blob hash list retain the full recovery barrier. Independent batch workers claim larger files first. The result buffer retains the caller's file order. These paths never share mutable account state between blocks.

On Linux, each [replay reader](../src/replay.cpp) decoding a file on one
thread can reuse up to 32 MiB of input space plus simdjson padding.
Uncompressed witnesses from 1 to 32 MiB grow this buffer to the next
power of two as needed. Smaller files use a separate allocation. A
larger plain file releases the reusable buffer before allocating its own.
Each read checks the byte count and clears the padding at the new end.
Decoded blocks and trie entries own their bytes, so the reader can
prepare the next witness while execution proceeds. Batch workers have
separate buffers. Gzip inputs use the existing decompression path.

## RPC scope

The Engine port accepts authenticated JSON-RPC POST requests at `/`, with a 32 MiB request limit and batches of up to 32 calls. Both HTTP listeners bind to IPv4 loopback. Optional `--rpc-port PORT` serves `eth_`, `net_`, `web3_`, `txpool_`, `admin_nodeInfo` and selected raw export calls without a JWT. It enforces an 8 MiB body limit, checks Host and Content-Type and rejects requests with Origin. The `testing_` methods can change fork choice. They require either the fixture driver or the explicit `--testing` flag on a disposable node. Any local application with access to a testing listener can call them.

The [peer service](../src/peers.cpp) negotiates ETH/69–72 and Snap/1–2. The application listener also offers HTTP filters, WebSockets, Prometheus metrics and limited diagnostics. See [peer sync and retention](peers.md) and [local RPC](rpc.md) for flags, trust boundaries and reproduction.

To stop `serve`, send SIGINT or SIGTERM. The Engine and public listeners
stop accepting connections. The same signals stop the read-only archive
listener. Stopping a peer worker interrupts its local transport socket,
including a handshake waiting for Status. The worker still closes the
descriptor and reaps the helper. The server drains its HTTP queues, joins
background workers and closes the database before returning success. An
active operation or a network timeout can delay shutdown.

An interrupted `eth_sendRawTransactionSync` wait returns RPC error `-32000`
with the submitted hash in `data`. Check that hash after restart. The
cancellation ends the wait and leaves the accepted transaction in the
pool unless it has already been processed or evicted.

The table lists the main methods. See [tested subsets](conformance.md) for coverage.

| Area | Implemented entry points |
| --- | --- |
| Engine | `exchangeCapabilities`, `getClientVersionV1`, `getBlobsV1–V4`, `newPayloadV1–V6`, `forkchoiceUpdatedV1–V5`, [`forkchoiceUpdatedWithWitnessV1–V4`](stateless.md#building-a-payload-with-a-witness), `getInclusionListV1`, `newPayloadWithWitnessV1–V6`, [`executeStatelessPayloadV1–V5`](stateless.md), `getPayloadV1–V6`, `getPayloadBodiesByHashV1–V2`, `getPayloadBodiesByRangeV1–V2` with the `engine_` prefix |
| Chain | `web3_clientVersion`, `net_version`, `net_peerCount`, `net_listening`, `eth_chainId`, `eth_blockNumber`, `eth_syncing`, `eth_getBlockByNumber`, `eth_getBlockByHash` |
| State | `eth_getBalance`, `eth_getCode`, `eth_getStorageAt`, `eth_getTransactionCount`, `eth_getProof`, `eth_call`, `eth_estimateGas`, `eth_createAccessList`, `eth_simulateV1` |
| Transactions | `eth_sendRawTransaction`, `eth_sendRawTransactionSync`, `eth_getTransactionByHash`, `eth_getTransactionReceipt`, `eth_getBlockReceipts`, `eth_getLogs`, raw and indexed transaction queries |
| Fees and pool | `eth_feeHistory`, `eth_gasPrice`, `eth_maxPriorityFeePerGas`, `eth_blobBaseFee`, `txpool_status`, `txpool_content`, `txpool_contentFrom`, `txpool_inspect`, `eth_pendingTransactions` |
| Tracing | `debug_traceCall`, `debug_traceTransaction`, block tracing by hash or number |
| Export | `debug_getRawBlock`, `debug_getRawHeader`, `debug_getRawReceipts`, `debug_executionWitness`, `debug_executionWitnessByBlockHash`, `eth_getBlockAccessList`, `debug_getRawBlockAccessList`, `debug_getBadBlocks` |

Versions are selected by fork. Method availability does not imply complete wire compatibility or support for every optional field. Queries support latest, earliest, safe and finalized, explicit heights and selected block-hash objects. Calls and estimates use a disposable overlay with a default 50 million gas ceiling. See [trace and simulation limits](tracing.md) for per-fork behavior and configurable caps. They accept ordinary transfers, contract creation and calls with legacy or dynamic fees and access lists. Estimation uses repeated execution and binary search. Logs are bounded to 2,048 blocks and 10,000 results. Proofs are limited to 1,024 slots. Body queries accept up to 32 items.

`eth_sendRawTransactionSync` waits for a canonical receipt. Both listeners use a two-second default and a ten-second maximum. Operators can set these independently with `serve --rpc-txsync-default-ms 2000 --rpc-txsync-max-ms 10000`. Both accept decimal milliseconds from 1 to 4294967295 and the default must fit within the maximum. In line with [draft EIP-7966](https://eips.ethereum.org/EIPS/eip-7966), omitted, invalid and above-maximum request timeouts use the configured default. A nonce gap returns code 6 and the expected nonce before insertion. An expired wait returns code 4 and the submitted hash. Only one such waiter per listener can hold a worker.

Both raw transaction methods require a `0x` prefix and two hex digits
per byte. Malformed hex returns `-32602` before pool admission. The
[receipt tests](../tests/engine.py) check that removing the prefix from
a valid signed transaction leaves both pool queues empty.

For a Bogota frame with a future nonce, the synchronous method checks
the frame and protocol proofs before returning code 6. The error's
`data` holds the sender's current canonical nonce as a hex quantity.
The frame stays out of the pool. A bad proof keeps its original rejection
even when it shares the valid frame's transaction ID. The [signed-frame
tests](../tests/frame.py) exercise both paths and retry after the earlier
transaction is mined.

Trace and multi-block simulation support excludes Bogota. Regular calls and estimates use the configured VM.

The transaction location index now stores the 32-byte canonical owner followed by a big-endian 32-bit position. Old 32-byte entries fall back to an in-block search. Take a backup before upgrading if you might need to roll back. The optional per-block sender index costs 20 bytes per transaction plus database overhead. Historical queries trust this local metadata just as they trust the stored receipts. A missing index on older blocks falls back to sender recovery and an incorrect length is rejected. Import, proposal building, replay and witness export still verify signatures. For single receipt queries the decoder counts earlier logs and retains the prior cumulative gas value. Log queries test the block and receipt blooms before decoding candidate events, then check exact addresses and ordered topics. A bloom hit alone cannot produce a result.

## Reference map

The [performance notes](performance.md) link the implementations that informed the hot paths. Paths refer to checkouts in [references.lock](../references.lock). These were used for design comparisons, protocol details and test formats. The native build links the [CMake dependencies](../cmake/Dependencies.cmake) and [c-kzg](../cmake/Kzg.cmake). The Bogota build additionally links the Rust LEVM bridge. The Go RLPx transport runs separately.

| Source | Files and reason for checking |
| --- | --- |
| Ethereum execution-specs, execution-apis, EIPs | `src/ethereum/forks/amsterdam/fork.py`, `src/engine/{paris,shanghai,cancun,prague,osaka,amsterdam}.md`, EIP-155, 2718, 4788, 4844, 7685, 7928. Block processing order, fork choice results and header commitments. |
| eth-rattle | `crates/chain/src/execute.rs`, `bin/stateless/src/main.rs`, `tests/conformance/src/{payloads,reorg,transaction}.rs`, `docs/{EIPS,TESTS,NETWORKS}.md`. Witness format, alternative scenario outcomes, manifest and comparison runner. |
| Geth | `core/{stateless,state_processor}.go`, `core/stateless/encoding.go`, `params/chainspecs`, `trie/proof.go`. Header order, fork times and independent execution and proof checks. |
| Reth, Erigon | `crates/engine/tree/src/tree/forkchoice.rs` and `execution/stagedsync/stage_execute.go`. Separation between validation, worker scheduling and canonical selection. |
| Silkworm, evmone | `silkworm/core/execution/processor.cpp`, `lib/evmone`, `test/state`. Native EVM integration, call context lifetime, receipt and transition boundaries. The evmone state library is an upstream tooling component and its revision is pinned. |
| Besu, Nethermind | `ethereum/core/.../mainnet/BlockProcessor.java`, `src/Nethermind/Nethermind.Consensus/Processing/BlockProcessor.cs`. Transaction and block receipt handling. |
| Ethrex, Nimbus, EthereumJS, ETH2030 | `docs/l1/architecture/block_execution.md`, `execution_chain/beacon/api_handler/api_newpayload.nim`, `packages/vm/src/runBlock.ts`, `docs/{DESIGN,EIP_SPEC_IMPL}.md`. Payload version checks, block order, access lists and development-fork scope. |
| Historical implementations | Aleth `libethereum/Block.cpp`, OpenEthereum `crates/ethcore/blockchain/src/blockchain.rs`, EthereumJ `BlockchainImpl.java`, py-evm `eth/vm/base.py` and Trinity `trinity/sync/full/chain.py` provide historical context. |
| Verification and networking | Ethereum tests, execution-spec-tests, Hive, benchmarkoor and its test corpus, devp2p, consensus-specs and the Yellow Paper. The secure-trie regression vector comes from `TrieTests/trietest_secureTrie.json`. The live peer tests cover Orbit and loopback interactions. Full Hive interoperability runs remain outstanding. |

## Scope still open

The replay presets use pinned post-Merge mainnet, Sepolia and Hoodi schedules through Amsterdam. Historical fixtures provide earlier fork contexts. The history importer checks Ethash seals and ommers. The client relies on an external consensus layer for finality. The Bogota path targets pinned devnet rules. Fixed-width header and transaction fields follow the embedded state library's limits. Open work includes public-network discovery and Snap interoperability, mainnet-scale state rotation, complete RPC semantics and independent live consensus-client testing.
