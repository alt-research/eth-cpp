# Cross-client consensus checks

Run the [offline adapter](../tools/consensus_vectors.py) from the project root. It reads the Git objects pinned in [references.lock](../references.lock) and disables automatic fetching. It launches isolated C++ processes over standard input and output. No listener or live peer is required.

```sh
python3 tools/consensus_vectors.py build/eth-cpp
python3 tools/consensus_vectors.py build-portable/eth-cpp
```

Use `--refs DIR` to override `.cache/refs`. Repeat `--suite` to select any combination of `storage`, `reorg`, `bal` and `mainnet`. Count mismatches, skipped cases, failed comparisons and failed controls cause a nonzero exit.

The macOS arm64 builds with and without the LEVM bridge produced identical results after the storage reset fix. Both exercise the native C++ execution path for these forks.

| Upstream inputs | Passed | Comparison |
| --- | ---: | --- |
| [Nethermind storage-only accounts](https://github.com/NethermindEth/nethermind/tree/c53abeaf17c18e16d3fcb19d8d1a3ebc3d5fa878/src/Nethermind/Ethereum.Blockchain.Block.Test/StorageOnlyAccounts) | 16 / 16 | 17 Amsterdam blocks, 24 transactions, 187 account rows and 554 slots |
| [Nethermind Engine reorg](https://github.com/NethermindEth/nethermind/blob/c53abeaf17c18e16d3fcb19d8d1a3ebc3d5fa878/src/Nethermind/Ethereum.Basic.Test/EngineReorgHarnessTests.cs) | 1 / 1 | Shanghai forkchoice and rejection of a payload naming itself as its parent |
| [Erigon Engine fixtures](https://github.com/erigontech/erigon/tree/017fe428379f516820e72f8b92bd13dee4929737/execution/tests/testdata/engine) | 2 / 2 | A two-block Amsterdam chain and an invalid balance change in a block access list |
| [EthereumJS mainnet transactions](https://github.com/ethereumjs/ethereumjs-monorepo/tree/5312629d9ef8903f7d60d68aa62f84c2191156d1/packages/vm/examples/data) | 1,589 / 1,589 | Distinct signed Osaka envelopes, hashes, senders and intrinsic gas |
| Same six mainnet block bodies | 6 / 6 | Header hashes, ordered transaction and withdrawal commitments and blob versioned hashes |

## Block execution

The adapter runs the original Nethermind and Erigon JSON through `fixtures`. It separately replays the storage and block access list cases in `rpc-fixtures`, checks the genesis hash and reads the expected code, balance, nonce and storage at each final block hash. The second pass checks the same cases and does not increase the fixture count.

Before the fix both clients failed 10 of 16 Nethermind storage cases with a gas mismatch. They rejected deployment to accounts with storage but empty code and zero nonce. The pinned Amsterdam [deployment check](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/amsterdam/state_tracker.py#L362-L370) checks nonce and code. The [creation path](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/amsterdam/vm/interpreter.py#L343-L358) clears existing storage before initcode executes. After the fix all 17 imported blocks matched the original RLP byte for byte. These checks cover execution and stored state. They do not exercise Nethermind's internal scheduling modes.

The pinned [EELS test module](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/tests/frontier/create/test_create_collision.py#L387-L395) marks the storage-only cases as skipped pending EIP-8253. The client follows the pinned EELS interpreter and the [Geth collision check](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/vm/evm.go#L596-L605). The new evidence comes from Nethermind's fixtures. The released execution-spec count remains unchanged.

The [Bogota deployment regression](../tests/bogota_tracing.py) runs seven signed transactions through proposal, import, restart and replay. It covers direct deployment, CREATE, CREATE2, failing constructors and a caller reverting after successful deployment. Both backends produced block `0x3ab8cd7eaf17a7cad052ccb160a5ac3b6a4e97150dfb2e857cbc8376359d50c9`. The local LEVM adapter follows the pinned [deployment rule](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/bogota/state_tracker.py#L362-L370). A constructor sees empty storage. Rollback restores the old slots. For EIP-7928, the [access list](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/bogota/block_access_lists.py#L813-L823) compares written slots with their values at the start of the transaction. This distinguishes writing zero over a seeded value from restoring an identical value.

The reorg check repeats the three deliberate expectation changes in Nethermind's test harness on temporary copies. Each must fail at the intended assertion.

Erigon's valid chain must return `VALID` with each supplied block hash. The two stored raw access lists and signed transactions must match the originals. Sending the child first must return `SYNCING`. Substituting its parent's access list must fail the payload hash check. The separate fixture has a recomputed header that commits to an incorrect balance change. The client must return `INVALID` for a computed access list mismatch, identify the parent as the latest valid block and leave the rejected block unavailable. The two final states include 23 account rows and 66 slots in total.

The [separate Engine error probe](erigon-engine-errors.md) checks three parameter and fork errors from Erigon's harness.

## Mainnet envelopes

The adapter uses all six heights in [EthereumJS's offline example](https://github.com/ethereumjs/ethereumjs-monorepo/blob/5312629d9ef8903f7d60d68aa62f84c2191156d1/packages/vm/examples/runMainnetBlock.ts), numbers 24,476,000, 24,476,001, 24,476,003, 24,476,004, 24,476,005 and 24,476,009. The adapter RLP-encodes the original signed fields for 292 legacy, 1,285 type-2, seven type-3 and five type-4 transactions. It compares the C++ sender and transaction hash with upstream RPC fields. Intrinsic gas is independently derived from [EthereumJS's gas schedule](https://github.com/ethereumjs/ethereumjs-monorepo/blob/5312629d9ef8903f7d60d68aa62f84c2191156d1/packages/tx/src/params.ts), with the calldata floor checked separately. Changing any of the expected sender, hash or intrinsic gas must fail the comparison.

The adapter hashes each saved header with `web3_sha3` and submits the original ordered body through `engine_newPayloadV4`. Reversing the transactions must fail the block hash comparison. Removing a versioned hash from any of the four blob-bearing blocks must also fail. For each unchanged body the client reconstructs the commitments and returns `SYNCING` because the local chain lacks the parent. These six checks stop before state execution. They cannot establish the mainnet state root, receipts, canonicality or blob availability.
