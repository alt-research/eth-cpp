# Execution client performance by workload

**At `de0cde6`, C++ won all 24 stateless replay pairs against Ethrex,
eth-rattle and Geth. At `7ad506b`, C++ won all 12 disk imports against
Geth on a Xeon 6975P-C with default write policies.** The previous two
runners split 6–6 and favored Geth 12–0. C++ used less CPU and memory
on all three. A [later fork-choice experiment](#fork-choice-experiment-on-amd-epyc-9v45)
lost all 20 disk imports against Geth and stayed off main.
There is no measured winner for sustained mainnet sync.

Read each row separately. A speed ratio above 1 means C++ was faster.
It is the median of the reference time divided by C++ time in each pair.
The side-by-side values are independent medians. Different hardware,
storage policies and workload weights make a single overall score misleading.
See the [pinned sources](../references.lock) and [feature coverage](coverage.md).

## Import results by storage medium

The same synthetic chain of 600 blocks and 612 transactions produced
different winners across Linux runs. Times are medians of 12 rounds
per configuration. The C++ revisions and hosts differ between rows.

| Storage | C++ elapsed | Geth default elapsed | C++ CPU / Geth CPU | C++ peak RSS / Geth peak RSS (KiB) | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| [RAM-backed tmpfs, receipt change](performance.md#encoding-ordinary-receipts) | 594 ms | 917 ms | 596 / 1,625 ms | 72,796 / 165,258 | 12/12 |
| [Persistent disk, header change](#persistent-import-cpu-and-disk) | 1,565 ms | 855 ms | 716 / 1,441 ms | 73,448 / 162,626 | 0/12 |
| [Persistent disk, AMD runner](#default-settings-at-4a53d2c) | 473 ms | 384 ms | 288 / 612 ms | 67,456 / 170,448 | 0/12 |
| [Persistent disk, Xeon 8573C](#four-write-policies-at-c094aad) | 586 ms | 588 ms | 317 / 949 ms | 67,708 / 159,528 | 6/12 |
| [Persistent disk, Xeon 6975P-C](#persistent-import-cpu-and-disk) | 307 ms | 428 ms | 256 / 749 ms | 67,728 / 162,990 | 12/12 |

C++ used less CPU and memory in all five runs. On disk, C++ took 710 ms
longer on the first host and 89 ms longer on the second. On the third
host the difference in medians was under 2 ms. C++ finished 121 ms
sooner on the fourth host. The gap is sensitive
to write barriers. A comparison with matched crash recovery guarantees
is still open. The [new receipt encoder](receipt-encoder-c91fd02.json)
split wins evenly with the previous C++ build in 24 repeat imports
on tmpfs, so the faster encoding alone has no demonstrated impact
on full import times.

### Reserving 8 MiB for SQLite WAL on Intel Xeon 6975P-C

[Run 53248059657](https://github.com/alt-research/eth-cpp/actions/runs/53248059657)
tested a [one-time WAL allocation hint](https://github.com/alt-research/eth-cpp/commit/d1950116db3b3ac9f7ec2c169187f9b7e03f8a2d)
on fresh disk databases. Each series alternated 20 pairs on the same four
logical CPUs with three jobs, 600 blocks and 612 transactions. Both C++
builds batched writes and used FULL synchronization. The Geth comparison
used its default write policy, so it measures different durability guarantees.

| Comparison | Build | Median wall ± sample SD | Median timed CPU | Median peak RSS (KiB) | Median output bytes |
| --- | --- | ---: | ---: | ---: | ---: |
| [C++ pair](wal-size-d195011-baseline.json) | Previous | 343.11 ± 29.46 ms | 242.25 ms | 51,276 | 94,056,448 |
| C++ pair | Hint | 372.99 ± 43.86 ms | 238.50 ms | 50,964 | 102,268,928 |
| [Geth pair](wal-size-d195011-geth.json) | Hint | 288.17 ± 5.25 ms | 241.89 ms | 66,776 | 102,268,928 |
| Geth pair | Geth | 426.84 ± 12.01 ms | 754.45 ms | 166,172 | 22,982,656 |

The hint won 7 of 20 C++ pairs with a median paired speedup of 0.922×.
It increased writes and left all 1,221 WAL sync calls in place, so we
kept it out of the client. The [sync counters](wal-size-d195011-result.json)
include one warmup per build. Median time in those calls for the same
candidate fell from 109.97 ms in the first series to 64.96 ms in the
second. The candidate beat Geth in 20 of 20 pairs in the second series
(median 1.483×, range 1.419–1.586×). Fork choice still took 43.29 ms
against Geth's 31.67 ms. The change in sync time between series makes
a direct comparison of the first baseline with Geth unreliable.

### Grouping index entries by hash on AMD EPYC 9V45

The [experimental helper at 58e6df2](https://github.com/alt-research/eth-cpp/commit/58e6df2bc155d9483a50b8ff4281e5b43b504d35)
sorted 33-byte keys by hash and then by record type in a SQLite unique
index. This puts a block's header, body and receipts close together.
The logical keys stayed unchanged. Only the helper's fresh databases
used the experimental format.

The [Linux run](https://github.com/alt-research/eth-cpp/actions/runs/53245426362)
used four CPUs, three workers and disk-backed storage. Each series
alternated order for 20 measured pairs after a warmup. Every C++ run
reopened the database, checked SQLite integrity and matched the same
digest of 16,961 ordered rows. Both C++ builds used 2 KiB pages, WAL
batching and FULL synchronization. Geth used its default write policy,
which has different durability guarantees.

| Comparison | Build | Median wall ± sample SD | Median timed CPU | Median peak RSS (KiB) | Median output bytes |
| --- | --- | ---: | ---: | ---: | ---: |
| [C++ pair](hash-index-58e6df2-baseline.json) | Previous | 462.20 ± 58.13 ms | 263.11 ms | 88,520 | 94,056,448 |
| C++ pair | Grouped | 456.59 ± 41.72 ms | 261.06 ms | 88,518 | 88,870,912 |
| [Geth pair](hash-index-58e6df2-geth.json) | Grouped | 458.91 ± 13.82 ms | 264.77 ms | 88,072 | 88,870,912 |
| Geth pair | Geth | 381.71 ± 19.83 ms | 612.06 ms | 161,924 | 22,982,656 |

Grouping reduced median output by 5.5%. It won 12 of 20 pairs against
the previous build with a median paired speedup of 1.008× and a range
of 0.740–1.600×. Geth won all 20 comparisons. Median fork choice time
was 86.50 ms for C++ and 26.09 ms for Geth. The small, variable time
savings do not justify changing the production database format.

### Fork choice experiment on AMD EPYC 9V45

The [candidate](https://github.com/alt-research/eth-cpp/commit/e80f355e8676ad62f8e256b7f6124f01cb205858)
borrowed cached headers and avoided a temporary vector when the selected
block directly extended the tip. It passed core, WAL, Engine, inclusion
and pruning checks on [the Linux runner](https://github.com/alt-research/eth-cpp/actions/runs/53242892328).
Against [the previous code](fork-choice-c99e97d-baseline.json), it won
8 of 20 alternating pairs with a median paired speed ratio of 0.997×.
Both builds spent 24.49 ms of CPU on fork choice and generated identical
median filesystem output. Both used FULL SQLite synchronization with
WAL batching. The experiment did not establish an improvement.

In a separate [20-pair comparison](fork-choice-c99e97d-geth.json) on
that same runner, Geth won all 20 fresh imports. Each importer used three
workers on the same four CPUs and the same 600 blocks. A warm-up pair
was excluded. Geth used its normal write policy. Crash durability may
differ between the two clients.

| Metric | C++ candidate | Geth |
| --- | ---: | ---: |
| Median wall time | 433.07 ms | 374.02 ms |
| Wall time standard deviation | 14.58 ms | 12.21 ms |
| Median submission time | 341.87 ms | 348.13 ms |
| Median fork choice time | 82.31 ms | 23.92 ms |
| Median timed CPU | 249.28 ms | 576.37 ms |
| Median peak RSS | 66,724 KiB | 168,938 KiB |
| Median filesystem output | 94,056,448 bytes | 22,982,656 bytes |

## Stateless execution

### Native Linux replay against three clients at de0cde6

The [January 2 measurements](replay-native-de0cde6.json) cover 115 mainnet
witnesses from blocks 26,687,151–26,687,265. All four clients agreed on the
ordered heights, block hashes and gas used (3,345,712,583 gas). C++ finished
sooner in every timed pair. It also used less median CPU time and less
median peak memory per worker in all six comparisons. At four workers the
closest memory result was against eth-rattle, at 70,464 versus 79,740 KiB.

| Reference | CPUs | C++ / reference Mgas/s | Paired speed (range) | CPU seconds | Peak worker RSS (KiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 1 | 201.87 / 149.22 | 1.354× (1.353–1.355) | 16.57 / 22.42 | 71,084 / 393,498 |
| Ethrex | 4 | 782.22 / 587.47 | 1.331× (1.258–1.343) | 16.59 / 22.52 | 70,532 / 293,644 |
| eth-rattle | 1 | 201.39 / 140.45 | 1.436× (1.429–1.440) | 16.61 / 23.82 | 71,046 / 96,222 |
| eth-rattle | 4 | 776.81 / 547.16 | 1.416× (1.416–1.432) | 16.79 / 23.98 | 70,464 / 79,740 |
| Geth | 1 | 201.66 / 72.63 | 2.781× (2.767–2.803) | 16.59 / 46.05 | 71,082 / 202,506 |
| Geth | 4 | 777.22 / 237.38 | 3.263× (3.196–3.287) | 16.78 / 55.42 | 70,584 / 179,886 |

Each row used one warm-up per client and four timed pairs with alternating
order. The three single-CPU comparisons ran concurrently on separate CPUs
of a shared GCP VM. The four-CPU comparisons then ran one at a time with
identical size-balanced shards. CPU time sums all workers and RSS records
the largest individual process peak. The report includes elapsed times,
binary hashes and input and output digests. This workload excludes peer
traffic and database writes.

### Reusing witness buffers at de0cde6

The [January 2 Linux replay](replay-memory-de0cde6.json) recovered the
single-worker memory increase at `29de3bc`. Median peak RSS fell **34.1%**
with one worker and **10.8%** per worker with four processes. One process
using four threads used **9.9%** less peak memory. C++ finished sooner in
all 12 pairs against the previous build and all eight against eth-rattle.

| Reference | Layout | C++ / reference Mgas/s | Paired speed (range) | CPU seconds | Peak process RSS (KiB) |
| --- | --- | ---: | ---: | ---: | ---: |
| C++ `29de3bc` | 1 worker | 199.68 / 197.06 | 1.016× (1.010–1.067) | 16.75 / 16.97 | 71,194 / 107,980 |
| C++ `29de3bc` | 4 processes | 766.03 / 758.73 | 1.012× (1.003–1.014) | 17.00 / 17.21 | 70,528 / 79,066 |
| C++ `29de3bc` | 4 threads | 777.41 / 762.61 | 1.019× (1.015–1.237) | 17.14 / 17.43 | 231,406 / 256,804 |
| eth-rattle | 1 worker | 199.36 / 140.05 | 1.435× (1.420–1.487) | 16.78 / 23.88 | 71,192 / 95,170 |
| eth-rattle | 4 processes | 769.19 / 545.05 | 1.412× (1.409–1.417) | 16.94 / 24.09 | 70,752 / 79,852 |

The [reader](design.md) reuses a padded allocation of up to 32 MiB per
thread and counts entries in the bounded hex arrays with 32-bit counters.
All runs matched the ordered block numbers, hashes and gas for 115
mainnet witnesses. After a warm-up, each row used four alternating
pairs on a shared GCP VM. The two single-worker comparisons ran on
separate CPUs alongside the four-CPU comparisons, which ran in sequence.
Four processes used identical size-balanced shards. RSS records the
largest process peak, while CPU time sums across workers. The previous
four-thread build had a slow round, with a sample standard deviation of
0.470 seconds against 0.003 seconds for the new build. These short
replays measure neither persistent imports nor network sync.

### Direct witness decoding at 29de3bc

The [January 2 rerun](replay-memory-29de3bc.json) found a memory
tradeoff. Compared with `cf43d3b`, median peak worker RSS **fell 11.9%
with four workers and rose 17.8% with one**. The new reader finished
sooner in only one of eight pairs against the previous C++ build.
It finished sooner in all eight pairs against eth-rattle. The four-worker
RSS difference from eth-rattle was under 0.5%.

| Reference | CPUs | C++ / reference Mgas/s | Paired speed (range) | CPU seconds | Peak worker RSS (KiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| C++ `cf43d3b` | 1 | 198.21 / 198.23 | 0.997× (0.987–1.141) | 16.88 / 16.87 | 107,772 / 91,522 |
| C++ `cf43d3b` | 4 | 762.78 / 767.06 | 0.994× (0.981–1.000) | 17.12 / 17.03 | 79,332 / 90,012 |
| eth-rattle | 1 | 198.67 / 140.08 | 1.421× (1.402–1.547) | 16.84 / 23.88 | 107,876 / 97,264 |
| eth-rattle | 4 | 769.36 / 547.36 | 1.403× (1.372–1.416) | 17.02 / 24.04 | 79,368 / 79,728 |

The reader follows [eth-rattle's treatment of plain JSON strings](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/json/src/lib.rs#L223-L244).
For large uncompressed witnesses a single reader can decode simple hex
arrays from the source while simdjson parses the surrounding object.
Escapes, ambiguous fields and unsupported layouts fall back to parsing
the complete file. Gzip and parallel decoding within one file are unchanged.

All 115 mainnet witnesses produced identical heights, block hashes and
gas totals. Single workers processed files in order. Four workers used
the same size-balanced shards for each client. The two single-CPU runs
shared the VM with the four-CPU runs on separate logical CPUs. Each row
used one warm-up and four alternating pairs. The linked report includes
individual samples and elapsed-time standard deviations. No database or
network work is included in these rates.

### Earlier native Linux run at 62b5ab1

The [January 2 native Linux run at 62b5ab1](replay-native-62b5ab1.json)
checked 115 mainnet witnesses from blocks 26,687,151–26,687,265.
All four clients returned identical heights, hashes and gas totals
(3,345,712,583 gas). C++ used less CPU time in all six comparisons.
**Peak worker memory changed rank with concurrency.** Against eth-rattle,
C++ used 10% less with one worker and 12% more with four workers.

| Reference | CPUs | C++ / reference Mgas/s | Paired speed (range) | CPU seconds | Peak worker RSS (KiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 1 | 196.75 / 142.70 | 1.379× (1.357–1.401) | 17.00 / 23.44 | 91,120 / 395,014 |
| Ethrex | 4 | 761.83 / 572.15 | 1.330× (1.327–1.349) | 17.07 / 23.16 | 89,650 / 293,468 |
| eth-rattle | 1 | 196.14 / 136.48 | 1.425× (1.415–1.449) | 17.05 / 24.51 | 91,390 / 101,610 |
| eth-rattle | 4 | 754.07 / 538.31 | 1.397× (1.369–1.436) | 17.33 / 24.35 | 89,658 / 79,700 |
| Geth | 1 | 194.91 / 70.55 | 2.761× (2.434–2.803) | 17.16 / 47.41 | 91,272 / 198,782 |
| Geth | 4 | 764.15 / 235.55 | 3.237× (3.216–3.254) | 17.10 / 55.96 | 89,780 / 179,746 |

Each row compares four alternating pairs after a warm-up on one shared
Linux VM. One-CPU comparisons ran concurrently on separate CPUs.
Four-CPU comparisons ran in sequence with identical size-balanced
shards. One-minute load samples ranged from 0.59 to 8.12. CPU time sums
worker user and system time. Peak RSS is the median of the largest
individual worker peak in each round. It excludes the runner. These
stateless results exclude database writes, networking and sync.

### Earlier native Linux run at 4dca630

The [native Linux run at 4dca630](replay-native-4dca630.json) checked
115 mainnet witnesses from 26,687,151 through 26,687,265. Each client
returned the same heights, hashes and gas totals. C++ finished sooner
in every pair. **eth-rattle used less memory** at both CPU counts.

| Reference | CPUs | C++ / reference Mgas/s | Paired speed (range) | CPU seconds | Peak worker RSS (KiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 1 | 199.56 / 149.64 | 1.336× (1.299–1.342) | 16.76 / 22.35 | 112,018 / 394,422 |
| Ethrex | 4 | 779.28 / 581.82 | 1.339× (1.338–1.348) | 16.68 / 22.77 | 97,594 / 293,480 |
| eth-rattle | 1 | 199.62 / 140.27 | 1.423× (1.420–1.448) | 16.75 / 23.84 | 112,150 / 97,088 |
| eth-rattle | 4 | 773.40 / 546.20 | 1.420× (1.410–1.431) | 16.87 / 24.04 | 97,570 / 79,848 |
| Geth | 1 | 196.35 / 72.79 | 2.707× (2.532–2.772) | 17.04 / 45.95 | 112,074 / 175,806 |
| Geth | 4 | 773.55 / 236.78 | 3.262× (3.257–3.271) | 16.87 / 55.53 | 97,630 / 178,192 |

Every row shows C++ first. After one warm-up, each pair shared inputs
and CPU placement for four alternating rounds. The one-CPU jobs ran
concurrently on separate CPUs. The four-CPU jobs ran in sequence with
the same size-balanced shards and one worker per CPU. Load averages
ranged from 1.21 to 3.69. CPU time sums worker user and system time.
RSS is the median of the largest worker peak in each round. It excludes
the runner and does not measure combined memory use across workers.
The C++ Release build used `NATIVE=ON`. These numbers exclude state
downloads, persistent writes and block propagation.

### Portable Linux comparison at c0a7e65

The [January 1 rerun at c0a7e65](replay-portable-c0a7e65.json) matched
all 115 mainnet witnesses from blocks 26,687,151–26,687,265 by height,
hash and gas. C++ led Ethrex by 22% on one CPU and 21% on four CPUs.
Four workers replayed independent witnesses. These rates exclude sync,
state downloads and persistent writes.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed (range) | 4 CPUs, C++ / reference Mgas/s | Paired speed (range) | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 179.33 / 147.31 | 1.219× (1.215–1.264) | 699.78 / 576.24 | 1.214× (1.210–1.525) | 8/8 |
| eth-rattle | 180.43 / 139.59 | 1.291× (1.287–1.402) | 693.87 / 542.35 | 1.279× (1.278–1.282) | 8/8 |
| Geth | 179.98 / 72.03 | 2.499× (2.479–2.642) | 694.24 / 234.38 | 2.958× (2.515–2.978) | 8/8 |

Each comparison used one warm-up and four alternating timed pairs with
identical inputs and CPU placement. The three single-CPU comparisons ran
concurrently on separate CPUs. The four-CPU comparisons ran in sequence.
One-minute load samples on the shared VM ranged from 1.33 to 9.24.
Across the six jobs, peak process RSS ranged from 97,724 to 398,936 KiB.
Each job included both clients and the runner, so these peaks cannot
rank the clients by memory use.

### Earlier Intel comparison at 98f3c80

The [January 1 Linux run at 98f3c80](replay-portable-98f3c80.json)
replayed 115 mainnet witnesses from blocks 26,687,151–26,687,265.
Every run matched the ordered heights, block hashes and gas totals.
C++ led Ethrex by 22% on one CPU and 23% on four CPUs. Four workers
replayed independent inputs. These rates exclude sync and storage.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed (range) | 4 CPUs, C++ / reference Mgas/s | Paired speed (range) | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 179.19 / 145.37 | 1.223× (1.151–1.239) | 694.96 / 568.13 | 1.227× (1.219–1.369) | 8/8 |
| eth-rattle | 178.07 / 139.47 | 1.268× (1.198–1.289) | 690.66 / 540.36 | 1.276× (1.274–1.297) | 8/8 |
| Geth | 179.52 / 70.31 | 2.567× (2.503–2.611) | 693.58 / 233.68 | 2.976× (2.949–3.128) | 8/8 |

Both sides used the same CPU placement, input bytes and warm-up policy.
Each range covers four timed pairs in alternating order. Devnet checks
shared the VM. One-minute load samples ranged from 2.03 to 9.09.
Across the six comparison jobs, peak process RSS ranged from 97,792
to 397,236 KiB. Each job measured both clients and the runner together,
so these peaks cannot rank clients by memory use.

### Earlier Intel comparison at 156fa01

The [January 1 Linux run at 156fa01](replay-portable-156fa01.json)
used the same 115 witnesses, reference binaries, runner and CPU placement
as the previous Intel run below. The checks matched all ordered height,
hash and gas tuples. Each speed column gives the median paired ratio
and the range over four pairs. The VM also handled devnet checks and
a build during the run. Host load changed between comparisons.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed (range) | 4 CPUs, C++ / reference Mgas/s | Paired speed (range) | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 177.89 / 143.11 | 1.229× (1.063–1.305) | 720.38 / 564.49 | 1.276× (1.261–1.283) | 8/8 |
| eth-rattle | 178.59 / 135.54 | 1.345× (1.156–1.459) | 725.66 / 541.70 | 1.334× (1.098–1.346) | 8/8 |
| Geth | 182.38 / 69.38 | 2.662× (2.577–2.970) | 565.04 / 208.67 | 2.868× (2.480–3.029) | 8/8 |

### Earlier Intel comparison at 4d40240

Each pass replayed 115 mainnet witnesses from blocks 26,687,151–26,687,265
covering 3,345,712,583 gas. Every pass matched height, block hash and gas.
The shared Linux VM assigned the same CPUs to each side in turn. The
four-CPU runs used four processes per client on independent inputs.
Peer download, state reconstruction and writes are outside these times.
The [portable build at 4d40240](replay-portable-4d40240.json) used an
Intel Xeon VM. We checked the witness and reference executable digests
against the earlier AMD run. The three single-CPU comparisons ran
concurrently on separate logical CPUs. The four-CPU comparisons ran in
sequence. Each comparison had one warmup per client and four timed pairs
with alternating launch order. Mainnet replay and peer tests shared the
host. The median paired advantage over Ethrex was 24% with one CPU and
25% with four. These figures apply to the supplied witnesses.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed | 4 CPUs, C++ / reference Mgas/s | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 186.20 / 150.38 | 1.240× | 723.20 / 580.55 | 1.248× | 8/8 |
| eth-rattle | 186.92 / 142.73 | 1.310× | 714.20 / 548.39 | 1.305× | 8/8 |
| Geth | 187.30 / 73.34 | 2.567× | 717.78 / 239.05 | 3.015× | 8/8 |

In the [previous Intel run at 81065d5](replay-portable-81065d5.json)
eth-rattle finished one four-CPU pair ahead of C++. That host also ran
a database transfer and a separate build. Host load varied between
sessions, so the tables cannot establish a speedup between revisions.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed | 4 CPUs, C++ / reference Mgas/s | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 183.66 / 145.19 | 1.247× | 645.18 / 559.45 | 1.164× | 8/8 |
| eth-rattle | 184.52 / 135.35 | 1.363× | 711.13 / 542.26 | 1.304× | 7/8 |
| Geth | 179.49 / 70.14 | 2.572× | 718.83 / 237.20 | 3.030× | 8/8 |

The [earlier AMD portable run](replay-portable-b0a747a.json) at `b0a747a` used
`NATIVE=OFF`. The [setup and times](performance.md#portable-replay-at-b0a747a)
include both the ratio of median rates and the median paired ratio.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed | 4 CPUs, C++ / reference Mgas/s | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 166.82 / 129.03 | 1.280× | 841.68 / 624.24 | 1.307× | 8/8 |
| eth-rattle | 168.94 / 134.85 | 1.246× | 774.70 / 610.08 | 1.254× | 8/8 |
| Geth | 168.03 / 59.76 | 2.828× | 769.36 / 238.85 | 3.293× | 8/8 |

The [earlier CPU-tuned build](replay-50acb7d.json) at `50acb7d` used
`NATIVE=ON`. All three reference binaries were identical across runs.
The shared VM had a lower load in this earlier session. Compare clients
within each row. The two C++ builds did not run head to head.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed | 4 CPUs, C++ / reference Mgas/s | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 236.32 / 168.24 | 1.392× | 908.80 / 690.19 | 1.314× | 8/8 |
| eth-rattle | 237.58 / 178.11 | 1.317× | 910.55 / 694.14 | 1.301× | 8/8 |
| Geth | 237.26 / 81.46 | 2.914× | 808.35 / 271.00 | 2.996× | 8/8 |

## Transaction trie construction

In a [separate comparison with Ethrex](ethrex-roots.md), C++ built
and checked the roots of 30,877 signed transactions in 28.86 ms per
pass on the same 115 mainnet blocks. Ethrex took 32.61 ms. C++ led
in all 16 paired trials with a median throughput ratio of 1.131×.
The ratio on the 600-block Geth fixture was 1.527×, also 16/16.
Both sides used one thread on an Apple M3 Pro. This comparison starts
after transaction serialization and excludes Ethrex's parallel path.

At `637f5f2`, C++ constructed and checked the transaction roots for all
30,877 transactions in the 115 mainnet blocks used for replay above.
The [median pass](tx-roots.md#replay-blocks-and-inline-index-keys)
took 31.48 ms in C++, 32.57 ms in Erigon and 67.47 ms in Geth. C++ led
in 18/18 rounds against each, with paired rates of 1.030× and 2.133×
respectively. This run used one thread on an Apple M3 Pro and excluded
execution and storage.

[Three client implementations](tx-roots.md) computed and checked roots
from the same signed transaction bytes on one Apple M3 Pro. The C++
implementation initially lost 33 of 36 rounds to Erigon on four mainnet
blocks. Reusing encoding storage and writing hashed children directly
put C++ ahead in all 36 follow-up rounds. A further run using the CMake
target at `5533284` gave the following ratios. This times the trie only.
The four mainnet blocks contain 993 transactions and the Geth fixture
has 612 transactions in 600 blocks.

| Corpus | C++ vs Erigon | C++ vs Geth | C++ wins per reference |
| --- | ---: | ---: | ---: |
| Mainnet 26,687,119–26,687,122 | 1.032× | 2.192× | 18/18 |
| Geth fixture | 2.055× | 2.592× | 18/18 |

## Engine API and block building

The [authenticated HTTP run](geth-engine.md) used the pinned Geth
600-block fixture on an Apple M3 Pro, two workers, fresh databases
and C++ at `5533284`. All imported blocks were VALID. Both clients
accepted each other's 64 proposals per round, each with eight withdrawals
and an empty pool. The timers exclude startup, close and the cross-checks.

| Time per operation | C++ µs | Geth µs | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| Submit payload | 608.88 | 2,176.44 | 3.624× | 12/12 |
| Select head | 262.96 | 621.90 | 2.355× | 12/12 |
| Import, both calls | 873.94 | 2,766.50 | 3.219× | 12/12 |
| Start build | 343.84 | 354.36 | 1.025× | 7/12 |
| Fetch payload | 145.58 | 185.66 | 1.266× | 12/12 |
| Proposal, both calls | 490.44 | 542.40 | 1.099× | 12/12 |

Both servers exited cleanly in all [12 pairs](geth-engine-usage-5533284.json).
Median peak RSS was 76.05 MiB for C++ and 229.62 MiB for Geth with a
64 MiB Geth cache. Geth's separate initialization process was excluded.
This short run leaves sustained CPU and memory efficiency open.

## Persistent import, CPU and disk

### WAL batching at 7ad506b

In the [January 2 disk trial](https://github.com/alt-research/eth-cpp/actions/runs/53236512047),
the [eth-rattle-inspired WAL batching option](performance.md#batching-sqlite-writes)
beat the default C++ build in all 12 pairs. The median paired speedup
was 1.049× (range 1.029–1.062×). Both builds kept SQLite FULL synchronization.
Batching saved 12 ms in median payload submission and 1 ms in fork choice.
It left database size unchanged and slightly increased filesystem output.

| Client and policy | Wall time | Sample SD | Import CPU | Peak RSS (KiB) | Process output (bytes) | Allocated database (bytes) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| C++ default | 307 ms | 3 ms | 256 ms | 67,728 | 93,925,376 | 16,666,624 |
| C++ with WAL batching | 293 ms | 4 ms | 243 ms | 67,728 | 94,056,448 | 16,666,624 |
| Geth default | 428 ms | 14 ms | 749 ms | 162,990 | 22,982,656 | 4,100,096 |
| Geth with two extra barriers per block | 587 ms | 9 ms | 840 ms | 155,890 | 35,102,720 | 4,100,096 |

Against default Geth, default C++ ran at 1.392× (1.329–1.510×) and
batched C++ at 1.439× (1.392–1.585×), both winning 12/12. Fork choice
still took 45 ms with batching versus 32 ms in Geth. The two engines
have different crash recovery guarantees, including in the extra-barrier
comparison. The unbatched build already led on this runner, so batching
explains only the within-run improvement over default C++.

The [samples and hashes](geth-persistent-import-7ad506b.json) cover a
Xeon 6975P-C running ext4 on `/dev/mapper/cow-root`. The workflow checked
both builds and ran the WAL tests. It used the same balanced four-way
design described below, replacing periodic C++ with the batched build
via `--batch-helper`. The storage device and CPU differ from the previous
two runners. Results describe this 600-block workload with a warm OS cache.

### Four write policies at c094aad

The [January 2 CI comparison](https://github.com/alt-research/eth-cpp/actions/runs/53235548520)
split the default imports evenly. Across [12 paired measurements](geth-persistent-import-c094aad.json)
the median Geth-to-C++ time ratio was 0.9997× (range 0.926–1.018×).
Submitting payloads took 463 ms in C++ and 543 ms in Geth. Fork choice
used most of that advantage, taking 112 ms in C++ and 40 ms in Geth.

| Client and policy | Wall time | Sample SD | Import CPU | Peak RSS (KiB) | Process output (bytes) | Allocated database (bytes) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| C++ default (FULL) | 586 ms | 22 ms | 317 ms | 67,708 | 93,925,376 | 16,666,624 |
| Geth default | 588 ms | 8 ms | 949 ms | 159,528 | 22,982,656 | 4,100,096 |
| C++ periodic (NORMAL) | 602 ms | 61 ms | 294 ms | 67,708 | 89,047,040 | 16,666,624 |
| Geth with two extra barriers per block | 968 ms | 14 ms | 1,081 ms | 165,350 | 35,102,720 | 4,100,096 |

Periodic C++ won one of 12 pairs against default Geth (0.967×,
range 0.731–1.012×). It can lose recent commits during power loss.
Default C++ won all 12 against Geth with an extra `SyncKeyValue` after
each payload and fork choice (1.648×, range 1.504–1.707×). Adding these
barriers measures their cost. It does not establish equivalent crash recovery.

The [harness](../tools/geth_import_bench.py) used `--policy-matrix --resources`
on four logical CPUs of one Xeon Platinum 8573C runner with ext4.
After one warm-up round, each group of four rounds balanced both run
position and which policy ran immediately before each other policy.
Each run imported the same 600 blocks into a fresh database with three
workers and a warm OS cache. Times include close. Peak RSS and filesystem
output also cover startup and the checks after reopening the database.
Allocated space counts file blocks after verification. Neither storage
metric predicts the size of a mainnet database. The host changed between
this run and the earlier comparison.

### Default settings at 4a53d2c

In the [January 2 CI run](https://github.com/alt-research/eth-cpp/actions/runs/53234510880),
Geth finished first in all 12 timed pairs. The [samples and file hashes](geth-persistent-import-4a53d2c.json)
show a median paired C++ speed of 0.812× (range 0.708–0.859×).
Fork choice showed the largest elapsed-time gap, at 84.4 ms for C++
and 25.4 ms for Geth. C++ spent less CPU time importing blocks but
recorded about four times as much filesystem output.

| Client | Wall time | Sample SD | Import CPU | Peak RSS (KiB) | Process output (bytes) |
| --- | ---: | ---: | ---: | ---: | ---: |
| C++ | 473 ms | 14 ms | 288 ms | 67,456 | 93,925,376 |
| Geth | 384 ms | 13 ms | 612 ms | 170,448 | 22,982,656 |

The [workflow](../.github/workflows/persistent-import.yml) ran both clients
on the same four logical CPUs of an AMD EPYC 9V45 runner using ext4.
Each import used a fresh database, with one warm-up pair followed by
alternating order. Both helpers reopened and checked all 600 blocks.
Import timers include shutdown. Linux peak RSS and output counters
also cover startup and verification. The kernel page cache stayed warm
between rounds. C++ used SQLite FULL synchronization and Geth used its
default Pebble policy. These defaults provide different power-loss
guarantees. The host differs from the earlier tests, so changes in
absolute time cannot be attributed to a code change alone.

### Configurable synchronization at 7e74355

One C++ executable now supports both modes. In the [Linux retest](geth-wal-7e74355.json),
Geth won 12/12 imports at default settings. C++ won 12/12 against default
Geth with `--wal-sync normal`, with a median paired speedup of 1.129×.
Periodic synchronization can lose recent commits during a power failure.
The default remains `full`.

| Configuration | Median elapsed | Sample SD | Median CPU | Median peak RSS, KiB | Output, 512-byte blocks |
| --- | ---: | ---: | ---: | ---: | ---: |
| C++ full | 1,605 ms | 23 ms | 702 ms | 73,596 | 183,448 |
| C++ normal | 724 ms | 7 ms | 601 ms | 73,596 | 173,920 |
| Geth default | 820 ms | 21 ms | 1,369 ms | 153,808 | 44,888 |
| Geth with two additional WAL barriers per block | 2,174 ms | 48 ms | 1,592 ms | 153,168 | 68,560 |

The benchmark rotated four configurations on CPUs 9–11 of the same
shared Linux VM, using three workers and fresh directories on the
same persistent disk. It discarded one warm-up round. Each import
processed 600 synthetic blocks and 612 transactions, including
fork choice and shutdown in the timer. Mainnet checkpoint export ran
on separate CPUs in memory. The two C++ modes passed integrity checks
and matched all 16,961 ordered database entries after reopening.
The [driver](../tools/geth_import_bench.py) accepts `--cpp-wal-sync normal`.
The results do not establish equivalent crash recovery or live sync speed.

### Periodic synchronization experiment at 156fa01

**Default Geth won 24/24 disk imports against default C++.** A separate
C++ experiment with periodic synchronization and 4,096-page checkpoints
beat default Geth in 12/12 rounds. The experiment changes what can be
lost in a power failure. This revision used full synchronization.

The [pinned Geth adapter](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/ethdb/pebble/pebble.go#L316-L323)
uses asynchronous writes and a 500 KiB WAL sync threshold.
SQLite checkpoints also copy pages back to the database. We tried
two checkpoint intervals with SQLite WAL and `synchronous=NORMAL`.
The [Linux measurements](geth-wal-156fa01.json) use the same 600 blocks,
three CPUs and warm inputs with fresh directories. Each session rotated
four configurations for 12 rounds after one warm-up.

| Session | Client | Median elapsed | Sample SD | Median CPU | Peak RSS, median KiB |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | C++ default | 1,597 ms | 49 ms | 714 ms | 72,740 |
| 1 | C++ periodic, 250 pages | 1,423 ms | 29 ms | 741 ms | 72,740 |
| 1 | Geth default | 847 ms | 18 ms | 1,441 ms | 159,798 |
| 1 | Geth with 1,200 extra barriers | 2,177 ms | 112 ms | 1,662 ms | 155,748 |
| 2 | C++ default | 1,638 ms | 36 ms | 745 ms | 72,772 |
| 2 | C++ periodic, 4,096 pages | 752 ms | 8 ms | 632 ms | 72,772 |
| 2 | Geth default | 881 ms | 24 ms | 1,493 ms | 156,748 |
| 2 | Geth with 1,200 extra barriers | 2,312 ms | 110 ms | 1,804 ms | 152,234 |

The second experiment was 1.167× faster than default Geth by median
paired time. It still recorded 173,912 filesystem output blocks versus
44,888 for Geth. All C++ runs passed SQLite integrity checks after
reopening and agreed on all 16,961 ordered rows. Clean reopen checks
do not measure recovery after power loss.

To reproduce the experimental helpers from `156fa01`, add
`sql("PRAGMA synchronous=NORMAL;");` immediately before the live
`sqlite3_wal_autocheckpoint` call during database initialization
in [database.cpp](../src/database.cpp). In session 1 only, replace
the checkpoint argument `std::min(4096, (16 << 20) / page)` with
`(500 << 10) / page`. Build only the isolated `geth-import-bench`
target for each variant. Neither variant changes validation.

### Default policies at cba870f

In the [January 1 retest](geth-disk-cba870f.json), default Geth finished
first in all 12 rounds. C++ used about half the CPU time. We rotated
four configurations on a shared Linux GCP volume, with one warm-up
round excluded. Each used CPUs 9–11, three workers, warm inputs and a
fresh directory for the same 600 blocks and 612 transactions. A mainnet
replay ran on separate cores on the same VM.

| Importer | Median elapsed | Sample SD | Median CPU | Median peak RSS (KiB) | Database bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| C++ before header change | 1.592 s | 0.046 s | 0.721 s | 73,448 | 16,687,104 |
| C++ with header change at `cba870f` | 1.565 s | 0.042 s | 0.716 s | 73,448 | 16,687,104 |
| Geth `3c308e7` defaults | 0.855 s | 0.030 s | 1.441 s | 162,626 | 4,083,191 |
| Same Geth with two additional WAL syncs per block | 2.216 s | 0.091 s | 1.705 s | 158,446 | 4,083,191 |

The header change won 7/12 against the previous C++ build with a median
paired speedup of 1.024×. The range was 0.972–1.058×, so this result
does not establish a reliable import improvement. The extra 1,200
barriers made Geth slower than C++ in 12/12. This isolates the cost of
additional syncs. The two clients still use different persistence
policies, caches and indexes. All runs reached the expected head.
The two C++ builds also matched all 16,961 ordered database entries.

### Earlier disk comparisons

The Linux runs at `95d7dc5` used a shared GCP disk and CPUs 25–27.
Each round imported Geth's 600-block devp2p chain into three fresh
databases. One ran Geth `3c308e7`. The two C++ builds used 4 KiB SQLite
pages and FULL synchronization, with the default checkpoint interval
of 4,096 pages or an experimental interval of 2,048. Each series
discarded a warmup round and ran all six orders twice.

| Geth write policy | Importer | Median elapsed | Sample SD | Median CPU | Median output bytes | C++ wins vs Geth |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| [Default](geth-defaults-95d7dc5.json) | Geth | 0.909 s | 0.042 s | 1.544 s | 22,978,560 | — |
| Default | C++ | 2.152 s | 0.065 s | 0.779 s | 121,339,904 | 0/12 |
| Default | C++ experiment | 2.009 s | 0.079 s | 0.780 s | 123,891,712 | 0/12 |
| [Two extra WAL barriers per block](geth-barriers-95d7dc5.json) | Geth | 2.963 s | 0.131 s | 2.038 s | 35,098,624 | — |
| Two extra barriers | C++ | 2.264 s | 0.129 s | 0.821 s | 121,339,904 | 12/12 |
| Two extra barriers | C++ experiment | 2.081 s | 0.145 s | 0.805 s | 123,891,712 | 12/12 |

With defaults, Geth finished in less than half the time and wrote
less data. C++ used about half the CPU time. Adding 1,200 explicit
Pebble syncs reversed the elapsed-time result. The clients differ in
indexes, storage format, cache policy and persistence semantics even
with those syncs. Neither run measures mainnet sync.

Timing includes payload submission, fork choice and close. Output
bytes use Linux `ru_oublock` multiplied by 512 across the entire helper
process, including setup and verification. Each helper reopened its
database and checked every block, state root, receipt root and receipt
count. The C++ runs also matched all 16,961 ordered key-value rows.
The [longer checkpoint experiment](performance.md#sqlite-checkpoint-frequency)
tested whether the shorter interval also helped a different workload.

The [Linux retest at 172f9df](geth-disk-172f9df.json) compared the
portable C++ importer with Geth `3c308e7` on the same GCP disk. Geth
finished sooner in every default run. C++ used less process CPU in
all 16 measured pairs across both write policies.

| Write policy | C++ / Geth elapsed | C++ / Geth CPU | Paired speed | C++ elapsed wins |
| --- | ---: | ---: | ---: | ---: |
| Defaults | 2.011 / 0.858 s | 0.686 / 1.412 s | 0.423× | 0/8 |
| Two added Geth WAL barriers per block | 2.060 / 2.635 s | 0.688 / 1.639 s | 1.281× | 8/8 |

Each pair imported 600 synthetic blocks and 612 transactions into fresh
databases using three workers on CPUs 8–10. The driver alternated order,
discarded one warm-up pair per policy and checked all blocks after
reopening. It used prebuilt helpers and pinned local inputs. C++ sources
and headers matched `172f9df` with build metadata from `9e96d36`.

SQLite used FULL synchronization throughout. The second row adds
1,200 flushes to Geth. It measures the cost of those barriers
and leaves differences in indexing and persistence semantics.
This synthetic chain cannot establish a mainnet sync rate.

The [Linux disk comparison at 8542946](geth-disk-8542946.json) used the
same synthetic 600-block chain with 612 transactions on a shared GCP
Intel Xeon VM. The portable C++ build used the source at `4d40240`
with the branch-copy change from `8542946`. Both clients used three
workers on CPUs 8–10 and a fresh database for each run. Timing covered
payload submission, fork choice at each height and close. The driver
checked the reopened databases outside the timer. Mainnet replay and
peer tests ran concurrently on the VM.

| Write policy | C++ / Geth wall time | C++ / Geth process CPU | Paired speed | C++ wall time wins |
| --- | ---: | ---: | ---: | ---: |
| Defaults | 2.586 / 0.934 s | 0.838 / 1.538 s | 0.379× | 0/8 |
| Two additional Geth WAL barriers per block | 2.360 / 3.778 s | 0.785 / 2.006 s | 1.647× | 7/8 |

Each row excludes one warm-up pair. C++ used less CPU in all 16 pairs.
SQLite used `synchronous=FULL` in both rows. The second row measures the
cost of forcing Geth to sync after every payload and fork choice. The
clients still differ in storage layout, indexing and Engine call paths.
The first row represents normal operation for these builds.

After the inline trie key change at `637f5f2`, Geth still finished
all [16 paired imports](geth-persistent-import-637f5f2.json) first.
Median elapsed time was 367.72 ms in C++ and 242.83 ms in Geth, a
paired rate of 0.662×. C++ used less process CPU in all 16 pairs
(296.19 vs 359.56 ms). Fork choice alone took 74.15 vs 12.40 ms.
A separate direct comparison against `72489d6` found little change
in end-to-end time (342.61 vs 343.75 ms, 1.003×, 10/16 wins).
Timing variation between sessions exceeds that difference. Both
sessions used the protocol and storage settings described below.

The [in-process run](geth-persistent-import-72489d6.json) at `72489d6` used
the same chain with 612 transactions, three workers and fork choice at
each height. It timed submission, selection and database close with
startup and reopen checks outside the interval. C++ parsed Engine JSON
and used SQLite FULL. The Geth adapter used typed core methods and
periodic Pebble WAL sync. These differences explain why the HTTP results
cannot establish which storage implementation is faster.

| Work for all 600 blocks | C++ ms | Geth ms | Lower time |
| --- | ---: | ---: | --- |
| Submission, elapsed | 270.59 | 226.97 | Geth |
| Fork choice, elapsed | 67.36 | 12.03 | Geth |
| Total elapsed including close | 346.75 | 242.49 | Geth 16/16 |
| Submission, process CPU | 229.11 | 342.31 | C++ |
| Fork choice, process CPU | 51.29 | 17.60 | Geth |
| Total process CPU including close | 284.30 | 360.91 | C++ 16/16 |

The median paired elapsed ratio was 0.699×. Geth also led in the
[previous run](geth-network-import-fa2f34a.json). In a separate
comparison of the C++ builds at `72489d6` and `950e30d`, total elapsed
time was 349.20 and 348.97 ms respectively. Each won eight pairs.
The recent changes made no measurable difference on this import.
Both comparisons used the [same driver](../tools/geth_import_bench.py)
with three workers, 16 alternating pairs after warmup, portable Release
builds and the native execution backend. After closing each database
the driver checked the reopened chain and historical data. The
[durability experiment](performance.md#write-policy-and-import-time-at-53f8f62)
describes how storage settings affect these timings.

In the [early mainnet history test](benchmark-history.md#importing-blocks-172032180223),
both sides imported blocks 172,032–180,223 from equivalent validated
prefixes. Geth used an external Ethash verifier and LevelDB with unsynchronized
WAL writes. C++ used SQLite FULL. In five pairs at `12ae4e1` with 128-block
groups, Geth took 4.722 s and C++ took 6.018 s.
With 512-block groups at `c8bd81d`, C++ won 3/5, then [5/7 in a repeat](history-172032-512-repeat.json)
at 7.116 s versus 7.584 s. In that repeat C++ stored 1,431,965,696 bytes
versus Geth's 686,942,053 bytes, a 2.085× footprint. This sums top-level
file lengths after exit, including the prefix. It cannot predict the
space required for a full mainnet archive.

In a separate [C++ archive test](benchmark-history.md#batching-archive-writes)
over 128 mainnet blocks, batching reduced elapsed time by 27.13% at the
median of six pairs on tmpfs and increased median peak RSS by 87 MiB.
The persistence and sync comparisons above used different inputs.

## Peer serving

### Native Linux peer serving at 6b38b8c

The [28 paired trials](peer-wire-6b38b8c.json) compared native eth-cpp
with Geth `3c308e7` on CPUs 8–15 of a shared Linux VM. The
[driver](../tools/peer_serve_bench.py) alternated providers over warm
loopback connections in two 14-pair sessions with opposite starting
orders. Each pair ran two passes over the same 600-block fixture.
All 39 reply digests matched.

| Service | C++ units/s | Geth units/s | Paired speed, median (middle 50%) | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 131,527 | 109,350 | 1.215× (1.184–1.258) | 28/28 |
| ETH bodies | 179,018 | 146,316 | 1.207× (1.183–1.239) | 28/28 |
| Snap block access lists | 74,637 | 64,011 | 1.166× (1.126–1.208) | 28/28 |
| Snap bytecodes | 63,261 | 62,090 | 1.003× (0.932–1.114) | 14/28 |
| Snap storage slots | 566,929 | 266,017 | 2.093× (2.039–2.355) | 28/28 |
| Snap accounts | 35,018 | 16,841 | 2.036× (1.923–2.177) | 28/28 |
| ETH receipts | 12,194 | 6,580 | 1.911× (1.662–2.043) | 28/28 |
| Mixed MiB/s | 155.01 | 90.71 | 1.772× (1.585–1.873) | 28/28 |

Receipts accounted for 92.8% of reply bytes. The mixed rate depends
heavily on that weighting. Neither client consistently served bytecodes
faster. This run recorded wire times and payloads only. It cannot rank
live sync throughput, CPU cost or memory use.

### Linux with verified block access lists

In the December 31 [Linux run against Geth](peer-wire-bal-fe4ade2.json),
C++ led on all seven median rates. Geth won six of the 28 bytecode
pairs. These measurements cover one warm loopback peer and a fixed
600-block chain on a shared VM. They do not predict live sync throughput.

| Service | C++ | Geth | Paired ratio | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 152,506 | 122,290 | 1.234× | 28/28 |
| ETH bodies | 211,427 | 163,798 | 1.288× | 28/28 |
| Snap block access lists | 93,110 | 73,485 | 1.278× | 28/28 |
| Snap bytecodes | 80,679 | 69,844 | 1.110× | 22/28 |
| Snap storage slots | 583,916 | 277,686 | 2.071× | 28/28 |
| Snap accounts | 43,369 | 19,088 | 2.242× | 28/28 |
| ETH receipts | 12,800 | 6,752 | 1.940× | 28/28 |
| Mixed MiB/s | 168.12 | 93.53 | 1.813× | 28/28 |

The [driver](../tools/peer_serve_bench.py) compared portable C++ at
`fe4ade2` plus the block access list cache with Geth `3c308e7`.
It used two sessions of 14 interleaved pairs with opposite starting
orders, two passes per pair and CPUs 8–15. All 39 response digests
matched. Rates are items per second except for mixed throughput,
where receipts account for 92.8% of bytes.

A [separate comparison](peer-bal-pair-fe4ade2.json) isolated the cache.
The new build served Snap/2 block access lists **1.485× faster** than
the previous C++ build, with 28 wins and a middle half of 1.456–1.537×.
Each provider answered 3,024 timed requests. Every pass covered the
same 565 lists in 18 requests. The [paired driver](../tools/peer_body_cache_bench.py)
used `wire --snap-access-lists --interleave` and checked the response
bytes against the pinned Geth fixture.

The exclusive SQLite writer retains up to 1,024 verified lists of at
most 4 KiB each. A write invalidates prior matches. Open transactions,
readers and overlays bypass the cache. The [tests](../tests/core.cpp)
cover changed rows, rollback and repair. Large lists still follow the
full validation path.

### Linux with the header cache

On December 31, 2026, the portable build served headers and bodies
faster than Geth in all 28 pairs. Geth served Snap block access lists
faster in every pair. The mixed result mostly reflects receipts, which
account for 92.8% of the response bytes.

| Service | C++ | Geth | Paired ratio | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 134,599 | 118,433 | 1.149× | 28/28 |
| ETH bodies | 201,020 | 160,206 | 1.269× | 28/28 |
| Snap block access lists | 57,189 | 68,316 | 0.839× | 0/28 |
| Snap bytecodes | 72,744 | 66,627 | 1.091× | 22/28 |
| Snap storage slots | 577,198 | 285,151 | 2.037× | 28/28 |
| Snap accounts | 40,538 | 18,324 | 2.212× | 28/28 |
| ETH receipts | 12,382 | 6,387 | 1.955× | 28/28 |
| Mixed MiB/s | 152.06 | 89.61 | 1.723× | 28/28 |

The [raw timings and response hashes](peer-wire-header-revision.json)
cover two 14-pair sessions with opposite starting orders on a shared
GCP VM. The [driver](../tools/peer_serve_bench.py) interleaved providers
on CPUs 8–15 with two repetitions per pair. Rates are items per second
except for the mixed row. This measures one warm loopback peer on a
600-block fixture. The C++ binary used `785aeb4` plus only the
[header patch](peer-header-revision-785aeb4.json) from `a9ce654`.
The [in-process test](peer-headers.md) isolates that patch. Other changes
since `b0a747a` also affect this comparison.

### Linux peer serving at ebede0b

The [first run](peer-snap-ebede0b.json) and [repeat](peer-snap-ebede0b-repeat.json)
compared native Release C++ with Geth at `3c308e7` on a shared Linux VM.
Each provider used two workers on CPUs 8–15. Each run included 14 pairs
in each starting order. Both clients matched the 600-block fixture's
head, state root and 39 reply digests. A separate witness replay used
other cores during part of the first run and finished before the repeat.

Each column gives the median paired throughput ratio and C++ wins.
The last column pools the individual pairs from both runs.

| Service | First 28 pairs | Repeat 28 pairs | All 56 pairs |
| --- | ---: | ---: | ---: |
| ETH headers | 1.007× · 19 | 0.979× · 7 | 0.997× · 26 |
| ETH bodies | 1.274× · 28 | 1.230× · 28 | 1.243× · 56 |
| ETH block access lists | 1.048× · 20 | 0.998× · 13 | 1.020× · 33 |
| Snap bytecodes | 1.069× · 21 | 1.037× · 17 | 1.060× · 38 |
| Snap storage | 2.122× · 28 | 2.026× · 28 | 2.064× · 56 |
| Snap accounts | 2.244× · 28 | 2.155× · 28 | 2.181× · 56 |
| ETH receipts | 1.812× · 28 | 1.548× · 28 | 1.640× · 56 |
| Mixed | 1.662× · 28 | 1.452× · 28 | 1.520× · 56 |

Median mixed rates were 143.14 MiB/s for C++ and 93.65 MiB/s for
Geth. Headers and access lists changed leaders between runs. In the
separate comparison with C++ at `19eb9a7`, repeated bytecodes improved
by 1.162× across 56 pairs, with 54 wins. These warm loopback requests
reuse a fixed head. They leave cold reads and live sync unmeasured.

### Snap bytecode collisions

Two contracts that map to the same cache slot used to evict each other
on every repeated request. The [regression](../tests/core.cpp) finds
a colliding pair among 65 codes. The first request must query SQLite,
and the second must return identical bytes without new statement runs.
The original client failed the second check. With the
[bounded lookup](../src/snap_serve.cpp) at `ebede0b` it passed. The
cache still holds 64 entries, retains at most 2 MiB of encoded data and
discards the entries when the writer's database revision changes.

The [paired Linux runs](peer-snap-probe-19eb9a7.json) used the same
native Release build at `19eb9a7` and relinked just the serving change
for the candidate. Both served the same 21 positions ten times per trial
through the same relay. Both matched the Geth fixture. The median
throughput ratios were **1.131×** and **1.118×** with 28/28 and 26/28
wins. They measure warm requests on a fixed head. A full cache miss can
now inspect up to eight slots.

### Testing the inbound transport at 9f0407b

An [isolated Linux experiment](peer-poller-9f0407b.json) gave the Go
network poller the duplex Unix socket between the server and its relay.
Both sides used the same C++ executable, requester, CPU set and wire
inputs. The candidate passed the framing and duplex I/O tests.
It achieved only 0.985× the baseline body rate in each of two 28-pair
runs, winning 5 and 8 pairs. For Snap bytecodes the paired ratios were
0.983× and 0.997×, with 11 and 14 wins. The client keeps the original
relay.

### Linux body serving at 0dac111

The [paired Linux runs](peer-bodies-0dac111.json) used the same 600-block
fixture and the same two CPU workers per provider. The C++ server reused
[verified body replies on an unchanged writer](peer-body-cache.md#reuse-on-an-unchanged-writer).
It was **1.732× faster than the previous C++ build** at `743d0e7` on
repeated body requests, winning all 28 pairs. The middle half of the
ratios was 1.711–1.773×. This comparison covers all changes between the
revisions. Headers were essentially unchanged at 1.002×.

The comparison with Geth pinned the head, state root and 39 reply
digests. Each of the two starting orders ran 14 pairs on CPUs 8–15.
Rates are items per second and the mixed row is MiB/s. These are warm
loopback requests at a fixed head. Cold reads and imports that keep
invalidating cache entries require separate measurement.

| Service | C++ | Geth | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 116,091 | 114,553 | 1.000× | 15/28 |
| ETH bodies | 197,626 | 157,175 | 1.258× | 28/28 |
| Snap block access lists | 69,973 | 70,160 | 1.006× | 16/28 |
| Snap bytecodes | 63,813 | 65,529 | 0.951× | 10/28 |
| Snap storage slots | 573,819 | 276,419 | 2.067× | 28/28 |
| Snap accounts | 42,108 | 19,402 | 2.167× | 28/28 |
| ETH receipts | 12,203 | 7,218 | 1.722× | 28/28 |
| Mixed throughput | 151.92 | 97.82 | 1.578× | 28/28 |

### Linux Snap bytecodes at 743d0e7

The [Linux measurements](peer-bytecodes-743d0e7.json) compare the new
verified code cache with the previous C++ client at `247f66b`. Repeated
bytecode replies were **1.084× faster** by paired median, winning 23 of
28 pairs. The middle half of the ratios was 1.040–1.145×. This comparison
includes all changes between the builds. Each trial requested the same
21 positions ten times at an unchanged head. The client checked every
reply against the pinned Geth output. Writes invalidate this cache, so
these results describe repeated reads and leave cold sync speed open.

The separate Geth comparison used the same 600-block chain, two
opposite starting orders, 14 pairs per order and 39 reply digests.
Both providers had two workers and shared CPUs 8–15. Rates are items
per second except for mixed throughput, which is in MiB/s.

| Service | C++ | Geth | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 109,586 | 110,194 | 1.003× | 16/28 |
| ETH bodies | 105,806 | 143,449 | 0.743× | 0/28 |
| Snap block access lists | 65,060 | 63,479 | 0.997× | 13/28 |
| Snap bytecodes | 53,563 | 60,538 | 0.874× | 5/28 |
| Snap storage slots | 548,942 | 263,327 | 2.083× | 28/28 |
| Snap accounts | 35,987 | 16,353 | 2.215× | 28/28 |
| ETH receipts | 11,670 | 7,200 | 1.652× | 28/28 |
| Mixed throughput | 141.71 | 95.57 | 1.470× | 28/28 |

### Linux body serving at 27fb73f

The newer build appended verified bodies directly to the output buffer.
In [the first run](peer-body-27fb73f.json) it served bodies at 0.985×
the speed of `de0d6b2`. The [repeat](peer-body-27fb73f-repeat.json)
gave 0.983×. C++ won only 3 of 28 pairs in each run against the older
C++ binary. The middle halves of the paired ratios were 0.973–0.995×
and 0.976–0.990×. These comparisons cover all changes between the two
revisions. They do not isolate the cost of the append itself.

The same 600-block fixture and CPU allocation also produced the
following comparisons against Geth. Each run checked all 39 reply
digests. The two runs kept the same 28-pair order and used the same
binaries. The mixed row measures bytes, with receipts making up most
of the traffic.

| Service | First paired speed | C++ wins | Repeat paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 0.993× | 13/28 | 1.005× | 16/28 |
| ETH bodies | 0.739× | 0/28 | 0.740× | 0/28 |
| Snap block access lists | 1.015× | 17/28 | 1.015× | 17/28 |
| Snap bytecodes | 0.781× | 1/28 | 0.794× | 2/28 |
| Snap storage slots | 2.060× | 28/28 | 2.168× | 28/28 |
| Snap accounts | 2.160× | 28/28 | 2.251× | 28/28 |
| ETH receipts | 1.720× | 28/28 | 1.928× | 28/28 |
| Mixed throughput | 1.546× | 28/28 | 1.694× | 28/28 |

### Linux header cache at b329710

On the same 600-block fixture, C++ served **37.1% more headers per
second** than the previous C++ build. Geth still led on headers,
bodies and bytecodes. The [measurements](peer-header-cache-b329710.json)
include separate comparisons against the old binary and Geth.

The [C++ comparison](../tools/peer_body_cache_bench.py) isolated two
changes. Probing the known height slot after the canonical hash lookup
gave 1.115× with the original 512 slots. Increasing capacity to 1,024
slots alone gave 1.212×. Together they gave 1.371×, with a middle half
of 1.350–1.383× and 28 wins in 28 pairs. Body speed was about even at
1.006× with 15 wins. Each side returned 2,800 checked replies in two
sessions, alternating the first provider and interleaving queries.
These measurements favor repeated scans that fit the larger cache.
The [memory cost](peer-rows.md#what-changed) includes up to 512 KiB
more encoded data and 512 more decoded header slots.

In the separate [Geth run](../tools/peer_serve_bench.py), both sides
returned all 2,184 expected replies and matched the 39 response
digests. The timer, CPU mask and two-worker configuration match the
Linux comparison below. Rates are items per second except for the
mixed row, where receipts account for 92.8% of reply bytes.

| Service | C++ | Geth | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 114,411 | 116,768 | 0.982× | 9/28 |
| ETH bodies | 110,411 | 153,620 | 0.727× | 0/28 |
| Snap block access lists | 69,146 | 68,838 | 1.001× | 14/28 |
| Snap bytecodes | 51,785 | 65,415 | 0.796× | 1/28 |
| Snap storage slots | 574,986 | 274,532 | 2.104× | 28/28 |
| Snap accounts | 42,297 | 19,099 | 2.286× | 28/28 |
| ETH receipts | 11,831 | 7,353 | 1.626× | 28/28 |
| Mixed MiB/s | 147.90 | 99.82 | 1.477× | 28/28 |

The experimental binaries kept the baseline revision string
`b0a747a2`. The production changes in the combined build match the two
source files in `b329710`. Its expanded regression tests ran separately.
A control build used CPUs 24–25 during part of the capacity-only run,
after the combined build finished. The VM was shared throughout.

### Linux at b0a747a

On the shared GCP Intel Xeon VM, both C++ binaries beat Geth in every
mixed trial and lost every header and body trial. Receipts made up
92.8% of the mixed reply bytes. A peer downloading headers or bodies
will see a different result from a peer fetching mostly receipts.

The [raw timings](peer-linux-b0a747a.json) cover two sessions per build
on the same 600-block chain. Each session used 14 pairs, alternating
the first provider and rotating the first workload. The
[driver](../tools/peer_serve_bench.py) interleaved providers on every
query and reversed the order on the second pass. It checked 2,184
timed replies per provider per build. The 39 response digests matched
the older Geth comparison. Each process used the same CPU affinity
mask (8–15), with two C++ workers and `GOMAXPROCS=2`.

The first two columns of rates show the portable binary used in the
replay comparison and its Geth counterpart, in items per second or
MiB/s for the mixed row. The CPU-tuned C++ build ran in separate
sessions against the same Geth binary. Both ratios are medians of
paired rates. The timer covers warm, single-peer RLPx exchanges over
loopback with one outstanding request, including IPC and decoding the
frame. Reply validation follows the timer.

| Service | Portable C++ | Geth | Portable ratio | C++ wins | CPU-tuned ratio | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| ETH headers | 86,296 | 119,338 | 0.725× | 0/28 | 0.725× | 0/28 |
| ETH bodies | 113,722 | 157,368 | 0.704× | 0/28 | 0.714× | 0/28 |
| Snap block access lists | 73,081 | 72,321 | 0.998× | 14/28 | 1.017× | 19/28 |
| Snap bytecodes | 56,749 | 69,988 | 0.797× | 0/28 | 0.793× | 1/28 |
| Snap storage slots | 587,439 | 272,942 | 2.145× | 28/28 | 2.135× | 28/28 |
| Snap accounts | 44,803 | 19,201 | 2.219× | 28/28 | 2.210× | 28/28 |
| ETH receipts | 11,834 | 6,893 | 1.754× | 28/28 | 1.841× | 28/28 |
| Mixed MiB/s | 143.30 | 95.52 | 1.534× | 28/28 | 1.588× | 28/28 |

### Earlier frame comparison

The [paired frame tests](peer-frames.md) isolated the transport
changes from `242e2ec` on top of `50acb7d`. They increased C++ header
throughput by 1.14% and body throughput by 0.81% over 48 pairs, at a
cost of about 136 KiB of retained buffer capacity per active relay.

In the [Geth comparison](peer-frames-geth.json) both clients served the
same warm 600-block chain over loopback with one outstanding request.
We alternated providers, rotated the first workload and verified 2,184
replies per client. Geth led on headers and bodies. C++ led on storage
and accounts. The middle half of mixed ratios spanned 0.912–1.128×.
Rates are items per second, except for the mixed row in decoded MiB/s.
See the [preceding test](peer-rows.md) for the earlier build.

| Service | C++ | Geth | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 193,182 | 245,240 | 0.768× | 1/28 |
| ETH bodies | 258,204 | 387,327 | 0.678× | 0/28 |
| Snap block access lists | 137,011 | 149,391 | 0.922× | 1/28 |
| Snap bytecodes | 102,707 | 136,425 | 0.734× | 2/28 |
| Snap storage slots | 1,021,704 | 671,830 | 1.601× | 28/28 |
| Snap accounts | 77,917 | 51,566 | 1.528× | 28/28 |
| ETH receipts | 23,767 | 22,370 | 1.097× | 19/28 |
| Mixed MiB/s | 281.36 | 261.35 | 1.026× | 17/28 |

## HTTP JSON-RPC

On a [four-CPU Linux runner](https://github.com/alt-research/eth-cpp/actions/runs/53242643852),
C++ at `0b37cae` had lower latency in all 20 paired rounds of each
of 22 workloads against Geth `3c308e7`. The [C++ first](geth-serial-0b37cae-1.json)
and [Geth first](geth-serial-0b37cae-2.json) runs used fresh databases,
600 blocks and 612 transactions. Both clients agreed on all 28,160
timed responses per client with zero reconnects. The separate contract
gas quote still differed and was excluded after checking both allowances.

The table shows median round means in microseconds, with 64 alternating
pairs per round. Speed is the median of paired Geth/C++ ratios.

| Method or input | C++ µs | Geth µs | Paired speed |
| --- | ---: | ---: | ---: |
| `eth_chainId` | 70.98 | 104.76 | 1.51× |
| `eth_blockNumber` | 75.77 | 105.12 | 1.43× |
| `eth_getBalance` | 85.14 | 128.09 | 1.60× |
| `eth_getTransactionCount` | 81.88 | 126.79 | 1.64× |
| `eth_getCode` | 79.89 | 127.96 | 1.58× |
| `eth_getStorageAt` | 81.82 | 130.11 | 1.62× |
| `eth_getProof` | 139.65 | 240.43 | 1.71× |
| `eth_getBlockByNumber` | 126.17 | 155.90 | 1.33× |
| `eth_getBlockByNumber` (full) | 105.90 | 161.56 | 1.58× |
| `eth_getTransactionByHash` | 79.60 | 123.62 | 1.56× |
| `eth_getTransactionReceipt` | 94.15 | 153.33 | 1.73× |
| `eth_getBlockReceipts` | 99.60 | 158.43 | 1.62× |
| `eth_getLogs` (range) | 589.91 | 1,412.31 | 2.39× |
| `eth_getLogs` (selective) | 96.17 | 176.02 | 1.78× |
| `eth_getLogs` (512 alternatives, wildcard first) | 311.28 | 452.62 | 1.45× |
| `eth_getLogs` (512 alternatives, wildcard last) | 314.17 | 473.77 | 1.51× |
| `eth_getLogs` (512 alternatives, match last) | 446.05 | 1,677.02 | 3.73× |
| `eth_feeHistory` | 125.93 | 183.72 | 1.55× |
| `eth_call` | 103.69 | 164.52 | 1.53× |
| `eth_call` (callme) | 108.89 | 159.70 | 1.52× |
| `eth_estimateGas` (transfer) | 102.36 | 157.04 | 1.55× |
| `eth_createAccessList` | 119.55 | 165.43 | 1.41× |

The broad log query's round means had standard deviations of 47.17 µs
for C++ and 45.29 µs for Geth. Lifetime server CPU including chain
loading was 1.91–1.98 s for C++ and 8.27–8.33 s for Geth. Peak RSS was
49–120 MB and 191–201 MB respectively. These are warm serial requests
on loopback. The [earlier Linux run](performance.md#serial-rpc-on-linux-at-e283df6)
used a different runner. A separate [same-host experiment](performance.md#sending-large-http-responses)
isolates the effect of changing the socket settings.

### Earlier 19-workload comparison

C++ at `fa2f34a` had lower median latency in each of 19 workloads.
Six starts covered 357 input variants and 131,328 timed calls per client
without reconnects. Each round used 96 calls per workload, through warm
serial loopback HTTP. The [record](geth-rpc-fa2f34a.json) retains the
72 round means. These results do not measure concurrent throughput or p99.

| Method or input | C++ µs | Geth µs | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| `eth_chainId` | 72.08 | 84.41 | 1.180× | 72/72 |
| `eth_blockNumber` | 77.82 | 84.54 | 1.084× | 72/72 |
| `eth_getBalance` | 81.50 | 91.70 | 1.135× | 71/72 |
| `eth_getTransactionCount` | 81.25 | 92.42 | 1.133× | 71/72 |
| `eth_getCode` | 83.08 | 94.87 | 1.129× | 71/72 |
| `eth_getStorageAt` | 82.74 | 93.07 | 1.134× | 70/72 |
| `eth_getProof` | 127.53 | 172.34 | 1.300× | 72/72 |
| `eth_getBlockByNumber` | 101.07 | 112.30 | 1.065× | 72/72 |
| `eth_getBlockByNumber` (full) | 92.63 | 112.20 | 1.194× | 72/72 |
| `eth_getTransactionByHash` | 87.41 | 91.78 | 1.050× | 71/72 |
| `eth_getTransactionReceipt` | 87.36 | 102.24 | 1.180× | 72/72 |
| `eth_getBlockReceipts` | 95.27 | 106.00 | 1.113× | 72/72 |
| `eth_getLogs` (range) | 763.46 | 979.74 | 1.280× | 72/72 |
| `eth_getLogs` (selective) | 101.61 | 116.07 | 1.153× | 72/72 |
| `eth_feeHistory` | 117.48 | 146.12 | 1.208× | 71/72 |
| `eth_call` | 104.63 | 108.05 | 1.038× | 60/72 |
| `eth_call` (callme) | 102.32 | 103.48 | 1.016× | 52/72 |
| `eth_estimateGas` (transfer) | 98.80 | 101.77 | 1.038× | 72/72 |
| `eth_createAccessList` | 102.76 | 104.68 | 1.013× | 64/72 |

We excluded the [contract gas quote](performance.md#combined-retest-at-fa2f34a)
because outputs differed. C++ returned 15,125 gas and Geth 15,285.
Both executed at 15,125 and both rejected 15,124. Only the matching
transfer estimate appears above.

Geth sets a [1.5% search tolerance](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L53-L55).
Its [estimator](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/gasestimator/gasestimator.go#L149-L190)
can stop when the remaining interval divided by the successful upper
bound falls below that tolerance. For this contract, the interval from
15,124 to 15,285 is about 1.05% of the upper bound. The two quotes
therefore agree on call success despite the 160 gas difference.

### Mixed batches

The [batch test](rpc-batches.md) at `72489d6` sent the same mix of 19
workloads and 357 request variants over one warm connection per client.
With Geth's default cache, C++ led in all 20 pairs at each width. At
4, 8, 16 and 32 calls per POST, C++ processed 1.190×, 1.181×, 1.182×
and 1.207× as many calls per second of HTTP time as Geth. Both clients
gained about 2.44× in throughput at width 32 compared with individual
requests. Waiting for the full C++ response took 1.85 ms at that width
versus 0.142 ms for one request. The contract estimate was again excluded.

## What remains unranked

| Area | Evidence so far | Measurement still needed |
| --- | --- | --- |
| Full sync, Snap and recovery | [Hive](hive.md#peer-sync) reached height 3,000 in all 11 full and nine Snap-mode pairings involving C++. Seven of nine transferred snapshots. The [Geth historical access list gap](geth-snap.md#diagnosing-historical-bal-gaps) remains reproducible on some runs. | Equivalent peer sets, initial state, checkpoints, verified live head, recovery and reorgs |
| Mainnet history and devnets | [Mainnet archive work](era1.md), [peer imports](mainnet-sync.md) and [Orbit](orbit.md) include audit checks. | Sustained execution to mainnet head and matching state retention |
| State and storage | [Larger writer cache](benchmark-history.md#writer-page-cache) saved time in C++ and raised RSS. | Peak RSS, disk writes, IOPS, growth, pruning, compaction and cold restart on comparable archives |
| RPC and tracing | [Local traces](performance.md#bogota-frame-tracing), [upstream vectors](upstream-vectors.md) and [RPC checks](conformance.md) validate selected paths. | Concurrent load, cold historical queries, WebSockets and trace throughput with matched outputs |
| Transactions, blobs and proposals | [Pool limits](txpool.md), [frame transactions](frames.md) and [Engine results](geth-engine.md) have different test scopes. | Loaded builders, pool churn, gossip, blob throughput, proposal value and missed deadlines |
| Wider client set | [Hive interoperability](hive.md) includes Besu, Nethermind and Reth. Reth was full sync only. | No matched speed measurements here for those three clients. Erigon has only the transaction trie comparison. Ethrex and eth-rattle only have matched replay timings here. |

[Compiler cache measurements](development.md#cache-unchanged-compilations)
describe developer builds. They carry no weight in client performance results.
