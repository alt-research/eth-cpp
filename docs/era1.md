# Mainnet history from local archives

The C++ history importer reads a concatenated RLP stream of Ethereum blocks.
The optional archive converter uses the [pinned Geth readers](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/era)
for Snappy, Era1 and ERE. Go is needed to build the converter. A temporary
Go source overlay gives it access to Geth's internal packages and leaves the
reference checkout clean. The C++ client has no Go dependency for RLP import.

## Reproduce the first 24,575 children

Run from the repository root with a configured build directory. The first
reference fetch and Go build may need network access. Set `GOPROXY=off`
for subsequent offline builds once the Go module cache is populated.

```sh
python3 tools/references.py --only ethereum/go-ethereum \
    --only NethermindEth/nethermind --only status-im/nimbus-eth1
cmake --build build --target eth-cpp pow-tests
python3 tools/era1.py --genesis .cache/history/genesis.json \
    --chain .cache/history/blocks.rlp
build/eth-cpp history --genesis .cache/history/genesis.json \
    --chain .cache/history/blocks.rlp --data .cache/history/db --jobs 6
```

With no archive arguments the converter checks the three pinned
[Nethermind Era1 samples](https://github.com/NethermindEth/nethermind/tree/c53abeaf17c18e16d3fcb19d8d1a3ebc3d5fa878/src/Nethermind/Nethermind.Era1.Test/testdata/mainnet).
It writes Geth's 8,893-account genesis allocation, preserving terminal total
difficulty as a hex string, and exports blocks 1 through 24,575. Block zero
is checked against mainnet genesis and omitted from the RLP file.

The sample imported from genesis to
`0x6e06861fcf5b367431b78f3bd12e496abe0602a6760db756c37a6445742faae3`.
It covers 24,575 blocks and 2,547 ommers, totaling 27,122 Ethash seals. These
blocks predate the first transaction. Repeating the import against the same
database checks the stored prefix and reports already present blocks.

## State retained during early mainnet import

Before Byzantium each receipt includes the state root after its transaction.
The importer computes every such root and verifies the block's receipt
commitment. After validation it walks new account and storage nodes from
the final block root, including referenced code. It stops at inherited
subtrees. Only objects needed by that block-end state enter the archive
and the cache shared with subsequent blocks.

In a full archive every block-end state remains available for historical RPC. Receipt bytes
are unchanged. A root that appears only between transactions need not have
a standalone trie in the database. Reconstruct such a state by replaying
the transaction prefix from its parent block. This applies to new file
and peer imports. It does not delete existing rows or require a migration.

## Resume from a checked mainnet head

Use `--progress` with either `history --chain` or `tools/history_sync.py`
to monitor long imports without opening the active database. Each SQLite
commit emits a JSON line on standard error with `committed: true`, height,
block hash, state root, total difficulty and counts for that invocation.
The counts reset when the Python driver starts the next import process.
A failed commit emits no update. The usual standard output still reports
the final result. The driver independently reopens each completed batch.

```sh
python3 tools/history_sync.py build/eth-cpp --data .cache/history/db \
    --through 401407 --jobs 6 --batch-eras 4 --min-free-gib 20 --max-seconds 7200
build/eth-cpp history --genesis .cache/history/genesis.json \
    --data .cache/history/db --status
```

The [sync tool](../tools/history_sync.py) downloads temporary Era1 files
from [ethPandaOps](https://data.ethpandaops.io/era1/mainnet/). It takes both
the names and SHA-256 digests from the
[pinned Geth manifest](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/era/eradl/checksums_mainnet.txt).
Pass `--offline DIR` to use existing files with the same checks. The
converter validates the whole archive even when the requested range
starts or ends partway through it. The last supported target for automated
downloads is the terminal PoW block, 15,537,393. A [local ERE
manifest](#continue-through-the-merge) can extend the same job beyond it.

Mainnet history requires explicit Cancun, Prague, BPO1 and BPO2 entries in
`config.blobSchedule`, following the [Geth chain configuration checks](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/params/config.go#L886-L915).
An incomplete schedule could otherwise carry earlier blob limits into
later blocks. The importer checks the schedule before creating the database.

### Reusing an offline conversion

For short verification windows, use one pinned helper and one offline
Era1 directory. For example, on the Linux worker with an empty data
directory and the first archive, use

```sh
python3 tools/history_sync.py "$CLIENT" --data "$DB" --offline "$ARCHIVES" \
    --helper-dir "$HELPER" --helper-sha256 "$DIGEST" --through 8191 \
    --audit-from 1 --window-blocks 256 --commit-interval 128 --min-free-gib 20
```

`--window-blocks` limits each offline Era1 or ERE import and reopen. The commit interval
controls durability within that window. Each window checks the pinned
source bytes again. With `--audit-from`, the driver also compares stored
blocks against that slice of the verified conversion. Repeat the same
audit bounds after an interruption to check the retained prefix before
adding blocks. Omitting `--audit-from` resumes at the durable head and
skips range comparisons.

When an offline batch straddles the stored head, the driver can reuse
one conversion for the prefix audit and the new blocks even without
`--window-blocks`. This requires one archive and a pinned helper.
A batch needing only one export goes straight to the range exporter,
avoiding an in-memory conversion that could exceed the cache limit.

In a [Linux resume benchmark](history-resume-1024.json), each trial
started from an identical database at block 512, audited blocks 1–512,
then executed and audited 513–1,024 with four workers and 128-block
commits. Reusing the conversion gave a **1.30× median paired speedup**.
The four alternating
pairs after warm-up took 6.13–6.91 seconds with two conversions and
4.94–5.27 seconds with one. All prefix and suffix audit results matched.

### Reusing Ethash verification data

With `--audit-from`, add `--audit-import` to have the importer close its
writer and state source, reopen both read-only and audit the new blocks
before it exits. This reuses the immutable Ethash epoch cache. The audit
still verifies every seal and reconstructs the canonical block stream.
The driver independently reopens the tip in another process and compares
the audit digest against the input RLP. It checks any committed prefix
from a previous run before importing the next range.

For a direct `history --chain FILE --audit-import` call, the nested
`audit` covers only the newly imported suffix. A file containing only
already stored blocks fails with `no new blocks to audit`. Use `--audit`
to verify existing data. If the audit fails, durable commits remain in
the database. Repeat the original driver command with the same audit
bounds to check those commits.

On Linux, [four alternating pairs](history-audit-import-6b2d377.json)
compared the two audit modes on blocks 2,506,752–2,508,799 with the
same executable and eight workers. Reopening in the import process
took 8.64–8.70 seconds versus 9.68–9.74 seconds with a separate audit
process, a **1.12×** median paired speedup. Each import used 16 durable
commits. All ten trials including warmups matched the same 2,197 seals,
13,715 transactions, closing audit and digest of 176,764 ordered rows.

A [full epoch 306 check](history-full-audit-6b2d377.json) combined
`--window-blocks 8192` with `--audit-import`. Execution and the window
checks took 23.97 seconds in this single run. A separate closing audit,
fresh export and state walk reproduced the earlier epoch results.
Both audit-mode experiments used the source at `6b2d377` with the
history changes identified by the patch digest in the reports.

Two interruption tests used disposable copies of that same epoch.
When the importer stopped [after commit 6](history-interrupted-8192-6.json),
the driver rechecked the first 768 blocks and imported 7,424 more in
58 commits. When it stopped [after commit 64](history-interrupted-8192-64.json),
the driver rechecked all 8,192 blocks without another commit. In both cases
the independent closing audit matched the uninterrupted run.

### Import window measurements

On Linux, reopening every **1,024 blocks** instead of every 256 improved
median throughput by **2.28×** across [four alternating pairs](history-windows-2508799.json).
The same client replayed blocks 2,506,752–2,508,799 on fresh overlays,
using eight jobs and 16 durable commits of 128 blocks each. Each timed
run included archive conversion, execution, window audits and tip
rechecks. The larger windows took 12.96–13.04 seconds per run compared
with 29.58–29.72 seconds. Both variants reproduced the same full range
audit. Creating the overlay, the separate closing audit and an initial
warm-up pair were outside the comparison. This test used a local Era1
archive and did not measure peer downloads or a full state walk.

On the same range, [four more alternating pairs](history-windows-2048.json)
compared one 2,048-block window with two 1,024-block windows. One window
took 10.17–10.26 seconds versus 12.92–13.00 seconds for two. Median
throughput improved by **1.27×** with the same 16 durable commits,
13,715 transactions and 2,197 seal checks. Both runs in every pair
reproduced the same closing audit. The comparison used eight jobs on
16 pinned CPU cores and excluded the initial warm-up pair.

In [four paired full-epoch imports](history-windows-8192.json) at
`6b2d377`, one 8,192-block window took 24.96–25.17 seconds compared
with 33.59–33.76 seconds for four 2,048-block windows. The median
paired speedup was **1.34×**. Both settings used eight workers, a
1,024 MiB SQLite cache and 64 durable commits on fresh overlays.
The timing includes conversion, execution and the per-window audits.
A separate closing audit matched all 8,192 blocks against the same
export and checked 8,743 seals. Longer windows increase the range to
recheck if a run stops between an import and its audit.

A separate [full epoch 306 replay](history-full-2048.json) used four
2,048-block windows and 64 commits. The import and window checks took
35.86 seconds. Outside that timing, a fresh Era1 export matched all
8,192 blocks, and the reopened state walk reproduced the
[original account and storage counts](mainnet-overlay-2514943.json).

In an [interruption test](history-interrupted-2048.json), the worker
killed a disposable importer after the sixth 128-block commit. The
reopened database ended at block 2,507,519. The driver rechecked all
768 committed blocks, imported the remaining 1,280 in ten commits,
and reproduced the uninterrupted audit through block 2,508,799.

The driver keeps one era in memory, capped at
128 MiB of RLP plus offsets. It only uses the output after the converter
has completed all checks and exited successfully. Larger conversions use
the ordinary range exporter. The cache expires at process exit. For ERE,
the converter checks the trusted final height and hash before the first
window can be used. Changing either value invalidates the cached conversion,
even when the input file and the requested range stay the same.

On [Nimbus's first mainnet ERE](ere-windows-8191.json), reusing the checked
conversion across eight windows cut conversion time from 17.59–18.85
seconds to 4.60–4.97 seconds. Median paired speedup was **3.79×** over
four alternating pairs after a warm-up pair. Both paths rechecked the
archive digest for each window and ran a separate full conversion to
compare the concatenated RLP for blocks 1–8,191. The timings exclude
block execution and database writes.

On a Linux worker the [epoch 301 conversion benchmark](era-slices-2473983.json)
used the same pinned Geth helper and the existing archive for blocks
2,465,792–2,473,983. In each of four alternating pairs it exported
32 windows of 256 blocks and an independent full closing export. Every
output digest matched the [closed audit](mainnet-overlay-2473983.json).
Fresh conversion took a median **90.42 s** across the four runs. Reuse
took **8.83 s**, winning all four pairs with a paired median speedup of
**10.04×**. This measures conversion, helper copies and digest checks.
Block execution, Ethash verification, database writes and state walks
are outside the timing. The original archive replay used fresh exports.

The [benchmark](../tools/bench_era_slices.py) used the conversion code
at `e25521f`. The separate window option was tested on both production
backends at `19eb9a7` with the driver at `3aac5d7`, including a fresh
import, a second pass over a complete database, altered sources,
oversized conversions and a converter that failed after emitting bytes.

The [extended Linux regression](era-windows-0d8fe84.json) on both
`ebede0b` builds checked an interrupted first window. After a commit
at 125 the driver rejected a damaged canonical mapping without advancing
the tip. With the correct mapping restored it audited 1–125, imported
126–127 and then 128–130, checking both parent links. Separate slices
of blocks 8,191 and 8,192 from adjacent archives matched a single
independent two-archive export byte for byte.

```sh
python3 tools/bench_era_slices.py docs/mainnet-overlay-2473983.json \
    --helper-dir "$HELPER" --helper-sha256 "$DIGEST" --offline "$ARCHIVES" \
    --min-free-gib 38 --pairs 4
```

Run `tools/history_sync.py` again with the same arguments to continue.
Close the archive server first. The driver locks the destination's
`history.lock` exclusively and takes a shared lock on the source's
`history.lock` if present. The client inherits both locks, so another
driver cannot take over while a surviving child finishes its commit.
Other writers must honor the same locks. The tool reads the durable
head, imports the next range and reopens the database to check the hash,
state root, height and total difficulty. Standard output contains one JSON
record per completed range and a resume record when reopening existing
data. `--status` checks an existing archive against its genesis and needs
no network or archive input. It does not re-execute historical blocks.

Add `--audit-from N` to compare the stored canonical blocks from N through
`--through`, inclusive, with the verified archive files. For example,
to check from the first child and resume any missing imports, run

```sh
python3 tools/history_sync.py build/eth-cpp --data .cache/history/db \
    --through 401407 --audit-from 1 --jobs 6 --batch-eras 4
```

Choose a start after the base checkpoint and no later than the first
missing block. The driver checks the existing part of the range before
writing any new blocks. It emits `imported: 0` with a nested `audit`
for each existing segment, even when the target was already reached.
Each new import also gets an `audit` after the database reopens. The
[range audit](#audit-a-stored-mainnet-range) checks canonical links and
seals. The driver compares its block stream digest against the uncompressed
archive RLP and checks each new range against the import counts and tip.

Reusing the same start after an interruption also checks any commits
that reached disk before their audit finished. A failed audit stops the
driver and leaves durable commits in place. Rechecking requires the source
archives and extra time for the reads and seal checks. Once a range passes,
you can move the start to the next block. Omit the option for the usual
tip check. Use `--audit-state` separately to walk the state trie.

The driver checks `--min-free-gib` between stages and passes it to the
client. Use matching versions of the driver and client. The default is
20 GiB in the driver. Direct `history --chain` and `sync --mainnet`
commands default to zero, which disables the check. A positive value
checks the database volume before opening it for writes and before
each new commit group. If available space falls below that value, the
client exits before starting the next group. Previously committed groups
remain available for restart. The check follows the database file on disk.

Allow extra room for a whole group of database and WAL growth, concurrent
disk use, downloaded files and decoded RLP. The check cannot reserve
space or prevent an in-progress group from crossing the floor. The time
limit bounds child processes, so a timeout may interrupt an import. SQLite
keeps committed batches. Each batch publishes the blocks and canonical
index together with full synchronization enabled. For a regular file and
multiple workers, one batch of PoW checks can overlap execution. The
importer defaults to a 64 MiB page cache and triggers a WAL checkpoint at
131,072 pages. On a database with 4 KiB pages that is about 512 MiB. Leave
room for the last batch to exceed that threshold. The [checkpoint tests](benchmark-history.md#checkpoint-interval)
measure the additional disk usage and the effect on import time. Keep the
data directory on a filesystem supporting SQLite locking.

On a machine with spare RAM, `--cache-mib 512` gives the SQLite writer
more room to reuse dirty index pages within a group. Both
`eth-cpp history --chain` and `tools/history_sync.py` accept 1 through
16,384 MiB. The setting is a target for that connection's page cache.
Allow additional memory for execution, seal checks and the filesystem.
The setting lasts for the current run and leaves the commit interval,
durability and free-space checks unchanged. See [the mainnet writer
trials](benchmark-history.md#writer-page-cache) for elapsed time, peak
memory and I/O at 64 MiB and 1,024 MiB.

Read-only history connections request mappings of up to 8 GiB on 64-bit
systems and 512 MiB on 32-bit systems. SQLite can impose a lower limit.
Each connection keeps a 64 MiB page cache for unmapped reads, including
WAL pages. Each attached state source opens its own connection.

On the [checkpoint at 2,506,751](mainnet-portable-2506751.json), the
[Linux comparison](state-map-2506751.json) measured **1.165× median
throughput** for an eight-reader state audit. SQLite mapped 2,147,418,112
bytes per reader, up from 536,870,912. The readers share the underlying
file pages. The candidate finished in 29.41–29.52 seconds across four
alternating pairs, compared with 34.04–34.98 seconds for the baseline.
The run excluded one warm-up pair from the timing summary. All ten walks
matched the original state counts and root. The database digest stayed
unchanged. The two portable builds used `81065d5` with only the read-only
mapping change in the candidate. This measures state verification alone.

With the same candidate and checkpoint, [16 readers versus eight](history-readers-2506751.json)
gave **1.725× median throughput** across four alternating pairs after one
warm-up pair. Both settings could use the same 16 CPUs. The 16-reader
walks took 16.63–17.16 seconds, compared with 28.97–29.35 seconds for
eight. All ten walks matched the expected root and counts. This measures
how the audit scales with additional workers on that host.

[Skipping path expansion](history-depth-2506751.json) reduced wall time
in all four measured pairs on this checkpoint. Eight readers took
28.86–29.18 seconds with the change and 29.13–29.50 seconds without
it, a median throughput gain of 1.15%. Both portable builds used
`ba0aa2a`, with the `ab6bcd8` change applied to the candidate.
All ten walks, including the warm-up pair, returned identical results.

On a [read-only overlay at 2,514,943](history-overlay-readers-2514943.json),
16 workers took 20.71–20.92 seconds per state walk versus 37.35–37.61
seconds with eight workers. Median throughput rose **1.800×** across four
alternating pairs after warm-up. All ten walks returned the same counts
and root. Peak reported RSS rose from 18.6 to 36.9 GiB. These figures
include shared file mappings and can count the same page more than once.

For a faster bulk import, try `--commit-interval 512` on either
`eth-cpp history --chain` or `tools/history_sync.py`. The interval limits
the number of new blocks per SQLite transaction. It defaults to 128 and
accepts 1 through 512. The importer closes a group once the stream ends,
it reaches the selected count or its encoded input reaches 32 MiB.
Already verified blocks in the prefix do not count toward the limit.

Larger groups can reduce repeated disk writes. They can also use more
memory and leave more work to repeat after interruption. A restart can
use a different interval. The sync tool's `--batch-eras` controls how many
archive files to prepare per invocation of the importer independently.
See the [timings and recovery test](benchmark-history.md#blocks-per-commit).

### Run on a host without Go

On a trusted build host with the same OS and architecture as the sync
host, export the converter and the Geth mainnet manifest. The command
requires a new destination directory and prints the converter's SHA-256.

```sh
python3 tools/era1.py --build-helper .cache/history/converter
```

Transfer that directory to the sync host. Set `HELPER_SHA256` from the
trusted build output, independently of the transferred files. The
following command uses the C++ client and the project's Python tools.
It needs neither Go nor a Geth checkout on this host.

```sh
python3 tools/history_sync.py build/eth-cpp --data .cache/history/db \
    --helper-dir .cache/history/converter --helper-sha256 "$HELPER_SHA256" \
    --through 24575 --audit-from 1 --jobs 4
```

The driver verifies the manifest against the pinned digest in
[`era1.py`](../tools/era1.py). It copies the executable to a private
working directory and checks that copy against the supplied digest
before running it. Archive, execution and audit checks are unchanged.

### Local import timings

Three alternating runs on isolated copies of each mainnet database used
six workers on macOS. Median wall time compares the previous C++ importer
with the pipelined version. Hashes, state roots, total difficulty, counters
and database sizes matched. Peak memory in the first range increased from
about 58 MiB to 114 MiB. These figures measure import alone with the initial 16,384-page checkpoint
setting. See the [Geth comparison](benchmark-history.md) for the updated
checkpoint interval, its disk cost and timings against another client.

| Blocks | Transactions | Previous | Pipelined | Speedup |
| --- | ---: | ---: | ---: | ---: |
| 24,576–32,767 | 0 | 9.988 s | 6.269 s | 1.59× |
| 65,536–73,727 | 5,821 | 21.548 s | 15.859 s | 1.36× |

## Replay through block 1,417,215

The macOS run continued with Era1 files 00003 through 00172 from the
[ethPandaOps archive](https://data.ethpandaops.io/era1/mainnet/), checked against
the published SHA-256 list and Geth’s manifest. A fresh Linux run imported through 106,495 and
then continued from that database. Reopening the Linux database and feeding
the last 98,304 blocks at height 204,799 again reported every block already present. Both
machines agreed on the block hash, state root and total difficulty.

The range covers 1,417,215 descendants, 3,798,455 transactions
and 108,417 ommers. It includes Homestead.

| Field | Value at 1,417,215 |
| --- | --- |
| Hash | `0xee68ce3b83a413e80fe2078cdd312fe85f615b4c77b12aec118980c6f2948f50` |
| State root | `0x5aab4e44bc17db3b2e5acc287000029848328ab9b658225bf3606cac1432ddd6` |
| Total difficulty | `0xdf03133ef60dcf73` |

## Linux replay beyond the common checkpoint

The Linux run continued from the shared history through block
2,301,951, including the [DAO transition](../src/dao.cpp) at
1,920,000. The cumulative totals were 10,374,523 transactions
and 179,252 ommers. The [recorded Linux checkpoint](conformance.json)
uses the same manifest, execution and proof-of-work checks as the shared
range. A second machine has yet to verify the entire extension.

| Field | Value at 2,301,951 |
| --- | --- |
| Hash | `0x7e3bdeedfebeac8fbfaff3aa3d6d52970489864abf6684fc9fa841d0da28acb4` |
| State root | `0x6f1785ede7a6689ac2a1f9ad3a89738d641ab26996ef6c314f80ddc95f7c38df` |
| Total difficulty | `0x3739668958c8f5885` |

## Durable heads after interruption

Both timed runs reached their limit during a 32,768-block batch.
After the importers stopped, `history --status` reopened each archive
and checked the committed tip against its mainnet configuration.
The batch totals above exclude partially completed batches.

| Archive | Durable block | Cumulative transactions | Cumulative ommers |
| --- | ---: | ---: | ---: |
| macOS | 1,442,559 | 3,968,375 | 110,230 |
| Linux | 2,319,231 | 10,499,231 | 181,731 |

For each block after the last complete batch, a read-only scan followed
the canonical hash index, checked the parent link, block number, stored
header and running total difficulty, and counted the RLP transactions
and ommers. The macOS extension of 25,344 blocks also matched the Linux
archive, including the SHA-256 of the concatenated raw blocks in height
order. The final 17,280 Linux blocks have only been checked on Linux.
The [results file](conformance.json) records the reopened heads and
range digests in `mainnetReopenedArchives`.

The [Linux continuation](conformance.json) resumed from that same tip.
It processed another 97,408 blocks, 713,626 transactions and 16,382 ommers
across 12 Era1 batches. After each batch the driver reopened the database
and matched the height, hash, state root and total difficulty. The latest
recorded checkpoint at **2,416,639** brings the totals to 11,212,857
transactions and 198,113 ommers. These are pre-Merge mainnet blocks.
See `mainnetHistoryContinuation` for the client digest and each batch result.

The [upgraded Linux client](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5)
reopened block 2,416,639 and audited the preceding batch before continuing.
The driver compared the reconstructed canonical block stream with the
RLP exported from the verified Era1 files. The results matched the prior
parent hash, height, tip hash, state root and total difficulty.

The database then committed 5,888 new blocks in 23 groups. Before the
next group, free space fell below the configured 64 GiB threshold. The
client stopped at **2,422,527**. Reopening the database under the
exclusive history lock matched the last reported commit. A separate
audit of those 5,888 blocks matched a fresh export from the pinned
Era1 archive, including 38,431 transactions and 6,464 seals.

Across both audits the client checked 14,080 blocks starting at
2,408,448. The first 8,192 overlap the prior batch and count only once
in the totals of 11,251,288 transactions and 198,689 ommers since genesis.
See `mainnetHistoryAuditedContinuation` in the [results](conformance.json).

### Reopening the archive on another host

The [Linux transfer](mainnet-portable-2422527.json) used a compact
checkpoint at 2,422,527. The original archive stayed on the first host.
The exporter walked the state trie and verified it again after reopening
the checkpoint. The second host verified the SHA-256 digest of the
788,049,920-byte file. The native client then reopened a working copy and
independently walked its state. The block hash, state root, total difficulty and all
nine audit fields matched. The state contained 1,438,088 accounts,
1,812,521 storage slots and 119,710 code references.

The continuation uses the verified converter, eight workers and a commit
every 64 blocks. The report counts only ranges that passed a fresh
reopen and canonical RLP audit. The compact database needs the original
archive to serve older history.

Through **2,424,831** the second host added 2,304 blocks.
The two stages together covered 11,265,767 transactions and
198,975 ommers since genesis.

### Reopening after a space limit

The [next audit](mainnet-audit-2429823.json) extended the verified chain
through **2,429,823**. The writer completed 78 more groups of 64 blocks
and stopped when free disk space fell below the 190 GiB reserve. The
database reopened under the exclusive history lock at the last reported
commit. The audit checked 4,992 blocks, 24,462 transactions, 920 ommers
and 5,912 proof-of-work seals. The block hash, state root and cumulative
difficulty matched the reopened tip. Independent Linux and macOS exports
of those blocks from the pinned Era1 archive produced the same SHA-256
digest as the stored blocks. This brings the totals since genesis to
11,290,229 transactions and 199,895 ommers.

We exported a [portable checkpoint](mainnet-portable-2429823.json)
at that height to a separate Linux tmpfs. We reopened it with the
new checkpoint ID, checked the tip against the prior audit and walked
the state trie again. Both walks counted 10,611,744 accounts,
1,813,220 storage slots and 119,779 code references. The 3,371,126,784-byte
database contains the state at 2,429,823. The original database remains
on persistent storage. The portable copy is volatile and requires a
new export if the VM restarts.

The [overlay audit](mainnet-overlay-2432127.json) extended that checkpoint
through **2,432,127** on Linux. The client executed 2,304 blocks in 18
commits, reopening the overlay every 256 blocks. It paused before the
next batch at the 34 GiB tmpfs reserve. A fresh audit of all 2,304 blocks
checked 13,129 transactions, 572 ommers and 2,876 seals. The block bytes
matched a new export from the pinned Era1 archive. A separate traversal
of the reopened state counted 13,135,697 accounts, 1,813,334 storage
slots and 119,801 code references. Cumulative totals since genesis
reached 11,303,358 transactions and 200,467 ommers.

Both the 4,542,603,264-byte overlay and its required state source live
on tmpfs. The persistent database still ends at 2,429,823.

### Resuming from the transferred overlay

On a second Linux VM, the [continuation](mainnet-overlay-2433023.json)
reused that overlay, its portable base and the same Era1 file.
The receiving VM checked the SHA-256 digests of both databases,
reopened the pinned checkpoint and repeated the previous 2,304-block
audit and full state traversal before writing.

The client then executed the remaining 896 blocks of epoch 296 in
seven commits through **2,433,023**. The reopened range matched
the bytes of a fresh Era1 export and covered 4,391 transactions,
132 ommers and 1,028 seal checks. The state traversal found 13,644,678
accounts, 1,813,362 storage slots and 119,801 code references. Totals
since genesis reached 11,307,749 transactions and 200,599 ommers.
The 5,493,735,424-byte overlay at this point still required its
portable base. The receiving VM used temporary storage.

The [epoch 297 audit](mainnet-overlay-2441215.json) then verified the
next 8,192 blocks through **2,441,215**. The range contained 52,490
transactions and 1,065 ommers. The client checked 9,257 seals, matched
the exported RLP and traversed the reopened state, finding 15,935,435
accounts, 1,814,495 slots and 119,855 code references. The overlay grew
to 10,180,239,360 bytes. The report links to its predecessor by SHA-256
and includes the cumulative 11,360,239 transactions and 201,664 ommers.

The [epoch 298 audit](mainnet-overlay-2449407.json) extended the replay
through **2,449,407**, adding 47,032 transactions and 816 ommers in
8,192 blocks. All 9,008 seals and the fresh RLP export matched.
The reopened state contained 17,050,691 accounts, 1,814,582 storage
slots and 119,861 code references. The 12,888,952,832-byte overlay
still depends on the portable checkpoint at 2,429,823.

The [epoch 299 audit](mainnet-overlay-2457599.json) verified blocks
2,449,408 through **2,457,599** against the Era1 export. All 9,238
seals passed. The 8,192 blocks added 50,100 transactions and 1,046
ommers, for 11,457,371 transactions and 203,526 ommers since genesis.
The reopened state had 18,600,106 accounts, 1,815,007 storage slots and
119,878 code references. The temporary overlay grew to 16,607,682,560
bytes and uses the same base.

The [epoch 300 audit](mainnet-overlay-2465791.json) passed the
[EIP-150 activation](../src/history.cpp) at block 2,463,000 and continued
through **2,465,791**. The 8,192-block range contained 64,018 transactions
and 976 ommers. The client checked 9,168 seals, matched the exported
blocks and reopened the linked overlay. The state traversal counted
19,784,617 accounts, 1,817,897 storage slots and 120,350 code references.
The temporary overlay occupied 19,598,569,472 bytes. The cumulative
totals reached 11,521,389 transactions and 204,502 ommers.

The [epoch 301 audit](mainnet-overlay-2473983.json) reached **2,473,983**.
The 32 windows of 256 blocks matched the independent full export. The
client checked 9,872 seals for 8,192 blocks and 1,680 ommers. The range
added 52,613 transactions, taking the cumulative totals to 11,574,002
transactions and 206,182 ommers. The reopened state held 19,786,519
accounts, 1,823,703 storage slots and 120,633 code references. The
19,911,790,592-byte overlay still needs the base at 2,429,823.

The [epoch 302 audit](mainnet-overlay-2482175.json) matched the
independent export through **2,482,175**. It checked 8,862 seals for
8,192 blocks and 670 ommers, with 77,644 additional transactions.
The full traversal found 19,788,746 accounts, 1,823,389 storage slots
and 120,728 code references. The linked overlay grew to 20,321,341,440
bytes. Cumulative execution covered 11,651,646 transactions and 206,852
ommers.

The [epoch 303 audit](mainnet-overlay-2490367.json) reached **2,490,367**.
All 8,768 seals passed, and the reopened chain matched the independently
exported 8,192 blocks. The range added 47,944 transactions and 576
ommers, bringing the cumulative totals to 11,699,590 and 207,428.
The full state walk counted 19,790,994 accounts, 1,825,738 storage
slots and 120,994 code references. The 20,609,318,912-byte overlay
continues to rely on the portable checkpoint at 2,429,823.

The [epoch 304 audit](mainnet-overlay-2498559.json) reached **2,498,559**.
The 32 windows matched a separate export of 8,192 blocks. All 8,771
seals passed. The range added 58,110 transactions and 579 ommers,
bringing the cumulative totals to 11,757,700 and 208,007. The reopened
state contained 19,792,840 accounts, 1,827,875 storage slots and
121,079 code references.

The [epoch 305 audit](mainnet-overlay-2506751.json) reached **2,506,751**.
All 8,192 blocks matched an independent export, with 8,801 seals and
68,077 transactions checked. Cumulative execution covered 11,825,777
transactions and 208,616 ommers. The reopened state held 19,796,045
accounts, 1,835,127 storage slots and 121,780 code references. This
21,282,951,168-byte overlay still requires the base at 2,429,823.

The [portable export at 2,506,751](mainnet-portable-2506751.json)
reopened independently of that overlay. The 6,089,674,752-byte file
retained the same state root and total difficulty. The second traversal
matched all state counts. It provides a new base for forward replay while
the earlier database retains the historical range.

The [epoch 306 audit](mainnet-overlay-2514943.json) reached **2,514,943**
using that new base. A separate export matched the 8,192 imported blocks.
All 8,743 seals passed. The range added 59,312 transactions and 551 ommers,
bringing the totals to 11,885,089 and 209,167. The reopened state traversal
counted 19,799,206 accounts and 1,838,552 storage slots.

The next 179 archives added 1,466,368 blocks. Each audit checked the stored
range against a fresh Era1 export, then walked the reopened state.

| Epoch | Last block and audit | Transactions | Ommers | Seals checked |
| ---: | ---: | ---: | ---: | ---: |
| 307 | [2,523,135](mainnet-overlay-2523135.json) | 59,784 | 549 | 8,741 |
| 308 | [2,531,327](mainnet-overlay-2531327.json) | 57,669 | 512 | 8,704 |
| 309 | [2,539,519](mainnet-overlay-2539519.json) | 55,727 | 628 | 8,820 |
| 310 | [2,547,711](mainnet-overlay-2547711.json) | 63,219 | 531 | 8,723 |
| 311 | [2,555,903](mainnet-overlay-2555903.json) | 61,411 | 529 | 8,721 |
| 312 | [2,564,095](mainnet-overlay-2564095.json) | 57,305 | 535 | 8,727 |
| 313 | [2,572,287](mainnet-overlay-2572287.json) | 44,899 | 566 | 8,758 |
| 314 | [2,580,479](mainnet-overlay-2580479.json) | 50,734 | 590 | 8,782 |
| 315 | [2,588,671](mainnet-overlay-2588671.json) | 54,000 | 581 | 8,773 |
| 316 | [2,596,863](mainnet-overlay-2596863.json) | 56,755 | 550 | 8,742 |
| 317 | [2,605,055](mainnet-overlay-2605055.json) | 54,563 | 529 | 8,721 |
| 318 | [2,613,247](mainnet-overlay-2613247.json) | 57,953 | 515 | 8,707 |
| 319 | [2,621,439](mainnet-overlay-2621439.json) | 54,830 | 571 | 8,763 |
| 320 | [2,629,631](mainnet-overlay-2629631.json) | 59,663 | 558 | 8,750 |
| 321 | [2,637,823](mainnet-overlay-2637823.json) | 58,111 | 513 | 8,705 |
| 322 | [2,646,015](mainnet-overlay-2646015.json) | 57,583 | 563 | 8,755 |
| 323 | [2,654,207](mainnet-overlay-2654207.json) | 56,522 | 607 | 8,799 |
| 324 | [2,662,399](mainnet-overlay-2662399.json) | 54,908 | 564 | 8,756 |
| 325 | [2,670,591](mainnet-overlay-2670591.json) | 56,588 | 549 | 8,741 |
| 326 | [2,678,783](mainnet-overlay-2678783.json) | 85,496 | 640 | 8,832 |
| 327 | [2,686,975](mainnet-overlay-2686975.json) | 59,696 | 1,393 | 9,585 |
| 328 | [2,695,167](mainnet-overlay-2695167.json) | 72,462 | 1,003 | 9,195 |
| 329 | [2,703,359](mainnet-overlay-2703359.json) | 55,726 | 1,227 | 9,419 |
| 330 | [2,711,551](mainnet-overlay-2711551.json) | 65,253 | 1,483 | 9,675 |
| 331 | [2,719,743](mainnet-overlay-2719743.json) | 64,428 | 1,100 | 9,292 |
| 332 | [2,727,935](mainnet-overlay-2727935.json) | 50,844 | 581 | 8,773 |
| 333 | [2,736,127](mainnet-overlay-2736127.json) | 54,672 | 545 | 8,737 |
| 334 | [2,744,319](mainnet-overlay-2744319.json) | 53,069 | 479 | 8,671 |
| 335 | [2,752,511](mainnet-overlay-2752511.json) | 55,338 | 495 | 8,687 |
| 336 | [2,760,703](mainnet-overlay-2760703.json) | 64,854 | 530 | 8,722 |
| 337 | [2,768,895](mainnet-overlay-2768895.json) | 55,278 | 509 | 8,701 |
| 338 | [2,777,087](mainnet-overlay-2777087.json) | 56,022 | 567 | 8,759 |
| 339 | [2,785,279](mainnet-overlay-2785279.json) | 52,967 | 502 | 8,694 |
| 340 | [2,793,471](mainnet-overlay-2793471.json) | 52,647 | 489 | 8,681 |
| 341 | [2,801,663](mainnet-overlay-2801663.json) | 55,240 | 533 | 8,725 |
| 342 | [2,809,855](mainnet-overlay-2809855.json) | 63,961 | 570 | 8,762 |
| 343 | [2,818,047](mainnet-overlay-2818047.json) | 65,734 | 530 | 8,722 |
| 344 | [2,826,239](mainnet-overlay-2826239.json) | 54,982 | 531 | 8,723 |
| 345 | [2,834,431](mainnet-overlay-2834431.json) | 49,671 | 511 | 8,703 |
| 346 | [2,842,623](mainnet-overlay-2842623.json) | 58,399 | 496 | 8,688 |
| 347 | [2,850,815](mainnet-overlay-2850815.json) | 64,186 | 497 | 8,689 |
| 348 | [2,859,007](mainnet-overlay-2859007.json) | 76,490 | 508 | 8,700 |
| 349 | [2,867,199](mainnet-overlay-2867199.json) | 55,683 | 485 | 8,677 |
| 350 | [2,875,391](mainnet-overlay-2875391.json) | 50,675 | 535 | 8,727 |
| 351 | [2,883,583](mainnet-overlay-2883583.json) | 50,153 | 475 | 8,667 |
| 352 | [2,891,775](mainnet-overlay-2891775.json) | 58,229 | 497 | 8,689 |
| 353 | [2,899,967](mainnet-overlay-2899967.json) | 60,121 | 518 | 8,710 |
| 354 | [2,908,159](mainnet-overlay-2908159.json) | 61,011 | 517 | 8,709 |
| 355 | [2,916,351](mainnet-overlay-2916351.json) | 54,301 | 457 | 8,649 |
| 356 | [2,924,543](mainnet-overlay-2924543.json) | 50,681 | 479 | 8,671 |
| 357 | [2,932,735](mainnet-overlay-2932735.json) | 63,041 | 528 | 8,720 |
| 358 | [2,940,927](mainnet-overlay-2940927.json) | 67,480 | 507 | 8,699 |
| 359 | [2,949,119](mainnet-overlay-2949119.json) | 61,821 | 517 | 8,709 |
| 360 | [2,957,311](mainnet-overlay-2957311.json) | 58,490 | 521 | 8,713 |
| 361 | [2,965,503](mainnet-overlay-2965503.json) | 59,726 | 516 | 8,708 |
| 362 | [2,973,695](mainnet-overlay-2973695.json) | 63,079 | 465 | 8,657 |
| 363 | [2,981,887](mainnet-overlay-2981887.json) | 64,885 | 503 | 8,695 |
| 364 | [2,990,079](mainnet-overlay-2990079.json) | 70,731 | 471 | 8,663 |
| 365 | [2,998,271](mainnet-overlay-2998271.json) | 58,897 | 452 | 8,644 |
| 366 | [3,006,463](mainnet-overlay-3006463.json) | 54,383 | 484 | 8,676 |
| 367 | [3,014,655](mainnet-overlay-3014655.json) | 65,031 | 518 | 8,710 |
| 368 | [3,022,847](mainnet-overlay-3022847.json) | 60,908 | 499 | 8,691 |
| 369 | [3,031,039](mainnet-overlay-3031039.json) | 58,556 | 508 | 8,700 |
| 370 | [3,039,231](mainnet-overlay-3039231.json) | 61,321 | 495 | 8,687 |
| 371 | [3,047,423](mainnet-overlay-3047423.json) | 62,091 | 474 | 8,666 |
| 372 | [3,055,615](mainnet-overlay-3055615.json) | 67,927 | 471 | 8,663 |
| 373 | [3,063,807](mainnet-overlay-3063807.json) | 62,018 | 528 | 8,720 |
| 374 | [3,071,999](mainnet-overlay-3071999.json) | 63,284 | 493 | 8,685 |
| 375 | [3,080,191](mainnet-overlay-3080191.json) | 65,671 | 499 | 8,691 |
| 376 | [3,088,383](mainnet-overlay-3088383.json) | 54,874 | 486 | 8,678 |
| 377 | [3,096,575](mainnet-overlay-3096575.json) | 63,303 | 556 | 8,748 |
| 378 | [3,104,767](mainnet-overlay-3104767.json) | 59,770 | 492 | 8,684 |
| 379 | [3,112,959](mainnet-overlay-3112959.json) | 58,878 | 444 | 8,636 |
| 380 | [3,121,151](mainnet-overlay-3121151.json) | 58,487 | 517 | 8,709 |
| 381 | [3,129,343](mainnet-overlay-3129343.json) | 63,535 | 475 | 8,667 |
| 382 | [3,137,535](mainnet-overlay-3137535.json) | 63,970 | 528 | 8,720 |
| 383 | [3,145,727](mainnet-overlay-3145727.json) | 70,620 | 546 | 8,738 |
| 384 | [3,153,919](mainnet-overlay-3153919.json) | 64,810 | 494 | 8,686 |
| 385 | [3,162,111](mainnet-overlay-3162111.json) | 70,080 | 504 | 8,696 |
| 386 | [3,170,303](mainnet-overlay-3170303.json) | 60,397 | 508 | 8,700 |
| 387 | [3,178,495](mainnet-overlay-3178495.json) | 73,278 | 496 | 8,688 |
| 388 | [3,186,687](mainnet-overlay-3186687.json) | 79,089 | 521 | 8,713 |
| 389 | [3,194,879](mainnet-overlay-3194879.json) | 71,074 | 470 | 8,662 |
| 390 | [3,203,071](mainnet-overlay-3203071.json) | 64,978 | 471 | 8,663 |
| 391 | [3,211,263](mainnet-overlay-3211263.json) | 68,504 | 490 | 8,682 |
| 392 | [3,219,455](mainnet-overlay-3219455.json) | 66,897 | 451 | 8,643 |
| 393 | [3,227,647](mainnet-overlay-3227647.json) | 75,727 | 436 | 8,628 |
| 394 | [3,235,839](mainnet-overlay-3235839.json) | 69,699 | 442 | 8,634 |
| 395 | [3,244,031](mainnet-overlay-3244031.json) | 68,691 | 444 | 8,636 |
| 396 | [3,252,223](mainnet-overlay-3252223.json) | 71,126 | 511 | 8,703 |
| 397 | [3,260,415](mainnet-overlay-3260415.json) | 70,649 | 498 | 8,690 |
| 398 | [3,268,607](mainnet-overlay-3268607.json) | 79,870 | 497 | 8,689 |
| 399 | [3,276,799](mainnet-overlay-3276799.json) | 82,620 | 517 | 8,709 |
| 400 | [3,284,991](mainnet-overlay-3284991.json) | 93,464 | 480 | 8,672 |
| 401 | [3,293,183](mainnet-overlay-3293183.json) | 81,211 | 490 | 8,682 |
| 402 | [3,301,375](mainnet-overlay-3301375.json) | 77,801 | 475 | 8,667 |
| 403 | [3,309,567](mainnet-overlay-3309567.json) | 85,411 | 461 | 8,653 |
| 404 | [3,317,759](mainnet-overlay-3317759.json) | 74,950 | 479 | 8,671 |
| 405 | [3,325,951](mainnet-overlay-3325951.json) | 89,542 | 471 | 8,663 |
| 406 | [3,334,143](mainnet-overlay-3334143.json) | 89,382 | 479 | 8,671 |
| 407 | [3,342,335](mainnet-overlay-3342335.json) | 91,012 | 490 | 8,682 |
| 408 | [3,350,527](mainnet-overlay-3350527.json) | 112,957 | 548 | 8,740 |
| 409 | [3,358,719](mainnet-overlay-3358719.json) | 108,487 | 565 | 8,757 |
| 410 | [3,366,911](mainnet-overlay-3366911.json) | 150,219 | 571 | 8,763 |
| 411 | [3,375,103](mainnet-overlay-3375103.json) | 129,381 | 634 | 8,826 |
| 412 | [3,383,295](mainnet-overlay-3383295.json) | 118,990 | 500 | 8,692 |
| 413 | [3,391,487](mainnet-overlay-3391487.json) | 113,058 | 497 | 8,689 |
| 414 | [3,399,679](mainnet-overlay-3399679.json) | 109,702 | 507 | 8,699 |
| 415 | [3,407,871](mainnet-overlay-3407871.json) | 112,341 | 532 | 8,724 |
| 416 | [3,416,063](mainnet-overlay-3416063.json) | 121,086 | 528 | 8,720 |
| 417 | [3,424,255](mainnet-overlay-3424255.json) | 111,279 | 475 | 8,667 |
| 418 | [3,432,447](mainnet-overlay-3432447.json) | 126,523 | 454 | 8,646 |
| 419 | [3,440,639](mainnet-overlay-3440639.json) | 116,760 | 461 | 8,653 |
| 420 | [3,448,831](mainnet-overlay-3448831.json) | 137,523 | 505 | 8,697 |
| 421 | [3,457,023](mainnet-overlay-3457023.json) | 132,374 | 493 | 8,685 |
| 422 | [3,465,215](mainnet-overlay-3465215.json) | 116,438 | 492 | 8,684 |
| 423 | [3,473,407](mainnet-overlay-3473407.json) | 138,957 | 487 | 8,679 |
| 424 | [3,481,599](mainnet-overlay-3481599.json) | 115,163 | 522 | 8,714 |
| 425 | [3,489,791](mainnet-overlay-3489791.json) | 129,380 | 492 | 8,684 |
| 426 | [3,497,983](mainnet-overlay-3497983.json) | 121,334 | 497 | 8,689 |
| 427 | [3,506,175](mainnet-overlay-3506175.json) | 101,934 | 492 | 8,684 |
| 428 | [3,514,367](mainnet-overlay-3514367.json) | 104,480 | 485 | 8,677 |
| 429 | [3,522,559](mainnet-overlay-3522559.json) | 110,663 | 475 | 8,667 |
| 430 | [3,530,751](mainnet-overlay-3530751.json) | 118,091 | 538 | 8,730 |
| 431 | [3,538,943](mainnet-overlay-3538943.json) | 116,581 | 544 | 8,736 |
| 432 | [3,547,135](mainnet-overlay-3547135.json) | 97,601 | 563 | 8,755 |
| 433 | [3,555,327](mainnet-overlay-3555327.json) | 105,494 | 516 | 8,708 |
| 434 | [3,563,519](mainnet-overlay-3563519.json) | 113,771 | 452 | 8,644 |
| 435 | [3,571,711](mainnet-overlay-3571711.json) | 122,233 | 435 | 8,627 |
| 436 | [3,579,903](mainnet-overlay-3579903.json) | 113,513 | 418 | 8,610 |
| 437 | [3,588,095](mainnet-overlay-3588095.json) | 103,737 | 444 | 8,636 |
| 438 | [3,596,287](mainnet-overlay-3596287.json) | 112,276 | 453 | 8,645 |
| 439 | [3,604,479](mainnet-overlay-3604479.json) | 136,623 | 497 | 8,689 |
| 440 | [3,612,671](mainnet-overlay-3612671.json) | 143,155 | 440 | 8,632 |
| 441 | [3,620,863](mainnet-overlay-3620863.json) | 145,735 | 476 | 8,668 |
| 442 | [3,629,055](mainnet-overlay-3629055.json) | 136,553 | 446 | 8,638 |
| 443 | [3,637,247](mainnet-overlay-3637247.json) | 160,446 | 500 | 8,692 |
| 444 | [3,645,439](mainnet-overlay-3645439.json) | 150,434 | 552 | 8,744 |
| 445 | [3,653,631](mainnet-overlay-3653631.json) | 167,475 | 471 | 8,663 |
| 446 | [3,661,823](mainnet-overlay-3661823.json) | 142,198 | 541 | 8,733 |
| 447 | [3,670,015](mainnet-overlay-3670015.json) | 152,274 | 506 | 8,698 |
| 448 | [3,678,207](mainnet-overlay-3678207.json) | 169,428 | 518 | 8,710 |
| 449 | [3,686,399](mainnet-overlay-3686399.json) | 156,323 | 541 | 8,733 |
| 450 | [3,694,591](mainnet-overlay-3694591.json) | 167,309 | 526 | 8,718 |
| 451 | [3,702,783](mainnet-overlay-3702783.json) | 147,734 | 525 | 8,717 |
| 452 | [3,710,975](mainnet-overlay-3710975.json) | 168,290 | 546 | 8,738 |
| 453 | [3,719,167](mainnet-overlay-3719167.json) | 176,742 | 588 | 8,780 |
| 454 | [3,727,359](mainnet-overlay-3727359.json) | 214,060 | 503 | 8,695 |
| 455 | [3,735,551](mainnet-overlay-3735551.json) | 229,309 | 507 | 8,699 |
| 456 | [3,743,743](mainnet-overlay-3743743.json) | 201,980 | 543 | 8,735 |
| 457 | [3,751,935](mainnet-overlay-3751935.json) | 260,320 | 579 | 8,771 |
| 458 | [3,760,127](mainnet-overlay-3760127.json) | 278,602 | 629 | 8,821 |
| 459 | [3,768,319](mainnet-overlay-3768319.json) | 279,027 | 612 | 8,804 |
| 460 | [3,776,511](mainnet-overlay-3776511.json) | 244,523 | 621 | 8,813 |
| 461 | [3,784,703](mainnet-overlay-3784703.json) | 224,825 | 634 | 8,826 |
| 462 | [3,792,895](mainnet-overlay-3792895.json) | 248,969 | 700 | 8,892 |
| 463 | [3,801,087](mainnet-overlay-3801087.json) | 314,283 | 731 | 8,923 |
| 464 | [3,809,279](mainnet-overlay-3809279.json) | 313,715 | 649 | 8,841 |
| 465 | [3,817,471](mainnet-overlay-3817471.json) | 280,584 | 643 | 8,835 |
| 466 | [3,825,663](mainnet-overlay-3825663.json) | 296,097 | 623 | 8,815 |
| 467 | [3,833,855](mainnet-overlay-3833855.json) | 317,815 | 629 | 8,821 |
| 468 | [3,842,047](mainnet-overlay-3842047.json) | 305,842 | 673 | 8,865 |
| 469 | [3,850,239](mainnet-overlay-3850239.json) | 325,329 | 625 | 8,817 |
| 470 | [3,858,431](mainnet-overlay-3858431.json) | 365,785 | 699 | 8,891 |
| 471 | [3,866,623](mainnet-overlay-3866623.json) | 451,029 | 809 | 9,001 |
| 472 | [3,874,815](mainnet-overlay-3874815.json) | 403,881 | 748 | 8,940 |
| 473 | [3,883,007](mainnet-overlay-3883007.json) | 399,281 | 693 | 8,885 |
| 474 | [3,891,199](mainnet-overlay-3891199.json) | 366,128 | 753 | 8,945 |
| 475 | [3,899,391](mainnet-overlay-3899391.json) | 401,481 | 780 | 8,972 |
| 476 | [3,907,583](mainnet-overlay-3907583.json) | 467,515 | 799 | 8,991 |
| 477 | [3,915,775](mainnet-overlay-3915775.json) | 448,093 | 786 | 8,978 |
| 478 | [3,923,967](mainnet-overlay-3923967.json) | 445,122 | 757 | 8,949 |
| 479 | [3,932,159](mainnet-overlay-3932159.json) | 393,982 | 768 | 8,960 |
| 480 | [3,940,351](mainnet-overlay-3940351.json) | 474,376 | 745 | 8,937 |
| 481 | [3,948,543](mainnet-overlay-3948543.json) | 452,759 | 809 | 9,001 |
| 482 | [3,956,735](mainnet-overlay-3956735.json) | 409,225 | 752 | 8,944 |
| 483 | [3,964,927](mainnet-overlay-3964927.json) | 391,207 | 675 | 8,867 |
| 484 | [3,973,119](mainnet-overlay-3973119.json) | 480,661 | 801 | 8,993 |
| 485 | [3,981,311](mainnet-overlay-3981311.json) | 439,817 | 808 | 9,000 |
| 486 | [3,989,503](mainnet-overlay-3989503.json) | 455,968 | 777 | 8,969 |
| 487 | [3,997,695](mainnet-overlay-3997695.json) | 401,602 | 684 | 8,876 |
| 488 | [4,005,887](mainnet-overlay-4005887.json) | 468,494 | 666 | 8,858 |
| 489 | [4,014,079](mainnet-overlay-4014079.json) | 521,091 | 671 | 8,863 |
| 490 | [4,022,271](mainnet-overlay-4022271.json) | 465,693 | 590 | 8,782 |
| 491 | [4,030,463](mainnet-overlay-4030463.json) | 422,713 | 563 | 8,755 |
| 492 | [4,038,655](mainnet-overlay-4038655.json) | 452,725 | 537 | 8,729 |
| 493 | [4,046,847](mainnet-overlay-4046847.json) | 494,371 | 633 | 8,825 |
| 494 | [4,055,039](mainnet-overlay-4055039.json) | 427,173 | 578 | 8,770 |
| 495 | [4,063,231](mainnet-overlay-4063231.json) | 409,155 | 514 | 8,706 |
| 496 | [4,071,423](mainnet-overlay-4071423.json) | 455,260 | 557 | 8,749 |
| 497 | [4,079,615](mainnet-overlay-4079615.json) | 411,396 | 596 | 8,788 |
| 498 | [4,087,807](mainnet-overlay-4087807.json) | 402,954 | 609 | 8,801 |
| 499 | [4,095,999](mainnet-overlay-4095999.json) | 350,526 | 519 | 8,711 |
| 500 | [4,104,191](mainnet-overlay-4104191.json) | 441,708 | 609 | 8,801 |
| 501 | [4,112,383](mainnet-overlay-4112383.json) | 474,371 | 535 | 8,727 |
| 502 | [4,120,575](mainnet-overlay-4120575.json) | 512,383 | 553 | 8,745 |
| 503 | [4,128,767](mainnet-overlay-4128767.json) | 539,646 | 595 | 8,787 |
| 504 | [4,136,959](mainnet-overlay-4136959.json) | 612,107 | 603 | 8,795 |
| 505 | [4,145,151](mainnet-overlay-4145151.json) | 669,703 | 694 | 8,886 |
| 506 | [4,153,343](mainnet-overlay-4153343.json) | 667,266 | 673 | 8,865 |
| 507 | [4,161,535](mainnet-overlay-4161535.json) | 802,050 | 710 | 8,902 |
| 508 | [4,169,727](mainnet-overlay-4169727.json) | 832,264 | 885 | 9,077 |
| 509 | [4,177,919](mainnet-overlay-4177919.json) | 822,941 | 782 | 8,974 |
| 510 | [4,186,111](mainnet-overlay-4186111.json) | 677,936 | 699 | 8,891 |
| 511 | [4,194,303](mainnet-overlay-4194303.json) | 736,067 | 809 | 9,001 |
| 512 | [4,202,495](mainnet-overlay-4202495.json) | 733,620 | 742 | 8,934 |
| 513 | [4,210,687](mainnet-overlay-4210687.json) | 736,501 | 633 | 8,825 |
| 514 | [4,218,879](mainnet-overlay-4218879.json) | 885,399 | 757 | 8,949 |
| 515 | [4,227,071](mainnet-overlay-4227071.json) | 909,493 | 791 | 8,983 |
| 516 | [4,235,263](mainnet-overlay-4235263.json) | 772,570 | 617 | 8,809 |
| 517 | [4,243,455](mainnet-overlay-4243455.json) | 1,021,887 | 744 | 8,936 |
| 518 | [4,251,647](mainnet-overlay-4251647.json) | 1,081,112 | 800 | 8,992 |
| 519 | [4,259,839](mainnet-overlay-4259839.json) | 880,444 | 706 | 8,898 |
| 520 | [4,268,031](mainnet-overlay-4268031.json) | 864,372 | 712 | 8,904 |
| 521 | [4,276,223](mainnet-overlay-4276223.json) | 867,684 | 751 | 8,943 |
| 522 | [4,284,415](mainnet-overlay-4284415.json) | 857,121 | 733 | 8,925 |
| 523 | [4,292,607](mainnet-overlay-4292607.json) | 764,868 | 726 | 8,918 |
| 524 | [4,300,799](mainnet-overlay-4300799.json) | 736,266 | 648 | 8,840 |
| 525 | [4,308,991](mainnet-overlay-4308991.json) | 739,108 | 483 | 8,675 |

After the temporary overlay became unavailable, a replay on persistent
storage reproduced the earlier audits through 2,572,287 and matched the
partial tip at 2,576,127 before advancing. The overlay through epoch 366
uses the portable checkpoint at 2,506,751. Beginning at epoch 351, the
replay reopened after 2,048 blocks instead of 1,024. It still committed
every 128 blocks and audited each complete era independently.

The [next portable checkpoint](mainnet-portable-3006463.json) contains
the state at 3,006,463 in 714,752,000 bytes. Reopening it without the
source databases reproduced the source state root and the full walk of
905,829 accounts and 2,204,528 storage slots. Epoch 367 started a fresh
overlay on that checkpoint. The earlier databases retain the history.

The [portable checkpoint at 3,137,535](mainnet-portable-3137535.json)
reopened with the same state root, 956,934 accounts and 2,363,281
storage slots. Epoch 383 used a fresh overlay on this checkpoint and
audited all 8,192 blocks in one import window with commits every 128 blocks.
After epoch 398 the [next checkpoint](mainnet-portable-3268607.json)
reproduced the state root at 3,268,607 and the full walk of 1,011,632
accounts and 2,648,744 storage slots. Epoch 399 resumed from that checkpoint.

At the end of epoch 406 the importer independently checked the last
8,192 blocks against a fresh Era1 export. It then wrote an 881,074,176-byte
[standalone checkpoint at 3,334,143](mainnet-portable-3334143.json).
Reopening it without the source database reproduced the block hash,
total difficulty, state root and full state traversal. The checkpoint
contains the state needed to continue execution. Historical block queries
still require the original databases.

A second Linux machine reopened a copy of that checkpoint, verified its
digest and repeated the state traversal before importing epoch 407.
The new overlay uses temporary storage. The audit reports are saved
separately so the verified range remains documented if the overlay is lost.

After epoch 446 the importer exported a [standalone checkpoint at
3,661,823](mainnet-portable-3661823.json). The 1,235,320,832-byte database
reopened with the same block hash, total difficulty and state root.
A second walk matched all 1,652,313 accounts and 3,616,054 storage slots.
The copy on persistent storage matched the export's SHA-256 digest.
Before continuing at epoch 447, the importer checked all 40 archive
digests and linked audit reports from epochs 407 through 446. It
rechecked the last 8,192 blocks against a fresh export and repeated the
state walk on the restored copy. The temporary overlay for those 40
epochs was then retired. Reconstructing its historical states requires
replaying the retained archives from the earlier checkpoint.

After epoch 470, the importer paused at its free-space limit before
exporting the [checkpoint at 3,858,431](mainnet-portable-3858431.json).
On resumption it verified the linked reports for epochs 447–470 and
rechecked the final 8,192 blocks against a fresh Era1 export. The
1,874,812,928-byte checkpoint matched its persistent copy byte for byte.
Reopening it reproduced the state root, 2,732,239 accounts and 5,615,681
storage slots. Epoch 471 started on a fresh overlay after the previous
temporary overlay was retired.

To resume beyond epoch 485, the importer reconstructed epochs 471–482
and saved a [portable checkpoint at 3,956,735](mainnet-portable-3956735.json).
The 2,411,077,632-byte persistent copy matched the export digest.
Reopening it and walking the state reproduced 3,694,700 accounts and
7,120,113 storage slots. Starting from this checkpoint, the importer
replayed epochs [483](mainnet-replay-3964927.json),
[484](mainnet-replay-3973119.json) and [485](mainnet-replay-3981311.json).
The [comparison](mainnet-recovery-3981311.json) links each replay to
the earlier report. The block digests and state roots matched at all
three boundaries. The cumulative totals count these blocks once.

Epoch 326 crossed Spurious Dragon at 2,675,000. At **4,030,463** the
replay had checked 38,112,849 transactions and 313,739 ommers since
genesis. The importer exported a [2,832,457,728-byte checkpoint](mainnet-portable-4030463.json)
to persistent storage and reopened a byte-identical copy. Both state
walks counted 4,284,370 accounts and 8,485,541 storage slots.

Starting from that checkpoint, the importer audited the next 65,536
blocks through **4,095,999**. This brought the cumulative totals to
41,516,409 transactions and 318,282 ommers. The reopened state
contained 4,797,265 accounts and 9,554,269 storage slots. The importer
wrote a [3,166,187,520-byte checkpoint](mainnet-portable-4095999.json)
to persistent storage. A separate copy matched the database digest,
reopened at the same block and reproduced the full state walk.

Resuming from that copy, the audit reached **4,136,959** with
44,096,624 transactions and 321,177 ommers since genesis. The reopened
state contained 5,225,322 accounts and 10,485,552 storage slots.
The [3,443,482,624-byte checkpoint](mainnet-portable-4136959.json)
was written to persistent storage. A separate copy matched its SHA-256,
reopened at the same block and reproduced the full state walk.

The next overlay resumed from that checkpoint and reached **4,169,727**.
The audit covered 47,067,907 transactions and 324,139 ommers from
genesis. The reopened state contained 5,744,764 accounts and 11,302,421
storage slots. The free-space check stopped this run before epoch 509.

A second run from 4,136,959 reproduced the four preceding epoch reports
byte for byte before completing [epoch 509](mainnet-overlay-4177919.json).
Through **4,177,919**, the audit covered 47,890,848 transactions and
324,921 ommers. The reopened state walk verified 5,871,847 accounts and
11,475,240 storage slots. The [portable checkpoint](mainnet-portable-4177919.json)
occupied 3,793,973,248 bytes on persistent storage. A separate copy
read back from disk matched the export's SHA-256 and reopened with the
same block hash, state root, total difficulty and checkpoint ID. The
full state walk on that copy reproduced the overlay counts.

The next overlay resumed from that checkpoint. Through **4,210,687**,
the cumulative audit covered 50,774,972 transactions and 327,804 ommers.
Reopening the overlay and walking the state verified 6,346,802 accounts
and 12,164,341 storage slots. The overlay requires the block 4,177,919
state source.

At block 4,210,687 the client exported a standalone checkpoint. The
[restore report](mainnet-restore-4210687.json) records both the
2,553,815,468-byte compressed archive on disk and the 4,048,744,448-byte
SQLite database restored to tmpfs. The restored bytes matched the
original export's SHA-256. SQLite's quick check passed, and reopening
the database reproduced the checkpoint ID, block hash, state root,
total difficulty and full state walk. A fresh overlay on the restored
database passed the same state walk before importing more blocks.

The restored overlay reached **4,243,455**. The cumulative audit covered
54,364,321 transactions and 330,713 ommers. Reopening the overlay
verified 6,909,206 accounts and 13,020,445 storage slots.

The [standalone export at 4,243,455](mainnet-portable-4243455.json)
occupied 4,368,478,208 bytes. After reopening without its state source,
the database passed SQLite's quick check and reproduced the full state
walk and block identity. This export was held in temporary memory.
The last durable recovery point was at block **4,210,687**.

The replay reproduced the receipt at 4,251,647 before advancing the
temporary overlay through epochs 519 and 520 to **4,268,031**. The
cumulative audit covered 57,190,249 transactions and 332,931 ommers.
The reopened state contained 7,341,972 accounts and 13,976,771 storage
slots. The epoch 520 report links to the SHA-256 of the epoch 519 report.

The [portable database at 4,268,031](mainnet-portable-4268031.json)
occupied 4,677,656,576 bytes. It reopened without the original state
source, passed SQLite's quick check and reproduced the overlay's state
walk. This copy lived on tmpfs. The last durable recovery point remained
4,210,687.

Starting from that portable database, a fresh overlay imported 8,192 blocks
in 64 commits through **4,276,223**. The cumulative audit reached
58,057,933 transactions and 333,682 ommers. After reopening the overlay,
the state walk verified 7,466,798 accounts and 14,393,291 storage slots.
The overlay still depends on the temporary database at 4,268,031.

The replay reproduced the previous head and extended the audit by
8,192 blocks through **4,284,415**. The cumulative counts reached
58,915,054 transactions and 334,415 ommers. The client reopened the
overlay and verified 7,585,817 accounts and 14,743,440 storage slots
against the state root.

The [standalone checkpoint at 4,284,415](mainnet-portable-4284415.json)
occupied 4,898,209,792 bytes. It passed SQLite's quick check and
reproduced the state audit after reopening without the source database.
This checkpoint lives on tmpfs. The latest durable recovery point
remained at 4,210,687.

Using that standalone checkpoint as its state source, the client
imported 8,192 blocks in 64 commits through **4,292,607**. The cumulative
audit reached 59,679,922 transactions and 335,141 ommers. After reopening,
the client walked 7,702,470 accounts and 15,147,288 storage slots and
reproduced the state root. The overlay and its state source remain on
temporary storage.

For epoch 524, the client resumed from a verified copy of that overlay.
It executed 8,192 blocks in 64 commits through 4,300,799 and checked
the archive receipts. The cumulative audit reached 60,416,188 transactions
and 335,789 ommers. After reopening, the client walked 7,841,841 accounts
and 15,510,612 storage slots and reproduced the state root. The overlay
still depends on the temporary checkpoint at 4,284,415. The latest
durable recovery point remains at 4,210,687.

A [second overlay opened at the same height](mainnet-pair-4300799.json)
using 3,256,320 bytes. The first overlay stayed frozen at 9,329,995,776
bytes alongside the 4,898,209,792-byte portable checkpoint. Six workers
repeated the state traversal through both sources and matched every
counter and the state root from the first audit. The source file hashes
were unchanged. This saved a copy of the first overlay. It did not advance
the chain or change the durable recovery point.

Epoch 525 used the two pinned state sources to execute blocks 4,300,800
through **4,308,991**. The client checked the Era1 receipts, committed
64 groups, reopened the database and matched the SHA-256 digest of the
canonical block stream. The cumulative audit covers 61,155,296 transactions
and 336,272 ommers. The independent state walk counted 7,939,722 accounts
and 15,790,732 storage slots. The new overlay grew to 4,468,867,072 bytes
on temporary storage. The durable recovery point remains at 4,210,687.

In an [epoch 306 replay with eight workers](history-senders-9e96d36.json),
recovering senders during proof-of-work checks improved median paired
throughput by 9.2% over commit `9e96d36` with 128-block commits. With one warm-up pair excluded,
all four alternating pairs favored the change. Imports took 18.35–18.46
seconds versus 19.96–20.17 seconds for blocks 2,506,752–2,514,943.
The audit covered 59,312 transactions and 8,743 seals. The warm-up runs
produced identical digests over 672,095 ordered key-value rows. This
measurement covers one historical archive on the same machine.

A [second run with 512-block commits](history-senders-512-9e96d36.json)
exercised the boundary between prepared and ordinary transactions in
every group. Median paired throughput rose 3.3% over the same baseline.
All ten imports matched the audit and ordered key-value digest.

During parallel PoW import, seal workers can recover senders for blocks
with 1–47 transactions in the first 128 blocks and first 4 MiB of each
group. Execution reuses a sender only for the same transaction bytes,
index and fork. Failed recovery falls back to execution in block order.

In a [separate replay of epoch 306](history-branch-2514943.json), deferring
the copy of a trie child until its branch collapsed saved one allocation
on multi-child branches with a hashed first child. Each run imported 8,192
blocks into a fresh overlay with eight workers and 128-block commits.
After one warm-up pair, the candidate took 19.62–19.87 seconds and the
baseline took 19.72–20.04 seconds. The candidate led in three of four
pairs with a median throughput ratio of 1.008×. The timings overlap.
All ten imports matched the reference audit and reopened tip.

A [second experiment](history-encoding-2514943.json) reused the encoded
header from each block for the header index. This removes one encoding per
block. Under the same protocol each variant led in two of four measured
pairs. The median throughput ratio was 1.0002×, too close to establish a
speedup. All ten imports matched the range audit and reopened tip.
A separate pair of imports produced identical SHA-256 digests over all
672,095 key/value pairs in key order, with each field length prefixed.

## Audit a stored mainnet range

Stop the writer. The audit opens a read-only SQLite snapshot. Omit both
bounds to check all descendants of genesis, or give inclusive heights.
The command below checks the macOS extension in the table above.

```sh
build/eth-cpp history --genesis .cache/history/genesis.json --data .cache/history/db \
    --audit --from 1417216 --through 1442559 --jobs 5
```

For each height the [auditor](../src/history.cpp) checks the canonical
index against the stored block and header, the parent link, fork rules,
total difficulty and Merge threshold. It verifies PoW seals and ommers,
transaction locations, receipt and transaction roots, the state root node
and applicable withdrawal and block access list commitments. It also checks
the parent links and total difficulty increments just outside a partial
range. These checks detect a constant offset across an audited interval
when either adjacent total remains correct. The state root check reads the
root object only. Re-execute into a separate directory to check the full
state transition again.

The auditor checks each receipt's outer encoding against its transaction
type before rebuilding the receipt trie. Wrapping a legacy list in an
extra RLP string could otherwise yield the same root after decoding.
The state walk also rejects extensions with an empty child. A
[read-only recheck of epoch 306](archive-recheck-2514943.json) matched
the saved range audit for 59,312 transactions and the full state walk
at 2,514,943. Both database file digests remained unchanged.

The [eight-worker range benchmark](history-batches-2514943.json) covered
blocks 2,506,752–2,514,943 on a fixed overlay. Increasing the batch limit
from 32 to 128 blocks reduced worker startup overhead. Both builds retained
the 16 MiB flush threshold. Across six alternating pairs after one warm-up
pair, the candidate took 3.64–3.78 seconds versus 4.10–4.15 seconds,
giving **1.108× median throughput**. Peak RSS rose from 357,824 to
358,408 KiB. All 14 audits returned the same JSON, including the digest
and 8,743 seals. This measures read-only range checks, excluding import
and full state traversal.

On success the command prints one JSON object. `parentHash` identifies the
block preceding the range. `hash`, `stateRoot` and `totalDifficulty` refer
to the last checked block. `sha256OfBlocks` covers the concatenated canonical
RLP blocks in height order and can be compared with the converter's output.
The counters cover only the requested range. A failed check exits nonzero
without printing a success record.

The [macOS audit](mainnet-audit.json) covered blocks 1 through 1,442,559
in 23 contiguous ranges. The LEVM build checked 3,968,375 transactions,
110,230 ommers and 1,552,789 Ethash seals. Each range starts at the
previous range's head hash, beginning with mainnet genesis. The totals,
last block hash, state root and total difficulty matched the reopened
archive. The report includes each range digest for independent checks.

Both macOS builds checked the final 25,344 blocks from 1,417,216 to 1,442,559,
including 169,920 transactions and 1,813 ommers. The 27,157 Ethash seals
passed. The range digest matched the [earlier independent archive
scans](conformance.json) on Linux and macOS,
`0xdbccee21c94d4493855ffdea07c08feb751e37bf4e35bc729c837961752256c6`.

## Audit all state at one height

Stop the writer and use a decimal block number, `0` for genesis or
`latest` for the archive tip.

```sh
build/eth-cpp history --genesis .cache/history/genesis.json --data .cache/history/db \
    --audit-state latest --jobs 8
```

The default is one reader. With multiple jobs the client splits the
16 children of the root branch across at most 16 readers. Each reader
opens its own read-only transaction, checks the archive head and selected
hash, and verifies the checkpoint source for an overlay. Keep both
databases offline throughout the scan. Each SQLite connection can use up
to roughly 64 MiB of page cache in addition to mapped pages. An overlay
uses two connections per reader. Single-threaded SQLite builds, roots
without branches and checkpoint exports use the serial walk.

In [four alternating Linux pairs](state-audit-e8210cf.json) on a shared
GCP VM, the same native executable audited the portable checkpoint at
2,422,527 in 20.53–21.25 seconds with one reader and 5.90–6.75 seconds
with eight. The median paired speedup was **3.28×**. The hash, root and
all traversal counts matched the original export on every pass, including
the warmup. This measures a warm 788 MB checkpoint on tmpfs. It excludes
block execution, checkpoint creation and network sync.

The command opens a read-only snapshot and checks the selected header
and its links to adjacent canonical blocks. Starting at the header's
state root, the [walker](../src/state_walk.hpp) follows every account,
storage trie and nonempty code reference. It recomputes the Keccak hash
of each fetched object before using it. Embedded children are part of
their parent's authenticated bytes. A missing or damaged object stops
the scan with a nonzero exit and no success record.

The JSON result identifies the block and state root. `accounts` and
`storageSlots` count leaves, including embedded leaves. `accountNodes`,
`storageNodes` and `codeReferences` count hashed objects read in each
role. `objectBytes` sums the lengths of those reads. Shared objects count
once per reference. This lets the walker release a subtree when it finishes
and keep memory proportional to traversal depth. Large states can require
many random reads.

This checks the availability of the selected block's execution state.
Use the range audit for chain history and replay for state transitions.
The scope is similar to [Geth's state verification](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/geth/snapshot.go#L260-L302).
The C++ check visits objects reachable from the selected root and leaves
unreferenced rows and secondary indexes alone.

Both macOS builds [checked the same stopped archive](mainnet-audit.json)
at genesis and at the tip of the earlier range audit. Genesis had 8,893
accounts. At block 1,442,559 the walker verified 181,063 accounts, 710,573
storage slots and 21,328 code references. Each scan at that height read
134,287,671 bytes of objects. Both builds share this C++ traversal.

On the [compact checkpoint](mainnet-checkpoint.json) at this height,
[four alternating pairs](history-state-read.json) measured a median
of 6.895 seconds with SQLite defaults and 2.736 seconds with mapping
and the larger page cache. The native build checked the same objects
and left the file digest unchanged each time. The 2.52× speedup measures
this read-only state walk on a shared Mac with a warm filesystem cache.
The checkpoint fits inside the mapping limit. Larger databases, cold
reads and block import require separate measurements.

## Continue from a compact checkpoint

When disk space is limited, export the tip of a stopped, trusted archive
to a new directory. Keep the original archive for historical queries and
independent checks. The export opens it read-only. The destination's parent
must exist and support hard links. Leave space for a temporary SQLite
journal in addition to the completed database.

```sh
build/eth-cpp history --genesis .cache/history/genesis.json \
    --data .cache/history/db --export-checkpoint .cache/history/base \
    --jobs 8 --min-free-gib 20 > .cache/history/base.json
```

Check the reported number, block hash, state root and total difficulty
against your verified tip. Keep the returned `checkpointId` separately
from the database. It is the Keccak-256 hash of the RLP list containing
the block number, block hash and cumulative difficulty. A database and
ID supplied together by an untrusted party cannot establish canonicality.

```sh
id=$(python3 -c 'import json; print(json.load(open(".cache/history/base.json"))["checkpointId"])')
build/eth-cpp history --genesis .cache/history/genesis.json \
    --data .cache/history/base --checkpoint-id "$id" --status
python3 tools/history_sync.py build/eth-cpp --data .cache/history/base \
    --checkpoint-id "$id" --through 401407 --jobs 6 --min-free-gib 20
```

The example target assumes a lower starting height. Each reopen requires
the original ID even as the tip advances. For a subsequent export, supply
that ID and choose another new directory. Keep the new ID with the new
export record. File imports and [peer sync](mainnet-sync.md) accept the
same option.

The exporter walks the reachable accounts, storage and code in bounded
batches. It retains genesis, up to 256 recent headers for `BLOCKHASH`,
their cumulative difficulties and up to seven recent block bodies and
receipt sets for the ommer window and tip checks. It reopens the staged
database, verifies the state a second time and publishes `chain.sqlite`
only if both traversals agree.

With multiple jobs and a thread-safe SQLite build, a single writer commits
one batch while the source traversal checks the next. The exporter waits
for the writer before checking disk space for another commit and before
installing the checkpoint headers. Each batch holds up to 16,384 distinct
objects or stops when it reaches 4 MiB of object data. Write order and
transaction boundaries are the same as with one job. With `--jobs 8`,
up to eight independent readers then check the closed staging file.
Omitting `--jobs` keeps both stages serial. An interrupted export can
leave a staging directory. Choose a fresh destination for a retry.

In a [five-pair comparison](checkpoint-export-16db90b.json) at block
3,006,463, overlapping traversal and writing reduced median export time
from 81.89 to 61.88 seconds. The only code change from `b62f629` was
`src/history.cpp` from `16db90b`. All five pairs favored the change.
Paired speedup ranged from 1.303× to 1.356× with a median of **1.323×**.
Median CPU time went from 94.66 to 94.98 seconds and median peak RSS
from 6,355,228 to 6,287,800 KiB. Every export matched the same
714,752,000 bytes. Both builds used eight jobs on the same eight CPUs
with warm input and fresh output on tmpfs. Other jobs ran on the shared
Linux VM. This measures checkpoint export only, without persistent disk I/O.

In a [Linux export comparison](checkpoint-export-0fb2f5b.json), eight
readers finished faster in all four alternating pairs after warmup.
The median paired speedup was **1.144×**. One reader took 127.16–155.83
seconds and eight took 114.32–117.99 seconds. All nine exports matched
the 788,049,920-byte source file byte for byte. The portable build with
the `0fb2f5b` history change read a warm checkpoint at block 2,422,527
from tmpfs and wrote fresh files to persistent disk on a shared Xeon VM.
Timing includes the serial copy, verification and publication. It excludes
external file hashing and cleanup. Import speed is a separate measurement.

The compact database supports forward execution. Use `--audit-state`
at or above its base and `--audit` for blocks executed after that base.
The [read-only RPC server](#query-imported-mainnet-history) also requires
the checkpoint ID for a compact database. The original archive retains
its existing history.

### Checked continuation at block 1,442,559

The [macOS run](mainnet-checkpoint.json) at
[5897bc4](https://github.com/alt-research/eth-cpp/commit/5897bc4e8f6cc4cbee07b5c2f00cad489239a1b5)
exported the [audited state](mainnet-audit.json) into a 202,342,400-byte
file. The source database contained 40,589,533,184 bytes plus a
354,019,272-byte write-ahead log. That difference reflects how much
history each database retains. The export took 175.38 seconds, including
the second state traversal.

The standalone client extended a copy through block 1,444,607 using a
Geth ETH/71 loopback peer. The LEVM build read the same 2,048 blocks
from a file into a separate copy. Both matched all eight commit reports
and the [full archive audit](mainnet-peer-2048.json), including 12,081
transactions, 146 ommers and 2,194 Ethash seals. Both reopened databases
also agreed on the new state traversal of 181,868 accounts, 711,944 storage
slots and 21,362 code references.

The [receipt checkpoint](../src/world.cpp) can reuse up to 16 decoded
accounts between transactions in the same block. It drops cached slots,
recomputes storage presence from each committed root and clears larger
account sets to bound the next scan. Instrumenting `World::access` on the
same 2,048 blocks showed 20,771 account trie lookups, down from 38,502
at `744f585`. Both runs made 102,835 account accesses and 11,414 storage
lookups. All eight commit reports and all 1,244,040 SQLite key-value
pairs matched. In four alternating pairs after warmup on the shared
Mac, median import time changed from 3.40 to 3.37 seconds. The small
time difference was within the observed run-to-run variation.

On a shared Linux x86-64 VM, [six alternating pairs](receipt-cache-linux.json)
compared `744f585` and `eb58ba7` on that same checkpoint after one warmup
per binary. Both used CPUs 4–7, four jobs and 256-block commits. The timed
interval includes process startup and durable writes. Every run matched
the eight commit reports and the block audit. The median elapsed times
were 7.82 and 7.68 seconds respectively. The newer build was faster in
two of six pairs, so these runs show no consistent speedup.

The first size comparison found a 4,096-byte increase in every newer
database. A separate pair reproduced the difference. SQLite's `dbstat`
showed one extra leaf page in the `kv` table. Insertion order differed,
but all 1,244,040 sorted key-value pairs had the same digest. Both
databases passed SQLite integrity checks and the complete state walk.

Both Linux x86-64 builds resumed from separate copies of the same
macOS arm64 checkpoint. Each verified the base state, imported the 2,048
blocks from a file and reproduced all eight commit reports, the block
audit and the final state traversal. Both exported a new checkpoint
at 1,444,607 with the [same identifier](mainnet-checkpoint.json).
Reopening each export and traversing its state gave the same counts
and root as the original extension.

A [longer Linux replay](mainnet-checkpoint-audit.json) used the
standalone build at `eb58ba7` and a fresh copy of the macOS checkpoint.
It executed and audited 40,192 blocks through 1,482,751, with 256,425
transactions, 3,033 ommers and 43,225 seal checks. Each of the five
reopened ranges reproduced the digest of its original RLP stream.
The block hash, state root and total difficulty matched a separate
full archive at 1,449,983 and 1,482,751. The final state traversal
covered 193,763 accounts, 743,504 storage slots and 22,290 code
references.

The [next 100 ranges](mainnet-checkpoint-continuation.json) extended
that replay through block 2,301,951. Each range passed an independent
reopen and block audit against the source RLP. From the macOS
checkpoint the replay covered 859,392 blocks, 6,406,148 transactions
and 69,022 ommers across 3,357 commits. At all 27 shared batch
endpoints through 2,301,951, the block hash, state root and total
difficulty matched the separate archive. A full traversal of the
reopened state at 2,301,951 verified 612,996 accounts, 1,698,285
storage slots and 111,379 code references.

The [independent checkpoint replay](mainnet-checkpoint-2388223.json)
continued for another 86,272 blocks through **2,388,223**. The 337
commits covered 640,462 transactions, 12,965 ommers and 99,237 seal
checks. The driver paused at its 150 GiB free space reserve. The final
4,352 blocks matched a fresh Era1 export byte for byte. A traversal of
the reopened state counted 662,072 accounts, 1,787,112 storage slots
and 132,785 code references. From the initial checkpoint at 1,442,559,
this run now covers 945,664 blocks and agrees with the separate archive
at 35 shared endpoints. These ranges overlap the primary replay.

On macOS, both builds used `--audit-from 1442560` with separate copies
of the original checkpoint. They first stopped at 1,443,071. On restart
the driver rechecked the first 512 blocks, imported the next 6,912 and
audited that extension. The 29 commit reports matched the Linux replay
after accounting for the per-process counters. A final run against the
completed target wrote no new blocks and reproduced the first Linux
range audit, including 47,927 transactions, 530 ommers and 7,954 seals.

For a shorter timing comparison, one macOS LEVM executable imported
blocks 1,442,560–1,443,071 into fresh APFS clones of the full archive
and the compact checkpoint.
The order alternated across four pairs. Both used four jobs and committed
every 256 blocks. Median elapsed time fell from **35.71 seconds to 2.27
seconds**. Each process started from the same height and processed the
same 2,989 transactions. All eight post-run audits matched. Timing
includes process startup and durable writes, excluding cloning, export
and the post-run audit. These measurements cover continuation on a
shared Mac. The export alone cost more time than one 512-block import.

## Continue with a read-only state source

To keep new writes out of a large archive, stop its writer and export an
overlay into a new directory. An overlay keeps genesis, the recent header
and ommer windows and a pin to the original tip. It stores subsequent
blocks and state changes locally. It reads missing state objects from
the original archive, which must remain accessible at exactly that tip.
The source can be a full mainnet archive or a portable checkpoint that
has never advanced beyond its exported height.

```sh
source_dir=.cache/history/db
layer=.cache/history/extension
genesis=.cache/history/genesis.json
build/eth-cpp history --data "$source_dir" --genesis "$genesis" \
    --export-overlay "$layer" --min-free-gib 20 > .cache/history/extension.json
```

Verify the hash, height, state root and cumulative difficulty against
the trusted source. Keep the returned `checkpointId` separately. The ID
uses the same formula as a portable checkpoint.

To reuse an existing portable checkpoint, set `source_dir` to its
directory and set `id` to the ID saved when you verified that export.
Add `--checkpoint-id "$id"` to the export command above. The overlay
must return the same ID. Only the small recent history window and genesis
are copied. Keep the checkpoint read-only while using the overlay.
An extended checkpoint needs a fresh portable export at its new tip.
The ordinary export rejects an overlay as its source. A different pin always fails.

Each command below requires both the ID and the source directory. Choose a target above
the current tip for `--through`.

```sh
id=$(python3 -c 'import json; print(json.load(open(".cache/history/extension.json"))["checkpointId"])')
build/eth-cpp history --genesis "$genesis" --data "$layer" \
    --checkpoint-id "$id" --state-source "$source_dir" --status
python3 tools/history_sync.py build/eth-cpp --data "$layer" \
    --checkpoint-id "$id" --state-source "$source_dir" --through 2408447 \
    --jobs 4 --commit-interval 256 --min-free-gib 20
build/eth-cpp history --genesis "$genesis" --data "$layer" \
    --checkpoint-id "$id" --state-source "$source_dir" --audit --jobs 4
build/eth-cpp history --genesis "$genesis" --data "$layer" \
    --checkpoint-id "$id" --state-source "$source_dir" --audit-state latest
```

Creation checks the anchor and state root without walking the entire
state. Each read verifies the requested object's hash. A corrupted
local value causes a failure even if the original archive has a valid
copy. The block audit covers the extension. The state audit traverses
both databases at the selected height. To make a standalone checkpoint
before moving or extending the original archive, replace
`--audit-state latest` with `--export-checkpoint NEW_DIRECTORY`. Verify
and save the new checkpoint ID. You can query the retained range of a
single overlay by supplying both the ID and the source directory.
Overlays cannot serve as full archives.

#### Continuing without copying a large overlay

Once the first overlay has advanced, stop its writer and audit its tip.
The `history` command can freeze that overlay and put subsequent writes
in a second one. This avoids copying the growing database. Both previous
databases must remain available, unchanged and read-only.

```sh
next=.cache/history/next
build/eth-cpp history --genesis "$genesis" --data "$layer" \
    --checkpoint-id "$id" --state-source "$source_dir" \
    --export-overlay "$next" --extend-overlay --min-free-gib 20
```

Verify the export against the audited tip. Save its new `checkpointId`
as `next_id` and check that `stateParentId` matches the original `id`.
Reopen the new database with both pins and both directories.

```sh
build/eth-cpp history --genesis "$genesis" --data "$next" \
    --checkpoint-id "$next_id" --state-source "$layer" \
    --state-parent "$source_dir" --state-parent-id "$id" \
    --audit-state latest
```

Use the same arguments with `--status`, `--chain FILE --audit-import`,
`--audit` or `--export-checkpoint DIR` in place of `--audit-state latest`.
Reads try the writable layer, then the frozen overlay and finally the
original database. Only a missing object permits fallback. The block
audit covers imports after the second anchor. To retire either source
or start another layer, first export and verify a standalone checkpoint.

To resume with the sync wrapper, set `first` to the block immediately
after the second anchor and `target` to the last block to verify. This
example checks the stored part of that range again on restart.

```sh
python3 tools/history_sync.py build/eth-cpp --data "$next" \
    --checkpoint-id "$next_id" --state-source "$layer" \
    --state-parent "$source_dir" --state-parent-id "$id" \
    --through "$target" --audit-from "$first" --audit-import \
    --jobs 4 --commit-interval 128 --min-free-gib 20
```

The wrapper checks both checkpoint IDs at startup and after each
import. It shares existing locks on the two source directories while
holding the writer lock on the destination. Archive RPC cannot open
a paired overlay.

On Linux, [an overlay at 2,422,527](portable-overlay-2422655.json)
started with a 2,940,928-byte database. The 788,049,920-byte portable
checkpoint remained in place and its digest stayed unchanged. The client
walked the base state through the overlay, executed another 128 blocks
from Era1, reopened the database and checked the resulting state.
The two 64-block commit reports and the full block audit matched the
[independent import into a writable copy](history-pager-05e36bd.json).
The overlay reached 230,539,264 bytes at 2,422,655. This saves the
initial copy while still requiring the original checkpoint and space
for all subsequent changes.

On a shared Apple M3 Pro, [four paired replays](history-overlay.json)
of mainnet blocks 1,442,560–1,443,071 took a median 36.68 seconds
writing directly to an APFS clone of the archive and 2.95 seconds
with an overlay, including its creation and first status check.
Both paths used four workers and committed every 256 blocks. Each
reopened audit matched all 512 blocks, 2,989 transactions and 42 ommers.
These timings exclude cloning and the final audit. The results depend
on the filesystem and early mainnet state size. They do not measure
live sync or compare clients.

## Continue through the Merge

Use `--ere-manifest FILE` to switch to ERE files starting at the first
epoch listed. By default the driver reads them beside the manifest. Each line
contains the last block number in decimal, its independently trusted full
block hash, the file's SHA-256 digest and the filename. Use lowercase hex.
For example, the pinned Nimbus sample at epoch zero has this entry.

```text
8191 0xa6860fefa339c963e1bb622526cc8dd4344eedd2a9b969e74de5cccc445fbed4 0cb10df02385fbe3a54e8be1a7d983f7d5e3823a5888460a3f991f71a7962b2a mainnet-00000-a6860fef.ere
```

To download one ERE at a time, save that line in `checkpoints.txt` and
point `--ere-url` at the [pinned Nimbus test directory](https://github.com/status-im/nimbus-eth1/tree/3aff763823ae669b5f832daabe73abe4c985f773/tests/replay).

```sh
python3 tools/history_sync.py build/eth-cpp --data .cache/history/sample \
    --through 8191 --ere-manifest checkpoints.txt --audit-from 1 \
    --ere-url https://raw.githubusercontent.com/status-im/nimbus-eth1/3aff763823ae669b5f832daabe73abe4c985f773/tests/replay
```

The driver requires a local manifest even for remote files. It uses
HTTPS for downloads and redirects, limits each download to 2 GiB and
removes the temporary archive and RLP stream after each batch. A failed
download or digest check stops that batch before execution. Omit
`--ere-url` when using `--offline`.

In a mainnet sample run, LEVM resumed the native import at block 128,
then the native build resumed at 256. A separate import of Nethermind's Era1 sample
matched at all 32 shared commit heights and across all 100,396 database
key-value pairs. The audits checked 8,191 blocks, 1,410 ommers and 9,601
seals. This early range contains no transactions and predates the Merge.

For the transition from the Geth Era1 series, start the manifest at
epoch 01896, which contains both PoW and PoS blocks. Supply consecutive
8,192-block epochs through the requested height. Only the final file may
end early. Names may include Geth's `-noproofs` suffix. The following
example needs the transition ERE and its checkpoint.

```sh
python3 tools/history_sync.py build/eth-cpp --data .cache/history/db \
    --through 15537394 --ere-manifest /path/to/mainnet/checkpoints.txt --jobs 6
```

Earlier epochs use the pinned Era1 series. A job resuming halfway through
an ERE still checks the entire file. Each ERE is imported separately even
with `--batch-eras`. The converter checks the file digest, receipt data,
header ancestry and final height and hash before passing any RLP to the
importer. This also checks the omitted suffix if the target falls inside
the file. The importer requires the first new block to extend the stored
tip and verifies the state transitions. A manifest gap after the terminal
block stops the job before import.

The operator supplies the trusted checkpoints. A digest and a hash
derived solely from the downloaded file cannot establish finality.
Already committed history is not replayed when the target is reached.
The automated path requires receipts. The standalone converter below
also accepts `--archive-head NUMBER:0xHASH` for its final input file.

## Use other archives

Pass consecutive local files in ascending order. The optional `--start` and
`--end` heights are inclusive. Every supplied file is checked in full before
any output file is replaced. A later segment requires a database containing
its parent. The example starts after the three sample archives.

```sh
python3 tools/era1.py --chain .cache/history/next.rlp --start 24576 \
    /path/to/mainnet-00003-*.ere
build/eth-cpp history --genesis .cache/history/genesis.json \
    --chain .cache/history/next.rlp --data .cache/history/db --jobs 6
```

* Era1 inputs contain pre-Merge blocks. ERE files can cover the Merge or
  post-Merge history. The converter checks block numbers, parent links,
  transaction and ommer commitments, withdrawals when present, and receipt
  roots. It checks total difficulty and recomputes the SSZ accumulator over
  PoW headers when the archive starts before the Merge.
* ERE profiles without receipts require `--allow-no-receipts`. The converter
  reports `receipts=false` for those files. C++ execution still derives and
  checks receipt roots for imported blocks.
* Archive consistency alone cannot establish canonicality. Use trusted files
  and compare the resulting head with an independently trusted block hash.
  The converter does not verify ERE proof records or consensus-layer finality.
  The C++ importer checks ancestry, fork rules, execution and PoW seals with
  [chfast/ethash v1.1.0](https://github.com/chfast/ethash/tree/83bd5ad51acf7d7fdba215347cc805d51a194d2b).
  The normal fixture runner retains its simulated PoW behavior.

## Offline checks

```sh
ctest --test-dir build --output-on-failure -R '^pow-seals$'
build/pow-tests --nimbus .cache/refs/nimbus-eth1/tests/test_stateless
python3 tests/era1.py
```

The seal test embeds mainnet blocks 1–3 including a real ommer, and a London
header at 15,515,648. It rejects changes to the nonce, mix, difficulty, extra
data and London base fee. The [Nimbus witness check](https://github.com/status-im/nimbus-eth1/tree/3aff763823ae669b5f832daabe73abe4c985f773/tests/test_stateless)
executes blocks 100 and 73,141 independently using the supplied state and
checks seals on each child and parent. Block 73,141 executed three transactions
using 231,648 gas with hash
`0xd24707ed7813e6fdbd8bdf8bbb9847639884f5fe72c3cbe2b3f754f4d58799fd`.

The offline converter regression checks the exact sample stream, substitutes
Nimbus's first ERE for Nethermind's first Era1 and compares bytes. It also
checks a range spanning two archives, damaged and missing records, and a
synthetic Geth ERE round trip through the Merge boundary.

## Query imported mainnet history

Stop the importer and point the archive server at the same genesis file and
data directory. This starts a loopback HTTP JSON-RPC listener.

```sh
build/eth-cpp serve --mainnet-archive --data .cache/history/db \
    --genesis .cache/history/genesis.json --rpc-port 18545
```

For a portable checkpoint, pass the base ID saved at export. The same
ID applies after importing more blocks. For an overlay, also pass
`--state-source DIR` pointing to the stopped archive at that exact base.
An advanced source or a different checkpoint fails before the listener
opens. For example, to query the portable copy, run

```sh
id=$(python3 -c 'import json; print(json.load(open(".cache/history/base.json"))["checkpointId"])')
build/eth-cpp serve --mainnet-archive --data .cache/history/base \
    --genesis .cache/history/genesis.json --checkpoint-id "$id" --rpc-port 18545
```

Use `eth_capabilities` to check the oldest retained block for each query.
For both checkpoint formats, state and proofs start at the base. The
transaction hash index, receipts and logs start with the next block.
The base and up to six preceding bodies are available for ommer checks.
Older headers can also remain available. An overlay uses its source only
for state objects. Query the full archive separately for earlier history.

In a [512-block mainnet replay](history-checkpoint-rpc.json) from 1,442,559,
both macOS builds returned the same 7,519 RPC results per database for
a portable copy and an overlay. The checks included all 2,989 transactions
by hash and by block, individual and grouped receipts, 381 logs, and
513 account proofs. All four databases kept their original file digest
during the read-only queries.

On the full archive, query the first block's miner balance after the block reward.

```sh
curl -s http://127.0.0.1:18545/ -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"eth_getBalance","params":["0x05a56e2d52c817161883f50c441c3228cfe54d9f","0x1"]}'
```

The expected result is `0x4563918244f40000`, or 5 ETH. The same address has
zero balance at genesis. Other reads include canonical blocks and their
`totalDifficulty`, ommers, transactions, receipts, logs, state proofs, and
raw headers and blocks. `latest` is the imported head. A local history import
supplies no consensus checkpoints, so `safe` and `finalized` block queries
return null.

The server checks the stored genesis and fork schedule, canonical tip,
total difficulty and endpoint state roots on startup. It opens SQLite
read-only in one snapshot. SQLite may create a WAL shared-memory sidecar
(`chain.sqlite-shm`). Stop the server before appending more blocks, then
restart it to see the new head. Engine API, wallet signing, transaction
submission, P2P, pruning, filters, simulation and tracing are disabled in this
mode. No JWT or node key is generated.

Run `python3 tests/history.py build/eth-cpp` and
`python3 tests/history_sync.py build/eth-cpp` to check interrupted imports,
restart, historical queries and the read-only restrictions on a disposable
130-block database.
