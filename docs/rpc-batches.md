# Mixed JSON-RPC batches against Geth

With Geth’s default cache, C++ processed this mixed workload at **1.18–1.21× Geth’s rate** for batches of 4–32 calls. Both clients processed about 2.44× as many calls per unit of HTTP time at width 32 as they did with individual requests. The tradeoff is longer waits for a complete response. For C++ the median round mean per POST rose from 0.142 ms for individual requests to 1.85 ms at width 32.

## Default cache

| Calls per POST | C++ µs/call | Geth µs/call | Paired C++/Geth rate | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| 1 | 142.28 | 171.25 | 1.214× | 20/20 |
| 4 | 77.81 | 93.48 | 1.190× | 20/20 |
| 8 | 67.40 | 79.97 | 1.181× | 20/20 |
| 16 | 60.80 | 71.24 | 1.182× | 20/20 |
| 32 | 57.82 | 69.67 | 1.207× | 20/20 |

The [round totals](rpc-batches.json) cover two fresh starts in opposite launch orders, each with ten paired rounds. At every width each client returned 12,160 checked results. This gives 60,800 calls in 17,860 timed HTTP POSTs per client, including 48,640 calls in batches. All 20 paired totals favored C++ at every width. These totals do not rank individual methods in the mix.

Times are medians of the round totals divided by the 608 logical calls in a round at that width. The rate ratio is the median of Geth time divided by C++ time for each pair. The comparison to individual requests uses the same calculation within each client and round. The numbers cover HTTP time only. They exclude the driver’s parsing, validation, connection setup and gaps between POSTs.

## Cache sensitivity

We also ran both launch orders with Geth’s cache restricted to 64 MB. The [restricted-cache totals](rpc-batches-64.json) use the same binaries, workload and output digests. The much larger ratios below apply only to this constrained configuration.

| Calls per POST | C++ µs/call | Geth µs/call | Paired C++/Geth rate | C++ wins |
| --- | ---: | ---: | ---: | ---: |
| 1 | 182.01 | 563.71 | 3.127× | 20/20 |
| 4 | 88.41 | 460.27 | 5.197× | 20/20 |
| 8 | 70.98 | 442.14 | 6.219× | 20/20 |
| 16 | 62.04 | 428.34 | 6.888× | 20/20 |
| 32 | 57.60 | 423.90 | 7.371× | 20/20 |

The pinned [Geth flag](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/utils/flags.go#L485-L513) defaults to 4096 MB. Using the same Geth binary, network ID and sync mode, `dumpconfig` confirmed database, clean trie, dirty trie and snapshot cache settings of 2048, 614, 1024 and 409 MB when the flag was omitted. With `--cache 64` these were 32, 9, 16 and 6 MB. The log cache stayed at 32 blocks. These settings describe configured budgets. We did not measure resident memory. The limited session ran first and the default session second, so differences between sessions also include host variability.

## What ran

Each pair of fresh nodes imported the pinned Geth devp2p fixture through the Engine API. Both clients had to accept all 600 blocks and match the final head, state, transaction and receipt roots. Fork choice advanced every 64 blocks and again at the head. During measurement the driver submitted only read requests and both nodes ran without peers.

The [driver](../tools/geth_batch_bench.py) reused the [serial benchmark](../tools/geth_rpc_bench.py) queries. It compared every distinct request first. The only exclusion was the contract call’s `eth_estimateGas` result. C++ returned 15,125 gas and Geth returned 15,285. Both clients executed the call at both quotes and rejected 15,124 gas. The transfer estimate remained in the mix.

Each round used the same ordered sequence of 608 calls for every width. The 19 workloads contributed 32 calls each. Requests cycled through variants across rounds, covering 357 distinct requests. The mix includes chain ID and height, balances, nonces, code, storage, four-key proofs, blocks with hashes or full transactions, transaction and receipt lookups, block receipts, range and selective logs, fee history, two contract calls, a transfer gas estimate and access-list creation. Width 1 sent ordinary individual requests. Width 32 is the [C++ batch limit](../src/rpc_input.hpp).

Within each round the driver alternated which client went first on every pair of POSTs. The first client alternated across rounds and the order of widths rotated. Both clients received identical pre-encoded requests. The result digest across the 357 requests matches the earlier [single-method comparison](geth-rpc-fa2f34a.json). Each connection was primed with a checked chain ID request before timing and refreshed after 64 POSTs. The driver rejects any timed reconnect. None occurred in the completed runs. The timer included transmission and receiving the entire uncompressed response over loopback HTTP. Parsing and validation ran outside the timer.

Every result had to match the serial reference by integer ID, even if a server reordered replies. JSON numbers such as `0` and `0.0` compare by value. Boolean values and string quantities remain distinct, and arrays keep their order. The [offline tests](../tools/test_geth_batch.py) also check shuffled responses, duplicate, missing and unexpected IDs, wrong types, errors and mismatched results. Only one POST was in flight at a time. This fixed synthetic state fits in memory. The timings give no estimate of concurrent or live mainnet performance.

Two preliminary attempts produced no complete rounds. The first stopped on an idle connection after import. The second compared JSON spellings and stopped on fee history. The completed sessions used fresh stores, closed idle sockets before validation and compared numeric values. Only the command-line parser changed between them to allow omission of the cache flag. The timing and validation code stayed identical.

## Versions and reproduction

C++ used the source committed as `72489d6` built with AppleClang 21 in Release mode and sccache. The binary reports the parent `40885db1` because the peer changes were still uncommitted at build time. The measured source and test diff matches `git diff --binary 40885db 72489d6 -- src tests`. Geth used Go 1.27.4 at the revision in [references.lock](../references.lock). C++ used two jobs and Geth used two Go processors. Tests ran on a shared Apple M3 Pro under macOS 27.2.1 without CPU affinity.

From the repository root, with the pinned checkout and cached dependencies, run the current driver against that source.

```sh
set -eu
out=$(mktemp -d)
mkdir "$out/src"
git archive 72489d6 | tar -xf - -C "$out/src"
cmake -S "$out/src" -B "$out/build" -DCMAKE_BUILD_TYPE=Release \
    -DNATIVE=OFF -DBOGOTA=OFF -DETHCPP_SCCACHE=ON -DETHCPP_ARCHIVE_REVISION=40885db1
cmake --build "$out/build" --target eth-cpp -j2
(cd .cache/refs/go-ethereum && GOMAXPROCS=2 go build -mod=readonly -p 2 -o "$out/geth" ./cmd/geth)
python3 -B tools/test_geth_batch.py
python3 -B tools/geth_batch_bench.py "$out/build/eth-cpp" "$out/geth" \
    --starts 2 --rounds 10 --geth-cache 64 > "$out/limited.json"
python3 -B tools/geth_batch_bench.py "$out/build/eth-cpp" "$out/geth" \
    --starts 2 --rounds 10 > "$out/default.json"
```
