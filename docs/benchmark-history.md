# Mainnet proof-of-work import benchmark

[The harness](../tools/bench_history.py) compares the C++ history importer with
[pinned Geth's `core.BlockChain.InsertChain`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/blockchain.go#L1901).
Both processes read the same local RLP stream and write independent archive
databases. The comparison covers offline import, including disk writes.
It cannot predict live sync or isolated EVM throughput.

## Measurements

On an Apple M3 Pro running macOS arm64 and Go 1.27.4, the median
for 8,192 blocks with 5,821 transactions fell from **6.988 s to 2.612 s**
when the C++ importer used the new archive layout. Geth with external
seal checks took 3.193 s in the same session. Each cell below shows
three process wall times in seconds with the median in bold.

| Mainnet heights | Transactions | Ommers | eth-cpp | Geth + external seals |
| --- | ---: | ---: | --- | --- |
| 1–8,192 | 0 | 1,410 | 2.643, **2.498**, 1.867 | 3.888, **2.986**, 2.246 |
| 65,536–73,727 | 5,821 | 693 | 2.794, 2.568, **2.612** | **3.193**, 2.918, 3.566 |

Use comparisons within a session. In an earlier session on the same
machine with the [previous layout](https://github.com/alt-research/eth-cpp/commit/9a82c05),
the second range took 8.958 s in C++ and 6.639 s in Geth.
The C++ executable SHA-256 for the table is
`4fb4c6e1dd928eee0c92ac25b21e125fc7e6d8921f4d2193b33404c568e9028e`.

Both clients agreed on every sampled canonical header and consensus receipt
list, including the 65,535-block prefix built for the second test. The
fingerprints below cover only the measured blocks.

| Heights | SHA-256 of input RLP | SHA-256 of alternating header and receipt-list RLP |
| --- | --- | --- |
| 1–8,192 | `f04dc203f5bb0f912e4346550f3514004abdf6d2e2267752681dc43ad82941cd` | `097182934a7ad4bd1826b431aec5ff1bc7578432086f99986aeafd81f6dbd114` |
| 65,536–73,727 | `7c91fdf29c3fc2d8de26033702e14d92d36ebb4df9e4ac0f609a0f2e2416bf35` | `be50add4dd553a004c5210081894369037eceac1300dda877353f8c52562ee99` |

The later run ended at block
`0x3eae1fdb84122d146a4ca01b4659f97cecc504d7a73cbc8a628a5fb7c5771310`,
state root `0x5415ac1b7d5acfc2af2d25d3e83c64b0ce3ec33d506320d1c46688af418e4940`
and total difficulty `0x145655cd4ba2f91`.

## Importing blocks 172,032–180,223

After the [receipt root update](performance.md#pre-byzantium-receipt-roots)
at `12ae4e1`, the same harness ran five alternating rounds with six jobs on
arm64 macOS. **Geth was faster on this segment.** Both clients independently
imported the first 172,031 blocks, then started each timed run from a fresh
copy of their own archive. The measured segment contained 8,192 blocks,
12,025 transactions and 316 ommers.

| Client | Median wall time | Blocks per second |
| --- | ---: | ---: |
| eth-cpp | 6.018 s | 1,361 |
| Geth + external seals | 4.722 s | 1,735 |

The [per-run results](history-172032.json) include hashes of both programs,
the input stream and the matching header and receipt lists. The two clients
also agreed on the state root, block hash and total difficulty after the
prefix and after each timed import. SQLite used synchronous WAL commits.
Geth used LevelDB with unsynchronized WAL writes. Other local jobs were
active, so compare the two clients within this run.

A [five-round repeat](history-172032-checkpoint.json) at `682bbed` with the
512 MiB checkpoint interval measured **5.465 s** for eth-cpp (1,499 blocks/s)
and **4.119 s** for Geth with external seals (1,989 blocks/s). The input,
verified prefix and final commitments matched the earlier run. Host load
varied between runs, so the [paired checkpoint measurements](#checkpoint-interval)
are a better measure of the effect of that change.

Two later runs at `c8bd81d` raised the group limit to **512 blocks for
both clients**. Both programs again produced the same prefix and final
commitments, including the digest over every header and receipt list.

| Alternating pairs | Median eth-cpp | Median Geth + external seals | Pairs won by eth-cpp |
| --- | ---: | ---: | ---: |
| [5 pairs](history-172032-512.json) | 6.888 s | 7.266 s | 3/5 |
| [7 pairs](history-172032-512-repeat.json) | 7.116 s | 7.584 s | 5/7 |

Both medians favored eth-cpp at this setting. These runs shared the
machine with other jobs and retained the durability differences described
below. The earlier 128-block trials favored Geth. For a comparison of the
two group limits in C++ under the same load, see [the paired measurements](#blocks-per-commit).

To repeat the test, give the harness consecutive mainnet block RLP from
height 1 through at least 180,223 and use `--start 172032 --blocks 8192
--jobs 6 --runs 5` with the [reproduction steps](#reproduction). Add
`--commit-interval 512` for the last two rows and `--runs 7` for the repeat.

## Archive layout

The [database constructor](../src/database.cpp) creates an ordinary SQLite
rowid table with an index over the binary primary key for both new
[history archives](../src/history.cpp) and new live nodes. New trie nodes
and block bodies have effectively random keys. Their values append in
rowid order while the compact index absorbs the scattered writes. Existing
`WITHOUT ROWID` tables keep values in key order. Both layouts stay
readable and writable without migration.

For the second range, the harness's `import_range` function rotated
between the two SQLite layouts and Geth. Each process used a copy of its verified
65,535-block archive. Both SQLite layouts used the same C++ binary, 64 MiB
cache, 65,536-page checkpoint interval and `synchronous=FULL`. The old layout
took **6.988**, 7.306 and 6.409 seconds. The new layout reduced median
wall time by 62.6% and database size from 448,430,080 to 413,372,416 bytes.
Both SQLite files passed `PRAGMA integrity_check`. All 998,100 key-value
rows agreed byte for byte. A separate Keccak check verified every stored
header and all 608,762 trie and code records, including the root node for
each of the 73,728 states from genesis through the final block.

Read results were sensitive to cache state. The following medians cover
four runs of each layout. The last two rows use the same 8,192 random
trie and code keys from the full archive, one new APFS clone for each
pair of reads, with a fresh read-only SQLite connection for each pass.

| Read workload | Previous layout | Indexed layout |
| --- | ---: | ---: |
| C++ replay of 8,192 already imported blocks | 136 ms | 118 ms |
| Shuffled root nodes for those blocks | 60 ms | 52 ms |
| Random keys, first pass on a clone | 2,909 ms | 2,766 ms |
| Random keys, repeated pass | 85 ms | 82 ms |

The timings include hashing the returned values for each SQLite probe.
A primary-key lookup can require a second tree traversal to reach the
value. These local measurements do not establish lookup performance on
larger archives or slower disks.

The trade-off also depends on the workload. In a separate four-pair
local replay of the first 256 [Orbit](orbit.md) blocks, both layouts used
the same native C++ client with one execution worker and full WAL
synchronization. Median time for Engine submission, fork choice after
each payload and close fell from 7.116 to 6.108 seconds. The closed file
grew by 5.8% and the sampled peak for database, WAL and shared memory
grew by 1.2%. A manual prune to eight states after reopening took
0.333 seconds with the previous layout and 0.408 seconds with the index.
Both layouts contained the same 236,890 rows before pruning and the same
65,198 afterwards. Every key and value agreed.

With automatic pruning set to keep 128 states and run every 32 blocks,
the same Orbit range triggered four maintenance passes. The benchmark
waited for each pass. Median import time including maintenance fell from
23.451 to 20.680 seconds, with lower elapsed time in all three pairs.
These macOS arm64 runs used fresh databases. An existing node keeps its
original layout across restarts.

## Copy an existing archive

The optional [offline converter](../tools/repack_history.py) accepts
legacy history archives only. It rejects the additional transaction pool
metadata found in live databases. Stop
all clients using the source and choose a new output directory outside
the source. Its parent must exist on a filesystem that supports hard links.
Allow free space equal to 1.5 times the source file size plus 32 MiB.

```sh
python3 tools/repack_history.py build/eth-cpp --genesis .cache/history/genesis.json \
    --source .cache/history/db --output .cache/history/indexed
build/eth-cpp history --genesis .cache/history/genesis.json \
    --data .cache/history/indexed --status
```

The converter opens the legacy database read-only. It rejects nonempty
WAL or rollback journals, unknown schemas and existing destinations.
It checks SQLite integrity on both files, compares every row in `kv`
and `pending_tx` and verifies matching mainnet heads with `history --status`.
Only then does it publish the staged file as `chain.sqlite`. It leaves
the original in place. The default time budget is 3,600 seconds. Use
`--timeout SECONDS` for larger copies. These checks validate the copy
without replaying its historical transactions.

## Checkpoint interval

A separate C++ experiment with the previous layout repeated blocks
65,536–73,727 from copies of one seed. With a 64 MiB SQLite cache,
moving the automatic WAL checkpoint from 16,384 to 65,536 pages
reduced median wall time from 8.38 seconds
(four runs) to 6.81 seconds (three runs). The sampled high-water mark of
the WAL rose from 147 to 275 MiB. Peak resident memory remained around
118 MiB. The interval is a checkpoint trigger, so a batch can exceed it.

Adding a 128 MiB file mapping lowered the median to 6.18 seconds but also
raised peak resident memory to 246 MiB. The selected configuration leaves
memory mapping unchanged.

The [current importer](../src/database.cpp) triggers an automatic checkpoint
at 131,072 pages only when writing historical archives. The live node's
settings are unchanged. Six alternating pairs per row on macOS arm64 used
the indexed layout, warmed copies of the same starting database, six
workers and 8,192 blocks per process. The two executables differed only in
the threshold. The host also ran other workloads.

| Range | 65,536 pages | 131,072 pages | Median time saved |
| --- | ---: | ---: | ---: |
| 65,536–73,727 | 5.410 s | 5.116 s | 5.4% |
| 172,032–180,223 | 8.798 s | 8.024 s | 8.8% |

The longer interval won five of six pairs on each range. Head, state root,
total difficulty and the digest of all encoded headers and receipt lists
matched on all 24 imports. A diagnostic run of the later range recorded
316,835 WAL frames with either setting. Counting each modified page once
per WAL generation gave 168,433 pages across five generations and 121,020
across three. The sampled peak WAL size rose from 278 to 534 MiB.

Every group in these runs committed with `synchronous=FULL`.
In two disposable copies, an instrumented executable exited immediately
after group 21 or just before group 22 committed. Both archives reopened
at block 174,719. Each resumed by matching 2,688 stored blocks and importing
5,504 more. The final block, state, difficulty and header and receipt digest
matched the uninterrupted run. These checks simulate process exit, without
testing a physical power loss.

## Blocks per commit

The [history importer](../src/history.cpp) defaults to 128 new blocks per
transaction. Two trial builds differed only in the group limit. Six
alternating pairs per range used six workers on arm64 macOS and warmed
copies of the same database at the preceding height. The 512-block limit
won 11 of the 12 pairs. The table reports median wall times and the median
of each process's peak resident memory. Other jobs were active.

| Mainnet blocks | 128 blocks | 512 blocks | Time saved | Peak memory at 128 / 512 |
| --- | ---: | ---: | ---: | ---: |
| 65,536–73,727 | 3.731 s | 3.287 s | 11.9% | 109 / 120 MiB |
| 172,032–180,223 | 5.619 s | 4.927 s | 12.3% | 127 / 149 MiB |

All runs agreed on the head, state root, total difficulty and the digest
of the encoded headers and receipt lists. The interval changes the amount
of work in each commit. Both settings retain full WAL synchronization.

In a separate test of the command-line option, the 512-block process was
killed with a 136,730,472-byte WAL. The database reopened at block 172,543.
The restarted importer recognized 512 blocks, imported 7,680 more and
matched the uninterrupted 128-block run through 180,223. Both archives
passed SQLite's integrity check and all 3,339,394 key/value pairs matched
byte for byte. The [regression tests](../tests/history.py) also exercise
failed publication, seal errors and an interval change after restart.

## Writer page cache

On mainnet blocks **2,422,528–2,422,655**, increasing the SQLite writer
cache target from 64 MiB to 1,024 MiB reduced repeated reads and writes
within each 64-block commit. We used the same Linux native executable
at [05e36bd](https://github.com/alt-research/eth-cpp/commit/05e36bd7af784ecdaa27505eadbee782117432fd)
for both settings. The [raw trials](history-pager-05e36bd.json) include
the warmup pair numbered zero. Medians below exclude that pair.

| Six timed pairs on tmpfs | Default | 1,024 MiB |
| --- | ---: | ---: |
| Elapsed time | 21.84 s | 19.15 s |
| Peak RSS | 157 MiB | 863 MiB |
| Bytes passed to write calls | 3,003,155,783 | 1,053,255,039 |
| Write calls | 1,038,257 | 409,679 |

The larger cache won six of six timed pairs, reducing elapsed time by
8.75% at the median of paired changes. Linux process I/O counters include
the child's standard streams. The 64.93% reduction in `wchar` measures
bytes submitted to system calls. On tmpfs both `write_bytes` counters
were zero. Peak memory grew by about 706 MiB, so the default remains
64 MiB.

We repeated the experiment on the VM's persistent volume. In four
timed pairs the larger cache won three times, cutting elapsed time by
9.82% at the median of paired changes. The separate time medians were
45.48 s and 42.28 s. Median Linux `write_bytes` was 1,641,910,272
for both settings. These trials establish no decrease in bytes written
to storage. Both processes ran at idle I/O priority on the shared disk.

Each process started from a fresh copy of the [verified checkpoint at
2,422,527](mainnet-portable-2422527.json). Copying the seed and verifying
it were outside the timer. The timed interval covered process startup
through database close. After each run we reopened the tip, audited the
128 blocks against the input RLP and hashed the closed database file.
Both commit records matched the forward mainnet import. Every run
reproduced the same 1,016,459,264-byte database, including all 897
transactions and 11 ommers. Both targets kept full WAL synchronization.
The VM was shared with other work.

To reproduce, use the checkpoint ID and the RLP stream identified by
the digests in the raw trials. Alternate the order of the two settings
between pairs, starting with the larger cache. Use a separate fresh
copy of the checkpoint as `$WORK` for every process.

```sh
# Set the positional arguments to --cache-mib 1024 or leave them empty.
taskset -c 24-31 "$CLIENT" history --genesis "$GENESIS" --data "$WORK" \
    --checkpoint-id "$ID" --chain "$RLP" --jobs 8 --commit-interval 64 \
    --progress "$@"
"$CLIENT" history --genesis "$GENESIS" --data "$WORK" --checkpoint-id "$ID" --status
"$CLIENT" history --genesis "$GENESIS" --data "$WORK" --checkpoint-id "$ID" --audit --jobs 8
sha256sum "$WORK/chain.sqlite"
```

### Batching archive writes

The [paired trials](history-batch-ce117d7.json) used the same 128 mainnet
blocks and 64 MiB SQLite cache target on both sides. Grouping validated
state objects and sorting large writes reduced elapsed time in all six
timed pairs. The median paired time reduction was **27.13%**. The median
peak RSS increased by 87 MiB.

| Six timed pairs on tmpfs | Before | Batched |
| --- | ---: | ---: |
| Elapsed time | 29.91 s | 21.88 s |
| User and system CPU | 30.28 s | 22.31 s |
| Peak RSS | 157 MiB | 245 MiB |
| Bytes passed to read calls | 5,782,388,757 | 3,138,117,605 |
| Bytes passed to write calls | 3,003,155,783 | 1,051,030,807 |
| Write calls | 1,038,257 | 559,626 |

In that build, a block with at least 1,024 new objects could start
a batch. Later blocks read staged objects by content hash. The writer
drains the batch at the end of the same database transaction or when the
estimated storage charge would exceed 128 MiB. This accounting limit
excludes the current block and allocator overhead. A save with at least
4,096 state rows sorts their keys before the SQLite writes. Every block
still undergoes execution and root checks. A failed group rolls back its
block metadata and its state together.

Both binaries used Linux Release with native CPU tuning, Bogota disabled
and sccache. The baseline was `8f4b644`. The second binary applied just the
production changes from `ce117d7` to that baseline, before a comment and a
redundant include were added. For a repeat, apply the diff from that
commit for `src/history.cpp`, `src/import_cache.hpp` and `src/database.cpp`.
Use the writer page cache procedure above with eight workers on CPUs
24–31, omit `--cache-mib` and use separate checkpoint copies. Run the
batched build first in warmup pair zero and reverse order each pair.

All 14 invocations matched both commit reports and the reopened audit
of 897 transactions and 139 seals. For each build the closed database
was byte-identical across its seven runs. Page layout differed across
builds. Both warmup databases passed SQLite integrity checks, had empty
pending pools and produced the same digest over **4,742,657** rows in
key order. For each row the digest input was two big-endian 32-bit lengths
followed by the key and value. The machine was shared and timings varied
across experiments. The 65% decrease in bytes passed to write calls includes
standard streams. Physical write counters were zero on tmpfs. The effect
on persistent storage and sustained sync remains unmeasured.

### Starting an archive batch earlier

The importer now begins staging at 32 new objects so ordinary blocks can
share a sorted write. The 128 MiB accounting limit and transaction
boundaries stay the same. A Linux comparison against `1df4c86` used
blocks 2,506,752–2,514,943, eight workers and a 1,024 MiB SQLite cache
on a persistent volume. Each run began with a fresh overlay on the same
checkpoint. Results exclude one warm-up pair per interval.

| Blocks per commit | Pairs finishing sooner | Median paired throughput gain |
| --- | ---: | ---: |
| [128](history-staging-1df4c86.json) | 4 of 4 | 1.64% |
| [512](history-staging-512-1df4c86.json) | 4 of 4 | 2.47% |

All 20 imports matched the reopened tip, the audit of 59,312 transactions
and 8,743 seals, and the digest of 672,095 ordered key-value rows.
These results cover one historical archive on a shared machine.

### Changing the commit interval on disk

Keeping the cache target at 1,024 MiB, we compared two 64-block commits
with a single 128-block commit on the same input. The larger group
reduced Linux `write_bytes` from 1,641,910,272 to 1,433,382,912 in
every pair, a 12.70% drop. Each commit used full WAL synchronization.
A larger group exposes more work to replay after an interruption.

In four measured pairs the larger group finished first three times.
Median elapsed times were 34.91 s for 64 and 33.74 s for 128. Paired
changes varied from 27% faster to 43% slower, with a median of 19%
faster on this shared disk. The [interval trials](history-pager-05e36bd.json)
include a separate warmup. The harness mapped the SQLite files during
its warmup checks, so the inherited peak RSS cannot distinguish memory
usage in this experiment.

To repeat, use the commands above with `--cache-mib 1024`, starting
with `--commit-interval 128` and alternating the order between pairs.
Both warmups passed SQLite integrity checks and agreed on 4,742,657
key/value rows. In ascending key order we hashed each pair's two
big-endian 32-bit lengths followed by the key and value. Each timed
copy matched its own warmup file byte for byte. The two layouts
differed by one page. Every run passed the same reopened block audit.

## What is comparable

* The [Go adapter](../tools/geth/bench/main.go) uses Geth's built-in mainnet
  genesis and consensus rules. At this pin,
  [Geth's Ethash engine](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/consensus/ethash/ethash.go#L34-L40)
  checks header rules and ommers but accepts PoW seals. The adapter computes
  each seal hash with Geth and passes it through a [C++ bridge](../tools/geth/bench/seal.cc)
  to the same chfast light verifier linked into eth-cpp. It verifies every
  block and ommer before insertion. This is a modified benchmark workload,
  and both paths share a seal verifier.
* Both clients execute transactions and check the state and receipt roots.
  The [Geth validator](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/block_validator.go#L149-L214)
  and [C++ execution path](../src/execute.cpp) derive their own receipts.
  After timing, the harness reopens each database and compares SHA-256 over
  consecutive RLP headers and receipt lists. It restores Geth's compact
  receipts to consensus encoding first. It also compares the head hash,
  state root, cumulative difficulty and counts of blocks, ommers and
  transactions. The Go adapter sums header difficulty starting at genesis.
  C++ persists the running total and checks the Merge threshold.
* Each process reads groups of up to 128 blocks by default. The benchmark
  option `--commit-interval N` sets both the C++ group limit and the Geth
  adapter's maximum blocks per `InsertChain` call. C++ can verify the next
  group during execution. The Go adapter verifies the group first and then
  calls `InsertChain`. The harness uses six C++ jobs and `GOMAXPROCS=6`.
  The shared machine had no CPU affinity or filesystem cache isolation.
* **Durability differs.** C++ uses SQLite WAL with `synchronous=FULL` and
  commits each verified group together with its canonical indexes. The
  Geth adapter uses a hash-trie archive, transaction indexing, no snapshots,
  64 MiB of clean trie cache and a 64 MiB LevelDB budget.
  [Geth's LevelDB wrapper](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/ethdb/leveldb/leveldb.go#L331-L344)
  has no explicit WAL sync in `SyncKeyValue`. The later database occupied
  about 413 MB in SQLite and 229 MB in LevelDB after process exit. Storage
  layout, compression and durability all affect the comparison.

## Reproduction

Use a configured release build, the pinned Geth checkout, a C++20-capable
compiler for cgo and the [archive preparation steps](era1.md). The Go
adapter builds in a temporary module using Geth's own requirements and
checksums. Use `--verifier PATH` if the matching `libethash_verifier.a`
is outside the executable's directory. Once modules are cached,
`GOPROXY=off` enables offline runs.

```sh
cmake --build build --target eth-cpp
python3 tools/era1.py --genesis .cache/history/genesis.json \
    --chain .cache/history/blocks.rlp
python3 tools/bench_history.py build/eth-cpp --genesis .cache/history/genesis.json \
    --chain .cache/history/blocks.rlp --start 1 --blocks 8192 --jobs 6 --runs 3
```

For the later range, set `ERA_DIR` to the directory containing mainnet
archives 00003 through 00008 verified against the
[pinned checksum list](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/era/eradl/checksums_mainnet.txt).

```sh
python3 tools/era1.py --chain .cache/history/next.rlp --start 24576 \
    "$ERA_DIR"/mainnet-0000[3-8]-*.era1
python3 tools/bench_history.py build/eth-cpp --genesis .cache/history/genesis.json \
    --chain .cache/history/blocks.rlp .cache/history/next.rlp \
    --start 65536 --blocks 8192 --jobs 6 --runs 3
```

Supply consecutive inputs beginning with block 1. The harness creates
temporary directories and imports the prefix once for each client. It
times each process from launch through shutdown, using a fresh copy of
its seed for every run and alternating which client runs first. Compilation,
prefix preparation, copying and subsequent database verification are
outside the timer. Allow disk space for both seeds, a working database,
the RLP slices and the active WAL. Use `--scratch DIR` to select a volume.
The JSON report contains individual timings, input and binary digests,
database sizes, verification results and median rates. It exits with an
error on any disagreement.
