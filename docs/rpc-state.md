# State RPC latency on the Geth test chain

Reusing verified trie nodes reduced the median paired latency of four-key
proofs by 28.9% and reads of 1,152 distinct populated slots by 18.7%. On
all eight affected workloads the candidate beat the baseline in 72 of
72 rounds. Transaction lookup by hash remained slower than Geth.

| Request | Baseline µs | Candidate µs | Geth µs | Candidate faster than Geth |
| --- | ---: | ---: | ---: | ---: |
| Storage, distinct slots | 106.8 | 86.5 | 93.4 | 71/72 |
| Storage, repeated slots | 106.0 | 80.1 | 92.0 | 72/72 |
| Proof, one slot | 121.2 | 97.7 | 115.0 | 72/72 |
| Proof, four slots | 178.1 | 126.9 | 163.2 | 71/72 |
| Proof, 16 slots | 390.8 | 227.8 | 296.5 | 72/72 |
| Balance | 91.2 | 78.8 | 91.3 | 72/72 |
| Account nonce | 90.6 | 78.4 | 90.6 | 72/72 |
| Code | 95.5 | 80.0 | 92.0 | 72/72 |
| Block by number, transaction hashes | 100.7 | 101.3 | 105.1 | 72/72 |
| Transaction by hash | 102.5 | 102.4 | 90.8 | 8/72 |

The C++ baseline was `c385e8efc91bac48fd09a05b8aba98a321055f9d`.
The candidate used that same source with only the RPC read cache change
in `8bde1442ccb8362047f9a383700ca2147d69badf`. The measured diff had SHA-256
`36ce50d4f57bd5cb43988870a61a76974f5cd1554f31e5e4158e69b2b76ea7a9`.
Both binaries report the baseline revision. The [samples](rpc-state.json)
include separate executable digests, with `base` for the baseline and
`fix` for the candidate.

The [driver](../tools/geth_state_bench.py) started fresh nodes in all six
orders on a shared Apple M3 Pro. Each accepted the same 600 blocks and 612
transactions through the Engine API. Each run began with the distinct
storage sweep, checking values against Geth's fixture. Other workloads
warmed all variants before timing. Each of 12 rounds per start used 96
serial HTTP requests per workload and client. Request order cycled through
the six permutations. All 69,120 timed responses per client matched across
1,377 distinct requests. The last two rows exercise unaffected paths.

Times are medians of round means from sending a pre-encoded request to
receiving the response body over a persistent loopback connection.
Decoding and validation ran outside the timer. Percentage reductions
are medians of paired changes within each round. C++ used two jobs and
Geth used two Go processors and its default cache. The synthetic state
fits in memory and stays fixed during timing. Frequent writes invalidate
cached nodes. These measurements do not predict throughput under writes,
concurrency or mainnet state sizes.

## Reproduce

Run from the repository root with the pinned Geth checkout. The recorded
Geth build used Go 1.27.4.

```sh
set -eu
base=c385e8efc91bac48fd09a05b8aba98a321055f9d
change=8bde1442ccb8362047f9a383700ca2147d69badf
tmp=$(mktemp -d)
for name in base fix; do
    mkdir "$tmp/$name"
    git archive "$base" | tar -x -C "$tmp/$name"
done
git diff "$change^" "$change" | (cd "$tmp/fix" && git apply --no-index -)
for name in base fix; do
    cmake -S "$tmp/$name" -B "$tmp/build-$name" -DCMAKE_BUILD_TYPE=Release \
        -DBOGOTA=OFF -DNATIVE=OFF -DETHCPP_ARCHIVE_REVISION=c385e8ef
    cmake --build "$tmp/build-$name" --target eth-cpp -j2
done
(cd .cache/refs/go-ethereum && GOMAXPROCS=2 go build -mod=readonly -p 2 -o "$tmp/geth" ./cmd/geth)
python3 tools/geth_state_bench.py "$tmp/build-base/eth-cpp" "$tmp/build-fix/eth-cpp" "$tmp/geth"
```
