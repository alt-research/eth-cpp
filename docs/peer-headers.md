# Serving ETH headers from the canonical chain

## Reusing verified heights on Linux

The exclusive SQLite writer records the connection's change count when it
matches a header to its canonical height. It can reuse that match until
the next write or cache eviction. Each request reads the tip. Read-only
handles, open transactions, fixture bases and history overlays bypass the
optimization. Regression tests cover a height deletion, rollback and reorgs.

| Warm query | Median throughput relative to 785aeb4 | Faster pairs |
| --- | ---: | ---: |
| Forward | 10.97× | 12 / 12 |
| Reverse | 11.62× | 12 / 12 |
| Sparse forward | 9.85× | 12 / 12 |
| Sparse reverse | 11.32× | 12 / 12 |

The [Linux measurements](peer-header-revision-785aeb4.json) compare two
portable Release binaries on one pinned CPU. Both ran the same driver on
the 600-block Geth fixture. Only the production column of each binary
entered the comparison. Each pair alternated process order. For each
process the median of four ten-pass samples supplied the time for that
pair. Every reply matched the fixture byte for byte. The timer excludes
networking and measures an unchanged chain with warm caches.

## Earlier header encoding comparison

Reading the canonical tip once per request and borrowing checked headers reduced the median time for 600 contiguous headers from **1.228 to 0.975 ms**. On a warm Apple M3 Pro, [the updated code](https://github.com/alt-research/eth-cpp/commit/2175a39bf1639220bfc8a18c140fbc6fad2670b2) was faster in all 28 pairs for each of four in-process workloads.

| Query pattern | Before headers/s | After headers/s | Paired ratio | Middle 50% |
| --- | ---: | ---: | ---: | ---: |
| Contiguous forward | 488,558 | 615,419 | 1.257× | 1.255–1.262× |
| Contiguous reverse | 492,798 | 618,516 | 1.256× | 1.252–1.260× |
| Sparse forward | 478,080 | 595,236 | 1.244× | 1.241–1.248× |
| Sparse reverse | 478,892 | 595,997 | 1.247× | 1.237–1.257× |

The [driver](../tools/peer_headers_bench.cpp) includes the exact `header_segment` function from [dc2ac00](https://github.com/alt-research/eth-cpp/commit/dc2ac00c148de1120b3f950881db06d97eb03255) and calls the new `Database::peer_headers` in the same executable. Both share the updated execution library. The node lock pins fork choice during a live query. Each height still resolves through the canonical index and a new request reads the tip again.

## Method and scope

The driver verified parent links, heights and RLP round trips for [Geth's 600-block fixture](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata). It populated one private SQLite memory database per method, selected the tip and checked every canonical mapping. Untimed cases covered a missing hash, zero count, tip and genesis boundaries, maximum skip, a 512-header reverse walk, a retained side branch, and a rewind followed by restoring the head.

Each pass fetched five batches of 120 headers by precomputed starting hash. Contiguous passes visited heights 1 through 600 or the reverse. Sparse passes used a skip of four and five interleaved origins to cover the same heights in each direction. Every batch was compared byte for byte with the original fixture after the timer stopped. Each pass returned 384,505 bytes of header RLP.

Each workload started with one warm-up pass per method. The 28 trials alternated which method ran first. Each side ran ten passes per trial, for 672,000 timed headers per method across all four workloads. [Raw observations and digests](peer-headers.json) include the elapsed nanoseconds for each pair in original and updated order. Rates are independent medians. The ratio divides original time by updated time within each pair. Quartiles use inclusive interpolation. For contiguous forward reads, the median ratios were 1.2571× when the original ran first and 1.2574× when the updated method ran first.

The timer covers database access and serialization into the response buffer. It excludes block execution, numeric origin resolution, packet framing, transport and validation of the returned bytes. The results do not establish network throughput, disk performance or mainnet sync speed.

## Reproduction

Run from the repository root with the pinned Geth checkout and the C++ build dependencies available. This builds the measured revision in a temporary directory. The original measurement linked the same driver to the portable Release library using the build flags of the existing body benchmark.

```sh
set -eu
revision=2175a39bf1639220bfc8a18c140fbc6fad2670b2
pin=3c308e7c515e72f6494fba4326a60fa1e440f7c5
work="$(mktemp -d)"
export GIT_NO_LAZY_FETCH=1
git archive "$revision" | tar -x -C "$work"
cp tools/peer_headers_bench.cpp "$work/tools/"
cat >>"$work/CMakeLists.txt" <<'CMAKE'

add_executable(peer-headers-bench EXCLUDE_FROM_ALL tools/peer_headers_bench.cpp)
target_link_libraries(peer-headers-bench PRIVATE execution)
CMAKE
cmake -S "$work" -B "$work/build" -GNinja -DCMAKE_BUILD_TYPE=Release \
    -DNATIVE=OFF -DBOGOTA=OFF -DETHCPP_SCCACHE=ON -DETHCPP_ARCHIVE_REVISION=2175a39b
cmake --build "$work/build" --target peer-headers-bench -j2
for file in genesis.json chain.rlp; do
    git -C .cache/refs/go-ethereum show "${pin}:cmd/devp2p/internal/ethtest/testdata/$file" >"$work/$file"
done
"$work/build/peer-headers-bench" "$work/genesis.json" "$work/chain.rlp" 28 10 >"$work/headers.json"
```
