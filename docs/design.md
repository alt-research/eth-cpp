# Design and implementation boundaries

## How a block becomes canonical

1. [block.cpp](../src/block.cpp) decodes header and body RLP or reconstructs the header from an Engine payload. It selects the revision and blob schedule, checks the parent, timestamp, gas, base fee and fork-specific fields.
2. [execute.cpp](../src/execute.cpp) reconstructs the signing preimage of each transaction and recovers senders with libsecp256k1. It checks ordered transaction and withdrawal commitments, versioned hashes when supplied, and the available gas budgets.
3. Block-start system calls, transaction transitions, finalization and request handling use the pinned evmone state library. Transactions execute in order. Each successful transition produces an overlay for later transactions. The block pipeline checks gas, receipt root, bloom, state root, requests and the Amsterdam block access list commitment as applicable.
4. [database.cpp](../src/database.cpp) persists only a validated block's new objects, encoded block, header, receipts, verified transaction senders and available access list in a SQLite WAL transaction. Validation alone leaves the head unchanged. An unknown parent yields `SYNCING`. A server configured with peers can recover missing ancestry after a fork-choice update. Other configurations require the caller to provide missing blocks.
5. Fork choice walks back to a canonical ancestor, checks branch membership of the supplied checkpoints and rejects forks that would replace the current finalized checkpoint. It updates canonical heights, transaction locations and latest, safe and finalized labels atomically. A stale head below finality on the existing branch cannot start a build. A valid update on the same branch can move the finalized label back. Detached transactions are considered for reinsertion into the local pool. A transaction index lookup rechecks canonical membership.

The persistent node requires a post-Merge genesis. Its configuration fingerprint prevents reopening the database under an accidentally changed genesis. The database retains historical and side-branch data and grows without pruning. State access is serialized. Receipt waits release the lock. The [transaction pool](../src/blobs.cpp) persists up to 4,096 entries subject to a byte limit. It accepts bounded future nonces, checks replacement fees and selects transactions in sender nonce order. It verifies blob wrappers using c-kzg, gossips transactions to connected peers and retains a bounded set of recent sidecars. Proposals are synchronous. Only the most recent eight proposals remain available.

The optional [Bogota backend](../src/bogota.cpp) replaces the evmone transition for the Hegotá devnet 1 fork. Its pinned Rust VM supplies state changes, execution requests, gas, receipts, the access list and senders. The C++ code computes trie roots, validates commitments and controls persistence. A failed parent read or VM infrastructure error is a local failure. It must never mark a valid block invalid.

[Peer retrieval](../src/sync.cpp) starts from an explicit target or an authenticated fork-choice request. Only a complete, validated branch may change the local head. The background worker takes the node lock for individual database operations and block imports. Network waits run outside the lock. A superseding fork choice cancels activation of the earlier request. See [Orbit](orbit.md) for usage and the trust model.

## State and replay

[world.cpp](../src/world.cpp) adapts account, code and storage reads to an immutable root plus a block-local write set. A failed storage lookup in a nonthrowing EVM callback is recorded and rethrown at the next transition boundary. Missing proof data never counts as a valid absence. The first missing object makes the replay unchecked.

[trie.cpp](../src/trie.cpp) sorts edits by nibble path, partitions at modified branches and preserves opaque siblings. It checks the fixed encoding before indexing a full branch directly. Deletion can require an extra sibling to collapse a branch. A proof sufficient to read one key may therefore be insufficient to compute the next root. The persistent store rehashes objects loaded from disk. Witness stores index the supplied bytes by their computed Keccak hashes. A freshly generated witness includes the trie reads during final root calculation.

[interpreter.cpp](../src/interpreter.cpp) gives each execution thread a 256-entry cache for evmone's padded code and jump destination map. Each of 64 sets keeps four entries in recency order. Length and two bytes pick the set. A hit requires equality across the full bytecode. Shared ownership keeps a caller's analysis alive through nested calls that evict it. Creation and code outside 64–32,768 bytes use the ordinary interpreter path. A full cache can hold 8 MiB of raw code per thread plus jump bitmaps, padding and bookkeeping. Active calls can retain evicted entries. The cache holds no state, gas or execution results. Recheck the revision independence of the analysis when upgrading evmone.

The state overlay skips a write only when an existing account has the same nonce and balance, no code change and no storage edits. Earlier changes remain dirty. New accounts and explicit code deletions are handled separately. Transactions, receipts and withdrawals use the RLP ordering of integer indices to build a fresh trie. Each finished subtree becomes a short inline node or a hash. This avoids sorting or retaining the intermediate nodes. Starting at 64 receipts and three jobs, one worker hashes receipts concurrently with the rest of finalization.

Persistent execution starts with the parent and follows parent hashes only when `BLOCKHASH` needs more history. The database caches up to 512 verified headers by hash. Canonical heights and fork choice labels always come from the current database view. A witness contains a contiguous range from the oldest requested header through the parent. Stateless replay has no database fallback for missing ancestors.

The client reuses simdjson parsers, decodes hex with SSSE3 or ARM NEON when compiled for those targets, and has a scalar fallback. Ordered replay uses a one-item queue between witness preparation and execution. Parallel sender recovery and disjoint storage trie updates stay within a block. With at least 48 transactions and three execution jobs, ordered imports can recover signatures while the caller computes commitments and executes earlier transactions. Each group of eight has one writer and a promise that publishes the decoded transactions or the failure. Workers join on every exit. Builders and Engine inputs with a supplied blob hash list retain the full recovery barrier. Independent batch workers claim larger files first. The result buffer retains the caller's file order. These paths never share mutable account state between blocks.

## RPC scope

The Engine port accepts authenticated JSON-RPC POST requests at `/`, with a 32 MiB request limit and batches of up to 32 calls. Both HTTP listeners bind to IPv4 loopback. Optional `--rpc-port PORT` serves `eth_`, `net_`, `web3_`, `txpool_`, `admin_nodeInfo` and selected raw export calls without a JWT. It enforces an 8 MiB body limit, checks Host and Content-Type and rejects requests with Origin. The `testing_` methods run only in the in-memory fixture driver.

The [peer service](../src/peers.cpp) supports `--gossip --peers FILE --transport build/eth-rlpx` for persistent outbound ETH/69 sessions. Supply one enode per line. Add `--p2p-port 0` for an ephemeral loopback listener and read `admin_nodeInfo.enode` to dial it. A listener can also run by itself with `--transport`. Use `--orbit` for the Orbit configuration. Peer status checks network, genesis and fork IDs against the configured schedule. The client bounds concurrent sessions and packet sizes. Its inbound identity is ephemeral.

The table lists the main methods. See [tested subsets](conformance.md) for coverage.

| Area | Implemented entry points |
| --- | --- |
| Engine | `exchangeCapabilities`, `getClientVersionV1`, `getBlobsV1–V4`, `newPayloadV1–V5`, `forkchoiceUpdatedV1–V4`, `getPayloadV1–V6`, `getPayloadBodiesByHashV1–V2`, `getPayloadBodiesByRangeV1–V2` with the `engine_` prefix |
| Chain | `web3_clientVersion`, `net_version`, `net_peerCount`, `net_listening`, `eth_chainId`, `eth_blockNumber`, `eth_syncing`, `eth_getBlockByNumber`, `eth_getBlockByHash` |
| State | `eth_getBalance`, `eth_getCode`, `eth_getStorageAt`, `eth_getTransactionCount`, `eth_getProof`, `eth_call`, `eth_estimateGas`, `eth_createAccessList`, `eth_simulateV1` |
| Transactions | `eth_sendRawTransaction`, `eth_sendRawTransactionSync`, `eth_getTransactionByHash`, `eth_getTransactionReceipt`, `eth_getBlockReceipts`, `eth_getLogs`, raw and indexed transaction queries |
| Fees and pool | `eth_feeHistory`, `eth_gasPrice`, `eth_maxPriorityFeePerGas`, `eth_blobBaseFee`, `txpool_status`, `txpool_content`, `txpool_contentFrom`, `eth_pendingTransactions` |
| Tracing | `debug_traceCall`, `debug_traceTransaction`, block tracing by hash or number |
| Export | `debug_getRawBlock`, `debug_getRawHeader`, `debug_getRawReceipts`, `debug_executionWitness` |

Versions are selected by fork. Method availability does not imply complete wire compatibility or support for every optional field. Queries support latest, earliest, safe and finalized, explicit heights and selected block-hash objects. Calls and estimates use a disposable overlay with a 50 million gas ceiling. They accept ordinary transfers, contract creation and calls with legacy or dynamic fees and access lists. Estimation uses repeated execution and binary search. Logs are bounded to 2,048 blocks and 10,000 results. Proofs are limited to 1,024 slots. Body queries accept up to 32 items.

Synchronous transaction submission waits for a canonical receipt. The default timeout is two seconds, with a ten-second maximum. A nonce gap returns code 6 and the expected nonce before insertion. An expired wait returns code 4 and the submitted hash. Only one such waiter per listener can hold a worker. Trace and multi-block simulation support excludes Bogota. Regular calls and estimates use the configured VM.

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

The replay presets use pinned post-Merge mainnet, Sepolia and Hoodi schedules through Amsterdam. Historical fixtures provide earlier fork contexts. The project does not verify Ethash seals, reconstruct mainnet from its original genesis or establish consensus finality independently. The Bogota path targets pinned devnet rules. Fixed-width header and transaction fields follow the embedded state library's limits. Further work includes Snap sync, durable pruning, wider gossip interoperability, complete RPC semantics and independent live consensus-client testing.
