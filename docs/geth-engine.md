# Engine API latency on Geth's 600-block devp2p fixture

Each imported block required two authenticated Engine calls. Together
they took 769 μs in C++ and 3,056 μs in Geth. We measured elapsed
request time over localhost HTTP with each client's normal storage
policy. The [in-process comparison](performance.md#combined-retest-at-fa2f34a)
found lower total disk import time in Geth. Those two tests differ in
interface, configuration and timing boundaries.

| Engine activity | C++ μs | Geth μs | Paired Geth / C++ | Lower C++ time |
| --- | ---: | ---: | ---: | ---: |
| Submit newPayload | 565.28 | 2,508.09 | 4.34× | 12/12 |
| Select head with forkchoiceUpdated | 204.59 | 534.03 | 2.58× | 12/12 |
| Both calls per imported block | 768.90 | 3,056.50 | 3.89× | 12/12 |
| Start build with forkchoiceUpdatedV4 | 289.20 | 345.32 | 1.20× | 12/12 |
| Fetch getPayloadV6 | 102.35 | 157.48 | 1.53× | 12/12 |
| Both calls per proposal | 391.78 | 502.80 | 1.28× | 12/12 |

Each column gives the median of 12 round means or of 12 paired ratios.
The [raw results](geth-engine-a824b7a.json) include the executable hashes,
per-round averages and digests of all proposal envelopes. One warmup pair
was discarded. Processes ran one at a time, alternating order each round.
Each had a new database. Timers start with an encoded HTTP request and
an available JWT and stop after reading all response bytes. The harness
decodes and verifies each reply outside the timer. It excludes startup,
close and validation calls. Proposal scheduling can shift work between
calls, so the combined proposal time is useful for comparing builders.

The [runner](../tools/geth_engine_bench.py) submits the pinned fixture's
600 blocks with 612 transactions in order. It calls newPayloadV2 for
5 blocks, V3 for 6, V4 for 24 and V5 for 565. Every block advances
head, safe and finalized to the same hash. Each reply must be VALID
with the correct latest valid hash. The three final labels must match
the fixture's height, hash and state, transaction and receipt roots.

Each client then builds 64 distinct Amsterdam children of block 600 with
eight withdrawals each and no pool transactions. The clients agree on
every envelope field except extraData and blockHash. Geth includes 26
bytes of [miner metadata](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/backend.go#L386-L402)
and C++ leaves extraData empty. The runner checks that each client repeats
its entire warmup envelope set, including these fields. Both clients must
also accept both sets unchanged via newPayloadV5 in every measured round.
This workload does not measure a loaded builder, live consensus traffic,
restart durability or mainnet sync speed.

## Reproduction

We used an Apple M3 Pro, [C++ a824b7a](https://github.com/alt-research/eth-cpp/commit/a824b7a090d24898c26a3835e3d22155ef454428)
in Release mode with `-DNATIVE=OFF -DBOGOTA=OFF`, and Geth at the
revision in `references.lock` built with Go 1.27.4. The runner sets
`--jobs 2` for C++ and `GOMAXPROCS=2` for Geth. It reads the public
fixtures from a local Geth checkout at the pinned commit.

```sh
python3 tools/geth_engine_bench.py --cpp build-portable/eth-cpp \
  --geth /path/to/geth --source .cache/refs/go-ethereum \
  --geth-cache 64 --proposals 64 --rounds 12 > results.json
```

## Server process measurements

A separate [12-pair run](geth-engine-usage-a824b7a.json) used the same
binaries, commands, fixture and checks. We added `--process-usage` to
the command above. The executable and proposal envelope digests matched
the latency run. After each server exited, macOS `wait4` returned the
user and system CPU time and peak resident set size (RSS) for its PID.
The values below are medians across the 12 measured processes per client.

| Server process | C++ | Geth |
| --- | ---: | ---: |
| User CPU seconds | 0.186 | 4.047 |
| System CPU seconds | 0.220 | 0.125 |
| Total CPU seconds | 0.405 | 4.175 |
| Peak RSS in MiB | 76.00 | 235.23 |
| Exit status in all 12 runs | Terminated by SIGTERM | 0 |

**The shutdown work differed.** The launcher sent SIGTERM to both
servers. Geth handled the signal and completed its shutdown. SIGTERM
ended the C++ process directly. Geth's totals therefore include graceful
cleanup with no equivalent C++ cleanup. The two CPU totals cannot
establish a ranking of execution efficiency. Peak RSS is the maximum
resident size during this short run with Geth's 64 MiB cache setting.
It does not predict memory use during sustained operation.

The accounting window spans server startup through exit, including
background work, API checks, the 1,328 timed requests and 128 additional
proposal validations per process. Those validations replayed each
client's 64 proposals on both servers outside the request timers. The
Python driver and the separate `geth init` process are excluded. C++
initializes its database inside the measured server. The runner keeps
the 15-second shutdown deadline and discards a run on timeout.

## Repeating the run with graceful shutdown

The [repeat at `5533284`](geth-engine-usage-5533284.json) used the same
options, including `--process-usage`, the same Geth executable and a
fresh C++ build. The two clients reproduced their respective earlier
proposal digests. **All 24 measured server processes exited with status
zero after SIGTERM.** C++ now drains the HTTP listeners, joins background
workers and closes the database. Both clients performed cleanup inside
the accounting window.

| Median per server process | C++ | Geth |
| --- | ---: | ---: |
| User CPU seconds | 0.183 | 3.509 |
| System CPU seconds | 0.233 | 0.117 |
| Total CPU seconds | 0.416 | 3.621 |
| Peak RSS in MiB | 76.05 | 229.62 |

The [operation timings](client-comparison.md#engine-api-and-block-building)
show a 3.219× paired advantage for the two import calls together and
1.099× for the two proposal calls together. Starting the build alone
favored C++ in seven of 12 rounds. These numbers include local HTTP
and JWT handling. They cover one short, low-occupancy fixture. Startup,
background work and cleanup affect the process results. Geth still runs
its separate initialization outside the measurement, which precludes a
like-for-like CPU comparison.

A [separate comparison of two C++ builds](get-payload.md) isolates
retrieving an already frozen proposal over authenticated HTTP with zero
or one signed blob. It includes no Geth latency measurement.
