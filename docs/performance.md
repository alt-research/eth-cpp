# Execution and RPC performance

## Cross-client results by workload

The [comparison tables](client-comparison.md) cover execution, the Engine API,
block building, CPU, memory, import, archive size, peer serving and all
22 measured public RPC workloads. They also list remaining coverage gaps.

* [Mainnet witness replay](client-comparison.md#stateless-execution) finished
  sooner in eth-c++ in 24 of 24 timed pairs against Ethrex, eth-rattle and Geth
  at `de0cde6`. The [worker measurements](replay-native-de0cde6.json)
  show lower median CPU time and peak worker RSS for C++ in all six
  configurations. [Reusing witness buffers](client-comparison.md#reusing-witness-buffers-at-de0cde6)
  reduced peak memory by 34% with one worker and 11% per worker with
  four processes compared with the previous C++ build.
* [Persistent import](client-comparison.md#persistent-import-cpu-and-disk)
  at `7ad506b` favored C++ on all 12 rounds of a synthetic 600-block
  chain. C++ took 307 ms by default and 293 ms with WAL batching.
  Geth took 428 ms. C++ generated 4.1× the filesystem output. Two
  earlier hosts split 6–6 and favored Geth 12–0 at default settings.
* [Warm HTTP RPC](client-comparison.md#http-json-rpc) at `0b37cae` had
  lower median latency in C++ on 22 workloads against Geth. The
  [previous Linux run](#serial-rpc-on-linux-at-e283df6) favored Geth for
  the broad log query.
* [Engine requests](geth-engine.md) took less time in C++ in 12/12 pairs
  for both two-call block imports and proposals with an empty pool.
* [ETH/72 and Snap/2 serving](client-comparison.md#native-linux-peer-serving-at-6b38b8c)
  at `6b38b8c` favored C++ in all 28 pairs on six services. Snap bytecode
  requests split the wins evenly. C++ achieved 1.772× Geth's rate on
  the mixture, which was dominated by receipts.

The latest disk comparison ran on Linux. The historical HTTP and Engine
runs used an Apple M3 Pro and the same Geth devp2p fixture as the Linux peer tests.
Linux replay used real mainnet witnesses. These different workloads
cannot establish an overall live sync ranking.

## Sending large HTTP responses

On Linux, allowing the TCP stack to buffer a short final write left
some log queries waiting about 40 ms after the HTTP headers arrived.
`0b37cae` enables `TCP_NODELAY` on both RPC listeners. A separate
harness fix closes the idle public connection while the Engine API
imports blocks. A [previous CI attempt](https://github.com/alt-research/eth-cpp/actions/runs/53241992107)
hit an expired connection during that untimed setup step.

The [same-host comparison](rpc-response-0b37cae.json) used the same
server CPU and the same cloned database for both builds. Each series
warmed a persistent connection twice and checked ten timed responses.
Ten rounds alternated build order. The table shows native public RPC medians.

| Response | Bytes | Previous | TCP_NODELAY |
| --- | ---: | ---: | ---: |
| Logs, 32 events | 13,427 | 0.654 ms | 0.645 ms |
| Receipts, 32 events | 15,402 | 0.680 ms | 0.669 ms |
| Logs, 88 events | 36,891 | 41.606 ms | 1.103 ms |
| Receipts, 88 events | 38,866 | 41.587 ms | 1.190 ms |

For the larger log response, round means had standard deviations of
0.030 and 0.039 ms. Average server CPU fell from 1.247 to 0.899 ms per
request. Across native and LEVM, public and authenticated ports, and
both large responses, body reads taking at least 20 ms dropped from
800 of 800 to zero. Smaller responses showed mixed changes. No delayed
ACK setting was forced. Network conditions outside loopback can differ.

Run the [driver](../tools/rpc_response_bench.py) on Linux with two
available CPUs on separate physical cores. Repeat for each backend.

```sh
for n in 16 44; do
  python3 tools/rpc_response_bench.py "$previous" "$candidate" \
    --server-cpu 2 --driver-cpu 3 --events "$n" --rounds 10 --repeat 10
done
```

## Serial RPC on Linux at e283df6

In [this four-CPU CI run](https://github.com/alt-research/eth-cpp/actions/runs/53240980530),
C++ had lower latency than Geth on 21 of 22 matched workloads. **The
broad log query took 41.84 ms in C++ and 2.62 ms in Geth.** That gap
dominated the elapsed time for this request mix. The earlier 19-workload
result above used a different host and build.

The [C++ first](geth-serial-e283df6-1.json) and
[Geth first](geth-serial-e283df6-2.json) runs each loaded 600 blocks
and 612 transactions into both clients through the Engine API.
The harness checked 28,160 timed responses per client over persistent
loopback HTTP. No connection reopened during timing. The contract gas
estimates differed (15,125 and 15,285), so the harness checked both
allowances on both clients and excluded that case from timing.

| Selected workload | C++ µs | Geth µs | C++ faster rounds |
| --- | ---: | ---: | ---: |
| Broad log range | 41,839.6 | 2,615.9 | 0/20 |
| Selective logs | 207.4 | 344.6 | 20/20 |
| 512 alternatives, wildcard first | 663.7 | 735.2 | 20/20 |
| 512 alternatives, wildcard last | 670.1 | 840.2 | 20/20 |
| 512 alternatives, concrete hit last | 880.4 | 2,671.1 | 20/20 |
| Account proof | 283.2 | 425.0 | 20/20 |
| Block receipts | 202.7 | 307.6 | 20/20 |

The table gives medians of 20 round means, each covering 64 requests.
The standard deviations of the broad log round means were 47.3 µs
for C++ and 72.9 µs for Geth. Across the two starts, lifetime server CPU
was 3.72–3.77 s for C++ and 13.65–13.66 s for Geth. Peak RSS was
49–119 MB and 203–222 MB respectively. These include payload loading,
warm-up and shutdown. The benchmark measures serial latency on a small
synthetic chain.

## Wildcard log filters

Following [Ethrex's wildcard handling](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/logs.rs#L4888-L4901),
`6e4a542` validates each alternative in a wildcard topic group and skips
building the bloom predicates that the wildcard would discard.
The [paired measurements](log-wildcards-6e4a542.json) compare this change
with `cd4a930` on the same eight-block chain. Each cell shows the median
round mean in milliseconds for the previous and updated C++ servers.

| Backend | Alternatives | Null first | Null last | Concrete miss |
| --- | ---: | ---: | ---: | ---: |
| Native | 128 | 0.782 → 0.723 | 0.772 → 0.707 | 0.700 → 0.700 |
| Native | 1,024 | 2.851 → 2.387 | 2.830 → 2.364 | 2.758 → 2.784 |
| LEVM | 128 | 0.803 → 0.727 | 0.794 → 0.717 | 0.734 → 0.717 |
| LEVM | 1,024 | 2.889 → 2.348 | 2.845 → 2.300 | 2.788 → 2.759 |

The [driver](../tools/log_range_bench.py) checked every response over
persistent loopback HTTP and alternated request order across ten rounds
of 40 calls per case. The driver and both servers shared two Linux CPUs.
The updated server won all 80 wildcard pairs. The native 1,024-way
concrete miss slowed by 1.2% on the median paired ratio and lost all ten
rounds. Its round standard deviation was 0.020 ms on each version.
The report includes all samples and combined process costs. This test
measures tip queries with two logs, including Python serialization.

The [follow-up at aaf16b6](log-hash-aaf16b6.json) decoded lowercase RPC
hashes directly into their fixed-width destination. Against `6e4a542`
on the same workload it won all 120 pairs with 128 or 1,024 topic
alternatives, including concrete misses. The native 1,024-way miss fell
from 2.735 to 2.438 ms (standard deviations 0.026 and 0.011 ms).
The address-only control was 0.2–0.9% slower by median paired ratio.

## Batching SQLite writes

[eth-rattle buffers adjacent pieces](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/disk/src/lib.rs#L879-L910)
before writing them together. The experimental `ETHCPP_WAL_BATCH` build
applies that idea inside one SQLite commit. The [Unix VFS wrapper](../src/wal_vfs.cpp)
recognizes a new [WAL header](https://sqlite.org/fileformat2.html#walformat)
with 2 KiB pages. During a prepared COMMIT under an exclusive lock, it
groups up to 31 consecutive non-commit frames with matching salts.
It drains pending bytes before the commit record, synchronization, reads
or discontinuous writes. Other connections retain their original VFS.
Enabling periodic synchronization disables batching for that writer.

The [WAL tests](../tests/wal_vfs.cpp) inject a grouped write failure
and an optional file shrink failure. A grouped write failure must abort
the commit. A failed optional trim must leave the commit visible and
the connection usable. The tests also exercise dirty page spills,
savepoint rollback, readers holding older snapshots, 4 KiB databases
and recovery with stock SQLite after abrupt process exit. These checks
do not simulate physical power loss.

In the [Linux tmpfs comparison at 37ddcb2](wal-batching-37ddcb2.json),
batching cut median wall time from 589.4 to 519.7 ms and CPU time from
592.5 to 522.8 ms. It won all 12 pairs at a median 1.134× speedup
(range 1.099–1.158×). Median peak RSS was 50,102 KiB with batching off
and 50,114 KiB with it on.

Both native builds imported the same 600-block Geth fixture with three
workers on CPUs 11–14. After a warm-up we alternated order, using fresh
SQLite databases with FULL synchronization and 2 KiB pages. Integrity
checks, all 16,961 key-value rows and the final head matched. Geth
supplied the fixture. This comparison measures two C++ write paths on
RAM-backed storage.

In the [disk retest at 7ad506b](client-comparison.md#wal-batching-at-7ad506b),
batching beat the default C++ build in 12/12 pairs at 1.049× with
unchanged peak RSS. Both used FULL synchronization. The option remains
experimental pending further recovery testing on other filesystems.

## Serving stored block bodies

[Geth serves raw RLP bodies](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/handlers.go#L229-L248).
At `54b0910`, eth-c++ uses the same decoder as a full block read but
skips allocating and copying each transaction for a peer reply. It
checks the header hash, envelope structure, size limit, ommers and
withdrawal encoding before appending the original lists.

The [paired measurements](peer-serving-54b0910.json) showed a **1.766×**
median speedup over `8cce2e2` for fetching and framing stored bodies.
All 12 pairs improved, with individual speedups of 1.724–1.804×.

| Native Linux build | Median wall | Sample SD | Median CPU | Peak RSS |
| --- | ---: | ---: | ---: | ---: |
| `8cce2e2` | 259.84 ms | 2.77 ms | 259.73 ms | 284,616 KiB |
| `54b0910` | 146.76 ms | 1.36 ms | 146.70 ms | 284,492 KiB |

Each process populated its own in-memory SQLite database from the
[first 2,055 Orbit 2 blocks](orb-devnet-2-peer-2055.json). Each sample
called `append_peer_body` with availability checks and a reusable output
buffer for three passes in height order. Per pass, 316,082 transactions
contributed to 129,813,764 bytes of replies. Of the 2,055 blocks, 1,286
exceeded the response cache admission limit. Both processes checked every
reply against the original block RLP before and after timing.

The two processes shared logical CPU 6 on one Xeon VM. After a warmup
pair, the first process alternated each round. RSS includes the database
and reference replies. This comparison covers the C++ serving code.
It excludes RLPx transport, network latency, execution and disk I/O.

## Assembling blocks from peer bodies

[Geth passes encoded bodies as raw RLP](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/protocol.go#L198-L206).
On receipt, eth-c++ now reserves space for the list prefix, header and
body payload together. This saves one copy of the payload. On the
[first 2,055 Orbit 2 blocks](orb-devnet-2-peer-2055.json) the median
paired speedup was **1.311×** for assembly alone and **1.019×** with
decoding and header, transaction root and withdrawal root checks included.

| Input and operation | Passes per sample | Prior ms | New ms | Paired speedup (range) | Faster pairs |
| --- | ---: | ---: | ---: | ---: | ---: |
| Orbit 2 assembly | 6 | 192.41 | 147.13 | 1.311× (1.216–1.362) | 12/12 |
| Orbit 2 with checks | 1 | 691.46 | 677.64 | 1.019× (0.948–1.028) | 11/12 |
| Geth devp2p assembly | 128 | 49.09 | 46.56 | 1.050× (1.024–1.074) | 12/12 |
| Geth devp2p with checks | 4 | 12.60 | 12.42 | 1.004× (0.927–1.096) | 9/12 |

The [paired wall and CPU times](peer-body-b9415f1.json) compare
`4dca630` with `b9415f1` in one native Linux binary per corpus. Each
binary ran on logical CPU 6 of a shared Xeon VM while Hegotá replay
used other CPUs. After one warmup pair the timed pairs alternated order.
The table shows median elapsed times and the median and range of the
individual ratios. Median CPU time for Orbit with checks fell from
686.42 to 671.93 ms. The small Geth corpus shows little change with checks.

Both functions had to reconstruct identical blocks and leave the next
body untouched. Inputs were resident in memory. Orbit bodies totaled
129,813,764 bytes across 316,082 transactions. Geth bodies totaled
90,776 bytes across 612 transactions. The timings exclude networking,
EVM execution and disk writes. They measure changes within eth-c++ only.

## Looking up compact trie paths

For a read, the trie can compare a leaf or extension with the requested
key without allocating a string for its path. The C++ lookup now checks
the length first, expands the validated bytes into a 66-byte local buffer
and takes a view past the flags. This follows the byte expansion in
[Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/trie/nibbles.rs#L18-L44)
and the handling of odd lengths in
[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/trie/encoding.go#L82-L96).

The [paired Linux trials](trie-lookup-faedd39.json) changed only the trie
object linked against `faedd39`. The [driver](../tools/trie_lookup_bench.cpp)
checked present and absent keys of lengths 0–64 nibbles with four value
sizes and compared the digest of all proof nodes. Timed batches used
96-byte values in a warm in-memory trie on logical CPU 11 of a shared VM.
Both versions agreed on roots, proof digest and every retrieved value.

| Keys | Reads per batch | Prior median | Updated median | Paired speedup (range) | Faster pairs |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 300,000 | 121.98 ms | 101.22 ms | 1.205× (1.165–1.240) | 12/12 |
| 64 | 150,000 | 127.68 ms | 116.85 ms | 1.092× (1.073–1.138) | 12/12 |
| 4,096 | 75,000 | 97.24 ms | 90.13 ms | 1.084× (0.940–1.158) | 11/12 |

**Full imports showed no consistent improvement.** With three workers
on CPUs 11–14, median elapsed time including close went from 586.89 to
581.41 ms. The paired median speedup was 1.003× (0.986–1.031), with
6 wins in 12 pairs. Median CPU time went from 590.02 to 584.61 ms.
Each fresh 16,666,624-byte SQLite database passed integrity checks and
matched the same head and all 16,961 ordered entries after 600 synthetic
Geth blocks and 612 transactions. This used FULL synchronization on
tmpfs. Persistent storage and other clients were outside this trial.

For both trials, skip one warm-up pair then alternate the order of
12 timed pairs. Use the Release compile and link commands for
`geth-import-bench` with the lookup driver for the first trial and
[the import driver](../tools/geth_import_bench.cpp) for the second.
Link the updated trie object before the original `libexecution.a` for
the candidate. The report records wall and process CPU times in seconds.

## Reading one account after a transaction

For [`debug_accountAt`](tracing.md#account-state-after-a-transaction),
the replay only needs one account's storage root. In `faedd39`,
`World::account_record` built that root in scratch memory. It finished
sooner in all 36 timed pairs than calling `World::commit` and reading the
account back from the resulting state trie in the same binary.

| Changed accounts | Rounds per sample | Full commit | Selected account | Paired speedup (range) | CPU speedup |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 2,048 | 24.692 ms | 8.524 ms | 2.904× (2.862–3.008) | 2.903× |
| 16 | 512 | 73.813 ms | 17.405 ms | 4.238× (3.995–4.295) | 4.227× |
| 128 | 128 | 133.077 ms | 33.925 ms | 3.939× (3.840–3.958) | 3.923× |

The [driver](../tools/account_preview_bench.cpp) seeds 512 accounts with
one slot each. Each timed round creates a private store and world on that
in-memory parent, applies the same nonce and storage changes, reads one
rotating account and checks its fields against a committed reference.
The selected path also checks that it published no writes.

The Linux x86-64 run used logical CPU 12 on a shared VM. To reproduce,
use the Release compile and link commands for `geth-import-bench` with
the driver in place of the benchmark translation unit and the same
`libexecution.a`. Pin the process with `taskset -c 12`. Each width has
one warm-up pair (index −1) and 12 timed pairs with alternating order.
Times are medians per sample. Speedups are medians of paired full over
selected times. Peak RSS for the combined process was 21,720 KiB.
The [raw samples](account-preview.json) record seconds and process CPU
seconds. Each summary array gives both medians, the median, minimum and
maximum paired ratios, and the selected path's win count.
This measures account extraction within one build. It excludes EVM
execution, disk and HTTP and gives no cross-client RPC comparison.

## Resubmitting known payloads after restart

After the in-memory validation cache is lost, an Engine retry can
execute the same block again. C++ now compares the validated records
with their stored values and skips identical writes. It still repairs
missing and changed records in one transaction. The [Engine tests](../tests/engine.py)
force an error on the last repair and check rollback for both ordinary
and witness requests.

The [persistent import trials](geth-retry-7e74355.json) compared this
change alone against `7e74355` on a shared Linux VM. Both used SQLite
WAL with FULL synchronization, CPUs 9–11 and three workers. Each pair
used warm inputs and fresh databases for the 600-block Geth fixture.
After one warm-up pair, the order alternated for 12 pairs.

| Operation | Previous median | Updated median | Updated wins |
| --- | ---: | ---: | ---: |
| Initial import and close | 1,576 ms | 1,599 ms | 3/12 |
| Resubmit 600 payloads after reopen and close | 907 ms | 320 ms | 12/12 |

Retry throughput improved by a median 2.879× per pair (2.797–3.027×).
The elapsed sample standard deviation fell from 16.8 to 6.0 ms and
median CPU time fell from 551 to 320 ms. Linux charged 46,600,192
output bytes to the previous helper during resubmission and zero to
the updated helper in every run. Initial import was slightly slower,
with a paired throughput ratio of 0.995×.

For the retry measurement the [helper](../tools/geth_import_bench.cpp)
reopens the database, repeats ordinary `newPayload` requests and checks
each status and latest valid hash. Run it with `retry` after the worker
count. The timed samples used a dedicated variant of the helper with
the same checks. All runs agreed on the ordered digest of the returned
hashes and all 16,961 database rows. SQLite integrity checks passed.

## Encoding ordinary receipts

Following [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/types/receipt.rs#L297-L351)
and [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/chain/src/receipt.rs#L189-L220),
the C++ executor uses the existing bloom and writes ordinary receipts
directly into a pre-sized buffer. Frame receipts retain their own format.
The new encoder matched evmone byte for byte in 2,358 comparisons,
including pre-Byzantium state roots, reverted transactions and log lengths
on either side of RLP boundaries.

The [Linux measurements and benchmark source](receipt-encoder-c91fd02.json)
compare the encoder alone with evmone on one CPU. Each batch repeatedly
encoded the same receipt with a precomputed bloom. One warm-up pair was
excluded. Each of the six workloads favored the new encoder in all 12
alternating pairs. These wall times are medians per batch.

| Receipt | Encodes | Before | After | Paired speedup |
| --- | ---: | ---: | ---: | ---: |
| Legacy, no logs | 100,000 | 28.23 ms | 13.88 ms | 2.04× |
| Type 2, no logs | 100,000 | 34.00 ms | 14.09 ms | 2.41× |
| Legacy with state root, one 32-byte log | 30,000 | 23.45 ms | 7.63 ms | 3.07× |
| Type 2, two 96-byte logs | 20,000 | 31.81 ms | 8.07 ms | 3.94× |
| Type 3, eight 4 KiB logs | 700 | 39.47 ms | 1.52 ms | 25.96× |
| Type 4, one 128 KiB log | 96 | 67.48 ms | 0.46 ms | 148.44× |

**Full imports showed no consistent improvement.** On the synthetic Geth
chain of 600 blocks and 612 transactions, the new encoder took 594 ms
versus 588 ms for `c91fd02` and won 2 of 12 rounds. A separate 24-pair
repeat took 618 ms versus 614 ms and split the wins evenly. The paired
speedup in the repeat ranged from 0.873× to 1.150×. All C++ runs agreed
on the digest of 16,961 ordered database rows.

In the 12 rotating rounds on the same three CPUs, Geth took 917 ms
with default settings and 955 ms with two additional WAL barriers per
block. C++ finished first against both in all 12 rounds. Median process
CPU times were 596 ms for the new encoder build and 1,625 ms for default
Geth. Median peak RSS was 72,796 and 165,258 KiB respectively. All runs
used fresh tmpfs directories, warm input and a shared VM. The clients
differ in indexing, Engine interfaces and write policies. The
[persistent disk comparison](client-comparison.md#persistent-import-cpu-and-disk)
still favors Geth on elapsed time with default settings.

## Packing trie leaf paths

Following [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/trie/nibbles.rs#L1067-L1100)
and [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/trie/src/lib.rs#L201-L217),
the encoder calculates the packed path size and writes nibble pairs
directly into the leaf's RLP buffer. The [core tests](../tests/core.cpp)
compare the resulting node and root with an independently assembled
encoding for every path length from zero through 64 nibbles.

The [paired trials](trie-paths-98f3c80.json) isolate this change on
4,096 in-memory leaves. Each of two Linux CPUs ran one warm-up pair
and 12 alternating pairs. The generated root digests and write counts
matched. Peak RSS during the second series was 18,088 KiB.

The [standalone benchmark](../tools/trie_paths_bench.cpp) uses the
compile and link settings of `geth-import-bench` with `src` on the
include path. For the baseline, link against the execution library
from `5add44e`. For the candidate, compile `src/trie.cpp` from `98f3c80`
with the same settings and link its object ahead of the original static
library. Run both on the same logical CPU and compare the `digest`
and `writes` fields for each width before comparing elapsed time.

| Edits per batch | Batches | Before | After | Median paired speedup (range) | Faster pairs |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 16,000 | 150.5 ms | 149.5 ms | 1.010× (0.860–1.726×) | 20/24 |
| 8 | 2,400 | 158.1 ms | 154.6 ms | 1.012× (0.888–1.625×) | 19/24 |
| 64 | 320 | 125.0 ms | 123.7 ms | 1.029× (0.625–1.879×) | 19/24 |

The 600-block import control showed **no clear end-to-end gain**.
The two C++ builds matched all 16,961 rows. The updated build won
7/12 pairs with a median paired ratio of 1.008×. Independent elapsed
medians were 632 ms before and 634 ms after. Sample standard deviations
were 128 and 77 ms. Fixture tests shared the VM during this run.

Each of the 12 rounds rotated the clients on the same three logical
CPUs with warm inputs and fresh tmpfs databases. Updated C++ finished
ahead of default Geth in all 12 pairs, with a median paired ratio of
1.800× (1.350–1.936×). Median CPU time was 639 versus 1,968 ms and
peak RSS medians were 72,780 versus 157,446 KiB. Linux charged zero
filesystem output blocks on tmpfs. The [persistent disk comparison](client-comparison.md#persistent-import-cpu-and-disk)
still favors Geth at default settings.

## Updating a full state trie branch

When all 16 children are hashes and at most 14 keys change, at least
two children survive. The branch therefore keeps its shape. The
[trie updater](../src/trie.cpp) copies the verified branch and replaces
only the affected references, starting at the highest offset. Deletions
and inline children can shorten the encoding. [Differential tests](../tests/core.cpp)
compare the root and every stored object with the general algorithm.

The [measurements](trie-update-1c2e7e6.json) compare the change alone
with `1c2e7e6` on one Linux VM CPU. Each timed batch starts from the same
4,096 in-memory leaves and uses a fresh write set. The two binaries
agreed on root digests and write counts. After one warm-up pair, the
order alternated for 24 pairs. Times are medians for all batches in a run.

| Edits per batch | Batches | Before | After | Median paired throughput gain | Faster pairs |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 16,000 | 161.5 ms | 149.6 ms | 8.1% | 24/24 |
| 8 | 2,400 | 161.8 ms | 152.8 ms | 6.6% | 23/24 |
| 64 | 320 | 125.2 ms | 122.7 ms | 2.1% | 22/24 |

CPU times closely tracked wall times. Peak RSS including the harness
was 17,968 KiB. The report includes the ranges and standard deviations.

For a separate 600-block import control, three CPUs ran each client in
turn with warm inputs and a fresh database on tmpfs. C++ matched the
same 16,961 ordered database rows before and after the change. The
median paired gain was 0.24% across 12 rounds, within the observed
variation. Median times were 592 ms before, 589 ms after and 910 ms for
Geth. All three had zero filesystem output blocks on tmpfs. The
[persistent disk results](client-comparison.md#persistent-import-cpu-and-disk)
remain the relevant comparison for durable imports.

## Recovery after an interrupted pool update

A process can exit after committing a new head and before clearing mined
transactions from the pending journal. Startup now removes stale entries
in one SQLite transaction. A forced failure on the second deletion left
both the journal and its remote-origin markers intact.

The [paired measurements](pool-recovery-1c236d4.json) compare this change
with `1c236d4` on a GCP persistent root volume. Each run opened a fresh
copy of the same warm 600-block database on CPUs 9–11 with SQLite WAL
and FULL synchronization. The timer covers node startup. We excluded
one warm-up pair, alternated order for 12 pairs and checked the head,
pool, SQLite integrity and ordered digest of 16,961 rows after each run.
Mainnet replay ran on separate CPUs and a separate in-memory filesystem.

| Stale entries | Previous median ms | New median ms | Paired speedup, median (range) | New faster |
|---:|---:|---:|---:|---:|
| 0 | 1.08 | 1.06 | 1.02× (0.91–1.15) | 7/12 |
| 128 | 170.24 | 9.33 | 17.99× (12.40–20.63) | 12/12 |
| 567 | 742.22 | 29.32 | 25.48× (21.84–28.94) | 12/12 |

The fixture used the 567 transactions with complete network encodings.
The other 45 had blob hashes without sidecars. At 567 entries median
CPU time fell from 87.66 to 24.39 ms and Linux `wchar` fell from
3,816,834 to 139,034 bytes. That counter includes diagnostic output
and measures logical writes. These gains apply to crash recovery.
Ordinary startup with a clean journal showed no consistent improvement.

## Sender recovery with large transaction inputs

The decoder now reserves the complete unsigned RLP buffer before copying
the transaction fields. To isolate this change against `666c50a`, one
Linux CPU ran 12 alternating pairs after a warm-up pair. Each process
signed a chain 31337 transaction outside the timer, checked the raw
transaction hash against the paired run and recovered the expected
sender on every decode. The timed loop called `signed_transaction` at
Cancun 96 times with 256 KiB of `0x42` calldata or 1,200 times without
calldata. Wall times below are medians for the entire loop.

| Transaction | Input | Previous ms | New ms | Paired speedup, median (range) | New faster |
|---|---:|---:|---:|---:|---:|
| EIP-155 legacy | 256 KiB | 141.56 | 92.78 | 1.526× (1.502–1.555) | 12/12 |
| Type 2 | 256 KiB | 96.22 | 92.81 | 1.038× (1.013–1.045) | 12/12 |
| EIP-155 legacy | Empty | 66.54 | 66.64 | 0.999× (0.992–1.067) | 4/12 |
| Type 2 | Empty | 67.85 | 67.81 | 1.000× (0.995–1.006) | 6/12 |

The 600-block, 612-transaction import on tmpfs showed no consistent
change. With three CPUs, both builds won six of 12 pairs and both had
median peak RSS of 72,568 KiB. Median wall times were 583 and 588 ms
respectively. Each fresh database passed SQLite integrity checks and
matched the same ordered digest over 16,961 key-value rows. A separate
build ran on other cores during this import check. These timings do
not measure persistent disk latency.

## Rechecking stored payloads with witnesses

When the Engine requests a witness, the client re-executes the block.
It now compares SQLite values before updating existing block records.
Changed and missing records are still repaired in the same transaction.
An inclusion-list result is written even when the block is unchanged.

The [Linux measurements](witness-recheck-c92ff21.json) used the same
[Geth devp2p fixture](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata)
for both C++ builds. Only the database object changed from `c92ff21`.
Each run imported 600 blocks with 612 transactions on a fresh persistent
database, closed it, reopened it and submitted all 600 payloads again
with `engine_newPayloadWithWitness`. Both passes include closing the
database. Each build ran on the same three CPUs with three workers,
2 KiB SQLite pages and FULL synchronous WAL. The order alternated for
12 pairs after a warm-up pair.

| Metric | Prior | Updated |
| --- | ---: | ---: |
| Median initial import | 1.561 s | 1.549 s |
| Median witness pass | 0.939 s | 0.395 s |
| Witness pass standard deviation | 13.5 ms | 5.7 ms |
| Median witness CPU time | 0.585 s | 0.396 s |
| Witness pass filesystem output | 45,203,456 B | 0 B |
| Median process peak RSS | 60,714 KiB | 60,442 KiB |

The witness pass was **2.39× faster** by median paired ratio, with a
range of 2.30–2.44× across all 12 pairs. The helper measured Linux
filesystem output using the change in `ru_oublock` during that pass.
Every pair matched on the ordered digest of 4,902,813 witness bytes
and all 16,961 key-value rows after reopening. Initial import times
overlapped. The improvement applies to repeated witness requests.

To reproduce one run, build the `geth-import-bench` target on Linux
and run `geth-import-bench genesis.json newpayload.json NEW_DIRECTORY 3 witness`
with the fixture files. The `recheck` field excludes opening the database,
hashing the returned witnesses and checking the reopened state.

## Transaction locations across reorganizations

The client keeps detached transaction locations and checks the current
canonical block before returning them. On SQLite builds with UPSERT,
it skips unchanged locations and updates moved transactions in place. This
works when fork choice first rewinds to an ancestor and then selects a
stored branch in a separate call. Historical imports keep their original
write path.

### Rewind and reattach in separate calls

The [Linux trial](rewind-index-73080cc.json) compared the database at
`73080cc` with the updated write statement. The [benchmark](../tools/rewind_bench.cpp)
repeated 128 cycles of selecting genesis and attaching the other stored
sibling. Each sibling had 128 synthetic transaction entries. Reversing
the order on the second branch changed every shared transaction's
position and owner.

| Shared entries | Median ms before → after | Median paired speedup (range) | Faster pairs | SQLite page writes before → after |
| ---: | ---: | ---: | ---: | ---: |
| 0 | 61.69 → 41.16 | 1.503× (1.466–1.537) | 12/12 | 2,607 → 384 |
| 64 | 62.16 → 43.57 | 1.419× (1.331–1.597) | 12/12 | 2,558 → 768 |
| 128 | 59.19 → 45.11 | 1.311× (1.268–1.343) | 12/12 | 2,175 → 1,024 |

Both helpers used CPUs 11–14 on a shared VM, 2 KiB pages, WAL with
full synchronization and fresh tmpfs databases. Each series discarded
one warm-up pair and alternated the order of 12 timed pairs. The timer
covered fork choice. The helpers checked the reopened head and transaction
positions. Each database passed SQLite integrity checks and matched its
counterpart's ordered key-value digest. The page counts measure SQLite
cache writes. Physical disk performance remains unmeasured here.

Fresh imports of Geth's 600-block fixture showed no clear speedup.
The new build won 5/12 pairs with a median ratio of 0.998× (0.758–1.027).

### Direct branch switches

The [Linux experiment](reorg-index-c14de73.json) alternated two stored
sibling blocks 128 times per trial on tmpfs. Each sibling contained 128
synthetic transaction entries. The second sibling reversed the order,
so a shared transaction needed a new owner and index on each switch.
The timer covered fork choice only. Each build also checked ownership,
positions, detached transactions and the reopened database. The two
builds matched on the final head and ordered database digest.

| Shared entries | Prior median ms | Updated median ms | Median paired speedup | Range | Faster pairs | SQLite cache writes before → after |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 57.46 | 37.13 | 1.55× | 1.05–2.58× | 12/12 | 2,353 → 256 |
| 64 | 58.32 | 40.16 | 1.46× | 0.70–2.59× | 10/12 | 2,431 → 640 |
| 128 | 55.76 | 42.24 | 1.32× | 1.19–2.28× | 12/12 | 2,048 → 896 |

Each series discarded one warm-up pair and alternated the order of the
next 12 pairs on CPUs 11–14. The prior build used the sources at
`c14de73`. Only the database object changed. Cache writes count SQLite
page writes on tmpfs. The results exclude network and EVM work.
On a separate fresh import of Geth's 600-block fixture the paired
speedup was 0.999× with six wins, consistent with no change.

## Shared peer downloads and Parity traces

On December 30 the [Linux comparison](sync-trace-bench.json) used the
native C++ binaries at `d25d972` and `b0a747a` on a shared GCP VM.
Each pair alternated which version ran first after one warm-up pair.
The times are medians in milliseconds. Speedup is the median of the
individual paired ratios. These workloads compare two C++ revisions.

| Workload | Previous ms | Updated ms | Speedup | Faster pairs |
| --- | ---: | ---: | ---: | ---: |
| Two ETH/72 providers, 270 blocks | 559.82 | 291.93 | 1.81× | 8/8 |
| Same blocks, 130 single-header replies | 6,388.43 | 1,303.69 | 5.04× | 8/8 |
| Two Bogota action frames with 5,001 operations each | 153.45 | 135.17 | 1.19× | 10/12 |
| Bogota trace exceeding the shared 100,000-step limit | 1,051.48 | 54.11 | 19.26× | 12/12 |

The [download benchmark](../tools/peer_sync_bench.py) times each fresh
node from startup through shutdown, including the Engine request,
header and body exchange over Unix sockets, execution, and checks on the
head and sampled raw blocks. Both clients first generated identical
headers and bodies. On active sessions, a queued request now wakes
the socket reader instead of waiting for the next 50 ms poll. The
fragmented case also exercises a simultaneous inbound request and the
128-packet receive window. These results exclude RLPx encryption and
public network latency. The earlier Geth serving comparison still stands.

The [Parity benchmark](../tools/parity_vm_bench.py) times one authenticated
`trace_call` per fresh node, after setup and through JSON decoding. Both
versions produced identical parsed results and the same step-limit error.
The [tracer](../src/parity_vm.hpp) records operations and stack words before
building response JSON. Rejected traces avoid converting the whole prefix.
For successful traces the temporary operation records coexist with the
response during conversion. Peak memory was not measured.

To repeat on a Linux dev VM with the two release builds, run

```sh
taskset -c 26-29 python3 -B tools/peer_sync_bench.py "$PREVIOUS" "$CANDIDATE"
taskset -c 22-25 python3 -B tools/parity_vm_bench.py "$PREVIOUS" "$CANDIDATE"
```

## Interleaved peer requests at b2d33bf

In the previous mixed peer comparison, whichever client ran second won
all 28 pairs. The 14 wins per client reflected the order of the two
providers. We changed the [runner](../tools/peer_serve_bench.py) to send
each query to both providers before moving on. It alternates the order
between queries and reverses that order on the second pass. Both
providers still see the same requests in the same sequence. Each
exchange has one outstanding request. The timer stops on the last
reply byte, before validation.

On the [new build](https://github.com/alt-research/eth-cpp/commit/b2d33bf49a45d24a1f4eb92303f21813320cd120)
we tested both schedules at two passes per trial. With a whole stream
per client, the second starter won 26 of 28 mixed trials. C++/Geth
throughput ratios had medians of 0.657× with C++ starting and 1.310×
with Geth starting. With interleaving, the second starter won 13 of
28 mixed trials and the corresponding medians were 0.888× and 0.874×.
The [raw results](peer-order-b2d33bf.json) include all clocks and
digests. Every one of the 4,368 timed replies per client matched.

| Interleaved service | Median paired C++/Geth rate | Middle 50% | C++ wins |
| --- | ---: | ---: | ---: |
| Headers | 0.695× | 0.683–0.708× | 0/28 |
| Bodies | 0.657× | 0.648–0.663× | 0/28 |
| Receipts | 1.006× | 0.899–1.181× | 14/28 |
| Block access lists | 0.895× | 0.882–0.903× | 0/28 |
| Bytecode | 0.718× | 0.681–0.734× | 0/28 |
| Storage | 0.516× | 0.485–0.543× | 0/28 |
| Accounts | 1.221× | 1.158–1.351× | 28/28 |
| Mixed | 0.879× | 0.826–0.963× | 5/28 |

Two changes improved C++ in isolation. [Reading the head once](peer-headers.md)
raised in-process header throughput by 1.244–1.257× across four query
patterns. [Probing neighboring cache slots](peer-body-cache.md) reduced
repeat decodes from 264 to 20 per 600-block pass and raised in-process
body throughput by 1.374×. Geth still delivered both faster on loopback.

We also [compared the C++ builds directly](peer-interleaved-b2d33bf.json)
on loopback. Each served 2,800 timed ETH/72 replies. Relative to
fa2f34a, b2d33bf achieved a paired median of **1.101×** for headers
and **1.159×** for bodies. The newer build won all 28 paired trials
for each workload. Each trial used ten passes of five requests for
120 headers and five requests for 120 bodies. The builds alternated
which one answered each query first on successive passes. The
comparison covers all intervening changes.

```sh
python3 tools/peer_body_cache_bench.py wire "$before" "$after" "$helper" --interleave
```

Use the [pinned providers and helpers](peer-serving.md#reproduction)
at the revision above. Set `$client`, `$helper` and `$snappeer` to the
native client, eth-rlpx and snappeer executables. Run the four fresh
sessions on the same machine. Compare schedules separately.

```sh
export GOMAXPROCS=2 GOWORK=off GOPROXY=off
measure_peer_order() {
    python3 tools/peer_serve_bench.py run "$client" "$helper" "$snappeer" \
        --repetitions 2 "$@"
}
measure_peer_order >control-a.json
measure_peer_order --interleave --geth-first >interleave-b.json
measure_peer_order --interleave >interleave-a.json
measure_peer_order --geth-first >control-b.json
for mode in control interleave; do
    python3 tools/peer_serve_bench.py combine "$mode-a.json" "$mode-b.json"
done
```

## Combined retest at fa2f34a

[fa2f34a](https://github.com/alt-research/eth-cpp/commit/fa2f34ac922a5243f7472542ab456462d8d80574)
adds [serialized full block and receipt replies](rpc-blocks.md), larger
[local peer send buffers](peer-ipc.md) on systems with small defaults and
a gas estimator that skips data inside PUSH instructions. The tests used
the same pinned Geth executable and fixture as at 7d7d41c. The
[HTTP benchmark](../tools/geth_rpc_bench.py) now also checks the gas
boundary for the excluded contract estimate before starting its timer.

| Workload | C++ | Geth | C++ faster |
| --- | ---: | ---: | ---: |
| Transaction by hash | 87.41 µs | 91.78 µs | 71/72 |
| Transaction receipt | 87.36 µs | 102.24 µs | 72/72 |
| Full block by number | 92.63 µs | 112.20 µs | 72/72 |
| Block receipts | 95.27 µs | 106.00 µs | 72/72 |
| 600-block disk import | 344.49 ms | 248.20 ms | 0/16 |
| Fork choice during import | 63.92 ms | 12.47 ms | 0/16 |
| Total process CPU for import | 285.73 ms | 365.51 ms | 16/16 |
| Mixed loopback peer traffic | 282.87 MiB/s | 286.64 MiB/s | 14/28 |

The [six HTTP starts](geth-rpc-fa2f34a.json) checked 131,328 timed
replies per client with matching digests and no reconnects. C++ led
on 18 workloads in every start. The second contract call varied by
start and favored C++ in 52 of 72 rounds. Both clients executed the
separate estimate fixture at 15,125 gas and rejected it at 15,124.
Geth returned a sufficient estimate of 15,285. The two quotes remain
outside the timing comparison. [Distinct first lookups](rpc-blocks.md)
for full blocks and receipts took 0.82% and 0.74% longer than before.

The [peer and disk trials](geth-network-import-fa2f34a.json) checked
3,276 wire replies per client and all 16 pairs of durable imports.
Mixed peer throughput had a paired C++/Geth median of 0.978× and a
middle half of 0.751–1.182×. Geth still led for headers and bodies.
The [isolated socket trials](peer-ipc.md) show how much of the change
came from local transport on macOS. Linux send buffer sizes can differ.
The disk results used normal write policies. C++ spent 21.31% less
CPU time but took 39.16% more elapsed time by paired medians.
Reproduce with the same [procedures as 7d7d41c](#combined-retest-at-7d7d41c).

### Gas estimation with PUSH data

An operand can contain bytes that resemble GAS, CALL or CREATE.
Skipping those bytes during the scan avoids unnecessary bisection.
Executable occurrences and delegated code still use the general search.
On the PUSH7 sample the median fell from 24.75 to 16.45 µs on Prague
and from 23.46 to 16.72 µs on Amsterdam. The other 16 controls ranged
from 0.954× to 1.053×. [All medians](estimate-push.csv) come from
15 alternating rounds of 512 calls on the Mac. To reproduce, run
`python3 tools/bench_estimate_gas.py BEFORE AFTER --rounds 15 --calls 512`
with the ad84776 native build before and after applying the query change
from fa2f34a. This harness uses a local fixture process and excludes HTTP.

## Combined retest at 7d7d41c

[7d7d41c](https://github.com/alt-research/eth-cpp/commit/7d7d41cbc8e80bc50fa11edd9828474eb7066abe)
adds prepared fork-choice writes and incremental receipt reads to
`53f8f62`. We repeated all three comparisons against the same pinned
Geth revision. Both C++ builds used Release, `-DNATIVE=OFF -DBOGOTA=OFF`.

| Workload | C++ | Geth | C++ lower time |
| --- | ---: | ---: | ---: |
| Transaction by hash | 86.58 µs | 89.75 µs | 72/72 |
| Transaction receipt | 86.39 µs | 100.08 µs | 72/72 |
| Full block by number | 108.43 µs | 107.43 µs | 19/72 |
| Block receipts | 103.72 µs | 103.53 µs | 32/72 |
| 600-block disk import | 327.68 ms | 237.47 ms | 0/16 |
| Fork choice during import | 58.98 ms | 12.38 ms | 0/16 |
| Total process CPU for import | 287.36 ms | 358.94 ms | 16/16 |
| Mixed loopback peer traffic | 247.22 MiB/s | 353.32 MiB/s | 0/28 |

The [HTTP data](geth-rpc-7d7d41c.json) cover 131,328 matching timed
requests per client and all six starts. C++ led on 17 methods by
paired medians and on 15 in every start. Full blocks and block receipts
favored Geth by about 1.0% and 0.2% this time. The separate contract
estimate still differed by 160 gas. The [peer and import samples](geth-network-import-7d7d41c.json)
include 3,276 matching wire replies per client and every timed import.
Use the [six-start RPC procedure](#warm-rpc-latency-against-geth),
[peer commands](peer-serving.md#reproduction) and the [default import
command](#write-policy-and-import-time-at-53f8f62) with this revision.
All listed times and rates are medians.

### Isolating the two storage changes

Each [isolated comparison](receipt-and-commit-comparison.json) applies
one change to `53f8f62`. Reusing prepared transactions and binding all
three fork-choice labels in one statement reduced median paired fork-choice
time 1.51% over 52 alternating disk imports. Total elapsed time fell 0.51%.
Both tests kept separate durable commits for payload and fork choice. The
reopened databases matched across all 16,961 rows. Tests cover an aborted
final label, an automatic rollback and a successful retry.

[Ethrex reads from a receipt index](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/storage/store.rs#L32152-L32181).
The C++ client locates the requested offset inside the existing SQLite
value. For the fixture's split at receipt 55, it read 504 bytes of RLP
prefixes and 190,303 bytes of remaining receipts from a 10,656,962-byte
value. These counts describe the application interface. Physical storage
traffic depends on SQLite and the operating system.

The continuation improved 4.2% by paired throughput, winning 23 of 28
trials. The full six-request exchange was inconclusive at 0.958× with
14 wins. Each trial made four passes and all 672 replies per server
matched Geth. A separate test sent just the continuation 64 times in
each of 16 pairs. All 1,024 replies per server matched. The median
paired ratio was 1.271× with a wide middle half of 0.953–1.853×.

## Changes based on Ethrex storage

The experiments below isolate changes to the C++ build on a shared
Apple M3 Pro. They measure the effect of adopting ideas from Ethrex.
The [direct comparison with Ethrex](#replay-with-equal-cpu-counts-at-50acb7d)
uses a different workload and revision.

### Recent headers

[Ethrex's recent headers](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/storage/recent_headers.rs#L17-L96)
separate height slots from hash hints. [34b5164](https://github.com/alt-research/eth-cpp/commit/34b5164ab3c478fb965b9f32ace10ee5bd29f00b)
keeps 512 headers and adds 2,048 two-byte hints. Every hit checks the
full hash. A sibling or collision can evict a hit. A miss still decodes
and verifies the stored header. Ancestor walks borrow the checked header
until the next lookup. Rollback clears the slots. Canonical labels are
always read from the current database transaction.

| Workload | Previous ms | New ms | Paired throughput | New faster |
| --- | ---: | ---: | ---: | ---: |
| 7 ancestors | 3.002 | 2.517 | 1.194× | 24/24 |
| 63 ancestors | 22.820 | 8.754 | 2.619× | 24/24 |
| 255 ancestors | 224.068 | 69.746 | 3.236× | 24/24 |
| 256 recent headers, 256 passes | 36.073 | 14.256 | 2.534× | 24/24 |
| All headers, eight passes | 21.109 | 20.241 | 1.045× | 23/24 |

The [benchmark](../tools/recent_headers_bench.cpp) creates 2,049
synthetic headers in SQLite memory. Each lookback checks the ancestor
from 1,537 consecutive starting heights. Every process primes each
workload once and checks every timed lookup. The [24 pairs](recent-headers-34b5164.json)
alternate process order after one discarded pair. The ratio is the
median of previous time divided by new time within each pair. Neither
transaction execution nor network transport is included.

To repeat, build `recent-headers-bench` at `34b5164` and at its parent
with just the benchmark source and its CMake target copied over.
The measured baseline was `d61e600`. The intervening commits changed
only documentation. Use Release, `-DNATIVE=OFF -DBOGOTA=OFF`.

### Direct extensions and block bodies

The [paired trials](ethrex-storage.json) apply each change independently
to `d61e600`. They use the same 600-block Geth fixture as the later
combined test.

* Following [Ethrex fork choice](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/blockchain/fork_choice.rs#L225-L238),
  a direct extension reuses the previous tip after checking the height,
  parent and durable height mapping. With safe and finalized both set to
  the parent, fork choice took 2.76% less elapsed time by paired medians
  and won 53 of 60 pairs. Database reads fell from 3,606 to 3,006 with
  identical contents across 16,963 rows, 600 full block decodes and 600
  commits. Setting both labels to the new head gave an inconclusive
  0.40% reduction and 33 wins. The parent variant uses the same import
  helper with both labels set to each payload's `parentHash`.
* Like [Ethrex's body reader](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/storage/store.rs#L6372-L6417),
  the C++ peer server reuses recent small bodies. The measured version
  reread the SQLite row and checked that the hash and all bytes matched.
  At most 1,024 entries retain 8 KiB each including raw block and reply bytes.
  The [loopback workload](peer-bodies.md#what-each-timer-measures)
  matched all 2,800 replies per version and improved repeated throughput
  by 15.3% paired, winning 23 of 28 pairs. In-process throughput rose
  28.4% warm and **fell 2.2%** while filling the table. On this small
  fixture 599 of 600 blocks qualified. Mainnet hit rates remain unknown.

### Peer serving at 53f8f62

The [combined seven-workload run](peer-serving-53f8f62.json) used the
[same wire benchmark](peer-serving.md) with the updated executable.
All 3,276 replies per side matched. Geth won all 28 mixed trials at
309.58 decoded MiB/s against 229.82 in C++. Geth led on block bodies
with 454,371 bodies/s against 235,367. C++ led on account ranges with
90,907 accounts/s against 69,678, winning 23 of 28 pairs. These rates
measure one serial loopback peer. They exclude discovery and catch-up.

## Cross-client replay

The [Linux conformance build](conformance.json) at [1c6b3ba](https://github.com/alt-research/eth-cpp/commit/1c6b3ba432b48a3335110ea907d96b802bea9043) processed 115 mainnet witnesses, blocks 26,687,151 through 26,687,265, with 3,345,712,583 gas. [All timed rounds](replay-vs-clients.json) contain the input and binary digests. Rates are millions of gas per second, calculated from median wall time. Each row is a separate paired measurement.

| Mode | Reference | eth-c++ Mgas/s | Reference Mgas/s | Ratio |
| --- | --- | ---: | ---: | ---: |
| Ordered | Ethrex | 376.77 | 154.33 | 2.44× |
| Ordered | eth-rattle | 377.46 | 220.57 | 1.71× |
| Ordered | Geth | 366.53 | 87.19 | 4.20× |
| Batch | Ethrex | 1,469.05 | 1,107.95 | 1.33× |
| Batch | eth-rattle | 1,395.93 | 989.31 | 1.41× |
| Batch | Geth | 1,441.54 | 358.43 | 4.02× |

The shared x86-64 Linux dev VM restricted both programs to logical CPUs 4–11. A separate historical mainnet import ran in the background. These results cover offline witness replay on this host. [The harness](../tools/compare.py) used one warmup per binary and three timed rounds in alternating order. It includes process startup, input parsing and verification, and compares every height, hash and gas count. Ordered replay uses an eight-job C++ pipeline and a single reference CLI process with its own concurrency. In batch mode the harness distributes independent inputs to eight reference processes by file size. Each process gets one CPU. The C++ client uses one process with eight workers.

The C++ mainnet execution path uses evmone. The [Ethrex adapter](../tools/ethrex/main.rs) calls the pinned Ethrex guest program's stateless validation with LEVM. The Geth and eth-rattle references use their respective stateless workflows. These comparisons describe one offline workload on a shared host. They do not establish a live sync speed ranking, a per-core execution advantage, or performance against every client.

To reproduce, use the [reference build instructions](results.md#reproduce-the-comparison), a Bogota build and the same uncompressed witness files. The Ethrex command builds against the Rust dependency pinned by that build.

```bash
bash tools/ethrex/build.sh build
files=("$BLOCKS"/266871{51..99}.json "$BLOCKS"/266872{00..65}.json)
for ref in ethrex eth-rattle geth; do
  case "$ref" in
    ethrex) exe=build/ethrex-replay-check ;;
    eth-rattle) exe=.cache/cargo/release/stateless ;;
    geth) exe=.cache/geth-check ;;
  esac
  for mode in ordered batch; do
    options=()
    if [[ "$mode" == batch ]]; then options=(--batch --shard-reference); fi
    python3 tools/compare.py "${options[@]}" --rounds 3 --reference-name "$ref" \
      --jobs 8 --cpus 4,5,6,7,8,9,10,11 build/eth-cpp "$exe" "${files[@]}"
  done
done
```

### Same-input retest

On December 29–30, 2026 UTC, the [da53893 Linux build](https://github.com/alt-research/eth-cpp/commit/da5389311c71ef4f54a4f447a55b64d4538a70c0) replayed the same 115 witnesses on another shared x86-64 Linux VM. The [eight paired results](replay-da53893.json) record the three measured rounds, after one warmup, and the same input and reference binary digests as above. The CPU affinity and worker counts were unchanged. Each round matched height, block hash and gas for all 115 inputs.

| Mode | Reference | eth-c++ Mgas/s | Reference Mgas/s | Ratio |
| --- | --- | ---: | ---: | ---: |
| Ordered | eth-c++ 1c6b3ba | 328.38 | 329.16 | 0.998× |
| Ordered | Ethrex | 324.24 | 132.50 | 2.447× |
| Ordered | eth-rattle | 323.12 | 189.46 | 1.706× |
| Ordered | Geth | 327.98 | 74.76 | 4.387× |
| Batch | eth-c++ 1c6b3ba | 1,288.51 | 1,147.27 | 1.123× |
| Batch | Ethrex | 1,344.92 | 841.28 | 1.599× |
| Batch | eth-rattle | 1,203.97 | 876.72 | 1.373× |
| Batch | Geth | 1,266.91 | 305.13 | 4.152× |

In the direct comparison with 1c6b3ba, ordered throughput was essentially unchanged (−0.24%). Batch throughput rose 12.3% at the median. The two sets of batch times overlap and the VM was shared. Compare the builds within the paired run, since throughput also varies between hosts. For this comparison, use `--reference-name previous` with the older C++ binary and omit `--shard-reference` in both modes. Both versions use the same eight-worker scheduling options.

### Replay at 0443ced

The [Linux binary](conformance.json) built from
[0443ced](https://github.com/alt-research/eth-cpp/commit/0443cedb73c365daf9837f3d861f6679dc4ca30f)
completed the same 115 mainnet witnesses on December 30, 2026 UTC.
All six comparisons matched the height, hash and gas of each block,
totaling 3,345,712,583 gas per pass. The [paired measurements](replay-0443ced.json)
include wall times and SHA-256 digests. The input and three reference
executable digests match the original comparison.

| Mode | Reference | eth-c++ Mgas/s | Reference Mgas/s | Ratio |
| --- | --- | ---: | ---: | ---: |
| Ordered | Ethrex | 302.55 | 123.52 | 2.449× |
| Ordered | eth-rattle | 300.57 | 196.51 | 1.530× |
| Ordered | Geth | 424.61 | 72.33 | 5.870× |
| Batch | Ethrex | 1,706.41 | 1,302.98 | 1.310× |
| Batch | eth-rattle | 1,385.22 | 1,030.62 | 1.344× |
| Batch | Geth | 1,446.16 | 347.13 | 4.166× |

Each row uses a separate warmup and three measured rounds in alternating
order on logical CPUs 4–11 of a shared x86-64 Linux VM. The mainnet
archive import ran on a different VM. In each pair, the slowest timed C++
run took less time than the fastest reference run. Ordered C++ medians varied
from 300.57 to 424.61 Mgas/s across pairs. Host load varied, so the
ratios describe these paired offline runs only. They cannot establish
relative live sync speed or a gain over a previous C++ release.

### Replay at 8f61ab0

The [December 30 retest](replay-8f61ab0.json) used the
[8f61ab0 Linux build](https://github.com/alt-research/eth-cpp/commit/8f61ab075b1c4054b0ff9a2232ead2ddcbebc0d6)
that passed both execution-spec releases. It used the same witness and
reference binaries as the earlier runs. All six comparisons checked
each height, block hash and gas total for 115 blocks and 3,345,712,583 gas.

| Mode | Reference | eth-c++ Mgas/s | Reference Mgas/s | Ratio |
| --- | --- | ---: | ---: | ---: |
| Ordered | Ethrex | 380.92 | 165.47 | 2.302× |
| Ordered | eth-rattle | 391.88 | 242.47 | 1.616× |
| Ordered | Geth | 308.27 | 65.94 | 4.675× |
| Batch | Ethrex | 1,588.10 | 1,114.62 | 1.425× |
| Batch | eth-rattle | 1,683.53 | 1,233.17 | 1.365× |
| Batch | Geth | 1,394.01 | 407.31 | 3.422× |

Each pair ran on CPUs 4–11 of the same shared x86-64 Linux VM with
one warmup per program and three timed rounds in alternating order.
In all six pairs the longest C++ time was shorter than the shortest
reference time.
Ordered replay uses different execution pipelines across clients.
Batch replay shards independent witnesses across the eight CPUs.
The ratios measure offline replay throughput. The VM load varied across
pairs, and these measurements cannot establish live sync performance.

### Replay at 5897bc4

The [paired results](replay-5897bc4.json) for
[5897bc4](https://github.com/alt-research/eth-cpp/commit/5897bc4e8f6cc4cbee07b5c2f00cad489239a1b5)
cover mainnet blocks 26,687,151–26,687,265. All clients agreed on each
height, block hash and gas total across 115 witnesses and 3,345,712,583 gas.
The reference executables and witness files were unchanged.

| Mode | Reference | eth-c++ Mgas/s | Reference Mgas/s | Ratio |
| --- | --- | ---: | ---: | ---: |
| Ordered | Ethrex | 293.25 | 120.10 | 2.442× |
| Ordered | eth-rattle | 390.71 | 236.41 | 1.653× |
| Ordered | Geth | 394.62 | 89.63 | 4.403× |
| Batch | Ethrex | 1,323.79 | 944.00 | 1.402× |
| Batch | eth-rattle | 1,493.37 | 1,217.46 | 1.227× |
| Batch | Geth | 1,636.58 | 399.04 | 4.101× |

Each pair used CPUs 4–11 on a shared x86-64 Linux VM. After one warmup
per program, the timed runs alternated order over three rounds. The
table compares median throughput. Within every pair, even the slowest
C++ run took less time than the fastest reference run.

Ordered replay includes each client's execution pipeline. Batch replay
distributes independent witnesses across eight CPUs. Host load varied
between pairs. These data measure offline replay and cannot establish
live sync speed or an improvement over the previous build.

### Replay at a6afac1

The [December 30 results](replay-a6afac1.json) compare
[a6afac1](https://github.com/alt-research/eth-cpp/commit/a6afac10fea8eb82e1ba5754baff2befabee5b47)
with the previous build and three other clients. The [runner](../tools/compare.py)
checked every block number, hash and gas total against the first warmup
of each pair. All runs agreed on the 115 mainnet witnesses from
26,687,151 through 26,687,265 and 3,345,712,583 gas.

| Mode | Reference | eth-c++ Mgas/s | Reference Mgas/s | Ratio |
| --- | --- | ---: | ---: | ---: |
| Ordered | 5897bc4 | 200.04 | 195.84 | 1.021× |
| Ordered | Ethrex | 267.17 | 132.84 | 2.011× |
| Ordered | eth-rattle | 307.16 | 195.32 | 1.573× |
| Ordered | Geth | 328.72 | 71.86 | 4.574× |
| Batch | 5897bc4 | 720.85 | 654.31 | 1.102× |
| Batch | Ethrex | 765.41 | 762.72 | 1.004× |
| Batch | eth-rattle | 1,498.14 | 1,092.82 | 1.371× |
| Batch | Geth | 1,364.42 | 316.93 | 4.305× |

Each program warmed up once. Four timed pairs alternated execution
order on logical CPUs 8–15 of a shared 32-vCPU Linux VM. The table uses
gas divided by median elapsed time. Both C++ revisions scheduled their
own batches. For the other clients the runner assigned independent
witnesses by input size to one process per CPU.

The C++ build finished first in all four ordered rounds against each
of the three other clients. The Ethrex batch result was effectively
tied. C++ took 3.02–4.51 seconds and Ethrex took 4.12–4.97 seconds.
The current build finished ahead of 5897bc4 in three of four rounds
in each mode. The host's one-minute load average changed from 41.75
to 9.64 during the experiment. Use the within-pair comparisons, since
absolute rates across pairs reflect different loads. These runs cover
offline witness replay. Live sync and sustained import require separate
measurements.

### Portable replay at b0a747a

The [portable release](replay-portable-b0a747a.json) finished first in
24/24 timed pairs. This is the same binary that passed the portable
[Linux checks](linux-b0a747a.json). Each side replayed 115 mainnet
witnesses covering 3,345,712,583 gas at heights 26,687,151–26,687,265.
Every block number, hash and gas value matched. The runner, reference
binaries, input and output digests, CPU assignments and trial order
matched the [CPU-tuned run](#replay-with-equal-cpu-counts-at-50acb7d).

| CPUs per side | Reference | eth-c++ Mgas/s | Reference Mgas/s | Rate ratio | Median paired ratio | C++ wins |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Ethrex | 166.82 | 129.03 | 1.293× | 1.280× | 4/4 |
| 1 | eth-rattle | 168.94 | 134.85 | 1.253× | 1.246× | 4/4 |
| 1 | Geth | 168.03 | 59.76 | 2.812× | 2.828× | 4/4 |
| 4 | Ethrex | 841.68 | 624.24 | 1.348× | 1.307× | 4/4 |
| 4 | eth-rattle | 774.70 | 610.08 | 1.270× | 1.254× | 4/4 |
| 4 | Geth | 769.36 | 238.85 | 3.221× | 3.293× | 4/4 |

We used GCC 13.3.0 with `NATIVE=OFF` so the Intel build could also run
on the AMD EPYC replay VM. The one-minute load samples on that shared
32-vCPU VM ranged from 19.14 to 38.98. The three one-CPU comparisons
ran concurrently on separate CPUs. The four-CPU comparisons ran in
sequence with four processes on identical, independent shards. Each
pair alternated the starting client after one warm-up per side.
Load and CPU tuning differed between runs, so the tables cannot isolate
revision effects or scaling. These trials exclude sync, networking and
persistent database writes.

### Replay with equal CPU counts at 50acb7d

[50acb7d](https://github.com/alt-research/eth-cpp/commit/50acb7db127840c069af9bb38fcf31b9353cece9)
finished first in all eight paired passes against Ethrex LEVM. The
median advantage was 39.2% on one CPU and 31.4% on four. All clients
matched the block number, hash and gas for every witness in mainnet
blocks 26,687,151–26,687,265. Each pass covered 3,345,712,583 gas.
The [measurements](replay-50acb7d.json) include every elapsed time,
the input and output digests and the binary hashes. The C++ binary
also passed the [Linux execution suites](conformance.md).

| CPUs per side | Reference | eth-c++ Mgas/s | Reference Mgas/s | Rate ratio | Median paired ratio | C++ wins |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Ethrex | 236.32 | 168.24 | 1.405× | 1.392× | 4/4 |
| 1 | eth-rattle | 237.58 | 178.11 | 1.334× | 1.317× | 4/4 |
| 1 | Geth | 237.26 | 81.46 | 2.913× | 2.914× | 4/4 |
| 4 | Ethrex | 908.80 | 690.19 | 1.317× | 1.314× | 4/4 |
| 4 | eth-rattle | 910.55 | 694.14 | 1.312× | 1.301× | 4/4 |
| 4 | Geth | 808.35 | 271.00 | 2.983× | 2.996× | 4/4 |

The rate ratio divides throughput calculated from each client's median
elapsed time. The paired ratio takes the median of reference time
divided by C++ time within each round. Each client warmed up once. The
four timed pairs alternated which client ran first. As in the
[previous comparison](#replay-with-equal-cpu-counts-at-fa2f34a), each
one-CPU pair shared a core in turn while the three comparisons ran on
separate cores. The four-CPU comparisons ran one at a time, with four
processes per client replaying independent witnesses. Both sides used
the same shards and CPUs. Timings include process startup, parsing and
verification. Download, persistent state writes and a sequential sync
from genesis are outside this workload.

The shared VM's one-minute load averages ranged from 14.30 to 22.82.
Both clients ran faster in absolute terms than in the preceding
Ethrex comparison. The paired advantage was smaller, particularly
on four CPUs. We did not time the two C++ revisions head to head.

### Replay with equal CPU counts at fa2f34a

[fa2f34a](https://github.com/alt-research/eth-cpp/commit/fa2f34ac922a5243f7472542ab456462d8d80574)
finished first in all 24 timed pairs. Every pass matched on height, hash
and gas for mainnet blocks 26,687,151–26,687,265. Each client replayed
115 witnesses covering 3,345,712,583 gas per pass. The [raw results](replay-fa2f34a.json)
include individual elapsed times, executable hashes and output digests.

| CPUs per side | Reference | eth-c++ Mgas/s | Reference Mgas/s | Rate ratio | Median paired ratio | C++ wins |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Ethrex | 178.79 | 126.31 | 1.415× | 1.423× | 4/4 |
| 1 | eth-rattle | 175.03 | 136.77 | 1.280× | 1.305× | 4/4 |
| 1 | Geth | 171.39 | 57.83 | 2.963× | 3.008× | 4/4 |
| 4 | Ethrex | 694.51 | 476.45 | 1.458× | 1.468× | 4/4 |
| 4 | eth-rattle | 690.31 | 528.16 | 1.307× | 1.327× | 4/4 |
| 4 | Geth | 704.60 | 198.05 | 3.558× | 3.558× | 4/4 |

The rates use median elapsed time. The paired ratios use the median of
reference time divided by C++ time within the same round. We repeated
the [94dccdf procedure](#replay-with-equal-cpu-counts-at-94dccdf) on the
same shared GCP VM with the same reference binaries, CPU assignments
and input files. The one-minute load average ranged from 21.54 to 42.18.
The four-CPU runs split independent witnesses among four processes per
client. They measure parallel replay throughput. Neither phase includes
peer download, state reconstruction from genesis or durable writes.

### Replay with equal CPU counts at 94dccdf

On December 30, 2026, [94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5)
replayed 115 mainnet witnesses from blocks 26,687,151–26,687,265.
All six comparisons matched block number, hash and gas in input order
for every pass. Each pass covered 3,345,712,583 gas. The [measurements](replay-94dccdf.json)
include all wall times and the digests of inputs, outputs and executables.

| CPUs per side | Reference | eth-c++ Mgas/s | Reference Mgas/s | Rate ratio | Median paired ratio | C++ wins |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Ethrex | 151.71 | 104.58 | 1.451× | 1.414× | 4/4 |
| 1 | eth-rattle | 146.64 | 113.85 | 1.288× | 1.282× | 4/4 |
| 1 | Geth | 161.87 | 51.29 | 3.156× | 3.147× | 4/4 |
| 4 | Ethrex | 831.97 | 603.11 | 1.379× | 1.420× | 4/4 |
| 4 | eth-rattle | 865.18 | 641.90 | 1.348× | 1.346× | 4/4 |
| 4 | Geth | 843.10 | 253.71 | 3.323× | 3.325× | 4/4 |

Rates divide total gas by median elapsed time. The first ratio divides
the two rates. The paired ratio takes the median of reference time
divided by C++ time within each round. Each experiment warmed up both
programs once, then timed four pairs in alternating order. Timers cover
CLI startup, parsing and verification. C++ used evmone, with GCC 13.3.0,
Release, `-DNATIVE=ON -DBOGOTA=OFF`. The reference binaries were identical
to the previous run, including the Ethrex LEVM stateless adapter.

The shared GCP Linux VM exposed 32 logical CPUs on 16 AMD EPYC 7B12
cores. The three one-CPU comparisons ran concurrently on separate cores,
each in block order. The four-CPU comparisons ran one at a time. Each
program received the same four input shards, balanced by file size,
one process per CPU. One-minute load averages sampled at experiment
boundaries ranged from 13.51 to 38.83. The lighter load in the four-CPU
phase makes the two phases unsuitable for measuring scaling.

Use the [reference binaries](results.md#reproduce-the-comparison), the
same `files` array as above, and the [updated runner](../tools/compare.py)
from [c385e8e](https://github.com/alt-research/eth-cpp/commit/c385e8efc91bac48fd09a05b8aba98a321055f9d).
For each `ref` and `exe` from the loop above, set `cpu` to 1 for Ethrex,
2 for eth-rattle and 3 for Geth. Use the following command for each phase.

```bash
export GOMAXPROCS=1 RAYON_NUM_THREADS=1 TOKIO_WORKER_THREADS=1
nice -n 8 python3 tools/compare.py --rounds 4 --reference-name "$ref" \
  --jobs 1 --cpus "$cpu" build/eth-cpp "$exe" "${files[@]}"
nice -n 8 python3 tools/compare.py --rounds 4 --reference-name "$ref" \
  --batch --shard-both --jobs 4 --cpus 0,1,2,3 build/eth-cpp "$exe" "${files[@]}"
```

### Measuring replay CPU and memory per client

On Linux, add `--resources` to either command with the current
[comparison runner](../tools/compare.py). It collects `wait4` counters
for each child separately and checks the same ordered block results.
The `resources` arrays follow the timed rounds in `seconds`. Both omit
the warm-up.

* `cpu_seconds` sums worker user and system time. It excludes the Python
  runner and can exceed elapsed time with concurrent workers.
* `max_process_rss_kib` is the largest individual worker peak. Concurrent
  peaks can occur at different times, so this cannot establish the job's
  total peak memory use.
* `workers` records those measurements by shard in CPU-list order, with
  major page faults and Linux block I/O counts (`inputs` and `outputs`).
  Unsharded runs have one entry.

Resource collection captures stdout and stderr in temporary files.
Compare timings collected in the same mode on the same filesystem.
The earlier replay reports include elapsed time only for each client.

## Bogota frame tracing

The LEVM [trace adapter](../cmake/LevmOverrides.cmake) now reads frame
gas and status directly from the execution report. It previously replayed
the block prefix a second time to collect that information.

On macOS arm64, the [paired run](frame-trace.json) compared the LEVM
build at `e11c794` with the changes through `5f53685`. Each request traced
a block with two signed frame transactions and one ordinary transaction.
All response fields matched for both tested configurations.

| Trace | Earlier median | New median | Faster pairs |
| --- | ---: | ---: | ---: |
| `callTracer` with default options | 900.4 ms | 711.1 ms | 8 of 11 |
| Default opcode trace | 850.6 ms | 772.8 ms | 9 of 11 |

Each time covers 1,024 requests over one local authenticated HTTP
connection, including Python request generation, response parsing and
equality checks. The harness alternates binary order, discards one warmup
pair and runs a single warmup request before each sample. It excludes
chain setup. Other jobs ran on the machine and elapsed times varied.
These measurements apply to this small block. They exclude log capture
and individual frame rows, whose results changed.

```sh
python3 tools/frame_trace_bench.py path/to/e11c794/eth-cpp build/eth-cpp --requests 1024 --pairs 11
```

## Engine X fixtures

The [Engine RPC fixture runner](conformance.md#checking-engine-responses)
used to write every preallocated trie node to SQLite for each payload
graph. One 13.7 MB allocation in v21 is shared by 16,533 graphs. Using a
read-only allocation beneath each graph's private writes reduced median
elapsed time from **21.944 to 0.608 seconds** on a high-reuse sample.
Median process CPU time fell from 49.802 to 1.432 seconds.

The comparison used the native macOS arm64 build, three workers, one
warmup pair and three measured pairs with alternating order. The
[baseline](https://github.com/alt-research/eth-cpp/commit/da5389311c71ef4f54a4f447a55b64d4538a70c0)
and candidate each passed all 1,037 cases from 108 files every time. Other
builds and tests ran on the same machine. These timings apply to test
setup and execution on this subset. They give no estimate of live
block throughput or the speedup across the full fixture release.

To select the subset, start from v21.0.3 `blockchain_tests_engine_x`.
Group files that use a single `preHash`. Rank groups by allocation file
size in bytes times graph count, and take the largest seven. For each,
take files in lexicographic path order until at least 135 graphs have
been selected, skipping files above 10,000,000 bytes or 500 graphs.
Keep each corresponding `pre_alloc` file. Run
`eth-cpp fixtures DIR --engine-rpc --jobs 3` on this directory.

## Persistent Orbit import

With six jobs on arm64 macOS, importing the first 600 Orbit blocks into a fresh SQLite database took **13.10 s** versus **28.33 s** for [442fe25](https://github.com/alt-research/eth-cpp/commit/442fe25), a **2.16×** throughput increase. Median peak resident memory fell from 452.55 to 334.55 MiB. All import rows were identical across runs, covering 145,984 transactions and 11,092,581,121 gas.

The [measurements](orbit-import.json) used a populated RLP cache, a new database on each run, one warmup and three timed rounds per version. They predate the last tracing, peer and fixture changes. The candidate groups up to 32 block imports per durable transaction and records the transaction index within each block. Several changes were measured together. The test excludes peer downloads and the later database audit.

```sh
python3 tools/import_bench.py build/eth-cpp path/to/442fe25/eth-cpp --jobs 6 --rounds 3
```

## Native trie updates and offline import

The [paired measurements](native-trie.json) used an Apple M3 Pro, six jobs
and a release build with `BOGOTA=OFF` and `NATIVE=OFF`. Each comparison
discarded one warmup per executable and alternated launch order. The table
shows median process wall time on the shared machine.

| Workload | Rounds | Before | After |
| --- | ---: | ---: | ---: |
| Offline Orbit import, blocks 1–600 | 3 | 14.026 s | 12.113 s |
| Mainnet witnesses 26,687,119–122 | 14 | 212.766 ms | 206.073 ms |
| The same four witnesses repeated six times per process | 8 | 1.149 s | 1.093 s |

### Reusing verified objects during import

The [offline sync loop](../src/sync.cpp) shares trie and code bytes by hash
between successfully executed blocks in the same SQLite transaction.
Every object comes from a hash-checked read or a locally hashed write.
The cache budgets 16 MiB for buffer capacities per transaction. After
32,768 entries it charges another 128 bytes per entry against the same
budget for the additional index space. Actual allocator overhead varies.
The cache takes ownership of map nodes after each block is saved. Commit
and rollback both discard it. Each block still checks the computed state,
receipts and access list before saving.

The original cache with a fixed 32,768-entry limit reduced median wall
time by 13.6% using a fresh database each time.
Median peak RSS rose from 302.9 to 314.4 MiB. The 600 execution rows agreed
for all 145,984 transactions and 11,092,581,121 gas. A separate pair of
imports passed SQLite integrity and canonical audits, and all 703,840
stored key-value rows matched exactly.

The [offline regression](../tests/orbit_cache.py) corrupts the parent
state root on disk at a commit boundary. The next group must reject that
object. It then forces a rollback, resumes and compares every row against
single-block commits. For an existing cache of hash-named RLP blocks,
supply the Orbit genesis and the cache directory.

```sh
ETHCPP_NATIVE_BOGOTA=1 python3 tools/import_bench.py build-native/eth-cpp previous/eth-cpp \
    --genesis "$GENESIS" --cache "$CACHE" --jobs 6 --rounds 3
python3 tests/orbit_cache.py build-native/eth-cpp --genesis "$GENESIS" --cache "$CACHE"
```

### Importing small trie nodes

On an Apple M3 Pro, the [revised cache](history-import-cache.json)
reduced median wall time from 9.648 s to 8.819 s (8.6%) for mainnet
blocks 1,442,560–1,449,983. It finished first in all six alternating
pairs after one warmup per binary. This sample covers 47,927 transactions
and 7,954 seals on a shared machine. It measures local historical import.

Both warmups passed the [range audit](mainnet-checkpoint-audit.json) and
produced the same 1,580,357 key-value rows. All 14 imports matched at
each of the 15 commits. Separate instrumented runs counted 132,762
and 117,022 database loads before the last block of each group, summed
over the import. Peak retained entries rose from 32,768 to 46,789 and
peak buffer capacity from 10,520,912 to 13,980,395 bytes.

The baseline was [742aa14](https://github.com/alt-research/eth-cpp/commit/742aa14).
The timed builds differ only in [the cache](../src/import_cache.hpp).
For each run, start with a fresh copy of the same closed
[checkpoint](mainnet-checkpoint.json) database at 1,442,559. Use the first
range's RLP digest in the audit report to verify the input. Time only the
first command. Check the reopened tip after each run and audit both warmups.

```sh
"$CLIENT" history --data "$COPY" --genesis "$GENESIS" --checkpoint-id "$ID" \
  --chain "$RLP" --jobs 4 --commit-interval 512 --min-free-gib 9 --progress
"$CLIENT" history --data "$COPY" --genesis "$GENESIS" --checkpoint-id "$ID" --status
"$CLIENT" history --data "$COPY" --genesis "$GENESIS" --checkpoint-id "$ID" --jobs 4 --audit
```

The same report separates a synthetic read test from block import. For
450,000 lookups cycling through 75,000 addresses, database loads fell from
200,102 to 56,681. With only 5,000 addresses, both versions made 8,367 loads.

### Linux retest of the same mainnet range

A [separate Linux run](history-import-linux-94dccdf.json) found no consistent
speedup on the same 7,424 blocks. It compared Release builds of
[f6196f1](https://github.com/alt-research/eth-cpp/commit/f6196f104bdd1f13ab196a2ad85f4ad1093d2d92) and
[94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5).
Several files changed between revisions, so this comparison cannot isolate
the cache change. Both builds used `NATIVE=ON` and `BOGOTA=OFF`. Each
measure_peer_order ran four jobs on logical CPUs 16–19 of a shared GCP VM with a fresh
copy of the checkpoint. To repeat the test, use the commands above with
the indicated commit interval and `--min-free-gib 192`.

| Blocks per commit | Before | After | Paired throughput | After faster | Paired CPU time, before / after |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 512 | 28.01 s | 29.53 s | 0.982× | 3/6 | 1.011× |
| 256 | 28.56 s | 29.31 s | 1.016× | 3/6 | 1.013× |

Each row covers six alternating pairs after a warmup per binary. The
time columns show per-build medians. Ratios are the median of the old
time divided by the new time within each pair. CPU time sums user and
system time. One-minute load averages at trial start ranged from 9.1
to 52.5. Other imports and audits ran concurrently. The results retain
one unusually slow pair at 256 blocks per commit, with 116.89 seconds
for the older build and 34.11 for the newer build.

All trials reopened at the same tip. Commit digests matched within each
interval. The four warmups and one additional `BOGOTA=ON` check passed
the range audit and matched the Mac digest of 1,580,357 key-value rows.

### Mainnet archive page lookups

The [history importer](../src/history.cpp) and Orbit sync use the same
[per-transaction cache](../src/import_cache.hpp). With six jobs on arm64
macOS, the archive importer made 20–22% fewer SQLite page lookups on two
mainnet proof-of-work segments. Both versions used copies of the same
indexed archive for each segment, verified all seals and state roots, and
committed every 128 blocks with `synchronous=FULL`.

| Mainnet blocks | Transactions | Lookups before | Lookups after | Page writes in each run |
| --- | ---: | ---: | ---: | ---: |
| 65,536–73,727 | 5,821 | 2,059,716 | 1,606,256 | 170,693 |
| 172,032–176,127 | 6,415 | 1,670,601 | 1,341,532 | 158,305 |

The instrumented builds read `sqlite3_db_status` at entry to
`Database::record_difficulty` for the final block of each segment, before
publishing the final batch. Lookups sum `SQLITE_DBSTATUS_CACHE_HIT` and
`SQLITE_DBSTATUS_CACHE_MISS` since opening the connection. Page writes use
`SQLITE_DBSTATUS_CACHE_WRITE`. Misses changed from 20,244 to 20,343 and
from 109,485 to 108,896. Most of the savings came from avoiding repeated
lookups of resident pages. Process timings varied too much to establish a
wall-clock speedup.

For blocks 65,536–73,727, SQLite integrity checks passed and all 998,100
key-value rows matched between the two versions. The header and receipt
digest matched the [earlier indexed archive benchmark](benchmark-history.md).
The [history regression](../tests/history.py) corrupts the saved state
root at a commit boundary and checks that the following block detects the
damage. It also checks whole-group rollback and restart on both database
layouts.

### Pre-Byzantium receipt roots

Before Byzantium, every transaction receipt commits to a state root.
[The updated importer](https://github.com/alt-research/eth-cpp/commit/12ae4e14c67761ff0232e7323f33c776c6cf4728)
uses each root as the starting point for the next transaction. This avoids
reapplying earlier transactions' writes for every receipt. The generated
trie nodes remain in the block's store. Simulated blocks follow the same rule.

The comparison used six jobs on arm64 macOS and alternated execution
order across five runs per binary. Each run
started from a fresh, warmed copy of the same indexed database for that
range. The timer includes process startup, seal verification, execution and
SQLite commits. Copies and verification after reopening are outside the
timer. Other local validation jobs were active.

| Mainnet blocks | Transactions | Earlier median | Updated median | Time reduction |
| --- | ---: | ---: | ---: | ---: |
| 65,536–73,727 | 5,821 | 2.890 s | 2.742 s | 5.1% |
| 172,032–180,223 | 12,025 | 8.710 s | 6.781 s | 22.2% |

On the second range every paired run was faster. On the first range the
two distributions overlap. Both versions produced identical canonical
headers and receipt lists at every height. An additional database
comparison passed both integrity checks on each range and matched 998,099
and 3,339,394 common rows respectively. The earlier database contained one
extra trie node per range. No shared record referred to either extra node.

[The simulation regression](../tests/engine.py) covers repeated writes to
one storage slot across the transition to status receipts. Pinned Geth
independently executed all eight calls and matched gas usage, returned
values and the transaction, receipt and state roots for both blocks.

### Persisting block-end state

The [history importer](https://github.com/alt-research/eth-cpp/commit/cf79b280f7ddefe5fe85922c6441875510817e58)
now omits transient trie objects after checking a pre-Byzantium block.
The [paired measurements](history-writes.json) cover blocks 1,442,560
through 1,443,583, including 5,292 transactions and 74 ommers. Both
macOS arm64 builds used six jobs, 256 blocks per commit and SQLite
`synchronous=FULL`. Each run started from a fresh APFS copy of the same
indexed database and WAL. The run order was old, new, new, old.

| Measurement | Earlier build | Filtered writes |
| --- | ---: | ---: |
| Elapsed time in seconds | 60.20, 62.84 | 43.80, 48.14 |
| Database growth in bytes per run | 51,466,240 | 27,463,680 |
| Peak sampled WAL size in bytes | 544,742,312 | 626,676,752 |
| New state and code keys | 95,087 | 47,689 |

Mean elapsed time fell 25.3% and database growth fell 46.6%. Peak
sampled WAL size rose 15.0%. Timing includes startup, reading inputs,
verification, execution, commits and close. Cloning and post-run audits
were outside the timer. Other jobs were active. These two pairs describe
one historical range, so they cannot predict full sync time or disk use.

Both pairs matched all 1,024 block-end roots, receipts and 47,689
reachable new objects byte for byte. The first pair also checked 52,526
inherited objects where the walk reached existing subtrees. The walk
stopped there. The receipts still contain all 5,292 transaction post-state
hashes. Reading those intermediate states now requires replaying the
[transaction prefix](era1.md#state-retained-during-early-mainnet-import).

### Walking account and storage tries

The [state walker](../src/state_walk.hpp) now uses the hashes it decodes
from each account directly. Earlier code encoded each storage root and
code hash as a 33-byte RLP string and immediately decoded it again. This
walk is shared by block-end retention, pruning and state audits.

One macOS arm64 release executable compared [the earlier walker](https://github.com/alt-research/eth-cpp/blob/1d58193/src/state_walk.hpp)
with [the direct walk](https://github.com/alt-research/eth-cpp/blob/9640666/src/state_walk.hpp)
on the same in-memory store. Both visitors read each object by hash and
summed its size. An untimed pass matched the complete ordered sequence of
hashes and roles before each comparison. Each timed sample included 25
walks. The order was ABBA, BAAB, ABBA with the earlier walker as A.

| State | References per walk | Earlier median | Direct median |
| --- | ---: | ---: | ---: |
| Mainnet genesis, 8,893 accounts | 12,356 | 2.152 ms | 1.793 ms |
| 2,048 synthetic contracts with two slots each | 10,901 | 1.216 ms | 1.134 ms |

The [sample times](state-walk.json) exclude building the tries, disk
reads, rehashing stored objects and database writes. The 16.7% and 6.7%
reductions describe this traversal alone.

### Partitioning witness updates

For a full root branch and at least 256 account edits, the
[trie updater](../src/trie.cpp) partitions sorted edits by the first
nibble. Workers read immutable witness data and build private sets of
new nodes. The caller merges these after all workers succeed. The
[core tests](../tests/core.cpp) compare roots and all generated nodes
against serial execution, including deletion and collapse cases.

The witness comparison changed only the final account update's job
count. The four unique inputs contain 993 transactions and 95,952,954
gas per pass. Every run reported identical heights, hashes and gas.
This small tuning sample had variable timings. It does not establish
a speedup on the separate Linux corpus above.

## Earlier optimization measurements

On 115 mainnet witnesses outside the tuning sample, [dc1e7df](https://github.com/alt-research/eth-cpp/commit/dc1e7df99ae6904665a94609905e75e2c0d9cd65) processed **40.9% more gas per second in ordered replay** and **23.9% more in batch** than [128bb3a](https://github.com/alt-research/eth-cpp/commit/128bb3a048bc96d8bbdaf63aa32d87cead00fc33). The two executables reported identical heights, block hashes and gas use for every run. [Raw measurements](performance.json) include per-round results, CPU selection and binary and input digests.

## How the changes were chosen

A three-second macOS CPU sample showed repeated analysis of the same contracts. With one worker replaying the same four witnesses in a loop, evmone's bytecode analyzer appeared at the top of the stack in 347 samples before the changes and 100 afterward. This short profile helped locate the cost. The throughput measurements below use separate Linux runs and distinct witnesses within each run.

| Source studied | Change in this client |
| --- | --- |
| [Silkworm's baseline interpreter](https://github.com/erigontech/silkworm/blob/aeb2302151d9212637f42d85de1cfade8fa5d879/silkworm/core/execution/evm.cpp#L277), [Geth's jump destination cache](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/vm/jumpdests.go#L27) and [Nethermind's code repository](https://github.com/NethermindEth/nethermind/blob/c53abeaf17c18e16d3fcb19d8d1a3ebc3d5fa878/src/Nethermind/Nethermind.Evm/CacheCodeInfoRepository.cs) | Cache immutable analysis per worker. Verify all bytes on a hit because the VM callback receives no trusted code hash. Retain active callers through nested eviction. |
| [evmone state diff](https://github.com/ipsilon/evmone/blob/be2bba83c76e1caabbdbfa239e2c5580e06be60a/test/state/state_diff.hpp#L23) | Suppress unchanged account writes while preserving creation, explicit code changes, storage changes and prior writes in the same block. |
| [Geth's DeriveSha](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/types/hashing.go#L108) and [Reth's receipt root task](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/engine/tree/src/tree/payload_processor/receipt_root_task.rs) | Visit indices in encoded key order, immediately reduce finished subtrees and overlap receipt hashing with block finalization when there are enough jobs. |
| [Geth's GetHashFn](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/evm.go#L98) and [header cache](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/headerchain.go#L37) | Follow parent hashes on demand and cache verified headers separately from canonical mappings. |
| [Erigon's WriteSenders](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/db/rawdb/accessors_chain.go#L763) and [Geth's bloom filter](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/filters/filter.go#L535) | Store verified senders with imported blocks, decode just the requested receipt and eliminate impossible log matches before constructing JSON. Check exact fields on all candidates. |

These are combined measurements. The table identifies design influences, and the runs do not isolate each change's speedup. The [design notes](design.md) describe cache limits, validation boundaries and storage costs.

## Mainnet witness replay

All paired measurements used a shared x86-64 Ubuntu 24.04.5 VM reporting an Intel Xeon at 2.20 GHz on December 29, 2026. Both C++ builds used GCC 13.3, Release and `NATIVE=ON`. CPU affinity was limited to logical CPUs 4–11. The comparison harness alternated launch order, discarded one warmup per executable, and timed the whole CLI including process startup, file reads, parsing and validation. The rate is total gas divided by median elapsed seconds, expressed in millions of gas per second.

| Mainnet range | Mode | Timed rounds | Previous Mgas/s | New Mgas/s | Gain |
| --- | --- | ---: | ---: | ---: | ---: |
| 26,687,119–26,687,150 | Ordered | 5 | 246.07 | 345.86 | 40.5% |
| 26,687,119–26,687,150 | Batch | 5 | 1,167.92 | 1,390.29 | 19.0% |
| 26,687,151–26,687,265 | Ordered | 3 | 248.60 | 350.29 | 40.9% |
| 26,687,151–26,687,265 | Batch | 3 | 1,246.86 | 1,544.59 | 23.9% |

The 32 tuning blocks total 944,145,290 gas. The next 115 total 3,345,712,583 gas. Ordered mode overlaps input preparation with execution and validates one block at a time. Batch runs validate independent files across eight workers. Both modes use the supplied witness for each block. The measurements exclude consensus and peer sync, and the replay sample alone gives no independent proof of canonicality.

Peak resident memory in three separate 115-block batch runs per executable had a median of **570.3 MiB** for the previous binary and **580.3 MiB** for the new one. This measures the entire process, including eight concurrent witnesses. The new cache can retain up to 8 MiB of raw bytecode per execution thread plus jump maps and allocation overhead. Actual usage depends on code diversity.

## Cross-client comparison

For each pairing, the harness measured both programs again on the first 32 blocks with one warmup and three timed rounds. The reference executables match the binary digests from the [earlier comparison](benchmarks.json).

| Mode | Reference | C++ Mgas/s | Reference Mgas/s | C++ / reference |
| --- | --- | ---: | ---: | ---: |
| Ordered | eth-rattle stateless | 344.73 | 224.40 | 1.536× |
| Batch | eth-rattle stateless | 1,348.47 | 996.72 | 1.353× |
| Ordered | Geth adapter | 346.64 | 74.99 | 4.623× |
| Batch | Geth adapter | 1,423.62 | 196.29 | 7.253× |

The eth-rattle stateless binary and the [Geth adapter](../tools/geth/main.go) have different parsing and validation paths. Ordered runs use one process per invocation. In batch mode, C++ distributes work dynamically across eight threads. Each reference uses eight processes pinned one per CPU with files balanced by input size. Startup costs, shard imbalance, file caching and VM load affect these numbers. They apply to these offline workloads only.

## Persistent execution and historical RPC

The [Engine harness](../tools/engine_bench.py) ran five alternating pairs on disposable SQLite databases. Each process built 256 warmup blocks and 128 timed blocks. Each block had eight withdrawals rotating through 128 addresses and no user transactions. A cycle covered four authenticated loopback RPCs to build, get, validate and select the payload. The harness checked all generated hashes, final heads and `BLOCKHASH` at distances 0, 1, 255, 256 and 257. Dividing the timed block count by median total cycle time gave **111.12 → 154.11 cycles/s** (+38.7%). These blocks exercise storage and header lookups with little EVM work.

The [RPC harness](../tools/rpc_bench.py) imported a block containing 128 signed calls from distinct test accounts. Each call emitted two events. After warming each method, the harness timed 32 authenticated loopback requests per query in each of five alternating rounds. Values below are medians of the per-round mean latencies including the Python client, HTTP and JSON. All decoded responses matched across versions and repetitions.

| Query | Previous ms | New ms | Latency reduction |
| --- | ---: | ---: | ---: |
| Full block with transactions | 10.666 | 3.009 | 71.8% |
| All block receipts | 13.764 | 6.306 | 54.2% |
| Final transaction receipt | 11.239 | 0.676 | 94.0% |
| One matching log | 2.353 | 0.546 | 76.8% |
| Absent topic | 2.307 | 0.435 | 81.1% |

The sender index adds 20 bytes per transaction plus SQLite overhead. Blocks already present on upgrade continue to recover senders on demand. The RPC timings use newly imported blocks. The single-receipt path still reads the block and counts earlier logs to preserve global indices.

## Correctness checks

- All 273,338 cases in the [six fixture suites](results.md#execution-fixtures) passed on Linux, with zero failures or skips. The same exclusions and scope apply.
- All 767 mainnet and 64 Sepolia successes matched the earlier height, hash and gas records. Of those, 620 mainnet records were previously checked against the eth-rattle manifest. The [four incomplete witnesses](results.md#chain-data) still reported unchecked and returned failure status.
- Native macOS and Linux builds passed CTest. A portable macOS build and the macOS AddressSanitizer and UndefinedBehaviorSanitizer build passed CTest, four local mainnet witnesses and 416 reorg scenarios. The sanitizer build also passed 750 transaction and 18 sync cases.
- Regression tests exercise forced bytecode cache collisions and eviction, unchanged account writes, ordered trie roots against generic edits, divergent histories after a reorg, incomplete ancestor witnesses, receipt gas, global log indices and exact topic matches. The signed log test also passed with the old binary writing and the new binary reading, and vice versa. The development genesis file is unchanged.

## Overlapping transaction recovery

The next build, [ee3724a](https://github.com/alt-research/eth-cpp/commit/ee3724afa485d473a25e5ed5c2b7ac7ee9c0057c), follows [Ethrex's early sender recovery](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/vm/backends/levm/mod.rs#L854). Previously, ordered replay waited for the complete transaction trie and all signature checks before running any transaction. On qualifying blocks, workers now claim groups of eight in ascending order while the caller builds the root. The caller waits for each group before executing it. Every sender is recovered, and one thread applies state changes in transaction order. The receipt task starts after recovery workers join.

[Five paired runs](sender-recovery.json) against [2d2c960](https://github.com/alt-research/eth-cpp/commit/2d2c9606fce6e957f61186f8b783fa19d113c993) used the same eight logical CPUs, native Release settings and witness digests as the original experiment. Each comparison discarded one warmup per binary and checked every output. The measured build precedes a required hash-field check in the separate Orbit command. That check does not affect mainnet replay.

| Mainnet sample | Mode | Previous median Mgas/s | New median Mgas/s | Previous wall time range (s) | New wall time range (s) |
| --- | --- | ---: | ---: | ---: | ---: |
| 32 blocks | Ordered | 357.50 | 366.23 | 2.612–2.718 | 2.539–2.645 |
| 115 blocks | Ordered | 353.37 | 370.86 | 9.273–9.515 | 8.888–9.082 |
| 115 blocks | Batch | 1,551.37 | 1,561.31 | 2.124–2.181 | 2.126–2.218 |

The longer ordered run improved by **4.95%**. The ranges overlap for the shorter run and the independent batch case. Neither provides clear evidence of a gain. Batch replay already assigns one thread per block, leaving no extra recovery worker. This experiment measures the paired binaries, including the Orbit hook, with ordinary mainnet rules. To reproduce it, use the commands below with the previous archive set to `2d2c960`, the candidate at `ee3724a`, and five rounds per sample.

## Reproduce the paired runs

Use Bash on Linux and [build the client](../README.md#build-and-test) at the new revision. Set `BLOCKS` to the directory holding the original uncompressed JSON witnesses. The Engine workload needs only the two local binaries. To generate the signed RPC calls, also download the [pinned sources](../README.md#download-the-reference-sources) and install Go.

```bash
mkdir -p .cache/previous
git archive 128bb3a048bc96d8bbdaf63aa32d87cead00fc33 | tar -x -C .cache/previous
cmake -S .cache/previous -B .cache/previous/build -DCMAKE_BUILD_TYPE=Release -DNATIVE=ON
cmake --build .cache/previous/build -j 6
current=build/eth-cpp
previous=.cache/previous/build/eth-cpp
short=("$BLOCKS"/266871{19..50}.json)
long=("$BLOCKS"/266871{51..99}.json "$BLOCKS"/266872{00..65}.json)
opts=(--jobs 8 --cpus 4,5,6,7,8,9,10,11 --reference-name previous)
for mode in ordered batch; do
  extra=()
  if [[ "$mode" = batch ]]; then extra=(--batch); fi
  python3 tools/compare.py "${opts[@]}" "${extra[@]}" --rounds 5 "$current" "$previous" "${short[@]}"
  python3 tools/compare.py "${opts[@]}" "${extra[@]}" --rounds 3 "$current" "$previous" "${long[@]}"
done
taskset -c 4-11 python3 tools/engine_bench.py "$current" "$previous" --rounds 5
(cd .cache/refs/go-ethereum && go run -mod=readonly ../../../tools/geth/logs/main.go) > .cache/calls.json
taskset -c 4-11 python3 tools/rpc_bench.py "$current" "$previous" .cache/calls.json --rounds 5 --repeat 32
```

For the cross-client comparison, follow the [reference build and run commands](results.md#reproduce-the-comparison) with `--rounds 3`. For peak memory, use a fresh Python process per measurement so the child resource count resets. The three pairs alternate first executable. Compare the six output digests.

```bash
for first in new previous new; do
  order=("$current" "$previous")
  if [[ "$first" = previous ]]; then order=("$previous" "$current"); fi
  for exe in "${order[@]}"; do
    taskset -c 4-11 python3 - "$exe" "${long[@]}" <<'PY'
import hashlib, resource, subprocess, sys
exe, *files = sys.argv[1:]
run = subprocess.run([exe, 'replay', '--batch', '--jobs', '8'] + files,
                     capture_output=True, check=True)
assert len(run.stdout.splitlines()) == len(files) == 115
print(exe, resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, hashlib.sha256(run.stdout).hexdigest())
PY
  done
done
```

## Engine proposal refresh

The [paired Engine measurements](engine-proposals.json) compare the client at
`55e9c45` with an earlier build from the `2b19f3b` development cycle on
arm64 macOS. Each measured cycle builds a proposal, gets it, submits the
payload and sets fork choice. Both programs produced the same block hash at
every height within each comparison. Each process had 256 warmup cycles.

| HTTP mode | Rounds × measured cycles | Earlier cycles/s | Current cycles/s | Change |
| --- | ---: | ---: | ---: | ---: |
| New connection per request | 5 × 128 | 533.9 | 501.9 | −6.0% |
| Reuse connections | 9 × 384 | 635.5 | 639.9 | +0.7% |

The table reports the median round throughput. The builds differ in several
features, and the benchmark uses withdrawals with an empty transaction pool.
It cannot isolate the cost of the proposal worker or establish a general
performance gain. A longer fresh-connection attempt exhausted the local TCP
port range. The keep-alive run exercises the same Engine methods without that
limit.

```sh
python3 tools/engine_bench.py "$current" "$previous" --rounds 5
python3 tools/engine_bench.py "$current" "$previous" --keep-alive --rounds 9 --blocks 384
```

### Attaching a long forkchoice branch

The [canonical index writer](../src/database.cpp) keeps one hash per
block while walking back to the common ancestor. It verifies each parent
height before deriving positions from the new head. This follows the
[contiguous update representation in Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/storage/store.rs#L166-L178).
On arm64 the path entries shrink from a 928-byte header plus any owned
buffers to a 32-byte hash. The writer still checks both checkpoints and
commits the canonical indices and labels together before publishing events.

The [benchmark](../tools/forkchoice_bench.cpp) writes empty synthetic
blocks, closes and reopens the database, then attaches the whole branch.
Only `Database::choose` is timed. Peak resident memory includes setup.
After the update, the helper checks every height, both checkpoints and
the order of up to 8,192 retained events. Use a new directory on each run.

```sh
cmake --build build --target forkchoice-bench
build/forkchoice-bench .cache/branch-65536 65536
```

The [measurements](forkchoice-path.json) compare
[87bd514](https://github.com/alt-research/eth-cpp/commit/87bd514d37b7ac240505eca2be5d1707f0194bb5)
with that revision plus the compact path. Both use the same helper in
native Release mode on a shared Apple M3 Pro. Each row shows independent
medians over five pairs with alternating order.

| Attached blocks | Peak RSS before / after | Elapsed before / after |
| ---: | ---: | ---: |
| 16,384 | 43.3 / 26.1 MiB | 179 / 178 ms |
| 65,536 | 133.1 / 90.7 MiB | 959 / 1,088 ms |

Peak memory fell in all ten pairs. Elapsed time improved in two of five
shorter pairs and three of five longer pairs. The longer run had a higher
median time with the compact path. SQLite integrity checks passed and
the digest of all key-value rows matched within every pair.

A separate replay from Orbit genesis through block 1,024 executed
279,924 transactions with each build. Both audits matched the verified
Orbit prefix at every height. The two databases had identical contents
across all 1,302,761 key-value rows.

### Repeating forkchoice requests

On arm64 macOS, the [retry benchmark](../tools/engine_bench.py) submitted
one signed transfer and repeatedly requested the same Cancun proposal
over a persistent loopback connection. A retry had to return the original
build ID and status. Each client then had to deliver the same complete
payload envelope, including the transfer. The separate full-cycle run
created fresh proposals with eight withdrawals each.

| Workload | Rounds × requests or cycles | Earlier (`e9c815e`) | Updated (`ecd78ea`) |
| --- | ---: | ---: | ---: |
| Identical forkchoice requests | 12 × 384 | 4,132/s | 5,439/s |
| Complete Engine cycles | 8 × 128 | 501/s | 517/s |

[Per-round timings](engine-proposals.json) include both executable digests
under `retryComparison`. Client order alternated across rounds while other
validation jobs were active. Reusing an existing proposal raised median
retry throughput by 31.6% in this workload. New proposals still require
execution. The full-cycle results were close.

```sh
python3 tools/engine_bench.py "$current" "$previous" --keep-alive --warmup 32 --rounds 12 --retries 384
python3 tools/engine_bench.py "$current" "$previous" --keep-alive --warmup 256 --rounds 8 --blocks 128
```

### Repeating validated payloads

Both backends now reuse successful Engine submissions in a 64-entry
table indexed by height. Each retry must pass [payload decoding](../src/block.cpp)
and the full header hash check. The [importer](../src/node.cpp) checks
the ordered blob hashes separately, as required by the [Cancun Engine API](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/cancun.md#engine_newpayloadv3).
Like [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/payload.rs#L2751-L2777),
the node requires evidence of execution for this exact block. A successful
SQLite commit populates the entry. A snapshot header alone cannot do so.

A changed V6 inclusion list forces another execution, following
[eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/node/src/node.rs#L1220-L1240).
The key covers the eligible transactions in order after removing duplicates.
Witness requests always execute. Restarting clears the table and preserves
the last durable inclusion result. The [restart and write tests](../tests/inclusion.py)
counted four writes for nine valid submissions, including two changes of list
and one witness request. Before this change the same sequence wrote nine times.

The [benchmark](../tools/engine_bench.py) imported two signed log-producing
calls in one block and submitted that block again over authenticated loopback
HTTP with connection reuse. V6 included both transactions in its list. Every
reply had to equal the first and the canonical head had to remain unchanged.
Both builds produced the same block for each fork.

| macOS arm64, median requests/s | Earlier (`029b53e`) | Updated | Ratio |
| --- | ---: | ---: | ---: |
| Cancun V3, LEVM-enabled build | 4,171 | 9,421 | 2.26× |
| Cancun V3, standalone C++ | 4,126 | 9,171 | 2.22× |
| Bogota V6, LEVM | 3,937 | 8,520 | 2.16× |
| Bogota V6, standalone C++ | 3,391 | 8,472 | 2.50× |

The updated builds were faster in all 32 paired rounds. A control with fresh
blocks and eight withdrawals per block measured 624.3 versus 623.9 complete
Engine cycles per second on the LEVM-enabled build. This gain applies to
retries. Both builds use evmone on Cancun. Other verification jobs ran during
the test. [Raw timings](engine-retries.json) include both executable digests.

```sh
python3 tools/engine_bench.py "$current" "$previous" --keep-alive --rounds 8 --warmup 32 --payload-retries 256
python3 tools/engine_bench.py "$current" "$previous" --keep-alive --rounds 8 --warmup 32 --payload-retries 256 --bogota
python3 tools/engine_bench.py "$current" "$previous" --keep-alive --rounds 6 --blocks 128
```

### First submissions

The Engine decoder computes transaction and withdrawal roots from the
payload and checks the block hash. Execution can reuse those roots while
the decoder owns that exact block, including when a child waits for its
parent. A separate mutable block, peer import or stateless witness still
gets independent checks. The [core tests](../tests/core.cpp) alter a
transaction and a withdrawal on copies and check both rejections.

An in-memory macOS arm64 comparison used one C++ execution worker, with
the retry cache enabled on both sides. Each process started at genesis
and submitted 256 new Orbit blocks containing 39,245 transactions through
`Node::request`. The input was already parsed. Each four-block batch
alternated which process ran first. Over eight paired runs the median
retired instruction count fell from 38.53 to 38.23 billion, with fewer
instructions in all eight. Median CPU time fell from 5.76 to 5.65 seconds.
Elapsed time improved in four of eight runs on the shared host, so this
test leaves the wall-time effect uncertain.

A separate authenticated loopback test submitted blocks 256 and 255 first.
Both backends returned `SYNCING`, executed the queued blocks after receiving
the missing prefix, and reached the same head. Witness replay also matched
at heights 1, 201 and 256.

### Reusing verified state reads

Consecutive Engine imports can reuse trie nodes and code that were read
from the database and checked against their content hashes. The next
block must directly extend the last imported block. The cache keeps at
most 8,192 objects and 4 MiB of buffer capacity, excluding map overhead.
A successful save removes every new write before passing on the reads.
The next import carries the capacity total forward, adding newly verified
buffers and subtracting any removed by writes.
Witness requests, pruning, Snap and branch changes bypass this path.
An unchanged object already verified in memory can mask a later disk
failure until the next cold read. [Engine tests](../tests/engine.py)
check detection of a damaged new root and compare a warm witness with
the result after restart.

A separate paired experiment compared native C++ at
[13b0850](https://github.com/alt-research/eth-cpp/commit/13b0850443c1493f3f664075b1074a3e58c15177)
with the same revision plus this cache. Each macOS arm64 process used
a fresh in-memory SQLite database and one execution worker. The two
processes alternated first position every 60 Geth or eight Orbit blocks.
Times cover first submissions through `Node::request` with parsed input.
The table reports the median of the paired before/after ratios, excluding
one warmup. Separate instrumented passes counted database object loads.

| Input | Pairs | CPU ratio | Elapsed ratio | Elapsed wins | Object loads before → after |
| --- | ---: | ---: | ---: | ---: | ---: |
| Geth, 600 blocks and 612 transactions | 12 | 1.142× | 1.144× | 12 | 20,618 → 10,332 |
| Orbit, 256 blocks and 39,245 transactions | 7 | 1.032× | 1.031× | 5 | 279,219 → 209,731 |

The paired elapsed ratios for repeated submissions were 1.008× and
0.994× respectively. These runs show no consistent gain on retries.
The comparison measures two C++ revisions on the same inputs.

### Reading new parent state on consecutive Engine imports

The [database reader](../src/database.cpp) can fetch nearby state rows in
one SQLite scan when the previous block wrote 8–4,096 rows. The reader
reuses the prepared statement. If the verified read cache exceeds its
budget, the parent hash and row count still guide the scan. It reads
at most 1 MiB of values before execution. Each requested value still has
to match its content hash. A moved receipt, a missing candidate or an
older table without row IDs leaves the original lookup path available.
The scan uses the same eligibility checks as the verified read cache.
[Regression tests](../tests/engine.py) cover corrupted roots, reordered
rows, old tables and witness generation.

The [paired measurements](engine-parent-reads.json) compare
[7e02472](https://github.com/alt-research/eth-cpp/commit/7e02472f429c064799ee9c8fb3a470624391b9d2)
with that revision plus the range scan. Each native macOS arm64 process
started at genesis in a fresh SQLite WAL database with full synchronous
writes. The timer covered payload submission, selecting each block as
head, safe and finalized, and closing the database. It excluded parsing,
genesis setup and the final integrity and content comparisons. The table
shows independent medians after one warmup pair.

| Fixture | Workers | Pairs | Elapsed before / after | CPU before / after |
| --- | ---: | ---: | ---: | ---: |
| Orbit 1–256 | 3 | 7 | 7.564 / 7.041 s | 6.783 / 6.430 s |
| Orbit 1–256 | 1 | 5 | 12.012 / 12.085 s | 6.455 / 6.300 s |
| Geth 1–600 | 3 | 7 | 0.530 / 0.548 s | 0.421 / 0.422 s |

With three workers the scan reduced elapsed time on Orbit in all seven
pairs. All 236,890 database rows matched. The single-worker run had a
slightly higher elapsed median under heavier load. At the original 64-row
threshold, none of the 600 Geth blocks triggered a scan. That control had
16,961 matching rows.

### Comparing persistent block imports with Geth

```sh
cmake --build build --target geth-import-bench
python3 tools/geth_import_bench.py build/geth-import-bench --pairs 7 --jobs 3
```

The [offline comparison](../tools/geth_import_bench.py) alternates which
program runs first, omits one warmup pair, then checks every canonical
hash, state and receipt root, receipt count and historical state after
reopening. The pinned Geth code uses typed inputs and Pebble in archive
mode. C++ uses parsed JSON and SQLite WAL. The two clients use different
indexes, caches and write policies. Timings exclude HTTP and restart
checks.

In this separate seven-pair run on the 600-block Geth fixture, Geth had
lower median elapsed time (0.519 s versus 0.665 s). Choosing each new
head took 0.025 s in aggregate for Geth and 0.196 s for C++. The C++
process used less CPU time in all seven pairs (median 0.434 s versus
0.566 s). These results cover 612 transactions on a synthetic chain.

An [11-pair retest](geth-persistent-import.json) used
[cd710de](https://github.com/alt-research/eth-cpp/commit/cd710def76193c0d29b9c9c1bb12e671de11a196)
and [Geth 3c308e7](https://github.com/ethereum/go-ethereum/commit/3c308e7c515e72f6494fba4326a60fa1e440f7c5)
on a shared Apple M3 Pro. Both ran with three workers. To repeat this
run, build the C++ helper in Release mode with `-DNATIVE=ON -DBOGOTA=OFF`
and use `--pairs 11 --jobs 3`. Each time below is the median for that
client across the 600-block imports.

| Measurement | C++ | Geth | Pairs with lower C++ time |
| --- | ---: | ---: | ---: |
| Payload submission | 371 ms | 469 ms | 9 of 11 |
| Fork choice | 84 ms | 24 ms | 0 of 11 |
| Close | 8 ms | 7 ms | 2 of 11 |
| Total elapsed | 469 ms | 501 ms | 5 of 11 |
| Total process CPU | 384 ms | 584 ms | 11 of 11 |

C++ used less CPU in every pair. Geth completed fork choice faster
in every pair. The median of the paired C++ to Geth elapsed time
ratios was 1.004. The two independent elapsed medians alone would
overstate the evidence for a speed advantage on this fixture.

### Geth import retest at a807026

Geth finished sooner in 23 of 24 paired disk imports, including all
12 against the CPU-tuned build. C++ used less process CPU in 23 pairs.
Fork choice took 58.09 ms in the tuned build and 12.34 ms in Geth.
The [trial times](geth-persistent-import-a807026.json) cover all 600
blocks and 612 transactions per trial, with a new database each time.

| C++ NATIVE | Metric | C++ ms | Geth ms | Paired Geth / C++ time | C++ lower |
| --- | --- | ---: | ---: | ---: | ---: |
| OFF | Submission | 377.12 | 276.11 | 0.809× | 2/12 |
| OFF | Fork choice | 92.77 | 13.51 | 0.147× | 0/12 |
| OFF | Close | 14.45 | 6.86 | 0.414× | 4/12 |
| OFF | Total CPU | 342.74 | 389.86 | 1.154× | 11/12 |
| OFF | Total elapsed | 499.25 | 297.72 | 0.679× | 1/12 |
| ON | Submission | 261.45 | 218.40 | 0.838× | 0/12 |
| ON | Fork choice | 58.09 | 12.34 | 0.213× | 0/12 |
| ON | Close | 5.67 | 3.47 | 0.593× | 0/12 |
| ON | Total CPU | 292.30 | 357.97 | 1.228× | 12/12 |
| ON | Total elapsed | 325.67 | 234.26 | 0.720× | 0/12 |

Times are per-client medians. The ratio is the median of the 12
individual Geth times divided by the corresponding C++ times.
The two sessions ran separately on a shared M3 Pro, and Geth's times
also varied. Compare within a session. The lower CPU time in C++
includes time on all worker threads. Elapsed time also includes waits
for storage and synchronization.

The [C++ source](https://github.com/alt-research/eth-cpp/commit/a80702603ab69240135ae14bee807bc8c0b3bdbc)
and import helpers were unchanged from 94dccdf. To reproduce each
session, use the command above with `--pairs 12 --jobs 3`, Release
mode, `-DBOGOTA=OFF` and the indicated `-DNATIVE` setting. Geth used
Go 1.27.4 and `GOMAXPROCS=3`. Each session discarded one warmup pair
and alternated order. The clients retained their different Engine
interfaces and storage policies, including full SQLite WAL synchronization
in C++. The harness checked all 600 canonical hashes, state and receipt
roots, receipt counts and access to historical state after reopening.

### Write policy and import time at 53f8f62

Geth finished the 600-block disk import sooner in all 32 default pairs.
C++ used less CPU in all 32. Both sessions used the same C++ executable.
The [samples](geth-persistent-import-53f8f62.json) include two ordinary
sessions and one separate experiment with two additional Pebble WAL
barriers per block. Each row shows medians across 16 alternating pairs.

| Geth policy | C++ elapsed ms | Geth elapsed ms | C++ fork choice ms | Geth fork choice ms | C++ CPU ms | Geth CPU ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Default | 324.42 | 234.87 | 56.16 | 12.34 | 290.29 | 357.20 |
| Default repeat | 326.70 | 235.58 | 57.26 | 12.18 | 289.63 | 359.47 |
| Two added barriers | 340.46 | 4,206.40 | 61.61 | 1,739.71 | 288.70 | 1,577.69 |

C++ keeps SQLite WAL with `synchronous=FULL` for each accepted payload and
each subsequent fork choice. The pinned [Geth Pebble adapter](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/ethdb/pebble/pebble.go#L234-L241)
uses `NoSync` writes and [periodic WAL synchronization](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/ethdb/pebble/pebble.go#L316-L323).
The last row times an explicit [SyncKeyValue](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/ethdb/pebble/pebble.go#L592-L601)
after insertion and again after selecting the head and setting both labels.
The driver verifies 1,200 successful calls. That row measures the cost of
adding barriers to this harness. It does **not** describe stock Geth or
establish identical crash recovery. Geth still [handles safe and finalized
labels differently](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/blockchain.go#L875-L893).

Use the three-worker command above with `--pairs 16`, the C++ helper at
`53f8f62`, Release, `-DBOGOTA=OFF -DNATIVE=OFF` and the [current
driver](../tools/geth_import_bench.py). Run once without extra flags
and then with `--sync-geth`. The first default trial used the original
driver, before adding the optional experiment. Startup and reopen checks
stay outside both timers.

### Persistent import retest at b08162f

The [eight alternating pairs](geth-persistent-import-b08162f.json) on
January 1, 2027 used the same three logical CPUs and disk-backed storage
on a shared Linux VM. Each client imported the same 600 blocks and 612
transactions into a fresh database. The driver discarded one warmup
pair and checked canonical data after reopening every database.

| Default write policy | Median elapsed | Median CPU | Submission elapsed | Fork choice elapsed |
| --- | ---: | ---: | ---: | ---: |
| C++ | 2.288 s | 0.842 s | 1.635 s | 0.636 s |
| Geth | 0.954 s | 1.608 s | 0.868 s | 0.076 s |

Geth finished sooner in all eight pairs. C++ consumed less process CPU
in all eight. The write policies differ as described above. These
measurements include storage latency and do not isolate EVM throughput.
Use the portable Release build at `b08162f` with `-DBOGOTA=OFF -DNATIVE=OFF`
and the import driver with `--pairs 8 --jobs 3 --work-dir` pointing to
persistent storage. The build used the source changes from `b08162f`
on an archive with the embedded revision `fdb9dd69`.

### Importing the same blocks on RAM-backed storage

On January 1, 2027 the [RAM-backed import runs](geth-ram-import-a9e7d38.json)
used the C++ sources at `a9e7d38` and Geth `3c308e7c` on a shared Intel Xeon
Linux VM. All helpers used logical CPUs 20–22, three workers, fresh
databases on tmpfs and the same 600 Geth blocks with 612 transactions.
We rotated the four runs in each round to balance execution order and
excluded one warmup round. Each helper checked all canonical headers,
receipt counts, roots and historical state after reopening. The C++ runs
also matched the digest of all 16,961 ordered database rows.

| Helper | Elapsed, median ± sample SD | Median CPU | Median peak RSS | Median stored bytes |
| --- | ---: | ---: | ---: | ---: |
| C++ (`prior`) | 0.620 ± 0.017 s | 0.624 s | 73,468 KiB | 16,687,104 |
| Geth (`geth`) | 0.992 ± 0.031 s | 1.781 s | 156,016 KiB | 4,083,191 |
| Geth with 1,200 extra WAL barriers (`gethSync`) | 1.024 ± 0.025 s | 1.788 s | 165,986 KiB | 4,083,191 |
| C++ trial grouping three state writes (`triple`) | 0.621 ± 0.015 s | 0.625 s | 73,468 KiB | 16,687,104 |

The median paired Geth-to-C++ time ratio was **1.57×** (range 1.52–1.65×).
C++ finished earlier in all 12 pairs and used more storage. The state
write trial won only three pairs against the existing C++ implementation,
so we kept the original writer. Peak RSS covers the whole process, including
reopen checks. Stored bytes sum file lengths after close.

The helpers retain their own cache and write policies. Geth used the
hash-based archive configuration above and C++ used 2 KiB SQLite pages
with FULL synchronization. The host had insufficient spare disk for a
new persistent comparison. **These timings exclude physical disk latency**
and do not supersede the disk-backed results. To repeat the comparison
on Linux, use the three-worker import driver above with `--pairs 12`
and a fresh tmpfs work directory. Run the additional barrier variant
with `--sync-geth`.

### Header RLP encoding

The [header encoder](../src/block.cpp) appends fixed-width fields directly
to a reserved buffer, then fills in the list prefix. This follows the
buffer-based encoders in [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/types/block.rs#L244)
and [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/chain/src/header.rs#L127).
[Regression tests](../tests/core.cpp) compare the bytes to the previous
field-by-field encoding across six fork layouts, including the pre-slot
Amsterdam variant and a 65,536-byte extra-data field.

The [benchmark source and samples](header-encoding-a2f4f9b.json) compare
`a2f4f9b` with just the encoder changed. Each timed process encoded
200,000 Cancun headers with sequential block numbers on logical CPU 20.
After one warmup pair, the order alternated for 12 pairs. Median time
fell from 237.24 ms to 98.37 ms (sample SD 1.66 and 1.11 ms). The new
encoder won all 12 pairs with a median paired speedup of **2.41×**.

The same change had little effect on the 600-block RAM-backed import
above. The prior and updated medians were 0.5934 s and 0.5927 s (sample
SD 0.0063 and 0.0109 s). The update won 7 of 12 rotated rounds. Geth
took 0.9209 s (sample SD 0.0210 s) with its normal write policy. All
helpers reopened the same head and both C++ builds reproduced the same
16,961-row digest. This run measured neither disk latency nor mainnet
sync throughput.

### Building an Engine response once

The [fork choice comparison](engine-forkchoice-50acb7d.json) used the
600-block Geth fixture and two portable C++ builds with three workers,
one warmup pair and 16 alternating pairs. The candidate applied the
`src/node.cpp` response change to `50acb7d`. The baseline at `637f5f2`
has the same production sources as `50acb7d`. Both builds retained
SQLite FULL synchronization. The driver checked every accepted payload
and selection, then reopened the database and checked all 600 blocks.

Following [Ethrex’s fork choice handler](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/fork_choice.rs#L1049-L1075),
the candidate builds the response after resolving the status. This saves
a discarded SYNCING envelope for every resolved choice. The shared
payload status builder also moves the result values into the JSON object.

| Time for 600 blocks | Prior ms | Candidate ms | Paired prior / candidate | Candidate lower |
| --- | ---: | ---: | ---: | ---: |
| Fork choice CPU | 47.44 | 46.87 | 1.021× | 13/16 |
| Fork choice elapsed | 66.85 | 66.40 | 1.018× | 11/16 |
| Submission CPU | 229.11 | 229.72 | 1.003× | 10/16 |
| Total CPU | 280.94 | 280.66 | 1.004× | 11/16 |
| Total elapsed | 356.89 | 353.95 | 1.008× | 13/16 |

Each time column is the median for that executable. The ratio is the
median across pairs. Total CPU varied by execution order, with ratios
of 0.9995× and 1.0060×. The small improvement in fork choice leaves
most of the [persistent import gap](client-comparison.md#persistent-import-cpu-and-disk)
open.

### Encoding transaction and receipt lists

Writing typed envelopes directly into a pre-sized list reduced CPU time in
[ten paired imports](envelope-import-8519088.json) on the Linux persistent
disk. The baseline (`old118`) used the source at `8519088`. The candidate
(`new118`) changed the two encoders. Both used the portable build, three
workers on CPUs 8–10 and a fresh 4 KiB SQLite database with FULL WAL
synchronization. After one warmup pair, the order alternated each round.

| 600 blocks, 612 transactions | Baseline median | Candidate median | Candidate wins |
| --- | ---: | ---: | ---: |
| Payload submission CPU | 580.2 ms | 564.9 ms | 10/10 |
| Total CPU | 677.8 ms | 663.9 ms | 10/10 |
| Elapsed including close | 2.044 s | 2.030 s | 7/10 |

Median paired elapsed speedup was only 1.006×. The change leaves the
two durable commits per block intact. The [import helper](../tools/geth_import_bench.cpp)
reopened each database and checked all 600 blocks. All 22 imports passed
SQLite integrity checks and matched the ordered digest of all 16,961 rows
in the [layout experiment](sqlite-pages-172f9df.json). The summary arrays
give baseline and candidate medians in seconds, median paired speedup and
candidate wins, in that order.

A separate [epoch 306 replay](history-envelopes-8519088.json) compared
`8519088` and the encoding change at `6840fc0` on mainnet blocks
2,506,752–2,514,943. Each build finished first twice in four timed pairs.
The median paired ratio of 1.002× shows no clear advantage on this
pre-typed-transaction workload. All ten runs, including warmups, matched
the same 672,095 ordered database rows and the reopened archive audit
with 59,312 transactions and 8,743 proof-of-work seals.

### SQLite page size on persistent storage

[Thirty-six imports](sqlite-pages-172f9df.json) compared fresh SQLite
databases on the same GCP Linux disk. Each imported the 600-block Geth
chain using three workers on CPUs 8–10. After warming up each layout,
the [driver](../tools/sqlite_pages_bench.py) rotated the four layouts
through each position and repeated the rotations in reverse order.
Each row summarizes eight measured runs.

| Page size | Median elapsed | Median CPU | Database bytes | Paired speed vs 4 KiB |
| --- | ---: | ---: | ---: | ---: |
| 1 KiB | 1.840 s | 0.792 s | 17,386,496 | 1.116× |
| 2 KiB | 1.804 s | 0.716 s | 16,654,336 | 1.133× |
| 4 KiB | 2.046 s | 0.676 s | 16,273,408 | 1.000× |
| 8 KiB | 2.279 s | 0.668 s | 16,154,624 | 0.897× |

The 2 KiB layout finished sooner than 4 KiB in all eight rounds,
at the cost of more CPU and disk space. The experiment preserved FULL synchronization and
the existing checkpoint policy, so changing the page size also changed
the amount of data represented by the checkpoint page count.

The portable build used the sources at `172f9df` plus the Engine V2
body access-list check and the optional benchmark page-size argument.
After reopening, all 36 databases passed block and receipt checks,
SQLite integrity checks and a comparison of all 16,961 key-value rows
in key order. Setup and verification were outside the timer.

```sh
cmake --build build --target geth-import-bench
python3 tools/sqlite_pages_bench.py build/geth-import-bench --work-dir .
```

The [longer Cancun test](cancun-pages-95d7dc5.json) used 2,048
blocks, each with eight withdrawals and a signed contract call
emitting two logs. On the same Linux disk, CPUs 25–27 ran one warmup
pair and six measured pairs in alternating order. The checkpoint
threshold stayed at 4,096 pages. All 14 databases passed integrity
checks and had the same 56,089 ordered key-value rows.

| Page size | Median elapsed | Sample SD | Median CPU | Database bytes | Median output bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| 4 KiB | 6.845 s | 0.056 s | 2.194 s | 17,334,272 | 389,816,320 |
| 2 KiB | 6.321 s | 0.030 s | 2.252 s | 18,628,608 | 294,862,848 |

The 2 KiB layout won all six pairs, with a median paired speed of
1.078× and 24.4% fewer output bytes. It used 2.6% more CPU and 7.5%
more database space. The measurements cover short imports. Long-term
growth and random reads on a full mainnet database remain unmeasured.

Fresh ordinary node databases now select 2 KiB pages before entering
WAL mode. Existing databases retain their page size. The change leaves
the history and public devnet layouts alone. The default still uses
FULL synchronization and a 4,096-page checkpoint threshold at 2 KiB.
The timings above used explicitly selected sizes, before the change
to automatic selection.

### SQLite checkpoint frequency

Two [Linux experiments](sqlite-checkpoints-95d7dc5.json) at `95d7dc5`
separated the effects of page size and checkpoint frequency. Both
used fresh databases on the same persistent GCP disk, three workers on
CPUs 25–27, the 600-block Geth input and FULL synchronization. In each
experiment the three configurations ran once to warm up, then rotated
through all six orders twice. Compare each row to the 4 KiB, 4,096-page
baseline in its own experiment. The machine also ran other replays.

| Experiment | Page size | Checkpoint pages | Median elapsed ± sample SD | Median CPU | Median output bytes | Paired speed | Wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Page size | 4 KiB | 4,096 | 2.252 ± 0.176 s | 0.823 s | 121,356,288 | 1.000× | — |
| Page size | 2 KiB | 4,096 | 2.057 ± 0.093 s | 0.864 s | 93,974,528 | 1.118× | 12/12 |
| Page size | 2 KiB | 8,192 | 2.185 ± 0.131 s | 0.856 s | 90,759,168 | 1.048× | 10/12 |
| Frequency | 4 KiB | 4,096 | 2.134 ± 0.075 s | 0.779 s | 121,356,288 | 1.000× | — |
| Frequency | 4 KiB | 2,048 | 1.990 ± 0.045 s | 0.763 s | 123,908,096 | 1.081× | 12/12 |
| Frequency | 4 KiB | 1,024 | 2.037 ± 0.097 s | 0.785 s | 128,163,840 | 1.054× | 9/12 |

The only source change for each candidate helper was the page count
in `std::min(4096, (16 << 20) / page)` in `src/database.cpp`. The
benchmark argument set the page size. Elapsed and CPU times cover
payload submission, fork choice and close. Output bytes use Linux
`ru_oublock` times 512 for the entire child process. The raw results
also include the largest WAL size observed at 20 ms intervals and the
reopened database size. All 78 imports produced identical ordered
contents across 16,961 key-value rows and passed the integrity,
block and receipt checks.

At the same 16 MiB checkpoint budget, smaller pages reduced elapsed
time by less than the original comparison suggested. Keeping 4 KiB pages
and halving the checkpoint interval won all 12 pairs but increased
output bytes by 2.1%. These experiments compare C++ configurations
on one short chain. The 4,096-page checkpoint threshold remains unchanged.

The [2,048-block Cancun test](cancun-checkpoints-95d7dc5.json) used
the same pinned CPUs and disk. Each block contained eight withdrawals
and one signed contract call that emitted two logs. Both variants used
4 KiB pages. After one warmup pair the order alternated across six
pairs. Every database matched all 56,089 ordered key-value rows.

| Checkpoint pages | Median elapsed | Sample SD | Median CPU | Median output bytes |
| ---: | ---: | ---: | ---: | ---: |
| 4,096 | 7.151 s | 0.211 s | 2.253 s | 389,816,320 |
| 2,048 | 7.104 s | 0.331 s | 2.263 s | 413,487,104 |

The shorter interval won just two pairs. Its median paired speed
was 0.991× and output rose 6.1%. The two independent medians hide
that difference in the paired results.

In [31 paired trials](checkpoint-benchmark.json) on macOS arm64, an
ordinary writable node imported the same Geth chain with SQLite 3.54.0,
4 KiB pages and three workers. The baseline was [09e2b52](https://github.com/alt-research/eth-cpp/commit/09e2b52411f7ce724a89665153696664f799c502).
The second build changed the automatic checkpoint trigger from 1,000 to
4,096 pages. Both kept full synchronous writes. The trials alternated the
order and excluded one warmup pair in each series of 11 and 20.

| Median elapsed time | 1,000 pages | 4,096 pages |
| --- | ---: | ---: |
| Submission | 435 ms | 415 ms |
| Fork choice | 101 ms | 80 ms |
| Close | 4.94 ms | 7.15 ms |
| Total | 545 ms | 495 ms |

The 4,096-page setting finished sooner in 24 of 31 pairs. The first
11 were noisy, with wins in six. In a separate instrumented run,
combined submission and fork choice latency per block fell from 1.57
to 1.08 ms at p95 and rose from 6.49 to 6.73 ms at p99. Peak WAL size
rose from 11.4 to 17.0 MB. After forced exit at block 418, median
reopen time rose from 6.39 to 13.79 ms. All 11,705 rows matched.
Orbit and history imports retain their own checkpoint settings.

For a paired run, build the same helper in each checkout and put both
temporary databases on the same disk. The helper verifies the saved
chain after each import.

```sh
python3 tools/geth_import_bench.py build/geth-import-bench \
  --baseline ../baseline/build/geth-import-bench --pairs 11 --jobs 3
```

### Recovering senders during Engine import

For Engine blocks with at least 48 transactions and at least three workers,
the client decodes the envelopes once and compares every blob hash in order
before starting execution. Sender recovery then runs ahead of the EVM in
groups of eight. Each group must finish before its first transaction
executes. A mismatch still waits for the sender checks so an invalid
signature can be distinguished from an incorrect side input. See
[Ethrex's parallel recovery](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/blockchain/blockchain.rs#L5706-L5713)
and [Geth's block importer](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/blockchain.go#L1975-L1976).

On macOS arm64 the native C++ client at
[22ccbf9](https://github.com/alt-research/eth-cpp/commit/22ccbf96dde088aa02d651e896d8238d09c0622b)
and the same code with this change processed identical, parsed Engine
requests in fresh in-memory databases. After one warmup, the two processes
alternated first position every eight Orbit or 60 Geth blocks and between
pairs. The host was shared. The table gives medians of first submissions
through `Node::request`. Ratios are the median of paired elapsed times.

| Input | Workers | Pairs | Elapsed seconds before → after | CPU seconds before → after | Elapsed ratio | Wins |
| --- | ---: | ---: | --- | --- | ---: | ---: |
| Orbit 1–256 | 3 | 7 | 4.934 → 4.228 | 5.609 → 5.638 | 1.167× | 7 |
| Orbit 1–256 | 1 | 5 | 8.021 → 7.814 | 5.435 → 5.367 | 1.026× | 5 |
| Geth 1–600 | 3 | 9 | 0.407 → 0.420 | 0.382 → 0.396 | 0.981× | 4 |

On Orbit, 239 qualifying blocks carried 39,231 of the 39,245 transactions.
With three workers elapsed time fell 14.3% and process CPU was essentially
unchanged. Four repeated submissions per block took 0.207 and 0.210
seconds in aggregate. The single-worker path keeps its original barrier.
Only one Geth block qualified. These data show no reliable benefit for
small blocks, single-worker runs or retries. The comparison excludes
JSON parsing, network, persistent storage and the separate LEVM Bogota path.

The [blob integration test](../tests/blobs.py) submits a 55-transaction
block with short, incorrect, overlong and corrected hash lists. It compares
the resulting witness with one from a fresh single-worker node and checks
stateless execution against the original roots.

## Warm RPC latency against Geth

On a shared Apple M3 Pro, [C++ 94dccdfa](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5)
had lower median paired latency on 14 of 19 workloads. [Geth 3c308e7c](https://github.com/ethereum/go-ethereum/commit/3c308e7c515e72f6494fba4326a60fa1e440f7c5)
responded faster on proofs, storage reads, code, transactions by hash and
individual receipts. The [full results](geth-rpc.json) include the means
from every round. Small differences can reflect background load.

| Workload | C++ µs | Geth µs | Paired Geth / C++ | Rounds with lower C++ latency |
| --- | ---: | ---: | ---: | ---: |
| Logs, 600 blocks and 54 hits | 758.7 | 969.0 | 1.284 | 72/72 |
| Logs, 32 selective queries with 2 hits | 99.6 | 114.6 | 1.153 | 72/72 |
| Fee history, 64 blocks with rewards | 116.5 | 144.5 | 1.204 | 72/72 |
| Contract call reading block context | 101.7 | 103.8 | 1.030 | 65/72 |
| Transaction by hash | 100.9 | 90.5 | 0.904 | 11/72 |
| Transaction receipt | 107.5 | 101.4 | 0.947 | 10/72 |
| Storage read | 104.6 | 92.1 | 0.890 | 15/72 |
| Proof for four storage keys | 179.3 | 162.5 | 0.871 | 3/72 |

The [harness](../tools/geth_rpc_bench.py) initialized fresh databases
six times and loaded Geth's 600-block, 612-transaction synthetic chain
through the Engine API. Both clients accepted every payload and agreed
on the canonical hash and roots. Startup order was C++, Geth, Geth,
C++, C++, Geth. Geth used its default cache. C++ used two jobs and Geth
used `GOMAXPROCS=2`.

Each run warmed both clients and timed 12 rounds of 96 serial requests
per workload, alternating client order for each pair. All 131,328 timed
responses per client matched after JSON decoding. No timed connection
reopened. The timer covers the Python HTTP request through receipt of
the body on a persistent loopback connection. JSON encoding, decoding,
validation and chain setup are outside the timer. The latency columns
give independent medians of round means. The ratio column takes the
median after dividing paired round means. These samples describe warm
local latency on this chain. They do not measure concurrent throughput
or mainnet performance.

A separate contract gas estimate differed. C++ returned 15,125 and
Geth returned 15,285. Both allowances produced the same call result on
both clients. The harness reports that difference and excludes this
request from timing. The matched transfer estimate is included.

To repeat the six runs, use a portable Release build of the C++ revision
above with `-DBOGOTA=OFF -DNATIVE=OFF` and the pinned Geth checkout.
The recorded build used Go 1.27.4.

```sh
geth="$PWD/.cache/geth-rpc-bench"
(cd .cache/refs/go-ethereum && GOMAXPROCS=2 go build -mod=readonly -p 2 -o "$geth" ./cmd/geth)
for n in 1 2 3 4 5 6; do
    set --
    case "$n" in 2|3|6) set -- --geth-first ;; esac
    python3 tools/geth_rpc_bench.py build-portable/eth-cpp "$geth" "$@" > ".cache/rpc-$n.json"
done
```

### RPC retest at 07073b2

[07073b2](https://github.com/alt-research/eth-cpp/commit/07073b2763d8f513471346da5177202aac2692a9)
repeated the six starts above against the same Geth executable and its
default cache. C++ had lower median paired latency in **16 of 19**
workloads, with 14 ahead in each of the six starts. All 131,328 timed
calls per client matched on the 357 distinct inputs. The same separate
contract estimate differed by 160 gas. Both estimates still produced
the expected call result. No timed connection reopened.

| Workload | C++ µs | Geth µs | Median paired Geth / C++ | C++ lower |
| --- | ---: | ---: | ---: | ---: |
| Four-key proof | 126.5 | 170.3 | 1.316× | 72/72 |
| Storage read | 81.6 | 91.6 | 1.132× | 72/72 |
| Contract code | 82.1 | 91.4 | 1.126× | 71/72 |
| Logs over 600 blocks | 753.3 | 993.9 | 1.300× | 72/72 |
| Fee history with rewards | 116.5 | 155.1 | 1.200× | 72/72 |
| Full block by number | 110.0 | 112.9 | 0.996× | 35/72 |
| Transaction by hash | 101.1 | 90.7 | 0.895× | 15/72 |
| Transaction receipt | 107.6 | 106.6 | 0.945× | 29/72 |

The [round means](geth-rpc-07073b2.json) cover all 19 workloads. The
latency columns show medians taken separately. The paired column divides
within each round before taking the median, so the ordering can differ
for close results such as full blocks. Use the same commands and build
flags as above, with the new source revision.

The separate [three-way comparison](rpc-state.md) isolates the read
cache change. It reduced paired latency by 18.7% across 1,152 distinct
populated storage slots and by 28.9% on four-key proofs. The cache is
local to the database connection and holds at most 4,096 verified
objects with at most 2 MiB of byte buffers. A write invalidates reuse.
Pending state and execution witnesses keep their own reads.

### RPC retest at 53f8f62

The [combined build](https://github.com/alt-research/eth-cpp/commit/53f8f622415987c98bcf82faad9bb33f41c3b210)
had lower median paired latency than the same Geth binary on **19 of 19**
workloads. It led in every startup order on 18 workloads. The full-block
ratio ranged from 0.999 to 1.022 across the six starts. The [round
means](geth-rpc-53f8f62.json) include all 72 rounds per workload, with
131,328 timed replies per client covering the same 357 inputs. All matched
and no timed request reconnected. As in the earlier run, the separate
contract estimate returned 15,125 gas in C++ and 15,285 in Geth. Both
estimates executed successfully. That call stays outside the timing table.

For this fixture, both clients return the same 224 bytes at 15,125 gas
and report out of gas at 15,124. The straight-line program writes seven
words and costs 125 gas above Amsterdam's 15,000 intrinsic gas. The
[RPC specification](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/execute.yaml#L57-L61)
asks for a sufficient allowance. [Geth's search](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/gasestimator/gasestimator.go#L150-L184)
stops when its remaining bracket is narrower than
[1.5% of its upper bound](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L53-L55).
Here that bracket is 15,124 through 15,285. C++ verifies the measured
peak and the preceding allowance. [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/transaction.rs#L1211-L1239)
also tries the measured cost before bisection. The benchmark now checks
both sides of this fixture's gas boundary before timing.

| Warm lookup | C++ µs | Geth µs | Median paired Geth / C++ | C++ lower |
| --- | ---: | ---: | ---: | ---: |
| Transaction by hash | 84.7 | 90.5 | 1.082× | 72/72 |
| Transaction receipt | 85.4 | 100.6 | 1.197× | 72/72 |
| Full block by number | 107.5 | 108.9 | 1.015× | 52/72 |
| Four-key proof | 125.7 | 167.1 | 1.326× | 72/72 |
| Logs over 600 blocks | 755.2 | 972.3 | 1.288× | 72/72 |

The [isolated change](rpc-transactions.md) tests the Ethrex-inspired
JSON cache against the previous build and Geth. In a [second comparison
with all four changes](rpc-transactions-53f8f62.json), repeated transactions
and receipts took 15.40% and 19.88% less time than the previous C++ build
by paired medians. The distinct scans improved 0.52% and 0.21%, reversing
small losses in the isolated trial. Both runs used the same 770 requests
and matched the same digest. There is no clear benefit for first lookups.

Use the six-start commands above with revision `53f8f62`. For the
three-way run, follow the [transaction benchmark instructions](rpc-transactions.md#reproduce)
with the unmodified `53f8f62` release as the candidate. These results
measure serial requests over loopback HTTP with a fixed 600-block chain
that fits in memory.

## Transaction and receipt lookups

[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/blockchain_reader.go#L222-L277)
keeps receipts by block hash. The C++ RPC path keeps one body with up to
4,096 transactions and 4 MiB of transaction bytes. It can also retain up
to 4 MiB of encoded receipts, the sender index and the positions reached
while reading receipts. Each position records cumulative gas and log count
so a later lookup can skip the prefix. Every request still resolves the
transaction's current canonical block. A reorg can move a signed transaction
to another block or detach it altogether.

To check all three by-hash methods, generate the 128 signed calls from the
[paired runs](#reproduce-the-paired-runs) and run the following command.
Each sweep checks every reply against a full block, full receipt list or
signed input. The order rotates between forward, reverse and a permutation.

```sh
python3 tools/rpc_bench.py "$current" "$previous" .cache/calls.json --sweep --rounds 16 --repeat 9
```

On a shared arm64 Mac with concurrent builds, median paired receipt
throughput rose 17% on the standalone build and 36% on the LEVM build.
The candidate won 11 of 16 pairs and 10 of 16 respectively. Transaction
and raw transaction timing moved in opposite directions between builds.
These loopback HTTP results include JSON processing and scheduling noise.
The [Geth test chain](../tools/geth_chain.py) also checks all 612 transaction
and receipt lookups after separate RLP and Engine imports on both builds,
including a block whose receipts exceed the cache limit.

The [Linux x86-64 run](rpc-lookup-linux.json) compared
[c7346f3](https://github.com/alt-research/eth-cpp/commit/c7346f371dac7c7a902e36f223b875d5b698229b)
with [aa74f40](https://github.com/alt-research/eth-cpp/commit/aa74f40536dd8e7bd844550de7630da30f1125d9).
Both clients and the driver ran on logical CPUs 4–7. Each cell shows the
median paired change in requests per second and the number of faster rounds
out of 16. Each round covered nine sweeps of 128 signed transactions per
method and build. Both builds agreed on the head and every reply.

| Lookup by hash | Native | LEVM |
| --- | ---: | ---: |
| Receipt | +18.0% (14/16) | +23.9% (15/16) |
| Transaction | +15.9% (13/16) | +13.0% (16/16) |
| Signed bytes | +14.6% (11/16) | +15.7% (12/16) |

These runs measure repeated lookups within a single block. They include
all intervening changes and provide no estimate for random archive reads
or the throughput of a different client.

## Fee history on Orbit

At Orbit block 10,303 the last 128 blocks contained 38,137 transactions.
Eight blocks exceeded the old 512-transaction cache limit. Each of those
eight had just one effective tip. Grouping equal tips by cumulative receipt
gas let the client retain all eight within the same 512-entry limit per block.

The [paired samples](orbit-fee-history.json) use the fee history code from
[253a311](https://github.com/alt-research/eth-cpp/commit/253a311da9dd7ea0ba058414bc4a63a3543bb74c)
as the baseline. Both builds used the same 4c97c25 archive and updated
node header. Only `src/fees.cpp` differed. Its candidate SHA-256 was
`039f980bf724d51f86e321cdcfcd18da8e348049297af2e57b99b1d74149c61e`.

| `eth_feeHistory`, 128 blocks | Native, ms | LEVM, ms | Faster rounds per backend |
| --- | ---: | ---: | ---: |
| Cold reward cache | 101.12 → 98.74 | 94.44 → 108.60 | 3/7 |
| Repeat the same query | 11.43 → 1.69 | 10.18 → 1.93 | 7/7 |
| Change all seven percentiles | 10.19 → 2.36 | 10.42 → 1.75 | 7/7 |
| Move the range back one block | 11.10 → 2.42 | 9.99 → 2.04 | 7/7 |

Each cell gives the median of seven round means, baseline → candidate.
The first reward read followed header-only scans in a fresh process.
Other rows average five calls per round. The shared arm64 Mac could retain
OS pages between rounds. Timings include loopback HTTP and JSON processing.
Only the warm queries show a consistent gain. All 210 paired responses per
backend matched, including 150,528 rewards recomputed from 116,414 receipts.

<details>
<summary>Replay the paired queries on macOS</summary>

Set `ORBIT` to an [Orbit sync directory](orbit.md#run-the-client) with
`genesis.json` and the hash-named `blocks` cache through the recorded head.
Set `BASELINE` and `CANDIDATE` to matching executables for one backend.
Export `ETHCPP_NATIVE_BOGOTA=1` for native and leave it unset for LEVM.
This command rebuilds the snapshot offline before timing, checks the head
and each response pair, then prints median milliseconds and faster rounds.
The separate receipt calculation was part of the recorded run.

```sh
PYTHONPATH=tests nice -n 17 python3 - "$ORBIT" "$BASELINE" "$CANDIDATE" <<'PY'
import json, statistics, subprocess, sys, tempfile, time
from contextlib import ExitStack
from pathlib import Path
from engine import start

src, *bins = map(Path, sys.argv[1:])
run = json.loads(Path("docs/orbit-fee-history.json").read_text())
genesis = src / "genesis.json"
head = run["head"]
times = {label: [[], []] for label, _, _ in run["schedule"]}
with tempfile.TemporaryDirectory() as tmp:
    dirs = [Path(tmp) / str(i) for i in range(2)]
    for d in dirs:
        d.mkdir()
    db = dirs[0] / "chain.sqlite"
    subprocess.run([bins[0].resolve(), "sync", "--genesis", genesis, "--cache", src / "blocks",
                    "--db", db, "--height", str(int(head["number"], 16)), "--hash", head["hash"],
                    "--jobs", "6"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["cp", "-c", db, dirs[1]], check=True)
    for r in range(run["rounds"]):
        with ExitStack() as stack:
            nodes = {}
            for i in ((0, 1) if r % 2 else (1, 0)):
                node = start(dirs[i], bins[i].resolve(), json.loads(genesis.read_text()), ("--orbit",))
                nodes[i] = stack.enter_context(node)
            assert all(rpc("eth_capabilities")["head"] == head for rpc in nodes.values())
            for label, count, params in run["schedule"]:
                elapsed = [0, 0]
                for j in range(count):
                    replies = []
                    for i in ((1, 0) if (r + j) % 2 else (0, 1)):
                        t = time.perf_counter_ns()
                        result = nodes[i](run["method"], *params)
                        elapsed[i] += time.perf_counter_ns() - t
                        replies.append(result)
                    assert replies[0] == replies[1]
                for i in range(2):
                    times[label][i].append(elapsed[i] / count / 1e6)
for label, (old, new) in times.items():
    print(label, statistics.median(old), statistics.median(new), sum(b < a for a, b in zip(old, new)))
PY
```

</details>

## Computing block size

The client counts the encoded transaction and withdrawal fields and their
RLP prefixes directly. The [core tests](../tests/core.cpp) compare the count
with serialization across length boundaries and check acceptance at
8,388,607 and 8,388,608 bytes and rejection at 8,388,609. A separate check
matched the actual encodings of all 600 Geth and 256 Orbit blocks.

For 256 consecutive `eth_getBlockByHash(hash, false)` calls on the
39,245-transaction [Orbit prefix](#first-submissions), median process CPU
time fell from 35.70 to 31.35 ms on arm64 macOS. The candidate won 15 of
16 paired passes. The in-memory measurement includes response construction
and checks each block hash, size and transaction count. It excludes JSON
transport. Results for the smaller Geth blocks and ordinary new Engine
submissions were within host noise.

On 18 near-limit EIP-7934 sync fixtures from v21, a single worker used
3.48 seconds of CPU before and 3.31 seconds after the change by medians.
All 18 cases passed in each of eight alternating pairs, with a median
paired throughput gain of 2.58%.
