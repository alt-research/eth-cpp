# Execution client performance by workload

**C++ led all 24 stateless replay pairs against Ethrex, eth-rattle and
Geth. Geth finished all 16 persistent imports first.** The fastest client
depends on the work being timed. These runs cover specific revisions and
inputs. There is no measured winner for sustained mainnet sync.

Read each row separately. A speed ratio above 1 means C++ was faster.
It is the median of the reference time divided by C++ time in each pair.
The side-by-side values are independent medians. Different hardware,
storage policies and workload weights make a single overall score misleading.
See the [pinned sources](../references.lock) and [feature coverage](coverage.md).

## Stateless execution

Each pass replayed 115 mainnet witnesses from blocks 26,687,151–26,687,265
covering 3,345,712,583 gas. Every pass matched height, block hash and gas.
The shared Linux VM assigned the same CPUs to each side in turn. The
four-CPU runs used four processes per client on independent inputs.
[Raw samples](replay-fa2f34a.json) and [setup](performance.md#replay-with-equal-cpu-counts-at-fa2f34a)
cover C++ at `fa2f34a`. Peer download, state reconstruction and writes
are outside these times.

| Client | 1 CPU, C++ / reference Mgas/s | Paired speed | 4 CPUs, C++ / reference Mgas/s | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ethrex | 178.79 / 126.31 | 1.423× | 694.51 / 476.45 | 1.468× | 8/8 |
| eth-rattle | 175.03 / 136.77 | 1.305× | 690.31 / 528.16 | 1.327× | 8/8 |
| Geth | 171.39 / 57.83 | 3.008× | 704.60 / 198.05 | 3.558× | 8/8 |

## Engine API and block building

The [authenticated HTTP run](geth-engine.md) used the pinned Geth
600-block fixture on an Apple M3 Pro, two workers, fresh databases
and C++ at `a824b7a`. All imported blocks were VALID. Both clients
accepted each other's 64 proposals per round, each with eight withdrawals
and an empty pool. The timers exclude startup, close and the cross-checks.

| Time per operation | C++ µs | Geth µs | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| Submit payload | 565.28 | 2,508.09 | 4.343× | 12/12 |
| Select head | 204.59 | 534.03 | 2.582× | 12/12 |
| Import, both calls | 768.90 | 3,056.50 | 3.895× | 12/12 |
| Start build | 289.20 | 345.32 | 1.197× | 12/12 |
| Fetch payload | 102.35 | 157.48 | 1.534× | 12/12 |
| Proposal, both calls | 391.78 | 502.80 | 1.285× | 12/12 |

A [separate 12-pair sample](geth-engine-usage-a824b7a.json) recorded
median server peak RSS of 76.00 MiB for C++ and 235.23 MiB for Geth
with a 64 MiB Geth cache. This was a short run. Geth cleaned up on
SIGTERM, C++ terminated directly and Geth's separate initialization
process was excluded. That prevents a fair lifetime CPU comparison.

## Persistent import, CPU and disk

The [in-process run](geth-network-import-fa2f34a.json) at `fa2f34a` used
the same chain with 612 transactions, three workers and fork choice at
each height. It timed submission, selection and database close with
startup and reopen checks outside the interval. C++ parsed Engine JSON
and used SQLite FULL. The Geth adapter used typed core methods and
periodic Pebble WAL sync. These differences explain why the HTTP results
cannot establish which storage implementation is faster.

| Work for all 600 blocks | C++ ms | Geth ms | Lower time |
| --- | ---: | ---: | --- |
| Submission, elapsed | 272.02 | 231.97 | Geth |
| Fork choice, elapsed | 63.92 | 12.47 | Geth |
| Total elapsed including close | 344.49 | 248.20 | Geth 16/16 |
| Submission, process CPU | 233.72 | 344.91 | C++ |
| Fork choice, process CPU | 48.16 | 18.61 | Geth |
| Total process CPU including close | 285.73 | 365.51 | C++ 16/16 |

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

## Peer serving

The [interleaved test](peer-accounts-950e30d.json) used C++ at
`950e30d` and Geth, the same 600-block fixture and one outstanding
loopback request. We alternated providers, rotated the first workload
and checked 2,184 replies per client. Rates below are items per second,
except for the mixed row which uses decoded MiB/s. This measures warm
serving on a fixed head. [Test details and earlier runs](peer-storage.md)
include the previous build, each pair and the limits on cache reuse.
C++ won 13 mixed pairs. The mixed middle half spans 0.960–1.142×.
The independent rates favor C++, while the paired median is 0.996×.

| Service | C++ | Geth | Paired speed | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| ETH headers | 194,979 | 261,815 | 0.741× | 0/28 |
| ETH bodies | 266,134 | 446,368 | 0.609× | 0/28 |
| Snap block access lists | 158,842 | 172,423 | 0.906× | 1/28 |
| Snap bytecodes | 103,713 | 144,487 | 0.717× | 0/28 |
| Snap storage slots | 972,195 | 636,071 | 1.545× | 28/28 |
| Snap accounts | 97,177 | 60,562 | 1.631× | 28/28 |
| ETH receipts | 25,216 | 23,503 | 1.073× | 18/28 |
| Mixed MiB/s | 293.20 | 274.15 | 0.996× | 13/28 |

## HTTP JSON-RPC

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

## What remains unranked

| Area | Evidence so far | Measurement still needed |
| --- | --- | --- |
| Full sync, Snap and recovery | [Hive](hive.md#peer-sync) reached height 3,000 in all 11 full and nine Snap-mode pairings involving C++. Seven of nine transferred snapshots. The [Geth historical access list gap](geth-snap.md#diagnosing-historical-bal-gaps) remains reproducible on some runs. | Equivalent peer sets, initial state, checkpoints, verified live head, recovery and reorgs |
| Mainnet history and devnets | [Mainnet archive work](era1.md), [peer imports](mainnet-sync.md) and [Orbit](orbit.md) include audit checks. | Sustained execution to mainnet head and matching state retention |
| State and storage | [Larger writer cache](benchmark-history.md#writer-page-cache) saved time in C++ and raised RSS. | Peak RSS, disk writes, IOPS, growth, pruning, compaction and cold restart on comparable archives |
| RPC and tracing | [Local traces](performance.md#bogota-frame-tracing), [upstream vectors](upstream-vectors.md) and [RPC checks](conformance.md) validate selected paths. | Concurrent load, cold historical queries, batch, WebSockets and trace throughput with matched outputs |
| Transactions, blobs and proposals | [Pool limits](txpool.md), [frame transactions](frames.md) and [Engine results](geth-engine.md) have different test scopes. | Loaded builders, pool churn, gossip, blob throughput, proposal value and missed deadlines |
| Wider client set | [Hive interoperability](hive.md) includes Besu, Nethermind and Reth. Reth was full sync only. | No matched speed measurements here for those clients, Erigon or other unlisted clients. Ethrex and eth-rattle only have matched replay timings here. |

[Compiler cache measurements](development.md#cache-unchanged-compilations)
describe developer builds. They carry no weight in client performance results.
