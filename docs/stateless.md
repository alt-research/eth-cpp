# Stateless Engine execution

The authenticated Engine listener supports Geth's [`engine_executeStatelessPayloadV1` through `V5`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/witness.go#L177-L335). These methods compute the post-state and receipts roots from a payload and an execution witness. A node can perform this check without importing the payload or having its parent in the local chain.

## Calling the methods

Pass the arguments for the corresponding `engine_newPayload` version, followed by a final `0x`-prefixed RLP witness. The first argument is always the payload.

| Version | Fork | Arguments after the payload |
| --- | --- | --- |
| V1 | Paris | witness |
| V2 | Paris or Shanghai | witness |
| V3 | Cancun | expected blob hashes, parent beacon block root, witness |
| V4 | Prague or Osaka, including BPO upgrades | expected blob hashes, parent beacon block root, execution requests, witness |
| V5 | Amsterdam or Bogota | expected blob hashes, parent beacon block root, execution requests, witness |

The payload must still contain 32-byte `stateRoot`, `receiptsRoot` and `blockHash` fields. Set the first two to zero before replay, as in [Geth's fork tests](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/witness_fork_test.go#L224-L253). The caller must compare the returned roots with trusted commitments. Stateless execution does not authenticate the supplied block hash or establish canonicality. Standard `engine_newPayload` calls still check all three commitments. On Bogota, submit through V6 to evaluate the inclusion list. The stateless V5 extension only checks execution.

A successful response contains `status: "VALID"`, `stateRoot`, `receiptsRoot` and `validationError: null`. A failed execution or unusable witness returns `INVALID` with zero roots and a diagnostic. Malformed arguments return JSON-RPC error `-32602` and an unsupported fork returns `-38005`.

## Building a payload with a witness

Use [`engine_forkchoiceUpdatedWithWitnessV1` through `V4`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/witness.go#L37-L68)
with the same fork choice and payload attributes as the corresponding
ordinary method. A null attributes argument only updates fork choice.
For a build, fetch the payload by its returned ID. The [envelope](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/miner/payload_building.go#L180-L199)
carries a top-level `witness` field alongside `executionPayload`.

| Fork | Fork choice with witness | Fetch envelope | Execute statelessly |
| --- | --- | --- | --- |
| Paris | V1 or V2 | getPayloadV2 | V1 or V2 |
| Shanghai | V2 | getPayloadV2 | V2 |
| Cancun | V3 | getPayloadV3 | V3 |
| Prague | V3 | getPayloadV4 | V4 |
| Osaka and BPO upgrades | V3 | getPayloadV5 | V4 |
| Amsterdam or Bogota | V4 | getPayloadV6 | V5 |

On Paris, `getPayloadV1` returns only the execution payload. Use V2 for
the witness. On Bogota, the V4 witness extension accepts no inclusion
list. Use ordinary `forkchoiceUpdatedV5` for a proposal with a list.

Repeating the same witness request keeps the same ID. Ordinary and witness
proposals have distinct IDs so a previously cached ordinary proposal
cannot suppress the witness. If a late pool transaction changes a live
proposal, the builder replaces the envelope and witness together. Fetching
the proposal freezes both.

## Witness format and isolation

Obtain the opaque bytes from the `witness` field of a valid `engine_newPayloadWithWitness` response. Geth's [ExtWitness](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/stateless/encoding.go#L72-L98) is an RLP list containing four lists in order.

* Headers are embedded RLP lists. They must form a contiguous chain ending at the payload's parent. The client orders them by height and checks the parent hashes.
* Contract code and trie nodes are separate lists of byte strings. The client indexes their contents by hash for this request.
* Keys are byte strings reserved for metadata. Supply an empty list when unused.

The client limits a witness to 16 MiB, 256 headers and 262,144 combined code, state and key entries. The Engine HTTP request limit of 32 MiB includes the payload, hex encoding and JSON. A witness above the byte limit returns `-38004` when the request reaches the method.

All state reads and writes use a temporary store. Missing nodes, code or required block hashes fail replay even when the local database contains them. The client checks the parent relationship, block header rules, signed transactions, withdrawals, gas, bloom, blob hashes, execution requests and block access list as applicable. Replay leaves the database, canonical head, invalid-block cache and transaction pool unchanged.

## Replaying eth-rattle witnesses

The [Linux replay](mainnet-rattle-26744347.json) used a running eth-rattle
v0.3.0 node and a finalized mainnet hash independently checked through
PublicNode. Both builds at `247f66b` replayed blocks **26,744,338–26,744,347**
with 2,977 transactions and 306,051,325 gas. The native build used the
node's raw blocks and witnesses. The build with LEVM enabled repeated the
check offline on the same files. Both use the evmone path for these
pre-Bogota blocks. The block hashes, parent hashes, gas, transaction
counts, state roots and receipts roots matched the public RPC for all
ten heights. The driver walks backwards from a trusted hash. These
results cover one linked range independently of the archive replay.

At block 26,744,346 both earlier builds at `27fb73f` reported missing
code. An accepted EIP-7702 authorization in transaction 113 (zero-based)
installed a delegation designation. A call to a different account
needed identical bytes before that transaction's final state diff.
[Eth-rattle's witness collector](https://github.com/alt-research/eth-rattle/blob/fe7101362970384fb126941cd28256f80a80c831/crates/evm/src/state.rs#L1995-L2007)
omits code already produced during execution. The C++ witness store
now retains the generated bytes by their actual hash when evmone
installs the designation. Only a matching code hash can retrieve them.
The authorization rules, account updates and persistent database are
unchanged.

Both builds passed the original witness without adding code to the file.
The [regression test](../tests/wallet.py) also checks that omitting the
designation without an authorization, or omitting the delegate's
runtime code, still stops replay. Both builds passed all 24 CTest targets.
The [driver](../tools/replay_rattle.py) rejected a missing cache entry, a
symlink, a wrong anchor, a wrong cached parent and a request that would
cross the configured space reserve.

### Code produced during a transaction

The [next 222 heights](mainnet-rattle-26744569.json) ran from 26,744,348
through 26,744,569. Both builds at `743d0e7` passed 221. At 26,744,415
a contract needed the same 171 bytes of runtime code that a successful
creation had already deposited elsewhere in the transaction. Both builds
reported the hash as missing. Both [updated builds](../src/world.cpp)
at `9f0407b` replayed the original file with one and two workers, matching
464 transactions and 48,353,250 gas. PublicNode and Blast returned the
same block hash, parent hash, state root, receipts root, transaction
count and gas.

The stateless store now saves the bytes under the code hash computed at
successful CREATE or CREATE2 deposit. Account changes still follow the
EVM journal. A later revert can undo an account change without changing
the bytes identified by the hash. A failed constructor cannot supply
runtime code. The [tests](../tests/wallet.py) exercise both creation
opcodes, rollback, failed initialization and an absent factory.

Both builds at `9f0407b` then passed [125 consecutive blocks](mainnet-rattle-26744694.json)
through the independently pinned finalized hash at **26,744,694**.
These added 40,028 transactions and 3,798,040,608 gas. Across all three
ranges the 357 linked blocks contain 109,043 transactions and
10,693,484,135 gas. That total combines revisions. The node had pruned
the states needed to begin repeat runs at 26,744,348 and 26,744,473.
Stateless replay checks the supplied witnesses separately from building
the local mainnet database from genesis.

### Reusing a witness cache

On a Linux test VM, set `CACHE` to a directory of files named
`NUMBER.json`. Set `HEIGHT` and `HASH` to a finalized height and its
independently verified block hash. Both binaries must accept the same
file and report the expected height, exact hash and equal gas. The
driver takes the next expected parent from the raw block just checked.

```sh
python3 tools/replay_rattle.py "$NATIVE" --compare-client "$LEVM" \
    --cache "$CACHE" --end "$HEIGHT" --end-hash "$HASH" --count 10 --offline
```

With a running local eth-rattle user RPC on that VM, replace `--offline`
with `--port "$PORT" --stream`. The driver fetches missing inputs by
block hash. It removes a freshly fetched file only after verification
and keeps all existing cache entries. A failed check leaves the new
input under a unique `pending-NUMBER-*.json` name and prints its path
to standard error. Omit `--stream` to keep new verified files for
offline use. Omit `--compare-client` for a single binary.

To join the next range, pass the previous range's verified tip as
`--parent-hash` and set `--count` to the difference in heights.
This checks the lower boundary as well as the pinned end hash. With
`--port` and both hashes, add `--oldest-first` when the provider
prunes recent state. The driver walks headers backwards by hash,
keeps only their hashes, then executes the oldest inputs first. It
checks each raw block's hash and parent against that plan. A header
by itself cannot establish finality. Only advance the saved tip after
the whole command succeeds, since a failure may leave partial output.

At `9f0407b` the [streaming run](mainnet-rattle-26744757.json) verified
**26,744,695–26,744,757** on both builds against the same independently
pinned finalized hash. The 63 blocks added 19,016 transactions and
1,955,795,627 gas. Both builds also replayed the ten cached files
offline. The stream left no files in its separate, initially empty
directory. The linked ranges through that endpoint cover 420 blocks
across three revisions, 128,059 transactions and 12,649,279,762 gas.

Both builds at `19eb9a7` checked [122 more blocks](mainnet-rattle-26744879.json)
through 26,744,879 in descending order, then [17 blocks](mainnet-rattle-26744896.json)
in ascending order. The ascending run pinned the prior hash, fetched
headers by hash and verified each raw parent before releasing its
witness. It also reproduced the ten offline results. Both runs selected
the public RPC's latest block and rechecked that same numbered block
after execution. At the last recheck the head was 26,744,898 and the
finalized height was 26,744,820. The 559 linked blocks through
**26,744,896** include a provisional suffix and span four revisions,
169,216 transactions and 16,789,336,468 gas.

The next [20 blocks](mainnet-rattle-26744916.json) connected that
provisional suffix to the independently observed finalized block at
**26,744,916**. The previous tip matched by number before replay. The
two builds verified the connecting parent and every intervening block.
After replay, both nodes reported finality through the selected height
and agreed on its hash. The linked sample now contained 579 blocks,
174,805 transactions and 17,373,774,346 gas across four revisions.

## Reproducing the cross-client check

From the repository root, use the Geth checkout pinned in [references.lock](../references.lock), with its Go dependencies available locally.

```sh
GOPROXY=off go -C .cache/refs/go-ethereum build -mod=readonly -buildvcs=false -p 2 \
  -o "$PWD/.cache/geth-witnesses" "$PWD/tools/geth/stateless/main.go"
GOMAXPROCS=2 python3 tools/geth_stateless.py build/eth-cpp .cache/geth-witnesses
ctest --test-dir build -R '^engine$' --output-on-failure
```

The [Go helper](../tools/geth/stateless/main.go) imports Geth's [devp2p chain](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata) in memory and generates each witness. The [driver](../tools/geth_stateless.py) sends it to a fresh C++ process that remains at genesis. In the reverse direction another C++ process imports the same payloads and Geth [executes each C++ witness](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/stateless.go#L35-L100). Both directions blank the input roots and compare both computed roots with the original block.

On macOS arm64 and Linux x86-64, native and LEVM-enabled builds each matched all 600 blocks in each direction. The same blocks are used for the existing Geth chain tests. The distribution was 5 V2, 6 V3, 24 V4 and 565 V5 payloads. These Geth fixtures stop at Amsterdam. The [local Engine tests](../tests/engine.py) also cover Paris V1, a Bogota frame, disconnected headers, missing witness data, malformed requests and fork errors.

### Verify proposals with Geth

With the same helper, add `--proposals` to build and verify one additional
proposal at each height before importing the original block.

```sh
GOMAXPROCS=2 python3 tools/geth_stateless.py build/eth-cpp .cache/geth-witnesses --proposals
```

On all four builds, Geth decoded all 600 envelopes, verified their block
hashes and recomputed both roots from the proposal witnesses. The driver
retrieved 5 V2, 6 V3, 6 V4, 18 V5 and 565 V6 envelopes. It reconstructed
the 45 missing blob sidecars from [Hive's fixture blob](https://github.com/ethereum/hive/blob/28abc34dfd2a8199560f0faee3a847a411b88ab4/cmd/hivechain/mod_txinvoke.go#L122-L153)
with Geth's KZG library and checked each commitment against the signed
transaction before submission.

**599 proposals** reproduced the fixture transactions, state and receipt
roots, gas, bloom, withdrawals, requests and access lists where applicable.
The proposal and import witnesses were byte-identical for those blocks.
Block 12 activates Prague. Its parent is still in Cancun, so [head-based
pool admission](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/txpool/validation.go#L73-L86)
rejects the type-4 transaction. The test checks that rejection and has Geth
verify an empty alternative proposal at that height. The original three
transactions still run in both directions in the 600-block import test.
