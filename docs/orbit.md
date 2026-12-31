# orb-devnet-1 execution and peer sync

On December 31, 2026, the [dual replay](orbit-continuation-18438.json)
matched the live head at **18,438** at 05:40:54 UTC. Both Linux builds
resumed from copies of the verified databases at 15,459 and executed
2,979 more blocks each. They reused the cached blocks through 18,076.
The LEVM build fetched the new suffix from public peers and the native
build executed the same branch offline. The two canonical audits agreed
with RPC from genesis through 18,438, including **5,576,936 transaction
hashes in order** and 333,322,303,924 gas. The rows through 18,076 matched
the previous run byte for byte. The finalized height at the head check
was 18,346.

At 05:54:58 UTC the [finality check](orbit-finality-18438.json) confirmed
block **18,438** at beacon slot 19,099. The execution RPC returned the same
block by height and hash, and the beacon API reported finalized execution
with optimistic execution disabled. The live head had advanced to 18,506.

The [public Snap/2 recovery test](orbit-snap-18438.json) passed at the
same head. It started during the second execution so the peer could
still serve the base state. The test interrupted the replica twice,
damaged one account page and one storage page, and verified that both
repairs reproduced their original SHA-256 digests. It required a matching
completed dual audit before checking the replica offline. See the
[peer test](peers.md#live-orbit-snap2) for the access list and receipt checks.

Earlier that day, [both execution backends](orbit-continuation-18076.json)
matched the live head at **18,076** at 04:28:37 UTC. Every block matched
RPC, including **5,469,376 transaction hashes in order**. Execution used
326,955,479,112 gas. The rows through 17,861 matched the previous run
byte for byte. At 04:44:21 UTC the [finality check](orbit-finality-18076.json)
confirmed block 18,076 at slot 18,737. The RPC lookups by height and hash
agreed and the beacon API reported finalized, non-optimistic execution.

The separate Snap/2 recovery test failed. After the first interruption
at target 18,073, the test damaged two staged pages. The replica installed
a snapshot at 18,011 with zero access lists and published 18,075 before
the test could interrupt it again. This run did not demonstrate recovery
of the staged pages or reuse of the original pivot.

The [previous dual replay](orbit-continuation-17861.json)
matched the live head at **17,861** at 03:45:25 UTC. They agreed with RPC
on all **5,405,714 transaction hashes in order** and used 323,235,685,254 gas.
The import rows through 17,680 matched the previous run byte for byte.
At 04:00:26 UTC, the [finality check](orbit-finality-17861.json) matched
block 17,861 by height and hash and confirmed its finalized beacon block
at slot 18,521 with optimistic execution disabled. The head was then 17,936.

That run's interrupted Snap/2 test stopped before node startup because
the remote test directory lacked `tools/orbit.py`. The full replay reports
above cover block execution and RPC checks only.

The [earlier dual replay](orbit-continuation-2660671.json)
matched the live execution head at **17,680** at 03:08:29 UTC. Both audits
matched the RPC history from genesis through that block, including
**5,351,245 transaction hashes in order** and 319,980,067,070 gas.
The finalized height at the recheck was 17,614.

At 03:27:30 UTC a [follow-up check](orbit-finality-17680.json) confirmed
that **17,680 had finalized**. Both RPC lookups matched the recorded block,
and the beacon envelope at slot 18,337 matched its height, hash and state
root with optimistic execution disabled. The network head had advanced
to 17,774. The replay covers the earlier head.

Both [Linux builds](linux-2660671.json) resumed from copies of the verified
databases at 15,459. The LEVM build fetched blocks over ETH/72. The native
build replayed the cached branch offline. Each executed 2,221 more blocks
and 662,528 more transactions. The two audits preserved the earlier rows
byte for byte and produced the same new rows. The RPC comparison reused
checked finalized responses and queried the remaining heights.

To check whether a recorded head has since finalized, pass the saved
dual replay report to [orbit_finality.py](../tools/orbit_finality.py).
The command reads the report once, checks the block by hash and height
and requires a finalized beacon envelope with optimistic execution disabled.
It waits 30 seconds between attempts while finalization is pending.

```sh
python3 tools/orbit_finality.py docs/orbit-continuation-2660671.json --attempts 48
```

## Earlier run through 15,459

The [Dec. 30 continuation](orbit-continuation-81065d5.json) reached the
live head at **15,459** at 19:41:54 UTC. The two execution databases
agreed with the public RPC from genesis through that height, including
all **4,688,717 transaction hashes in order** and 280,860,656,235 gas.
The finalized block at the time was 15,391.

At 20:05 UTC a [second check](orbit-finality-15459.json) confirmed that
**15,459 had finalized**. The beacon payload at slot 16,104 matched the
execution block number, hash and state root with optimistic execution
disabled. RPC queries by hash and by height agreed. The network head had
advanced to 15,578. This check covers finality of the earlier head only.

Both Linux builds at `81065d5` resumed from the previously checked
databases at 13,870. The LEVM build fetched blocks from ETH/72 peers.
The native build executed the same 1,589 new blocks from the local cache
without peer access. Each executed 487,319 additional transactions.
The [wrapper at a1e4237](https://github.com/alt-research/eth-cpp/blob/a1e4237/tools/orbit_sync.py)
checked the finalized envelope before import and again after the head
matched. Both independent audits preserved every prior row. The RPC
comparison reused finalized responses through 13,797 and queried every
later height. The report records the head at the time of the recheck.

## Earlier run through 13,870

The [recorded run](orbit-run.json) reached the live execution head at **block 13,870** on December 30, 2026 at 14:09:05 UTC. The node computed genesis from the allocation and executed all 13,870 descendants in order, including **4,201,398 transactions** and **252,083,158,576 block gas**. The beacon API confirmed the finalized execution block at 13,797. Head and safe blocks can reorganize. The report captures one instant on a moving chain.

| Checkpoint | Execution block | Hash |
| --- | ---: | --- |
| Genesis | 0 | `0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6` |
| Finalized | 13,797 | `0x1ad16163221ac693a20999b1a060489f65f15076f2bed8be48a2a15c6f113ba5` |
| Safe | 13,829 | `0xd0016ab29ed01dc807c3aa30abddee13dc2031b15beedf83ed8faf6697cfc9b9` |
| Head | 13,870 | `0xb7b8e3d46e235802952c09dc99e3c00f0698d2f314759434e644e84cc2e6707e` |

A [later finality check](orbit-finality-13870.json) at 17:33 UTC confirmed
that the executed head at 13,870 had finalized. The execution RPC gave
the same block by hash and height. The beacon envelope at slot 14,440
matched its block number, hash and state root, with optimistic execution
disabled. The public head had advanced to 14,824 and finalized height to
14,758. This check extends the finality evidence for the earlier run.
The 954 subsequent blocks were outside that run.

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

To verify both execution paths as the head advances, build the standalone
client with `-DBOGOTA=OFF` in `build-native` and run the following command.

```sh
python3 tools/orbit_sync.py build/eth-cpp --jobs 6 --connections 3 \
    --verify-with build-native/eth-cpp --verify-data .cache/orbit-native \
    --rpc-cache .cache/orbit --rounds 16 >> imports.txt
```

The second client reads the downloaded blocks offline and maintains its own
database. Both clients audit their canonical chains. The helper compares
each row with its counterpart and the public RPC, rechecking the target
height to detect a reorganization during verification. A changed target
starts a new catch-up round. If the target disappears, the helper checks
whether the latest height has fallen below it while still covering the
finalized checkpoint. A missing finalized block, an RPC error or a
disagreement at an unchanged target fails the run.
On success, `verified.rows` contains one canonical row per
descendant, even if the append-only import log includes replaced blocks.
Check its SHA-256 against `matchingImportRowsSha256` in `synced.json`.
The report records the head observation time and `rpcVerifiedThrough`.
Only finalized heights are eligible for reuse in the RPC cache.
If a finalized entry is missing, the comparison still checks later cached
entries. It requests up to 16 missing heights per batch and compares the
responses in chain order. A cached block that disagrees with the audits
fails the comparison.

An offline comparison used captured Orbit responses from genesis through
15,391. It set the reuse cutoff to 15,359 and left one gap at 8,192.
Both versions read the same audit rows and returned the same digest.
The RPC stub served saved responses and skipped network delays, so these
counts measure request volume only.

| Comparison | Heights requested | RPC batches |
| --- | ---: | ---: |
| Before [542b070](https://github.com/alt-research/eth-cpp/commit/542b0705f51d5f2125e4113e2162d7536b12e14d) | 7,200 | 450 |
| Reuse finalized entries after a gap | 33 | 3 |

To serve a local consensus driver after sync, use the same data directory. The server binds to loopback and generates `jwt.hex` there. An authenticated fork-choice update for a missing head returns `SYNCING` and queues peer retrieval. The client validates missing ancestors and applies the requested head only if that fork choice still stands.

```sh
d=.cache/orbit-node
build/eth-cpp serve --orbit --data "$d" --genesis "$d/genesis.json" --jobs 6 \
    --peers "$d/peers.txt" --transport build/eth-rlpx
```

## What the run checks

The current [sync wrapper](../tools/orbit_sync.py) confirms the finalized
checkpoint with the beacon API **before each import**, including on resume.
The client can persist the finalized label even if the head moves during
the import. If the envelope is optimistic or still awaiting finality, the
wrapper waits and fetches a new fork choice within the round limit. A
conflicting payload stops the run. Once the execution head matches, the
wrapper checks the beacon envelope again before replay or publication.

1. The [public EL RPC](https://rpc.orb-devnet-1.ethpandaops.io/) supplies chain ID 708091751, genesis identity and the finalized, safe and latest anchors. The wrapper rechecks the selected height and latest hash after import. The default is six catch-up rounds. The recorded run allowed 16 rounds for the local catch-up and 40 for the fresh Linux sync. It also checks the finalized slot, height, hash, state root and finalized/non-optimistic flags in the [beacon payload envelope](https://beacon.orb-devnet-1.ethpandaops.io/eth/v1/beacon/execution_payload_envelopes/14367).
2. [The C++ downloader](../src/sync.cpp) verifies [ETH/69–72](https://github.com/ethereum/network-specs/blob/master/execution/eth.md) status, network, fork ID and genesis. It follows the requested hash backward to a known ancestor and validates the headers in forward order. It checks transaction and withdrawal roots before caching bodies. The [transport](../tools/geth/rlpx/main.go) uses Geth libraries for RLPx authentication, encryption, compression, devp2p Hello and optional discovery. Neither a Geth node nor a state snapshot is needed.
3. The client re-executes from the parent trie. It checks header fields, parent links, signatures or frame authorization, transactions, withdrawals, gas and blob gas, receipt root, bloom, execution requests, block access list and state root. Failed imports cannot become canonical. The public RPC supplies no bodies, receipts, post-state or witnesses to the peer import path.
4. The optional read-only audit walks all canonical entries, verifies the stored headers, bodies, receipt roots, sender counts, transaction IDs, access list hashes, root trie objects and fork-choice labels. It reports Keccak-256 of the concatenated 32-byte block hashes in height order, including genesis. This storage check complements execution. It does not traverse every stored trie node.
5. An independent per-height RPC check matched genesis and every imported block hash, parent link, state root, gas total, transaction count and ordered transaction IDs through 13,870. It reused checked finalized RPC responses through 13,487 and queried every later height by number. The [signed frame test](../tests/bogota_tracing.py) separately covers EIP-8141.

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
        --db "$d/$b-replay.sqlite" --jobs 6 --height 13870 \
        --hash 0xb7b8e3d46e235802952c09dc99e3c00f0698d2f314759434e644e84cc2e6707e \
        > "$b.rows" || exit 1
done
python3 tools/compare_orbit.py docs/orbit-run.json build.rows build-native.rows
# Optional public RPC comparison, reusing finalized captures from tools/orbit.py.
python3 tools/compare_orbit.py docs/orbit-run.json build.rows build-native.rows \
    --check-rpc --rpc-cache .cache/orbit --save-finalized
```

The two canonical audit logs matched at every height from 1 through 13,870. The SHA-256 digest of the matching rows was `3a3f85463a1b2090b631d91015c0da160fe7d5dc2cb3d45718c8a7fb106c1af2`. Each line uses a single space between fields and a final LF. The database report separately commits to the sequence of binary block hashes.
Both clients also compute `sha256OfOrderedTransactionHashes` by feeding
the 32-byte IDs into SHA-256 in canonical block and transaction order,
excluding genesis. Type 6 uses the frame transaction ID. With `--check-rpc`,
the comparison computes the same digest from RPC transaction hashes
and checks each block’s transaction count. The original five-column rows
are unchanged. Reports without that digest support the earlier count check.

A separate x86-64 Linux dev VM started with a fresh database and an empty block cache. The build at `eccd089` fetched the chain over ETH/72 with three outbound connections. At 18:58:05 UTC the peer import and database audit covered 8,235 descendants, 2,494,028 transactions and 151,362,244,502 gas. Every row matched both local execution paths. The [Linux report](conformance.json) records the binary digest, checkpoints and import digest.

A second Linux sync used the standalone C++ build at `2ae4356`, with an empty cache and database. It independently downloaded and executed 8,433 blocks and 2,553,616 transactions over ETH/72. Every audited row matched the two local histories. The [Linux report](conformance.json) includes this run under `linuxNativePeerSync`.

At [`e11c794`](https://github.com/alt-research/eth-cpp/commit/e11c7942182effa577fe065ca60a28d6974f0053), a Linux VM
resumed both its genesis sync and its offline replay after separate
reboots. The client reused blocks downloaded during the same run. LEVM and
the standalone C++ backend independently executed 9,987 blocks containing
3,024,117 transactions and 182,597,391,363 gas. Both canonical audit
logs matched the macOS prefix byte for byte. The public RPC comparison
also checked every ordered transaction hash. See `linuxDualPeerSync` in
the [Linux results](conformance.json) for the checkpoints and binary hashes.

The [December 30 Linux continuation](https://github.com/alt-research/eth-cpp/blob/c8efb0d/docs/orbit-run.json) started at block
9,987. The two builds at [0443ced](https://github.com/alt-research/eth-cpp/commit/0443cedb73c365daf9837f3d861f6679dc4ca30f)
added 1,804 blocks and 546,406 transactions. The first used three ETH/72
connections. The second executed the downloaded blocks offline. Both
audits agreed with the [earlier macOS record](https://github.com/alt-research/eth-cpp/blob/9ceeb4a/docs/orbit-run.json)
through 10,584 and with RPC through 11,791. The pinned tip was still
canonical when the RPC comparison finished at 07:27 UTC.

The [next Linux run](https://github.com/alt-research/eth-cpp/blob/cb907a0/docs/orbit-run.json) used both builds at
[cf79b28](https://github.com/alt-research/eth-cpp/commit/cf79b280f7ddefe5fe85922c6441875510817e58).
It added 169 blocks and 53,526 transactions. A second read of all
canonical rows matched the previous 11,791 rows byte for byte and the
two executions agreed through block 11,960. The public RPC comparison
finished at 07:43 UTC. The report records both binary digests.

The [following comparison](https://github.com/alt-research/eth-cpp/blob/e8147b3/docs/orbit-run.json) used the two Linux builds at
[24a212a](https://github.com/alt-research/eth-cpp/commit/24a212aa6f9e0f1a804407ff324dc7ed39c8ac4f).
It added 77 blocks, 22,583 transactions and 1,344,212,640 gas. All 11,960
prior rows remained byte-identical. The beacon API confirmed block 11,954
at slot 12,479. The RPC comparison completed at 07:54 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/837c7eb/docs/orbit-run.json) used both Linux builds at
[1d58193](https://github.com/alt-research/eth-cpp/commit/1d5819345b82efc49d195caef5c09fdaf85c4358).
It added 103 blocks, 30,513 transactions and 1,796,648,691 gas.
All 12,037 prior rows remained byte-identical. The beacon API confirmed
block 12,050 at slot 12,575. The RPC comparison completed at 08:19 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/792f152/docs/orbit-run.json) resumed from block 12,140 with
both Linux builds at [5897bc4](https://github.com/alt-research/eth-cpp/commit/5897bc4e8f6cc4cbee07b5c2f00cad489239a1b5).
They added 168 blocks, 50,970 transactions and 3,023,909,906 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 12,240 at slot 12,767. The RPC comparison finished at 08:56 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/c564e41/docs/orbit-run.json) resumed from block 12,308 with
both Linux builds at [eb58ba7](https://github.com/alt-research/eth-cpp/commit/eb58ba7c0d0b7c75237795e1bf92dd3e821cfb2e).
They added 171 blocks, 51,744 transactions and 3,069,907,875 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 12,399 at slot 12,927. The RPC comparison finished at 09:31 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/912752a/docs/orbit-run.json) resumed from block 12,479 with
both Linux builds at [6ee3009](https://github.com/alt-research/eth-cpp/commit/6ee3009082c928e5adaff2c019d4cf44c4fca66f).
They added 235 blocks, 70,689 transactions and 4,174,235,911 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 12,648 at slot 13,183. The RPC comparison finished at 10:25 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/6bdf0a7/docs/orbit-run.json) resumed from block 12,714 with
both Linux builds at [f6196f1](https://github.com/alt-research/eth-cpp/commit/f6196f104bdd1f13ab196a2ad85f4ad1093d2d92).
They added 226 blocks, 69,102 transactions and 4,077,828,680 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 12,864 at slot 13,407. The RPC comparison finished at 11:07 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/05e0f5d/docs/orbit-run.json) resumed from block 12,940 with
both Linux builds at [bf2ee76](https://github.com/alt-research/eth-cpp/commit/bf2ee76a5185d9dc45baf833f3606a2ab6bb7614).
They added 64 blocks, 19,034 transactions and 1,119,476,725 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 12,928 at slot 13,471. The RPC comparison finished at 11:11 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/a26c842/docs/orbit-run.json) resumed from block 13,004 with
both Linux builds at [94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5).
They added 100 blocks, 31,203 transactions and 1,845,815,832 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 13,019 at slot 13,567. The RPC comparison finished at 11:41 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/ccd2858/docs/orbit-run.json) resumed from block 13,104 with
both Linux builds at [94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5).
They added 113 blocks, 33,887 transactions and 2,001,790,191 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 13,143 at slot 13,695. The RPC comparison finished at 12:07 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/e88b8af/docs/orbit-run.json) resumed from block 13,217 with
both Linux builds at [94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5).
They added 122 blocks, 36,859 transactions and 2,189,378,335 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 13,271 at slot 13,823. The RPC comparison finished at 12:30 UTC.

The [next comparison](https://github.com/alt-research/eth-cpp/blob/acac515/docs/orbit-run.json) resumed from block 13,339 with
both Linux builds at [7d7d41c](https://github.com/alt-research/eth-cpp/commit/7d7d41cbc8e80bc50fa11edd9828474eb7066abe).
They added 219 blocks, 66,723 transactions and 3,890,578,036 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 13,487 at slot 14,047. The RPC comparison finished at 13:23 UTC.

The [latest comparison](orbit-run.json) resumed using copies of the two
databases at block 13,558 on tmpfs. Both closed databases matched the
originals byte for byte before the run. We used
both Linux builds at [dc2ac00](https://github.com/alt-research/eth-cpp/commit/dc2ac00c148de1120b3f950881db06d97eb03255).
They added 312 blocks, 94,042 transactions and 5,600,268,567 gas.
Both audit logs preserved every previous row. The beacon API confirmed
block 13,797 at slot 14,367. The RPC comparison finished at 14:10 UTC.

### Reorganizations during live sync

The latest block changed twice while the clients were catching up. The
original import logs retain both versions of heights 7,960 and 7,964.
The two databases agreed on each replacement. Each canonical audit row was
present in its own execution log and matched the public RPC by height.

For a faster check, run `build/eth-cpp audit DB GENESIS --rows --jobs 4`.
The audit accepts 1 to 64 workers and defaults to one. The sync helper
takes `--audit-jobs` per database, separately from the import worker count.
One SQLite reader checks the canonical path in a single snapshot. Workers
check body, receipt and access list commitments and compute transaction IDs.
The reader consumes results in block order. It groups at most 64 blocks,
closing a group once it reaches 16 MiB of buffered input. A single block
can take the batch above that target.

On the first 1,024 Orbit blocks, [five paired runs](orbit-audit-bench.json)
on a shared Mac took a median 1.54 s with one worker and 0.64 s with
four. Median CPU time was 0.85 s and 0.87 s respectively. Every row
and summary matched the earlier serial implementation. These timings
cover the post-import check on a warm filesystem cache.

Use `--rows` to export one row per canonical descendant in one read-only
snapshot. The JSON audit report goes to standard error. Check the exit
status before using the rows. A failed audit can leave a partial file.

```sh
build/eth-cpp audit .cache/orbit-node/chain.sqlite .cache/orbit-node/genesis.json \
    --rows >canonical.rows 2>audit.json || exit 1
```

`--save-finalized` publishes verified RPC captures only after both inputs
match the snapshot and every requested block. They contain transaction
hashes and are stored under `checked-headers/`, separately from full
transaction captures in `blocks/`. When the snapshot has an ordered
transaction digest, the verifier also creates hash-only copies of finalized
full captures. Subsequent audits prefer the smaller files and still
recheck every hash. A mismatched digest or extra audit row prevents
publication. Each run fetches heights above the recorded finalized block
again.

An offline comparison through height 8,736 checked all 2,644,293 transaction
hashes on macOS arm64. The cache held full transactions through 7,259 and
hashes through the recorded finalized block at 8,660. The remaining 76
responses came from later finalized RPC captures, with the usual delay
between batches. Over three alternating pairs the median comparison
fell from 12.012 s to 4.195 s after creating the smaller files. The first
run that built them took 19.182 s. These timings exclude EVM execution,
database audits and live RPC latency.

## Replay full RPC transactions

The [RPC capture tool](../tools/orbit.py) can replay a finalized prefix
without the peer database. Use a separate directory for full transactions.

```sh
python3 tools/orbit.py build/eth-cpp --cache .cache/orbit-full --to 10
python3 tests/orbit.py build/eth-cpp --cache .cache/orbit-full
```

The [replay code](../src/orbit.cpp) checks each transaction's block number,
block hash and index before reconstructing the signed bytes. The transaction
hash alone cannot detect a wrong block number or a conflicting deprecated
`v` field alongside `yParity`. Blob hashes and authorizations must use
JSON arrays. The [offline test](../tests/orbit.py) compares one and six
execution workers and checks that changing these fields stops the replay
at the affected block.

On December 31, the native build and the LEVM build at `2660671` produced
identical output rows from genesis through block 201 on the same RPC
capture. This covered 21,159 transactions of types 0 through 4 and
3,549,966,846 gas. The SHA-256 of the 202 lines was
`801a694d02eef7aebdc229c0a4b818ec00813fb7f579dac697ee5a31ae4edbfc`.
The capture contained no type-6 transactions.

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

Both releases completed with zero failures and zero skips on each of the native C++ and LEVM builds. Their coverage overlaps. [Engine X](conformance.md#execution-specifications) replays the payload graphs with shared genesis allocations and separate state overlays. The fixture peer uses supplied blocks. The live test exercises actual network retrieval.

The Bogota build embeds [Ethrex LEVM](https://github.com/lambdaclass/ethrex/tree/4ee3793b10c305a519d10958c0822286b0fba4cd) through a [synchronous interface](../bogota/src/lib.rs). It reads the C++ parent state and returns changes for independent trie application. This covers frame transactions, protocol verifiers, post-quantum verification, system requests and the fork's EVM changes. The C++ client indexes type-6 transactions by their proof-aware identifier, exposes per-frame receipt data and uses LEVM for admission checks, calls and estimates. The comparison with eth-rattle used revision `b4d95b1b028085e20501f8908f556bcd1f804ec1`, especially its frame handling, call journal, execution tests and `crates/p2p/src/eth.rs`.

The standalone C++ path includes the Orbit registration queues, ECRECOVER account checks, SENDALL, VOUCH and delegation handling. Blocks 10, 201, 2,390 and 3,122 exposed differences during development. The [native frame path](frames.md) passed the pinned frame and verifier tests. Serving Orbit uses `--orbit` with either the Bogota build or the experimental standalone build with `ETHCPP_NATIVE_BOGOTA=1`.

The checker records a run only when the beacon envelope matches the execution checkpoint and the beacon endpoint reports finalized, non-optimistic execution. An optimistic response triggers a bounded retry that rechecks fork choice. A mismatched hash or state root fails immediately.

The client depends on external fork choice. It does not independently verify beacon consensus, finality proofs or blob availability. The recorded replay uses full sync with up to three outbound connections. The [peer service](peers.md) also supports ETH/69–72, transaction gossip and a separate Snap bootstrap mode. The proposal builder can trim a stale pool prefix. Production pruning, complete JSON-RPC compatibility and wider network testing remain open. Keep funded validators disconnected.
