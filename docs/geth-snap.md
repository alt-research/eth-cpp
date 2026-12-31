# Bidirectional Snap/2 with Geth

Run [the adapter](../tools/geth_snap.py) with a built C++ client, a clean Geth checkout at the [locked revision](../references.lock), its Go toolchain and cached Go dependencies.

```sh
python3 tools/geth_snap.py build/eth-cpp --geth .cache/refs/go-ethereum
python3 tools/geth_snap.py build/eth-cpp --geth .cache/refs/go-ethereum --sparse
python3 tools/geth_snap.py build/eth-cpp --geth .cache/refs/go-ethereum --sparse-code
python3 tools/geth_snap.py build/eth-cpp --geth .cache/refs/go-ethereum --roll --sparse-code
```

The adapter builds the RLPx helper and [Geth peer](../tools/geth/snappeer/main.go) with module downloads disabled. All chain data lives in temporary directories or memory. The nodes use loopback addresses, no discovery and no external peers. Independent Geth services run the pinned [ETH and Snap handlers](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/backend.go#L450-L462).

On December 31, all four commands passed on Linux with the
[bytecode reuse change](https://github.com/alt-research/eth-cpp/commit/230249b).
The [four reports](geth-snap-230249b.json) record identical final block
hashes and state roots. In each run the C++ replica reopened with 320
access lists and Geth stored all 565. Both sparse-code runs recovered
the missing contract from the second provider. The binary used the
archive revision string `c4d9624c` and the patch committed as `230249b`.
These runs did not reproduce the intermittent Geth storage gap described
below.

The [repeat at 75eb094](geth-snap-75eb094.json) also passed all four
modes. Geth stored all 565 access lists in each run. The Linux binary
included the sparse cache retry fix and passed all 24 CTest targets.
A separate `tests/snap.py --shared-storage` regression reconstructed a
cached reply that omitted code already verified on an earlier page.
Before the fix the replica requested that code again. After the fix it
resumed from the same cache with zero additional Snap responses.

## Geth serves the C++ downloader

Geth imports the original [devp2p test chain](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata) through `BlockChain.InsertChain`. It computes receipts and block access lists (BALs) from execution. The adapter checks the canonical block RLP against the fixture and the executed BALs against the published Engine payloads.

The C++ replica starts at genesis with `--sync snap`. At head 376 it downloads state at 280 and applies BALs through 312. A recorder between the client and its normal RLPx helper stops the second body request. It checks that the pivot is still unpublished, then shuts down the replica. The recorder forwards packets unchanged.

Geth advances to 600. On restart, the old base is outside the [128-block state retention requirement](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L122-L129). The adapter requires the exact suffix of BAL hashes from 313 through 536 and rejects any repeated state download. It compares every received BAL with Geth’s full replay. The replica executes the final 64 blocks.

After a second restart with no peers, the adapter checks all 600 raw headers and blocks, 320 retained BALs, all 59 raw receipts from the executed tail and the pinned head state for 48 accounts and 1,814 slots. It also checks the state floor and that receipts at the pivot are unavailable.

### Resuming across BAL windows

With `--roll`, Geth initially serves head 132. The replica proves state at 36 and applies BALs through 68. At head 600 the adapter requires only the missing 468 BALs from 69 through 536. It compares all 500 lists to the full replay and rejects any repeated state query. The restart must expose the latest 256 pre-execution BALs from 281 through 536 and all 64 executed lists. The adapter checks that 280 is unavailable. Combining `--roll` and `--sparse` or `--sparse-code` moves the first two deliberately missing lists to 38 and 64.

In a single-provider run, 15 extension replies totaled 191,799 decoded bytes. This small 48-account fixture costs more to advance than a new download of its recent state. The [larger state test](peers.md) shows the opposite tradeoff. Both use bounded windows, as in [Geth’s catch-up loop](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L871-L914).

### A second provider fills missing BALs

The optional `--sparse` run starts another independent Geth provider. Both replay the same chain and must produce exactly the same canonical data. The test then removes seven BALs from the first provider’s temporary in-memory database to model incomplete retention. Geth’s unmodified [Snap/2 handler](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/handlers.go#L570-L602) emits the positional `0x80` entries. The adapter requires the alternate peer to receive exactly the two missing hashes at heights 282 and 308 before interruption and the five at 314, 341, 455, 523 and 536 after restart. It checks that only the original provider supplies range proofs and code.

### Reusing that provider for missing code

With `--sparse-code`, the adapter introduces the same seven BAL gaps and removes the deterministic deployer's code from the first provider's temporary database after its replay through 376. It verifies that the code was present and that [Geth's normal lookup](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/state/database_code.go#L131-L147) now misses. It restores the code before block 377. The second provider keeps all code.

The [Geth handler](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/handlers.go#L348-L375) returns 17 of the 18 requested contracts, then an empty response to the single-hash retry. The adapter checks that the C++ client requests just this contract on the session that supplied BALs 282 and 308. It compares every bytecode and requested hash with the pinned state. The report identifies the omitted and recovered hash. Runs without `--sparse-code` require all 18 contracts from the first provider. All modes require zero further state requests after the restart.

## C++ serves the Geth downloader

A separate C++ provider imports the original RLP with `--testing --fixture-chain` in memory. A fresh Geth node starts with genesis and receives just two trusted headers through [BeaconSync](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/downloader/beaconsync.go#L128-L137). Its first target is 540. After three account replies the target advances to 600. The adapter requires Geth to move the pivot from 476 to 536 and [fetch and apply 60 BALs](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L842-L908) over Snap/2. It separately checks that Geth received ETH receipts and BAL packets.

Geth must complete trie generation and expose the expected head with state available. The test checks its entire canonical chain against the full replay, including all 565 Amsterdam BALs. Each Geth service rederives every receipt root from its 612 stored receipts.

Packet counts can vary with scheduling. The JSON field `responseBytes` measures decoded Snap response payloads before RLPx framing and compression. These checks cover this pinned corpus on loopback. Public peer discovery, a consensus client and sustained mainnet sync are outside this test.

### Diagnosing historical BAL gaps

The Geth peer records ETH and Snap BAL messages at the downloader’s protocol handlers. It passes the original bytes through immediately by default. The adapter matches replies by protocol and request ID and compares every received BAL to Geth’s independent full replay by block hash and position. In `cppToGeth.balChecks`, entry counts include repeated requests across the pivot change. Unique counts cover distinct heights with matching bytes. The 60 Snap heights must match 477 through 536 exactly. The separate database check still requires every historical BAL through the head.

Geth [delivers a block once its body and receipts are ready](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/downloader/queue.go#L154-L159), [prunes queued ETH BAL requests](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/downloader/queue.go#L475-L480) and [discards late replies](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/downloader/queue.go#L1064-L1071). It [persists the BAL when attached](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/downloader/downloader.go#L1197-L1209). A successful Snap pivot can therefore coexist with gaps in the historical BAL index. The adapter fails on any such gap. It lists heights with a matching ETH reply under `missingAfterETH` and those without one under `missingWithoutETH`. Wire mismatches and incorrect stored values are separate failures.

Run the comparison controls offline. The second command is an optional timing diagnostic and can exit nonzero.

```sh
python3 tests/geth_bal_observer.py
python3 tools/geth_snap.py build/eth-cpp --geth .cache/refs/go-ethereum --sparse-code --delay-eth-bal 421
```

The gap also occurred without an artificial delay. In one native
`--sparse` run, Geth received all 565 distinct ETH BALs and 60 distinct
Snap BALs with matching bytes. After sync, 556 remained in Geth’s
database. Heights 421 through 429 were absent. Four consecutive reruns
with the same binary stored all 565. The comparison fails on any missing
height even if both clients report the expected chain head.

A second unpaced run with `--roll --sparse-code` reproduced the same
nine missing heights. The peer received 565 distinct ETH and 60 distinct
Snap BALs, and persisted 556. Three more runs with identical flags and
binary persisted all 565 each time.

The default unpaced test also reproduced the gap on the LEVM build.
Geth received 565 distinct ETH and 60 distinct Snap BALs, then stored
556, again missing heights 421 through 429. The same binary passed
three consecutive reruns with all 565 stored.

The diagnostic queues the ETH request containing the selected block hash for 50 ms. Bodies, receipts and Snap messages proceed normally. In a local run Geth received 513 exact ETH BALs and all 60 Snap BALs but omitted heights 421 through 536 from its database. The unpaced run stored all 565 BALs. The missing range depends on scheduling. The diagnostic keeps the same checks and never repairs stored results.
