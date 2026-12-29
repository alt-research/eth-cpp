# Design and implementation boundaries

## How a block becomes canonical

1. [block.cpp](../src/block.cpp) decodes header and body RLP or reconstructs the header from an Engine payload. It selects the revision and blob schedule, checks the parent, timestamp, gas, base fee and fork-specific fields.
2. [execute.cpp](../src/execute.cpp) reconstructs the signing preimage of each transaction and recovers senders with libsecp256k1. It checks ordered transaction and withdrawal commitments, versioned hashes when supplied, and the available gas budgets.
3. Block-start system calls, transaction transitions, finalization and request handling use the pinned evmone state library. Transactions execute in order. Each successful transition produces an overlay for later transactions. The block pipeline checks gas, receipt root, bloom, state root, requests and the Amsterdam block access list commitment as applicable.
4. [database.cpp](../src/database.cpp) persists only a validated block's new objects, encoded block, header, receipts and available access list in a SQLite WAL transaction. Validation alone leaves the head unchanged. An unknown parent yields `SYNCING`. The caller must supply the missing blocks and retry.
5. Fork choice walks back to a canonical ancestor, checks branch membership of the supplied checkpoints and rejects forks that would replace the current finalized checkpoint. It updates canonical heights, transaction locations and latest, safe and finalized labels atomically. A stale head below finality on the existing branch cannot start a build. A valid update on the same branch can move the finalized label back. Detached transactions are considered for reinsertion into the local pool. A transaction index lookup rechecks canonical membership.

The persistent node requires a post-Merge genesis. Its configuration fingerprint prevents reopening the database under an accidentally changed genesis. The database retains historical and side-branch data and grows without pruning. RPC execution is serialized. The in-memory FIFO pool accepts signed, currently executable non-blob transactions and has no gossip, fee market or persistent queue. Proposals are synchronous. Only the most recent eight proposals remain available.

## State and replay

[world.cpp](../src/world.cpp) adapts account, code and storage reads to an immutable root plus a block-local write set. A failed storage lookup in a nonthrowing EVM callback is recorded and rethrown at the next transition boundary. Missing proof data never counts as a valid absence. The first missing object makes the replay unchecked.

[trie.cpp](../src/trie.cpp) sorts edits by nibble path, partitions at modified branches and preserves opaque siblings. It checks the fixed encoding before indexing a full branch directly. Deletion can require an extra sibling to collapse a branch. A proof sufficient to read one key may therefore be insufficient to compute the next root. The persistent store rehashes objects loaded from disk. Witness stores index the supplied bytes by their computed Keccak hashes. A freshly generated witness includes the trie reads during final root calculation.

The client reuses simdjson parsers, decodes hex with SSSE3 or ARM NEON when compiled for those targets, and has a scalar fallback. Ordered replay uses a one-item queue between witness preparation and execution. Parallel sender recovery and disjoint storage trie updates stay within a block. Independent batch workers claim larger files first. The result buffer retains the caller's file order. These paths never share mutable account state between blocks.

## RPC scope

The server accepts authenticated JSON-RPC POST requests at `/`, with a 32 MiB request limit and batches of up to 32 calls. It has no unauthenticated listener.

| Area | Implemented entry points |
| --- | --- |
| Engine | `exchangeCapabilities`, `newPayloadV1–V5`, `forkchoiceUpdatedV1–V4`, `getPayloadV1–V6`, `getPayloadBodiesByHashV1–V2`, `getPayloadBodiesByRangeV1–V2` with the `engine_` prefix |
| Chain | `web3_clientVersion`, `net_version`, `eth_chainId`, `eth_blockNumber`, `eth_getBlockByNumber`, `eth_getBlockByHash` |
| State | `eth_getBalance`, `eth_getCode`, `eth_getStorageAt`, `eth_getTransactionCount`, `eth_getProof`, `eth_call`, `eth_estimateGas` |
| Transactions | `eth_sendRawTransaction`, `eth_getTransactionByHash`, `eth_getTransactionReceipt`, `eth_getBlockReceipts`, `eth_getLogs` |
| Export | `debug_getRawBlock`, `debug_getRawHeader`, `debug_getRawReceipts`, `debug_executionWitness` |

Versions are selected by fork. Method availability does not imply complete wire compatibility or support for every optional field. Queries support latest, earliest, safe and finalized, explicit heights and selected block-hash objects. Calls and estimates use a disposable overlay with a 50 million gas ceiling and no state overrides. They accept ordinary transfers, contract creation and calls with legacy or dynamic fees and access lists. Estimation uses repeated execution and binary search. Logs are bounded to 2,048 blocks and 10,000 results. Proofs are limited to 1,024 slots. Body queries accept up to 32 items.

## Reference map

Paths refer to checkouts in [references.lock](../references.lock). These were used for design comparisons, protocol details and test formats. Only [the CMake dependencies](../cmake/Dependencies.cmake) are linked. The Rust and Go programs are separate test references.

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
| Verification and networking | Ethereum tests, execution-spec-tests, Hive, benchmarkoor and its test corpus, devp2p, consensus-specs and the Yellow Paper. The secure-trie regression vector comes from `TrieTests/trietest_secureTrie.json`. Network interoperability and Hive runs remain outstanding. |

## Scope still open

The replay presets use pinned post-Merge mainnet, Sepolia and Hoodi schedules through Amsterdam. Historical fixtures provide earlier fork contexts. The project does not verify Ethash seals, reconstruct mainnet from its original genesis, implement public Hegotá/Bogota rules or establish consensus finality independently. Unsupported forks must be kept out of service. Fixed-width header and transaction fields follow the embedded state library's limits. Further work includes peer networking and sync, durable pruning, blob propagation, complete RPC semantics and independent live consensus-client testing.
