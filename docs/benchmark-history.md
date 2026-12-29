# Mainnet proof-of-work import benchmark

[The harness](../tools/bench_history.py) compares the C++ history importer with
[pinned Geth's `core.BlockChain.InsertChain`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/blockchain.go#L1901).
Both processes read the same local RLP stream and write independent archive
databases. The comparison covers offline import, including disk writes.
It cannot predict live sync or isolated EVM throughput.

## Measurements

On an Apple M3 Pro running macOS arm64 and Go 1.27.4, the result depended on
the block range. C++ was faster on the transaction-free range. Geth with
external seal checks was faster on the later range. Each cell shows three
process wall times in seconds with the median in bold. This build used
the 65,536-page checkpoint interval described below.

| Mainnet heights | Transactions | Ommers | eth-cpp | Geth + external seals |
| --- | ---: | ---: | --- | --- |
| 1–8,192 | 0 | 1,410 | 4.607, **3.397**, 3.334 | 7.447, **5.908**, 5.018 |
| 65,536–73,727 | 5,821 | 693 | 9.053, **8.958**, 8.575 | 7.227, **6.639**, 5.733 |

Host load varied considerably. In an earlier session with the
[16,384-page configuration](https://github.com/jiayaoqijia/eth-cpp/commit/563e39f),
median times for C++ and Geth were 1.953 and 2.539 seconds on the first
range, then 8.277 and 3.675 seconds on the second. Use comparisons
within a session. The C++ executable SHA-256 for the table is
`9c3d474739093bdef72151feffa94972838eb1732056d75dc6a82081df535c48`.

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

## Checkpoint interval

A separate C++ experiment repeated blocks 65,536–73,727 from copies of
one seed. With a 64 MiB SQLite cache, moving the automatic WAL checkpoint
from 16,384 to 65,536 pages reduced median wall time from 8.38 seconds
(four runs) to 6.81 seconds (three runs). The sampled high-water mark of
the WAL rose from 147 to 275 MiB. Peak resident memory remained around
118 MiB. The interval is a checkpoint trigger, so a batch can exceed it.

The [database configuration](../src/database.cpp) applies this setting
only during writable historical import. SQLite can combine more updates
to the same pages between checkpoints. Every batch still commits with
`synchronous=FULL`. Adding a 128 MiB file mapping lowered the median
to 6.18 seconds but also raised peak resident memory to 246 MiB. The
selected configuration leaves memory mapping unchanged.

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
* Each process reads groups of up to 128 blocks. C++ can verify the next
  group during execution. The Go adapter verifies the group first and then
  calls `InsertChain`. The harness uses six C++ jobs and `GOMAXPROCS=6`.
  The shared machine had no CPU affinity or filesystem cache isolation.
* **Durability differs.** C++ uses SQLite WAL with `synchronous=FULL` and
  commits each verified group together with its canonical indexes. The
  Geth adapter uses a hash-trie archive, transaction indexing, no snapshots,
  64 MiB of clean trie cache and a 64 MiB LevelDB budget.
  [Geth's LevelDB wrapper](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/ethdb/leveldb/leveldb.go#L331-L344)
  has no explicit WAL sync in `SyncKeyValue`. The later database occupied
  about 448 MB in SQLite and 229–236 MB in LevelDB after process exit. Storage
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
