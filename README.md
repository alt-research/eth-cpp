# eth-c++

A C++23 Ethereum execution client for post-Merge chains, [mainnet archive import](docs/era1.md), execution fixtures and stateless replay. It runs an authenticated Engine API, executes blocks, builds proposals, tracks competing branches and syncs [orb-devnet-1 from peers](docs/orbit.md). The C++ core owns block validation, trie updates, storage, fork choice, RPC and ETH/69–72 peer sessions. It uses [evmone](https://github.com/ipsilon/evmone), [native frame execution](docs/frames.md) and an optional [Ethrex LEVM](https://github.com/lambdaclass/ethrex) backend for Bogota.

**Experimental and unaudited.** Keep funded validators disconnected. The client relies on external fork choice. Full peer sync has been exercised on Orbit. Snap bootstrap, [automatic pruning](docs/retention.md) and [signed DNS discovery](docs/dns.md) have local test coverage. Public mainnet bootstrap and full RPC and consensus interoperability remain open. See the [design notes](docs/design.md).

[Feature coverage and gaps](docs/coverage.md) · [Peer sync and retention](docs/peers.md) · [RPC and events](docs/rpc.md) · [Tracing](docs/tracing.md) · [Specification and cross-client tests](docs/conformance.md) · [Orbit devnet test](docs/orbit.md) · [Performance changes and measurements](docs/performance.md) · [Validation and earlier benchmarks](docs/results.md) · [Pinned references](references.lock)

**[Compare clients by workload](docs/client-comparison.md)** for timings, resource costs and gaps. At [`de0cde6`](docs/replay-native-de0cde6.json), C++ won 24 of 24 stateless replay pairs against Ethrex, eth-rattle and Geth. It used less median CPU time and peak memory per worker in all six configurations. C++ won 12/12 [disk imports](docs/client-comparison.md#persistent-import-cpu-and-disk) against Geth on the `7ad506b` runner. Optional WAL batching cut the C++ median from 307 to 293 ms, with Geth at 428 ms. C++ still generated 4.1× as much filesystem output. Two earlier runners split 6–6 and favored Geth 12–0. At `0b37cae`, C++ had lower latency on [22 warm serial RPC workloads](docs/client-comparison.md#http-json-rpc) against Geth. Separate tests cover [authenticated Engine calls](docs/geth-engine.md). In [28 Linux peer pairs](docs/client-comparison.md#native-linux-peer-serving-at-6b38b8c), C++ served a receipt-heavy mix at 1.772× Geth’s rate. Bytecode requests split evenly. Live sync speed remains unranked.

## Build and test

Use a C++23 compiler, CMake 3.24+, Python 3.9+, OpenSSL, SQLite3 and zlib development files. The first build downloads sources checked against the hashes in [Dependencies.cmake](cmake/Dependencies.cmake). Orbit peer transport requires Go. The Bogota build also uses Rust and Cargo. On macOS with Homebrew, add `-DOPENSSL_ROOT_DIR="$(brew --prefix openssl@3)"` if needed.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DNATIVE=ON
cmake --build build -j 6
ctest --test-dir build --output-on-failure
```

For the [fast development loop](docs/development.md), build the `check-fast` target after an edit and `check` for all local suites. For cached builds, configure with `-DETHCPP_SCCACHE=ON` and put sccache on PATH. `-DETHCPP_PCH=ON` separately enables precompiled dependency headers.

Leave `NATIVE` off for binaries that need to work on other CPUs. The local tests cover cache collisions and eviction, trie updates, malformed inputs, authenticated Engine sessions, signed calls and transfers, filtered logs, reorgs, restart and simulation. They also export witnesses from both sides of a fork and replay them without the database.

## Run an isolated node

```sh
build/eth-cpp serve --data data/dev --genesis tests/genesis.json --jobs 4 --port 8551
```

The sample genesis is a Cancun development chain with ID 31337 and public test accounts. Keep the same genesis and configuration on restart. A new data directory gets a SQLite database and an owner-only `jwt.hex`. The Engine listener binds to IPv4 loopback and requires an HS256 JWT with a recent `iat` on every request. Configure a local consensus driver with that file, or pass an existing secret file with `--jwt FILE`. Never publish the secret.

Use `--builder-gas-limit 60000000` to steer Engine proposals toward 60 million gas before Amsterdam. The default keeps the parent's gas limit. Each block moves by at most `floor(parentGasLimit / 1024) - 1` gas, following [Geth’s calculation](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/block_validator.go#L227-L249). From [Amsterdam](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/amsterdam.md#L228) onward, proposals use the consensus client's `targetGasLimit`. The option also works with `rpc-fixtures`. Incoming payload validation always follows the chain rules.

On private Prague through Amsterdam chains, the genesis `config` may set `depositContractAddress`, `withdrawalRequestContractAddress` and `consolidationRequestContractAddress`. The client uses the specified accounts for payload processing, simulation and `eth_config`. Omitted addresses use the mainnet deployments, except for the Sepolia deposit contract on chain 11155111. The mainnet history importer, Orbit and chains with `bogotaTime` require the standard mainnet addresses. If an older build imported blocks past Prague with custom addresses, replay from genesis in a fresh directory to validate the request roots.

Optional `--rpc-port 8545` adds a separate loopback endpoint without JWT for local applications. Anyone on that host can submit transactions through it. The Engine and tracing methods remain restricted. This listener also supports WebSocket subscriptions and Prometheus metrics at `/metrics`. See [RPC options](docs/rpc.md).

Fresh databases for ordinary `serve` nodes use 2 KiB SQLite pages with
full synchronization by default. Existing databases retain their page size.
History imports and public devnet sync keep their own settings.
The [page-size experiments](docs/performance.md#sqlite-page-size-on-persistent-storage)
show the tradeoff between faster imports, CPU use and database size.

The experimental CMake option `-DETHCPP_WAL_BATCH=ON` lets a live writer
combine [adjacent WAL writes](docs/performance.md#batching-sqlite-writes).
It requires SQLite's Unix VFS, exclusive locking and 2 KiB pages. It is
off by default. The option keeps SQLite's commit and sync boundaries.

With `-DETHCPP_HEADER_REUSE=ON`, direct fork choice can reuse a decoded
header when its authenticated bytes match the stored block exactly.
This experiment defaults to off. In [24 paired disk import trials](https://github.com/alt-research/eth-cpp/actions/runs/53250963347)
with WAL batching, the candidate won 7 trials. Median import time was
615 ms versus 554 ms for the previous build. Results varied widely.

For replayable workloads, `serve --wal-sync normal` synchronizes the
SQLite write-ahead log at checkpoints. **A system crash or power loss
can discard recent blocks, fork choice updates and pending transactions.**
Keep `--wal-sync full` when each acknowledged commit must survive a power
loss. The choice applies to one server process. Restarting without the
option restores the default. Both settings reject invalid blocks.

**Upgrading an existing database** — back it up first. New transaction locations include the position in the block. This version reads old locations too. Earlier builds cannot read the new entries.

[tests/engine.py](tests/engine.py) is a runnable example using Python's standard library. It supplies the fork choice, obtains a proposal, submits it for validation, then selects it as the canonical head. Running it creates a disposable node on a free port.

```sh
python3 tests/engine.py build/eth-cpp
```

For local applications, see [GraphQL](docs/graphql.md), [development account signing](docs/wallet.md), [pool selection and reorgs](docs/txpool.md) and [tracing](docs/tracing.md). These options leave the default Engine listener authenticated. Mainnet archives can import [checked Era1 and ERE files](docs/era1.md) and extend the verified tip from [ETH peers](docs/mainnet-sync.md) using a trusted target and a configurable block limit.

## Bogota Engine API

Enable `-DBOGOTA=ON` for the pinned Hegotá devnet rules. At the configured Bogota timestamp, submit `engine_newPayloadV6` with the inclusion-list array and build through `engine_forkchoiceUpdatedV5` with `inclusionListTransactions`. Retrieve proposals through `engine_getPayloadV6`. The node can suggest up to 8,192 bytes of eligible pool transactions through `engine_getInclusionListV1`.

A valid block can return `inclusionListSatisfied: false`. The [inclusion check](src/inclusion.cpp) uses pre-withdrawal state, both remaining gas dimensions and encoded payload size. See the [Bogota Engine API](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/bogota.md) and [EIP-7805](https://eips.ethereum.org/EIPS/eip-7805). Use `--legacy-engine` only to interoperate with earlier devnet controllers that still submit V5 payloads or V4 build attributes. It also tolerates their empty-string inclusion entry. Strict version checks are the default.

The node saves the latest valid V6 inclusion result with the block in one SQLite transaction. A fork choice after a restart or reorganization returns the result for that exact block hash. Following [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/node/src/node.rs#L1200-L1214), a valid head without a recorded list has no inclusion constraints. This includes heads imported before persistent results were available. Resubmit the original V6 request to check an earlier list. Invalid and syncing responses return `null`.

## Verify existing blocks

```sh
build/eth-cpp replay --network mainnet --jobs 8 blocks/*.json
build/eth-cpp replay --network sepolia --batch --jobs 8 sepolia/*.json.gz
build/eth-cpp replay --genesis tests/genesis.json dev-witness.json
```

Each file contains the raw RLP block in `block` and the result of `debug_executionWitness` in `witness`. The latter contains `headers` from oldest to parent, `codes` and `state`. The client also exports these inputs with `debug_getRawBlock` and `debug_executionWitness`.

Replay defaults to one worker. Ordered mode with multiple workers prepares the next witness while executing the current block. Batch mode distributes independent files across workers and prints results in input order. Memory scales with concurrent witnesses. Both modes validate each witness independently. Neither asserts that the given files make a canonical chain. Use an independently trusted hash manifest for that comparison.

```sh
python3 tools/check_replay.py build/eth-cpp mainnet-blocks.csv blocks/ old/ --jobs 8
```

The manifest has `number,hash,gas` columns. Files are named by decimal height followed by `.json` or `.json.gz`. A missing input, missing trie node, incorrect commitment or manifest mismatch fails the check.

To reuse a running eth-rattle node on the same host, get a recent finalized
height and its canonical hash from an independent source. Supply both to
[the replay driver](tools/replay_rattle.py). Use the node's user RPC port.

```sh
python3 tools/replay_rattle.py build/eth-cpp --port 8545 --cache witnesses \
    --end "$HEIGHT" --end-hash "$HASH" --count 10
python3 tools/replay_rattle.py build/eth-cpp --offline --cache witnesses \
    --end "$HEIGHT" --end-hash "$HASH" --count 10
```

The driver checks each block before caching it and follows the parent
hash in its raw header. It issues one request at a time and rechecks
existing files. The oldest block needs its parent's state on the source
node unless its witness is already cached. This [mainnet check](docs/stateless.md#replaying-eth-rattle-witnesses)
does not advance the history database.

To extend an existing sample, pin the previous tip with `--parent-hash`.
The [streaming mode](docs/stateless.md#reusing-a-witness-cache) can run
two builds against one witness at a time. Use `--oldest-first` to check
the blocks closest to the provider's pruning limit first.

## Continue mainnet execution

Use the [history importer](docs/era1.md) for sequential execution from genesis.
For short audit windows on an existing archive, use
[`--window-blocks`](docs/era1.md#reusing-an-offline-conversion) to reuse
the checked conversion within one process.
For a bounded [ETH peer import](docs/mainnet-sync.md), supply a trusted target
height and hash. Peers can serve different portions of the requested history.
The mainnet peer tests use local Geth providers.

To continue on a smaller volume, [export a checkpoint](docs/era1.md#continue-from-a-compact-checkpoint)
from a stopped archive and keep the returned ID separately. The original
archive retains historical RPC access. The new database supports forward
execution and audits from its retained base.

## Check the public Orbit and Hegotá devnets

The [public devnet runner](tools/public_devnet.py) uses the genesis files
from the [pinned ethPandaOps configuration](https://github.com/ethpandaops/ethereum-devnets/tree/b796790f986737f3c8541eaf0f2171c2e4fd3980/networks).
Run on a Linux test machine with the Bogota build or export
`ETHCPP_NATIVE_BOGOTA=1` for the native backend.

```sh
python3 tools/public_devnet.py build/eth-cpp --network orb-devnet-2 --cache .cache/live --to 0
python3 tools/public_devnet.py build/eth-cpp --network hegota-devnet-1 --cache .cache/live --to 16 --check-receipts
```

`--to` sets the last finalized block to execute from genesis. Zero only
checks genesis. Use `--to finalized` to pin the finalized height at
capture start. This can download the entire finalized chain on a cold
cache. The runner separately samples the latest and finalized
blocks, recomputes header hashes, checks signed transaction envelopes
and body roots, and rechecks both hashes by height. These samples do
not execute the intervening blocks. The report records beacon finality
separately. The two Orbit networks share a chain ID and have distinct
genesis hashes. Keep their databases separate.

To execute an observed public head on two Linux builds, pass the
`BOGOTA=OFF` binary first and the `BOGOTA=ON` binary second.

```sh
python3 tools/devnet_head.py build-native/eth-cpp build-levm/eth-cpp \
  --network orb-devnet-2 --cache .cache/live >head.json
python3 tools/orbit_finality.py head.json --network orb-devnet-2 --attempts 48
```

The [head comparison](tools/devnet_head.py) reuses finalized blocks
and downloads the remaining suffix into a temporary directory on each
run. Both processes replay the same chain from genesis in RAM. Allow
enough memory for two databases. The tool checks the finalized, safe
and latest checkpoints, compares every execution row, requires identical
output and checks all tip receipts by hash and height. It confirms the
original finalized checkpoint with the beacon API before and after
replay. Use the second command to check the observed head itself once
it finalizes. Either command also accepts `--network hegota-devnet-1`.

For a JSON replay with limited temporary disk space, add `--in-memory`
to `tools/public_devnet.py` or `eth-cpp orbit`. SQLite keeps the
temporary replay database in RAM. Allow room for the entire executed
prefix. The downloaded JSON cache stays on disk and peer sync still
uses its persistent database.

Use `--check-receipts` to compare the last executed block's stored
receipts with `eth_getBlockReceipts` by block hash. The runner compares
all fields, including log order and frame receipts. It also checks the
cumulative gas and aggregate logs bloom. This extra RPC comparison
covers one block. Replay checks the receipt root at every executed height.
If the hash lookup disagrees, the runner also checks the receipts by
height for the same canonical block. A match by height helps diagnose
the discrepancy. The hash mismatch still fails the run.

On January 1, 2027 at 13:25 UTC, the [Orbit 2 RPC](docs/orb-devnet-2-0.json)
reported genesis as both latest and finalized. The client reproduced
the genesis hash. On [Hegotá 1](docs/hegota-devnet-1-16.json), it executed
blocks 1–16 with 1,638 transactions and checked the headers and bodies
of blocks 20,982 and 21,050. The beacon API confirmed finality for
20,982 at slot 21,055 with optimistic execution disabled.
The [longer Hegotá replay](docs/hegota-devnet-1-720.json) then executed
blocks 1–720, crossing the Bogota activation at block 640. It matched
72,378 transactions and 9,231,530,358 gas. Its latest header and body
sample was block 21,062. At 13:45 UTC the [replay through block
2,048](docs/hegota-devnet-1-2048.json) matched 227,538 transactions and
31,674,640,550 gas. The latest sample was 21,150 and the beacon API
confirmed block 21,078 at slot 21,151. The executed prefix was still
19,030 blocks behind that finalized sample. The [next replay through
4,096](docs/hegota-devnet-1-4096.json) matched 473,524 transactions and
67,899,128,782 gas. At 13:59 UTC the latest and finalized samples were
21,219 and 21,142, leaving 17,046 blocks to that finalized height.
The [8,192-block replay](docs/hegota-devnet-1-8192.json) matched
965,446 transactions and 141,943,316,942 gas. Its 14:18 UTC snapshot
had head 21,312 and finalized block 21,238, leaving 13,046 blocks
between the replay and that finalized checkpoint.

The receipt comparison matched all 95 receipts and 242 logs at
[Bogota activation](docs/hegota-devnet-1-receipts-640.json) and all
130 receipts and 294 logs at [block 896](docs/hegota-devnet-1-receipts-896.json).
Block 896 included 11 type-6 transactions. Both comparisons used
the native backend and requested the receipts by block hash.

### Sync from public peers

Use the same Bogota build or native backend as above. These commands
select the current network's genesis, RPC, beacon API and Dora peer
directory. The helper builds the RLPx transport from the pinned Geth
checkout if needed. Use `--transport PATH` for an existing build.

```sh
python3 tools/orbit_sync.py build/eth-cpp --network hegota-devnet-1 --audit --check-receipts
python3 tools/orbit_sync.py build/eth-cpp --network orb-devnet-2 --audit --check-receipts
```

The helper stores the databases under `.cache/hegota-devnet-1-node`
and `.cache/orb-devnet-2-node`. Reuse the same directory to resume.
The C++ `sync` and `audit` commands take the same `--network` value.
To serve a synced database, pass `--devnet NAME` to `serve` together
with its data directory and genesis file. The default network for
the sync helper and the `--orbit` server alias remains Orbit 1.
Only Orbit 1 has pinned discovery bootnodes for `--discv4`.

With `--check-receipts`, the sync helper reopens each audited database
and compares the latest and finalized receipts with the public RPC by
both hash and height. It checks all fields including nested frame logs.
The helper records counts and digests in `synced.json` only after
checking that the observed head remains canonical. Use this flag with
`--audit` or a second execution. For a contiguous range, use
`--receipt-window 64` to check up to 64 non-genesis blocks ending at
the observed head. This also checks the finalized tag. The helper
follows parent hashes backwards and stores per-block summaries in
ascending order under `receiptChecks.window`. By default each additional
height gets its own public RPC request. Add `--receipt-batch 4` to check
up to four heights per request. Use a smaller batch for large blocks or
endpoints with response size limits. The helper requests gzip for JSON-RPC
and accepts uncompressed replies too. It checks the declared length when
present, verifies gzip trailers and limits both the wire response and
decoded data to 512 MiB each.

Use `--receipt-keep-alive` to reuse one direct HTTPS connection for
sequential receipt batches. This avoids repeated TLS handshakes without
increasing concurrency. If a reused socket closes before the response
starts, the helper retries the read once. With an HTTPS proxy configured,
it keeps the default proxy-aware request path.

To extend a trusted receipt audit from block 1, replace `--receipt-window`
with `--receipt-checkpoint previous.json --receipt-checkpoint-sha256 DIGEST`.
Supply the lowercase SHA-256 of the saved report. Use a complete
`synced.json` or standalone receipt report for the same network and
number of databases. The helper checks every reused summary against local
canonical headers, fetches the boundary from public RPC and compares
receipts for the new suffix, head and finalized block. It records the
source digest and boundary in `receiptChecks.checkpoint`. The remaining
older receipt bodies are trusted from the saved audit. To compare them
again, use a window covering the entire chain.

For long audits, add `--receipt-progress-dir PATH` to the pinned checkpoint
command. The helper works forward and saves a new file after each 32
additional blocks before the target. It prints the path and SHA-256 to
stderr. After an interruption, pass the last saved path and its logged
digest as `--receipt-checkpoint` and `--receipt-checkpoint-sha256`.
Each partial file covers only the contiguous prefix it names. The helper
rechecks that prefix against the reopened databases and the canonical
boundary before extending it. Only a completed audit updates `synced.json`.

To check every height against public RPC with one database, add
`--audit --check-rpc`. The audit compares block and parent hashes,
state roots, gas, transaction counts and the digest of all transaction
hashes in order. It writes the checked rows to `verified.rows` and
records `auditRowsSha256` and `rpcAuditDatabases: 1` in `synced.json`.
Add `--rpc-cache .cache/live/hegota-devnet-1` for Hegotá to reuse the
finalized captures from the public devnet runner. The single-database
audit saves newly checked finalized headers and fetches the unfinalized
suffix again on each run. Keep a separate cache for each network.
With `--audit-jobs` above one, up to four workers decode cached full
blocks. The parent process checks each height and updates the transaction
digest in order. This leaves the number of public RPC calls unchanged.

The replay and audit tools also accept gzip archives such as
`blocks/000640.json.gz` and `checked-headers/000640.json.gz`. Plain
`.json` files take precedence. The checks use the decompressed bytes.
Replaying the first 2,048 Hegotá blocks with 1,989 compressed captures
reproduced the [original prefix digest](docs/hegota-devnet-1-2048.json)
and all 227,538 transactions. Keep raw peer `.rlp` files uncompressed.

To verify each height against RPC and a second execution, add
`--verify-with SECOND_BINARY --verify-data SEPARATE_DIRECTORY` to the
sync command. Once the replay has recorded `rpcVerifiedThrough`, you
can check whether that specific head has finalized, even as the network
advances.

```sh
python3 tools/orbit_finality.py .cache/hegota-devnet-1-node/synced.json --network hegota-devnet-1 --attempts 10
```

This checks the recorded head by hash and height and confirms the
corresponding beacon payload. At genesis it checks only the pinned
allocation and RPC identity, leaving beacon finality unset.

On January 1 the [native Hegotá peer test](docs/hegota-devnet-1-peer-896.json)
downloaded and executed blocks 1–896 over RLPx. The database audit
matched every import row and the public RPC captures, including all
90,239 transaction hashes in order. After reopening, the server returned
the same 130 receipts as RPC for block 896. The test set all three local
fork-choice labels to that block. At 14:11 UTC the public head was
21,280 and the beacon API confirmed finality for block 21,206 at
slot 21,279. Orbit 2 still reported genesis, so that run checked
the allocation and database without downloading peer blocks.

On Hegotá 1, [native and Ethrex LEVM execution](docs/hegota-devnet-1-dual-4096.json)
matched through block 4,096 using the same peer blocks. The LEVM
database audit matched both sets of import rows. Public RPC captures
matched all 473,524 transaction hashes in order. The
[beacon check](docs/hegota-devnet-1-finality-4096.json) confirmed
block 4,096 at slot 4,096. At 14:31 UTC the public head was 21,378
and the finalized block was 21,302.

The [receipt checks](docs/hegota-devnet-1-receipt-lookups.json) found
an inconsistency in the public RPC. At block 3,072 all 118 receipts by
height matched local execution, as did the individual lookups for all
10 frame transactions. The block hash lookup omitted the payer and
frame receipts for those transactions and failed comparison. At block
4,096 both methods matched all 138 receipts.

The [second execution through 8,192](docs/hegota-devnet-1-dual-8192.json)
matched all 965,446 transaction hashes in order and the 117 receipts
at that height. The [beacon API](docs/hegota-devnet-1-finality-8192.json)
confirmed block 8,192 at slot 8,209.

The native client reached the [Hegotá 1 public head at block
21,402](docs/hegota-devnet-1-peer-21402.json) from genesis over RLPx.
Every import row matched the reopened database audit. A [subsequent
sync](docs/hegota-devnet-1-peer-21418.json) caught up to the 14:39 UTC
head at block 21,418 on January 1, 2027. The audit covered 2,537,036
transactions and 377,128,777,949 gas. Both receipt lookup methods
matched all 121 receipts at the head and 117 at the beacon-confirmed
finalized block 21,334. The [Orbit 2 check](docs/orb-devnet-2-peer-genesis.json)
at the same time found only genesis. Both databases matched the pinned
allocation and empty receipt list.

The native client resumed from [block 21,466](docs/hegota-devnet-1-peer-21466.json)
and reached the [14:52 UTC Hegotá head at 21,482](docs/hegota-devnet-1-peer-21482.json).
The reopened database audit matched the import records. A separate RPC
comparison checked every block hash and all 2,544,582 transaction hashes
in order, using 15,881 captured blocks including genesis and 5,602 fresh
RPC responses. Both receipt lookup methods matched local execution for
all 99 receipts at the head and 120 at finalized block 21,430.
The [beacon follow-up](docs/hegota-devnet-1-finality-21482.json)
confirmed block 21,482 at slot 21,555 with optimistic execution disabled.

At 15:06 UTC the [Hegotá peer](docs/hegota-devnet-1-peer-21555.json)
reached block 21,555. The RPC comparison covered 2,553,304 transaction
hashes in order. Both lookup forms matched all 128 receipts at that
head and 128 at finalized block 21,462. A [four-block receipt
check](docs/hegota-devnet-1-window-21555.json) then matched all 469
receipts and 1,071 logs from blocks 21,552 through 21,555. The
[beacon API](docs/hegota-devnet-1-finality-21555.json) later confirmed
block 21,555 at slot 21,629.

At 15:22 UTC the [native replay through 21,631](docs/hegota-devnet-1-peer-21631.json)
matched 2,562,250 transaction hashes in order. Both RPC lookup forms
matched the 362 receipts in the last three blocks and the 107 receipts
at beacon-confirmed finalized block 21,557. The [beacon follow-up](docs/hegota-devnet-1-finality-21631.json)
confirmed block 21,631 at slot 21,705.

The [15:39 UTC replay](docs/hegota-devnet-1-peer-21717.json) reached
block 21,717 and matched all 2,572,369 transaction hashes in order.
The comparison used 21,271 captured blocks including genesis and
447 fresh RPC responses. Receipt checks covered all 343 transactions
in the last three blocks and 117 at finalized block 21,621.
The [beacon API](docs/hegota-devnet-1-finality-21717.json) later
confirmed block 21,717 at slot 21,791.

At 15:53 UTC [native execution](docs/hegota-devnet-1-peer-21790.json)
reached block 21,790 and matched 2,580,968 transaction hashes in order.
With two blocks per RPC batch, the last five blocks matched all 677
receipts and 1,639 logs. Both lookup forms also matched 113 receipts at
finalized block 21,717. The [beacon follow-up](docs/hegota-devnet-1-finality-21790.json)
confirmed block 21,790 at slot 21,864.

At 16:03 UTC the [native Hegotá peer](docs/hegota-devnet-1-peer-21840.json)
reached block 21,840. The reopened chain matched all 2,586,872
transaction hashes in order. Receipt comparisons by hash and height
covered 480 receipts and 1,084 logs in the last four blocks, plus 117
receipts at beacon-confirmed finalized block 21,749. The [beacon
API](docs/hegota-devnet-1-finality-21840.json) later confirmed block
21,840 at slot 21,914.

The [16:09 UTC replay](docs/hegota-devnet-1-peer-21866.json) reached
block 21,866, matching 2,589,929 transaction hashes in order, 481
receipts in the last four blocks and 124 at finalized block 21,781.
The [beacon follow-up](docs/hegota-devnet-1-finality-21866.json)
confirmed block 21,866 at slot 21,940.
At 16:16 UTC the [peer continued to 21,903](docs/hegota-devnet-1-peer-21903.json).
The reopened database matched all 2,594,274 transaction hashes in order.
The last six blocks matched 673 receipts and 1,560 logs. Finalized
block 21,813 matched another 97 receipts.
The [beacon API](docs/hegota-devnet-1-finality-21903.json) subsequently
confirmed block 21,903 at slot 21,977.

At 16:25 UTC the [native peer](docs/hegota-devnet-1-peer-21945.json)
matched all 2,599,301 transaction hashes through block 21,945. Both RPC
lookup forms matched 920 receipts and 2,190 logs in the last eight
blocks and 95 receipts at finalized block 21,877.
The [beacon follow-up](docs/hegota-devnet-1-finality-21945.json)
confirmed block 21,945 at slot 22,021.

At 16:33 UTC the [single-database RPC audit](docs/hegota-devnet-1-peer-21984.json)
checked the peer chain through block 21,984. All 2,603,962 transaction
hashes matched in order. The last five blocks matched 596 receipts and
1,325 logs. Finalized block 21,908 matched another 130 receipts.
The [beacon API](docs/hegota-devnet-1-finality-21984.json) later
confirmed block 21,984 at slot 22,060.

At 16:40 UTC the [native peer](docs/hegota-devnet-1-peer-22019.json)
matched all 2,608,078 transaction hashes through block 22,019. The last
five blocks matched 696 receipts and 1,638 logs. Finalized block 21,939
matched another 90 receipts.
The [beacon follow-up](docs/hegota-devnet-1-finality-22019.json)
confirmed block 22,019 at slot 22,095.

At 16:45 UTC [the same peer database](docs/hegota-devnet-1-peer-22044.json)
matched all 2,611,045 transaction hashes through block 22,044. The last
five blocks matched 585 receipts and 1,323 logs. Finalized block 21,971
matched another 215 receipts.

At 16:52 UTC the [peer audit](docs/hegota-devnet-1-peer-22080.json)
matched 2,615,391 transaction hashes through block 22,080. The last
five blocks matched 585 receipts and 1,329 logs. Finalized block 22,003
matched another 112 receipts.

At 16:58 UTC the [native client](docs/hegota-devnet-1-peer-22108.json)
matched 2,618,668 transaction hashes through block 22,108. The last five
blocks matched 580 receipts and 1,347 logs. Finalized block 22,035
matched another 115 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22044.json)
confirmed finality for block 22,044 at slot 22,120.

At 17:11 UTC [native peer sync](docs/hegota-devnet-1-peer-22173.json)
matched 2,626,368 transaction hashes through block 22,173. The last
five blocks matched 587 receipts and 1,363 logs. Finalized block 22,098
matched another 122 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22080.json)
confirmed finality for block 22,080 at slot 22,157.

At 17:18 UTC [native peer sync](docs/hegota-devnet-1-peer-22210.json)
matched 2,630,734 transaction hashes through block 22,210. The last
five blocks matched 590 receipts and 1,349 logs. Finalized block 22,130
matched another 120 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22108.json)
confirmed finality for block 22,108 at slot 22,185.

At 17:29 UTC [native peer sync](docs/hegota-devnet-1-peer-22262.json)
matched 2,636,960 transaction hashes through block 22,262. The last
five blocks matched 596 receipts and 1,329 logs. Finalized block 22,194
matched another 124 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22173.json)
confirmed finality for block 22,173 at slot 22,250.

At 17:34 UTC [native peer sync](docs/hegota-devnet-1-peer-22290.json)
matched 2,640,345 transaction hashes through block 22,290. The last
five blocks matched 579 receipts and 1,316 logs. Finalized block 22,225
matched another 137 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22210.json)
confirmed finality for block 22,210 at slot 22,287.

At 17:43 UTC [native peer sync](docs/hegota-devnet-1-peer-22334.json)
matched 2,645,684 transaction hashes through block 22,334. The last
five blocks matched 606 receipts and 1,385 logs. Finalized block 22,257
matched another 122 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22262.json)
confirmed finality for block 22,262 at slot 22,340.

At 17:54 UTC [native peer sync](docs/hegota-devnet-1-peer-22389.json)
matched 2,652,173 transaction hashes through block 22,389. The last
five blocks matched 592 receipts and 1,385 logs. Finalized block 22,319
matched another 116 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22290.json)
confirmed finality for block 22,290 at slot 22,369.

At 18:06 UTC [native peer sync](docs/hegota-devnet-1-peer-22445.json)
matched 2,658,771 transaction hashes through block 22,445. The last
five blocks matched 598 receipts and 1,364 logs. Finalized block 22,351
matched another 114 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22334.json)
confirmed finality for block 22,334 at slot 22,414.

At 18:11 UTC [native peer sync](docs/hegota-devnet-1-peer-22474.json)
matched 2,662,187 transaction hashes through block 22,474. The last
five blocks matched 594 receipts and 1,353 logs. Finalized block 22,383
matched another 102 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22389.json)
confirmed finality for block 22,389 at slot 22,469.

At 18:20 UTC [native peer sync](docs/hegota-devnet-1-peer-22516.json)
matched 2,667,154 transaction hashes through block 22,516. The last
five blocks matched 603 receipts and 1,374 logs. Finalized block 22,447
matched another 109 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22445.json)
confirmed finality for block 22,445 at slot 22,525.

At 18:27 UTC [native peer sync](docs/hegota-devnet-1-peer-22552.json)
matched 2,671,388 transaction hashes through block 22,552. The last
five blocks matched 586 receipts and 1,334 logs. Finalized block 22,479
matched another 127 receipts. The [beacon follow-up](docs/hegota-devnet-1-finality-22474.json)
confirmed finality for block 22,474 at slot 22,554.

At 18:33 UTC [native peer sync](docs/hegota-devnet-1-peer-22581.json)
matched 2,674,828 transaction hashes through block 22,581. The last
five blocks matched 585 receipts and 1,351 logs. Finalized block 22,511
matched another 139 receipts.

At 18:38 UTC [native peer sync](docs/hegota-devnet-1-peer-22607.json)
matched 2,677,869 transaction hashes through block 22,607. The last
five blocks matched 571 receipts and 1,287 logs. The [beacon follow-up](docs/hegota-devnet-1-finality-22516.json)
confirmed finality for block 22,516 at slot 22,596.

The following native runs matched every block and transaction hash through
the observed head. Receipt counts cover the last five blocks of each run.

| UTC | Hegotá head | Transactions since genesis | Receipts | Logs | Earlier head confirmed final |
| --- | ---: | ---: | ---: | ---: | ---: |
| 18:43 | [22,634](docs/hegota-devnet-1-peer-22634.json) | 2,681,047 | 565 | 1,281 | [22,552](docs/hegota-devnet-1-finality-22552.json) |
| 18:50 | [22,666](docs/hegota-devnet-1-peer-22666.json) | 2,684,707 | 494 | 1,164 | [22,581](docs/hegota-devnet-1-finality-22581.json) |
| 18:56 | [22,698](docs/hegota-devnet-1-peer-22698.json) | 2,688,623 | 606 | 1,356 | [22,607](docs/hegota-devnet-1-finality-22607.json) |
| 18:59 | [22,710](docs/hegota-devnet-1-peer-22710.json) | 2,690,035 | 603 | 1,365 | [22,634](docs/hegota-devnet-1-finality-22634.json) |
| 19:02 | [22,728](docs/hegota-devnet-1-peer-22728.json) | 2,692,148 | 589 | 1,312 | [22,666](docs/hegota-devnet-1-finality-22666.json) |
| 19:07 | [22,751](docs/hegota-devnet-1-peer-22751.json) | 2,694,773 | 582 | 1,345 | — |
| 19:11 | [22,773](docs/hegota-devnet-1-peer-22773.json) | 2,697,457 | 597 | 1,326 | [22,698](docs/hegota-devnet-1-finality-22698.json) |
| 19:16 | [22,796](docs/hegota-devnet-1-peer-22796.json) | 2,700,190 | 588 | 1,346 | [22,710](docs/hegota-devnet-1-finality-22710.json) |
| 19:26 | [22,845](docs/hegota-devnet-1-peer-22845.json) | 2,705,909 | 659 | 1,521 | [22,728](docs/hegota-devnet-1-finality-22728.json) |
| 19:33 | [22,883](docs/hegota-devnet-1-peer-22883.json) | 2,710,408 | 583 | 1,293 | [22,751](docs/hegota-devnet-1-finality-22751.json) |
| 19:37 | [22,903](docs/hegota-devnet-1-peer-22903.json) | 2,712,776 | 593 | 1,327 | [22,773](docs/hegota-devnet-1-finality-22773.json) |
| 19:46 | [22,946](docs/hegota-devnet-1-peer-22946.json) | 2,717,836 | 669 | 1,540 | [22,796](docs/hegota-devnet-1-finality-22796.json) |
| 19:55 | [22,992](docs/hegota-devnet-1-peer-22992.json) | 2,723,310 | 587 | 1,384 | [22,845](docs/hegota-devnet-1-finality-22845.json) |
| 20:08 | [23,059](docs/hegota-devnet-1-peer-23059.json) | 2,731,196 | 558 | 1,296 | [22,883](docs/hegota-devnet-1-finality-22883.json) |
| 20:14 | [23,085](docs/hegota-devnet-1-peer-23085.json) | 2,734,250 | 573 | 1,381 | [22,903](docs/hegota-devnet-1-finality-22903.json) |
| 20:31 | [23,171](docs/hegota-devnet-1-peer-23171.json) | 2,744,385 | 567 | 1,312 | [22,946](docs/hegota-devnet-1-finality-22946.json) |
| 20:35 | [23,193](docs/hegota-devnet-1-peer-23193.json) | 2,746,970 | 558 | 1,260 | [22,992](docs/hegota-devnet-1-finality-22992.json) |
| 20:43 | [23,234](docs/hegota-devnet-1-peer-23234.json) | 2,751,833 | 604 | 1,361 | [23,059](docs/hegota-devnet-1-finality-23059.json) |
| 20:51 | [23,273](docs/hegota-devnet-1-peer-23273.json) | 2,756,427 | 607 | 1,350 | [23,085](docs/hegota-devnet-1-finality-23085.json) |
| 21:04 | [23,336](docs/hegota-devnet-1-peer-23336.json) | 2,763,845 | 585 | 1,353 | [23,171](docs/hegota-devnet-1-finality-23171.json) |
| 21:09 | [23,361](docs/hegota-devnet-1-peer-23361.json) | 2,766,789 | 594 | 1,331 | [23,193](docs/hegota-devnet-1-finality-23193.json) |
| 21:22 | [23,427](docs/hegota-devnet-1-peer-23427.json) | 2,774,591 | 611 | 1,369 | [23,234](docs/hegota-devnet-1-finality-23234.json) |
| 22:11 | [23,670](docs/hegota-devnet-1-peer-23670.json) | 2,803,179 | 531 | 1,229 | [23,427](docs/hegota-devnet-1-finality-23427.json) |
| 22:38 | [23,809](docs/hegota-devnet-1-peer-23809.json) | 2,819,607 | 574 | 1,295 | [23,670](docs/hegota-devnet-1-finality-23670.json) |
| 22:55 | [23,891](docs/hegota-devnet-1-peer-23891.json) | 2,829,291 | 608 | 1,375 | [23,809](docs/hegota-devnet-1-finality-23809.json) |
| 23:14 | [23,986](docs/hegota-devnet-1-peer-23986.json) | 2,840,476 | 565 | 1,254 | [23,891](docs/hegota-devnet-1-finality-23891.json) |
| 23:33 | [24,083](docs/hegota-devnet-1-peer-24083.json) | 2,851,950 | 596 | 1,362 | [23,986](docs/hegota-devnet-1-finality-23986.json) |
| 23:53 | [24,182](docs/hegota-devnet-1-peer-24182.json) | 2,863,594 | 589 | 1,335 | [24,083](docs/hegota-devnet-1-finality-24083.json) |
| 00:11 | [24,274](docs/hegota-devnet-1-peer-24274.json) | 2,874,343 | 489 | 1,136 | [24,182](docs/hegota-devnet-1-finality-24182.json) |
| 00:31 | [24,371](docs/hegota-devnet-1-peer-24371.json) | 2,885,869 | 615 | 1,370 | [24,274](docs/hegota-devnet-1-finality-24274.json) |
| 00:50 | [24,466](docs/hegota-devnet-1-peer-24466.json) | 2,897,068 | 606 | 1,346 | [24,371](docs/hegota-devnet-1-finality-24371.json) |
| 01:09 | [24,563](docs/hegota-devnet-1-peer-24563.json) | 2,908,463 | 598 | 1,353 | [24,466](docs/hegota-devnet-1-finality-24466.json) |
| 01:28 | [24,658](docs/hegota-devnet-1-peer-24658.json) | 2,919,675 | 585 | 1,353 | [24,563](docs/hegota-devnet-1-finality-24563.json) |
| 01:48 | [24,755](docs/hegota-devnet-1-peer-24755.json) | 2,931,109 | 594 | 1,353 | [24,658](docs/hegota-devnet-1-finality-24658.json) |
| 02:07 | [24,850](docs/hegota-devnet-1-peer-24850.json) | 2,942,319 | 587 | 1,339 | [24,755](docs/hegota-devnet-1-finality-24755.json) |
| 02:26 | [24,947](docs/hegota-devnet-1-peer-24947.json) | 2,953,777 | 582 | 1,309 | [24,850](docs/hegota-devnet-1-finality-24850.json) |
| 02:45 | [25,043](docs/hegota-devnet-1-peer-25043.json) | 2,965,073 | 593 | 1,342 | [24,947](docs/hegota-devnet-1-finality-24947.json) |
| 03:04 | [25,138](docs/hegota-devnet-1-peer-25138.json) | 2,976,196 | 471 | 1,083 | [25,043](docs/hegota-devnet-1-finality-25043.json) |
| 03:24 | [25,236](docs/hegota-devnet-1-peer-25236.json) | 2,987,826 | 577 | 1,387 | [25,138](docs/hegota-devnet-1-finality-25138.json) |
| 03:43 | [25,332](docs/hegota-devnet-1-peer-25332.json) | 2,999,185 | 584 | 1,349 | [25,236](docs/hegota-devnet-1-finality-25236.json) |
| 04:05 | [25,443](docs/hegota-devnet-1-peer-25443.json) | 3,012,180 | 485 | 1,083 | [25,332](docs/hegota-devnet-1-finality-25332.json) |
| 04:22 | [25,527](docs/hegota-devnet-1-peer-25527.json) | 3,022,151 | 597 | 1,333 | [25,443](docs/hegota-devnet-1-finality-25443.json) |

The 22:11 UTC snapshot came from a fresh native replay starting at
genesis. All 2,803,179 transaction hashes matched public RPC in order.
At 22:29 UTC, the [finality check for block 23,670](docs/hegota-devnet-1-finality-23670.json)
matched the saved execution hash and state root by both number and hash.
The Beacon API confirmed finality at slot 23,750.

The [next confirmation](docs/hegota-devnet-1-finality-23809.json) matched
block 23,809 at slot 23,889. The native writer then resumed from the
verified database and [reached 23,891](docs/hegota-devnet-1-peer-23891.json).
It matched all 2,829,291 transaction hashes in order. The receipt checks
covered the last five blocks and the finalized block at height 23,823.

The [Beacon API confirmed block 23,891](docs/hegota-devnet-1-finality-23891.json)
at slot 23,971. Build `6b38b8c` then imported 95 more blocks over peer
sync, reaching [23,986](docs/hegota-devnet-1-peer-23986.json) at 23:14 UTC.
The public RPC agreed on all 2,840,476 transaction hashes in order. Both
receipt lookup forms matched for blocks 23,982–23,986 and all 109 receipts
at finalized block 23,919.

At 23:33 UTC the Beacon API confirmed [23,986 at slot
24,066](docs/hegota-devnet-1-finality-23986.json). The native client
imported another 97 blocks and [matched the observed head at
24,083](docs/hegota-devnet-1-peer-24083.json). All 2,851,950 transaction
hashes matched in order. The last five blocks contained 596 receipts,
and both lookup forms also matched all 107 receipts at finalized block
24,015.

The Beacon API confirmed [24,083 at slot
24,163](docs/hegota-devnet-1-finality-24083.json). The native client
then imported 99 blocks and [reached 24,182](docs/hegota-devnet-1-peer-24182.json)
at 23:53 UTC. All 2,863,594 transaction hashes matched public RPC in
order. Receipt lookups by hash and height agreed for the last five blocks
and all 133 receipts at finalized block 24,111.

On January 2 the Beacon API confirmed [block 24,182 at slot
24,262](docs/hegota-devnet-1-finality-24182.json). At 00:11 UTC the
native client reached 24,274 after executing 92 more blocks with 10,749
transactions. Public RPC matched the full ordered transaction history.
Receipt lookups by height and hash agreed for the last five blocks and
all 121 receipts at finalized block 24,207.

The Beacon API confirmed [block 24,274 at slot
24,354](docs/hegota-devnet-1-finality-24274.json). At 00:31 UTC,
the native client at `62b5ab1` reached 24,371 with 97 new blocks and
11,526 transactions. Public RPC matched every block and transaction
hash in order, plus receipts by height and hash for the last five
blocks and all 128 receipts at finalized block 24,303.

At 00:50 UTC the native client at `50ff7ad` reached 24,466 with
95 more blocks and 11,199 transactions. Public RPC matched every block
and ordered transaction hash, the last five blocks' receipts and all
116 receipts at finalized block 24,399. The Beacon API confirmed
[block 24,371 at slot 24,451](docs/hegota-devnet-1-finality-24371.json).

At 01:09 UTC the native client at `522ed22` reached 24,563 after
executing 97 more blocks and 11,395 transactions. Public RPC matched
every block and transaction hash in order. Receipts matched for the
last five blocks and all 126 at finalized block 24,495. The Beacon API
confirmed [block 24,466 at slot 24,546](docs/hegota-devnet-1-finality-24466.json).

At 01:28 UTC the native client at `29de3bc` reached 24,658. The
95 new blocks carried 11,212 transactions. Public RPC matched every
block and transaction hash in order, all receipts for the last five
blocks and all 137 receipts at finalized block 24,591. The Beacon API
confirmed [block 24,563 at slot 24,643](docs/hegota-devnet-1-finality-24563.json).

At 01:48 UTC the native client at `29de3bc` reached the observed
head at 24,755. It executed 97 more blocks with 11,434 transactions.
Public RPC matched every block and transaction hash in order, the
last five blocks of receipts and all 111 receipts at finalized block
24,687. The Beacon API confirmed [block 24,658 at slot
24,738](docs/hegota-devnet-1-finality-24658.json).

At 02:07 UTC the native client at `47fe83e` reached the observed
head at 24,850. It executed 95 more blocks with 11,210 transactions.
Public RPC matched every block and transaction hash in order, all
587 receipts for the last five blocks and all six receipts at finalized
block 24,783. The Beacon API confirmed [block 24,755 at slot
24,835](docs/hegota-devnet-1-finality-24755.json).

At 02:26 UTC the native client at `a20a9f6` reached the observed
head at 24,947. It executed 97 more blocks with 11,458 transactions.
Public RPC matched every block and transaction hash in order, all
582 receipts for the last five blocks and all 119 receipts at finalized
block 24,879. The Beacon API confirmed [block 24,850 at slot
24,930](docs/hegota-devnet-1-finality-24850.json).

At 02:45 UTC the native client at `a20a9f6` reached the observed
head at 25,043. It executed 96 more blocks with 11,296 transactions.
Public RPC matched every block and transaction hash in order, all
593 receipts for the last five blocks and all 120 receipts at finalized
block 24,975. The Beacon API confirmed [block 24,947 at slot
25,027](docs/hegota-devnet-1-finality-24947.json).

At 03:04 UTC the native client at `a9a942a` reached the observed head at
25,138. Public RPC matched the 95 new blocks and their 11,123 transaction
hashes in order, all 471 receipts for the last five blocks and all 121
receipts at finalized block 25,071. The Beacon API confirmed
[block 25,043 at slot 25,123](docs/hegota-devnet-1-finality-25043.json).

At 03:24 UTC the native client at `214b6d1` reached the observed head
at 25,236. Public RPC matched the 98 new blocks and 11,630 transaction
hashes in order, all 577 receipts from the last five blocks and all 107
receipts at finalized block 25,167. The Beacon API confirmed
[block 25,138 at slot 25,218](docs/hegota-devnet-1-finality-25138.json).

At 03:43 UTC the native client at `6e4a542` reached the observed head
at 25,332. Public RPC matched the 96 new blocks and 11,359 transaction
hashes in order, 584 receipts from the last five blocks and all 87
receipts at finalized block 25,263. The Beacon API confirmed
[block 25,236 at slot 25,316](docs/hegota-devnet-1-finality-25236.json).

At 04:05 UTC the native client at `0b37cae` reached the observed head
at 25,443. The audit resumed after a storage pause and matched the
111 additional blocks and 12,995 transaction hashes against public RPC
in order. It checked 485 receipts in the last five blocks and all 120
receipts at finalized block 25,359. The Beacon API confirmed
[block 25,332 at slot 25,412](docs/hegota-devnet-1-finality-25332.json).

At 04:22 UTC on January 2, the native client at `2cadb09` executed
84 more blocks through 25,527. Public RPC matched the block hashes
and 9,971 transaction hashes in order, 597 receipts across the last
five blocks and 118 receipts at finalized block 25,455. The Beacon
API confirmed [block 25,443 at slot 25,523](docs/hegota-devnet-1-finality-25443.json).
At 04:40 UTC we also confirmed [finality for 25,527 at slot 25,607](docs/hegota-devnet-1-finality-25527.json).

A separate [native in-memory replay](docs/hegota-devnet-1-memory-21270.json)
executed the captured Hegotá prefix from genesis through block 21,270.
It matched 2,519,562 transactions and checked all 137 receipts and 332
logs at that block against public RPC by hash. Blocks 21,557 and 21,624
were header and body samples outside this replay.

Orbit 2 began producing blocks. The [first dual replay](docs/orb-devnet-2-peer-28.json)
reached the 15:06 UTC head at block 28 and matched all 219 transaction
hashes. The head had no receipts and the finalized tag still pointed
to genesis. A [later beacon check](docs/orb-devnet-2-finality-28.json)
confirmed block 28 at slot 28 with optimistic execution disabled.

The [Orbit 2 receipt audit through block 64](docs/orb-devnet-2-peer-64.json)
compared both local databases against the public RPC by hash and height
for every block since genesis. All 654 receipts and 1,878 logs matched.
The [beacon follow-up](docs/orb-devnet-2-finality-64.json) confirmed
block 64 at slot 64 with optimistic execution disabled.
The [15:21 UTC continuation](docs/orb-devnet-2-peer-104.json) reached
block 104 with 961 transactions. Both execution paths matched every
block and transaction hash. This run sampled receipts only at the
head and finalized tag, which still pointed to genesis. The [beacon
API](docs/orb-devnet-2-finality-104.json) later confirmed block 104 at slot 104.

By 15:31 UTC the [Orbit 2 peer and replay databases](docs/orb-devnet-2-peer-149.json)
had matched the public head at block 149 and all 1,463 transaction
hashes in order. All 14 head receipts matched by hash and height.
The beacon API confirmed block 63 as finalized. That block was empty.
A [later check](docs/orb-devnet-2-finality-149.json) confirmed block
149 at slot 150 with optimistic execution disabled.

At 15:39 UTC [both execution paths](docs/orb-devnet-2-peer-188.json)
matched the Orbit 2 head at block 188 and all 1,876 transaction hashes.
Both databases matched the 28 receipts at the head and 28 at finalized
block 95, by hash and by height.
The [beacon follow-up](docs/orb-devnet-2-finality-188.json) confirmed
block 188 at slot 190.

Through [block 217](docs/orb-devnet-2-peer-217.json), the native and
LEVM peer databases each matched all 3,424 receipts and 8,992 logs
by hash and height. The [beacon API](docs/orb-devnet-2-finality-217.json)
confirmed that block at slot 219.

The [complete receipt audit through block 763](docs/orb-devnet-2-receipts-763.json)
reused the verified first 217 blocks and checked blocks 218–763
against public RPC by hash and height. Both execution databases
matched all 93,981 receipts and 390,470 logs across the full prefix.

The [next receipt audit through block 994](docs/orb-devnet-2-receipts-994.json)
rechecked the first 763 block headers against that receipt checkpoint
and re-executed blocks 764–994 from cached peer data on both backends.
The audit matched 40,732 more receipts against public RPC by hash
and height. The combined prefix covers 134,713 receipts and 564,445 logs.

The [saved receipt prefix through block 1,282](docs/orb-devnet-2-receipts-1282.json)
extends that checkpoint by 288 blocks. Both execution databases
matched another 50,051 receipts by block hash and height, bringing the
total to 184,764 receipts and 778,822 logs. This is a partial audit
of the 2,485-block peer run. Above 1,282, the peer run checked selected
receipt windows and finalized blocks.

The [native in-memory replay](docs/orb-devnet-2-memory-221.json)
matched finalized Orbit 2 block 221, including 159 receipts and 769
logs. At 16:04 UTC [native and LEVM execution](docs/orb-devnet-2-dual-315.json)
then matched the observed head at block 315. Each replay executed all
18,437 transactions from genesis using public RPC block bodies. The
two outputs agreed byte for byte. Both public lookup forms matched
all 268 receipts and 1,165 logs at block 315. At that observation
the beacon API confirmed block 221 at slot 223 as finalized. It
[later confirmed block 315](docs/orb-devnet-2-finality-315.json) at slot 317.
The next two in-memory comparisons covered [block 337](docs/orb-devnet-2-dual-337.json)
and [block 370](docs/orb-devnet-2-dual-370.json). Block 337 was empty.
At 16:15 UTC both builds matched all 25,707 transactions through 370,
including 110 receipts and 512 logs at the head. The finalized block
at that observation was 285.
The [beacon API](docs/orb-devnet-2-finality-337.json) confirmed block
337 at slot 339. The [16:21 UTC replay](docs/orb-devnet-2-dual-399.json)
matched 30,033 transactions through block 399, which was empty.
The [beacon follow-up](docs/orb-devnet-2-finality-370.json) confirmed
block 370 at slot 372.
The [beacon API](docs/orb-devnet-2-finality-399.json) later confirmed
block 399 at slot 401.

At 16:26 UTC the [native and LEVM peer databases](docs/orb-devnet-2-peer-426.json)
reached block 426. Both matched all 35,155 transaction hashes in order.
The last six blocks matched 1,158 receipts and 4,909 logs by hash and
height. Finalized block 349 was empty.
The [beacon API](docs/orb-devnet-2-finality-426.json) later confirmed
block 426 at slot 428.

At 16:36 UTC [both databases](docs/orb-devnet-2-peer-476.json)
matched 43,236 transaction hashes through block 476. The last four
blocks matched 663 receipts and 2,687 logs. Finalized block 381 matched
another 262 receipts.
The [beacon follow-up](docs/orb-devnet-2-finality-476.json) confirmed
block 476 at slot 478.

At 16:44 UTC [both builds](docs/orb-devnet-2-peer-517.json) matched
all 50,797 transaction hashes through block 517. The last eight blocks
matched 1,751 receipts and 7,554 logs. Finalized block 445 matched
another 327 receipts.

At 16:52 UTC [both builds](docs/orb-devnet-2-peer-557.json) reached
block 557 and matched 58,463 transaction hashes in order. The last
eight blocks matched 1,355 receipts and 5,724 logs. Finalized block
477 matched another 342 receipts.

At 16:58 UTC [both builds](docs/orb-devnet-2-peer-583.json) matched
63,023 transaction hashes through block 583. The last eight blocks
matched 1,605 receipts and 6,746 logs. Finalized block 509 was empty.
The [beacon follow-up](docs/orb-devnet-2-finality-517.json) confirmed
finality for block 517 at slot 519.

At 17:10 UTC [both builds](docs/orb-devnet-2-peer-643.json) matched
73,701 transaction hashes through block 643. The last eight blocks matched
1,380 receipts and 5,861 logs. Finalized block 573 was empty. The
[beacon follow-up](docs/orb-devnet-2-finality-557.json) confirmed
finality for block 557 at slot 559.

At 17:17 UTC [both builds](docs/orb-devnet-2-peer-682.json) matched
80,886 transaction hashes through block 682. The last eight blocks matched
1,709 receipts and 7,401 logs. Finalized block 605 matched 340 more
receipts. The [beacon follow-up](docs/orb-devnet-2-finality-583.json)
confirmed finality for block 583 at slot 585.

At 17:28 UTC [both builds](docs/orb-devnet-2-peer-737.json) matched
89,517 transaction hashes through block 737. The last eight blocks
matched 1,069 receipts and 4,462 logs. Finalized block 669 was empty.
The [beacon follow-up](docs/orb-devnet-2-finality-643.json) confirmed
finality for block 643 at slot 645.

At 17:34 UTC [both builds](docs/orb-devnet-2-peer-763.json) matched
93,981 transaction hashes through block 763. The last eight blocks
matched 1,429 receipts and 5,968 logs. Finalized block 669 was empty.
The [beacon follow-up](docs/orb-devnet-2-finality-682.json) confirmed
finality for block 682 at slot 684.

The beacon API subsequently confirmed [block 737 at slot 739](docs/orb-devnet-2-finality-737.json)
and [block 763 at slot 765](docs/orb-devnet-2-finality-763.json).

At 17:49 UTC [both builds](docs/orb-devnet-2-peer-842.json) executed
the chain from genesis through block 842. Both matched all 107,669
transaction hashes in order. The last eight blocks matched 1,443 receipts
and 6,208 logs. Finalized block 765 matched another 251 receipts.

At 17:54 UTC [both builds](docs/orb-devnet-2-peer-866.json) matched
111,824 transaction hashes through block 866. The last eight blocks
matched 1,492 receipts and 6,487 logs. Finalized block 797 matched
another 342 receipts.

At 18:05 UTC [both builds](docs/orb-devnet-2-peer-922.json) matched
121,915 transaction hashes through block 922. The last eight blocks
matched 1,616 receipts and 6,905 logs. Finalized block 829 matched
another 226 receipts. The [beacon follow-up](docs/orb-devnet-2-finality-842.json)
confirmed finality for block 842 at slot 844.

At 18:11 UTC [both builds](docs/orb-devnet-2-peer-952.json) matched
126,713 transaction hashes through block 952. The last eight blocks
matched 1,214 receipts and 5,289 logs. Finalized block 861 matched
another 133 receipts. The [beacon follow-up](docs/orb-devnet-2-finality-866.json)
confirmed finality for block 866 at slot 868.

At 18:20 UTC [both builds](docs/orb-devnet-2-peer-994.json) matched
134,713 transaction hashes through block 994. The last eight blocks
matched 1,732 receipts and 7,468 logs. Finalized block 925 had no
receipts. The [beacon follow-up](docs/orb-devnet-2-finality-922.json)
confirmed finality for block 922 at slot 924.

At 18:27 UTC [both builds](docs/orb-devnet-2-peer-1030.json) matched
140,877 transaction hashes through block 1,030. The last eight blocks
matched 1,554 receipts and 6,818 logs. Finalized block 957 matched
another 344 receipts. The [beacon follow-up](docs/orb-devnet-2-finality-952.json)
confirmed finality for block 952 at slot 954.

At 18:33 UTC [both builds](docs/orb-devnet-2-peer-1058.json) matched
145,543 transaction hashes through block 1,058. The last eight blocks
matched 989 receipts and 4,104 logs. Finalized block 989 matched another
263 receipts.

At 18:38 UTC [both builds](docs/orb-devnet-2-peer-1085.json) matched
149,708 transaction hashes through block 1,085. The last eight blocks
matched 1,337 receipts and 5,612 logs. The [beacon follow-up](docs/orb-devnet-2-finality-994.json)
confirmed finality for block 994 at slot 996.

Both execution paths matched every block and transaction hash in the
following runs. Receipt counts cover the last eight blocks of each run.

| UTC | Orbit head | Transactions since genesis | Receipts | Logs | Earlier head confirmed final |
| --- | ---: | ---: | ---: | ---: | ---: |
| 18:43 | [1,111](docs/orb-devnet-2-peer-1111.json) | 154,460 | 1,173 | 5,076 | [1,030](docs/orb-devnet-2-finality-1030.json) |
| 18:50 | [1,143](docs/orb-devnet-2-peer-1143.json) | 160,022 | 1,211 | 4,931 | [1,058](docs/orb-devnet-2-finality-1058.json) |
| 18:56 | [1,175](docs/orb-devnet-2-peer-1175.json) | 165,885 | 1,474 | 6,285 | [1,085](docs/orb-devnet-2-finality-1085.json) |
| 18:58 | [1,187](docs/orb-devnet-2-peer-1187.json) | 168,001 | 1,155 | 4,837 | [1,111](docs/orb-devnet-2-finality-1111.json) |
| 19:02 | [1,206](docs/orb-devnet-2-peer-1206.json) | 170,625 | 1,585 | 6,782 | [1,143](docs/orb-devnet-2-finality-1143.json) |
| 19:07 | [1,228](docs/orb-devnet-2-peer-1228.json) | 174,367 | 1,062 | 4,606 | — |
| 19:11 | [1,251](docs/orb-devnet-2-peer-1251.json) | 178,497 | 1,493 | 6,497 | [1,175](docs/orb-devnet-2-finality-1175.json) |
| 19:16 | [1,273](docs/orb-devnet-2-peer-1273.json) | 183,035 | 1,893 | 8,371 | [1,187](docs/orb-devnet-2-finality-1187.json) |
| 19:26 | [1,323](docs/orb-devnet-2-peer-1323.json) | 191,678 | 1,524 | 6,500 | [1,206](docs/orb-devnet-2-finality-1206.json) |
| 19:34 | [1,365](docs/orb-devnet-2-peer-1365.json) | 198,913 | 1,028 | 4,205 | [1,228](docs/orb-devnet-2-finality-1228.json) |
| 19:38 | [1,385](docs/orb-devnet-2-peer-1385.json) | 201,717 | 883 | 3,621 | [1,251](docs/orb-devnet-2-finality-1251.json) |
| 19:47 | [1,430](docs/orb-devnet-2-peer-1430.json) | 207,932 | 1,450 | 6,318 | [1,273](docs/orb-devnet-2-finality-1273.json) |
| 19:56 | [1,474](docs/orb-devnet-2-peer-1474.json) | 215,468 | 1,745 | 7,643 | [1,323](docs/orb-devnet-2-finality-1323.json) |
| 20:10 | [1,542](docs/orb-devnet-2-peer-1542.json) | 226,810 | 1,389 | 5,810 | [1,365](docs/orb-devnet-2-finality-1365.json) |
| 20:14 | [1,566](docs/orb-devnet-2-peer-1566.json) | 231,221 | 1,722 | 7,704 | [1,385](docs/orb-devnet-2-finality-1385.json) |
| 20:32 | [1,653](docs/orb-devnet-2-peer-1653.json) | 246,039 | 977 | 3,993 | [1,430](docs/orb-devnet-2-finality-1430.json) |
| 20:36 | [1,673](docs/orb-devnet-2-peer-1673.json) | 249,335 | 1,169 | 4,802 | [1,474](docs/orb-devnet-2-finality-1474.json) |
| 20:45 | [1,716](docs/orb-devnet-2-peer-1716.json) | 257,938 | 1,725 | 7,755 | [1,542](docs/orb-devnet-2-finality-1542.json) |
| 20:52 | [1,754](docs/orb-devnet-2-peer-1754.json) | 265,331 | 1,431 | 6,032 | [1,566](docs/orb-devnet-2-finality-1566.json) |
| 21:05 | [1,818](docs/orb-devnet-2-peer-1818.json) | 276,883 | 1,483 | 6,268 | [1,653](docs/orb-devnet-2-finality-1653.json) |
| 21:10 | [1,841](docs/orb-devnet-2-peer-1841.json) | 280,621 | 1,705 | 7,146 | [1,673](docs/orb-devnet-2-finality-1673.json) |
| 21:23 | [1,909](docs/orb-devnet-2-peer-1909.json) | 291,882 | 1,824 | 7,933 | [1,716](docs/orb-devnet-2-finality-1716.json) |
| 21:46 | [2,020](docs/orb-devnet-2-peer-2020.json) | 310,389 | 1,602 | 6,912 | [1,909](docs/orb-devnet-2-finality-1909.json) |
| 21:53 | [2,055](docs/orb-devnet-2-peer-2055.json) | 316,082 | 1,101 | 4,700 | [2,020](docs/orb-devnet-2-finality-2020.json) |
| 22:06 | [2,119](docs/orb-devnet-2-peer-2119.json) | 328,254 | 1,416 | 6,032 | [2,055](docs/orb-devnet-2-finality-2055.json) |
| 23:19 | [2,485](docs/orb-devnet-2-peer-2485.json) | 385,472 | 1,436 | 6,336 | [2,119](docs/orb-devnet-2-finality-2119.json) |
| 23:43 | [2,607](docs/orb-devnet-2-peer-2607.json) | 405,471 | 1,789 | 7,551 | [2,485](docs/orb-devnet-2-finality-2485.json) |
| 00:09 | [2,738](docs/orb-devnet-2-peer-2738.json) | 425,701 | 1,555 | 6,769 | [2,607](docs/orb-devnet-2-finality-2607.json) |
| 00:24 | [2,811](docs/orb-devnet-2-peer-2811.json) | 438,237 | 906 | 4,033 | [2,738](docs/orb-devnet-2-finality-2738.json) |
| 00:44 | [2,909](docs/orb-devnet-2-peer-2909.json) | 452,590 | 1,017 | 4,150 | [2,811](docs/orb-devnet-2-finality-2811.json) |
| 01:03 | [3,004](docs/orb-devnet-2-peer-3004.json) | 468,873 | 1,326 | 5,523 | [2,909](docs/orb-devnet-2-finality-2909.json) |
| 01:22 | [3,100](docs/orb-devnet-2-peer-3100.json) | 485,972 | 1,720 | 7,416 | [3,004](docs/orb-devnet-2-finality-3004.json) |
| 01:41 | [3,196](docs/orb-devnet-2-peer-3196.json) | 502,117 | 1,414 | 5,971 | [3,100](docs/orb-devnet-2-finality-3100.json) |
| 02:05 | [3,316](docs/orb-devnet-2-peer-3316.json) | 523,627 | 1,425 | 6,048 | [3,196](docs/orb-devnet-2-finality-3196.json) |
| 02:19 | [3,387](docs/orb-devnet-2-peer-3387.json) | 534,265 | 847 | 3,465 | [3,316](docs/orb-devnet-2-finality-3316.json) |
| 02:39 | [3,485](docs/orb-devnet-2-peer-3485.json) | 550,890 | 1,184 | 4,717 | [3,387](docs/orb-devnet-2-finality-3387.json) |
| 02:58 | [3,578](docs/orb-devnet-2-peer-3578.json) | 566,719 | 1,212 | 5,262 | [3,485](docs/orb-devnet-2-finality-3485.json) |
| 03:17 | [3,675](docs/orb-devnet-2-peer-3675.json) | 581,876 | 1,264 | 5,347 | [3,578](docs/orb-devnet-2-finality-3578.json) |
| 03:36 | [3,768](docs/orb-devnet-2-peer-3768.json) | 597,383 | 1,102 | 4,580 | [3,675](docs/orb-devnet-2-finality-3675.json) |
| 03:58 | [3,876](docs/orb-devnet-2-peer-3876.json) | 615,610 | 794 | 3,158 | [3,768](docs/orb-devnet-2-finality-3768.json) |
| 04:22 | [3,996](docs/orb-devnet-2-peer-3996.json) | 636,793 | 1,251 | 5,377 | [3,876](docs/orb-devnet-2-finality-3876.json) |

At 04:22 UTC on January 2, native execution and LEVM at `2cadb09`
reached the observed head at 3,996. Both executed 120 more blocks
with 21,183 transactions. The block and transaction hashes matched
public RPC in order. Receipt checks covered 1,251 receipts across
the last eight blocks and 268 at finalized block 3,924. The Beacon
API confirmed [block 3,876 at slot 3,886](docs/orb-devnet-2-finality-3876.json).
At 04:40 UTC we also confirmed [finality for 3,996 at slot 4,007](docs/orb-devnet-2-finality-3996.json).

At 03:58 UTC on January 2, native execution and LEVM at `0b37cae`
reached the observed head at 3,876. Both executed 108 new blocks with
18,227 transactions. Public RPC matched block and transaction hashes
in order, 794 receipts across the last eight blocks and 239 receipts
at finalized block 3,798. The Beacon API confirmed [block 3,768 at
slot 3,777](docs/orb-devnet-2-finality-3768.json).

At 03:36 UTC on January 2, native execution and LEVM at `6e4a542`
reached the observed head at 3,768. Both executed 93 more blocks with
15,507 transactions. Public RPC matched the block and transaction hashes
in order, 1,102 receipts from the last eight blocks and all 227 receipts
at finalized block 3,703. The Beacon API confirmed [block 3,675 at slot
3,682](docs/orb-devnet-2-finality-3675.json).

At 03:17 UTC on January 2, native execution and LEVM at `214b6d1`
reached the observed head at 3,675. Both executed 97 more blocks
with 15,157 transactions. Public RPC matched the block and transaction
hashes in order, all 1,264 receipts from the last eight blocks and the
empty receipt list at finalized block 3,608. The Beacon API confirmed
[block 3,578 at slot 3,585](docs/orb-devnet-2-finality-3578.json).

At 02:58 UTC on January 2, native execution and LEVM at `a9a942a`
reached the observed head at 3,578. Both executed 93 more blocks
with 15,829 transactions. Public RPC matched all transaction hashes
in order and the last eight blocks of receipts and logs. Both clients
and RPC returned no receipts for finalized block 3,512. The Beacon API
confirmed [block 3,485 at slot 3,492](docs/orb-devnet-2-finality-3485.json).

At 02:39 UTC on January 2, native execution and LEVM at `a20a9f6`
reached the observed head at 3,485. Both executed 98 more blocks
with 16,625 transactions. Public RPC matched all transaction hashes
in order, all 1,184 receipts from the last eight blocks and all 213
receipts at finalized block 3,417. The Beacon API confirmed [block
3,387 at slot 3,393](docs/orb-devnet-2-finality-3387.json).

At 02:19 UTC on January 2, native execution and LEVM at `a20a9f6`
reached the observed head at 3,387. They executed 71 more blocks with
10,638 transactions. Public RPC matched all transaction hashes in
order, the last eight blocks of receipts and all 131 receipts at
finalized block 3,321. The Beacon API confirmed [block 3,316 at slot
3,322](docs/orb-devnet-2-finality-3316.json).

At 02:05 UTC on January 2, native execution and LEVM at `47fe83e`
reached the observed Orbit head at 3,316. Both executed 120 more
blocks with 21,510 transactions. Public RPC matched all transaction
hashes in order and the receipts and logs for the last eight blocks.
Finalized block 3,225 had no receipts on either backend or public RPC.

At 01:41 UTC on January 2, native execution and LEVM at `29de3bc`
reached the observed head at 3,196. Both executed 96 more blocks and
16,145 transactions. Public RPC matched all 502,117 transaction
hashes in order. Receipts matched on both backends for the last eight
blocks and all 169 transactions at finalized block 3,129. The Beacon
API confirmed [block 3,100 at slot 3,106](docs/orb-devnet-2-finality-3100.json).
At 02:00 UTC, a [follow-up check](docs/orb-devnet-2-finality-3196.json)
confirmed finality for block 3,196 at slot 3,202. The hash and state
root matched the block both backends had executed.

At 01:22 UTC on January 2, native execution and LEVM at `29de3bc`
reached the observed Orbit head at 3,100. The 96 new blocks carried
17,099 transactions. Public RPC matched all transaction hashes in
order. Both databases matched the last eight blocks of receipts and
all 346 at finalized block 3,033. The Beacon API confirmed [block
3,004 at slot 3,010](docs/orb-devnet-2-finality-3004.json).

At 01:03 UTC on January 2, native execution and LEVM at `522ed22`
reached the observed head at 3,004. Both executed the same 95 new
blocks and 16,283 transactions. Public RPC matched the ordered hashes
from genesis and both sets of receipts for the last eight blocks and
finalized block 2,937. The Beacon API also confirmed [block 2,909
at slot 2,915](docs/orb-devnet-2-finality-2909.json).

At 00:44 UTC on January 2, native execution and LEVM at `50ff7ad`
matched the observed Orbit head at 2,909. The 98 new blocks carried
14,353 transactions. RPC matched the full ordered history and both
databases matched receipts for the last eight blocks and all 343 at
finalized block 2,841. The Beacon API also confirmed [block 2,811
at slot 2,817](docs/orb-devnet-2-finality-2811.json).

On January 2 the Beacon API confirmed [block 2,738 at slot
2,744](docs/orb-devnet-2-finality-2738.json). At 00:24 UTC, native
execution and LEVM at `62b5ab1` reached 2,811 after executing 73 more
blocks, 12,536 transactions and 3,561,969,328 gas. Public RPC matched
the full ordered transaction history. Both databases matched RPC
receipts for the last eight blocks and all 139 at finalized block 2,745.

At 00:09 UTC, native execution and LEVM reached block
2,738. Both agreed on 131 new blocks, 20,230 transactions and
5,732,362,118 gas. Public RPC matched all 425,701 transaction hashes in
order. Both databases matched receipts by height and hash for the last
eight blocks and all 312 receipts at finalized block 2,649.

At 23:43 UTC, native execution and LEVM at `6b38b8c` agreed on another
122 blocks, 19,999 transactions and 5,772,365,417 gas. Both reached
the observed head at 2,607. Public RPC matched all 405,471 transaction
hashes in order. The receipt check used a persistent HTTPS connection
and matched both lookup forms for the last eight blocks and all 228
receipts at finalized block 2,521.
At 23:59 UTC the Beacon API confirmed [block 2,607 at slot
2,613](docs/orb-devnet-2-finality-2607.json) as finalized. Public RPC
returned the saved hash and state root by both height and hash.

At 23:19 UTC, native execution and LEVM at `a5a3215` agreed on 366 new
blocks, 57,218 transactions and 16,284,833,950 gas. The public RPC
matched the full ordered transaction history through 2,485. Both databases
also matched RPC receipts by height and hash over the last eight blocks
and at finalized block 2,393. A separate receipt audit saved progress
through block 1,282 before its time limit.
At 23:33 UTC, the Beacon API confirmed [2,485 at slot
2,491](docs/orb-devnet-2-finality-2485.json) as finalized. Public RPC
matched its hash and state root by both height and hash.

At 22:06 UTC, build `8cce2e2` advanced both databases from 2,055 to
2,119 over peer sync and replay. The two execution paths agreed on
12,172 new transactions. At 22:22 UTC the Beacon API confirmed
[block 2,119 at slot 2,125](docs/orb-devnet-2-finality-2119.json)
as finalized. The public RPC returned the saved hash and state root
when queried by both height and hash.

The [intermediate root comparison](docs/orb-devnet-2-roots-2119.json)
reopened both databases and called `debug_intermediateRoots` at blocks
2,112 through 2,119 and finalized block 2,041. Native execution and LEVM
agreed on 1,683 roots and three empty blocks. Each digest covers the
compact JSON result array or `null`. Public RPC provided the block and
receipt comparisons. The intermediate roots were compared locally
between the two implementations on the Linux VM.

The 19:47 run advanced both execution paths by 45 blocks over peer
sync. Native execution and LEVM agreed on 6,215 new transactions and
1,734,091,605 gas. Both matched the RPC head by hash. The beacon API
confirmed block 1,341 as finalized at slot 1,343.

Two [public Snap/2 downloads](docs/peers.md#orbit-devnet-2) independently
reached the same head. After restarting offline, both replicas matched
the stored access lists and receipts from full execution.

## Historical Orbit devnet 1 peer sync

```sh
cmake -S . -B build -DBOGOTA=ON -DNATIVE=ON
cmake --build build -j 6
python3 tools/orbit_sync.py build/eth-cpp --jobs 6 --audit > imports.txt
```

The helper pins the chain and fork choice, downloads blocks over RLPx, executes from genesis, checks the resulting head against the public RPC and verifies the finalized block against the beacon API. Rerun to catch up. The [December 31 dual replay](docs/orbit-continuation-18438.json) verified **18,438 blocks and 5,576,936 transactions** after genesis. A separate [public Snap/2 recovery test](docs/orbit-snap-18438.json) restored both damaged pages and reached the same head. See [the Orbit guide](docs/orbit.md) for serving, optional discv4 discovery, cache verification, native replay and fork coverage.

## Reproduce conformance results

```sh
build/eth-cpp fixtures --jobs 4 fixtures/blockchain_tests_engine_reorg
python3 tools/eest.py build/eth-cpp fixtures --jobs 8
```

The second command enforces the expected counts of seven suites from [execution-specs tests@v21.0.3](https://github.com/ethereum/execution-specs/releases/tag/tests%40v21.0.3). See the [test matrix and commands](docs/conformance.md) for Hegotá, RPC, peer and external client tests. The [earlier results](docs/results.md) include the archive digest.

## Download the reference sources

```sh
python3 tools/references.py
```

The downloader checks out 28 revisions in `.cache/refs` and checks each HEAD and working tree. Access to the private eth-rattle reference requires an authorized Git credential. The C++ build fetches its own pinned dependencies. The optional RLPx helper uses only the pinned Geth checkout. Chain data, keys, reference sources and binaries stay outside Git.
