# Caching small ETH block bodies

On Linux at `0dac111`, checking for writes before repeating the database
lookup helped C++ serve the same 600 bodies **1.732× faster than
`743d0e7`** and **1.258× faster than Geth**. C++ won 28/28 pairs in
each [loopback comparison](client-comparison.md#linux-body-serving-at-0dac111).
The later test covered warm replies on an unchanged exclusive writer.

The earlier [bounded lookup in dc2ac00](https://github.com/alt-research/eth-cpp/commit/dc2ac00c148de1120b3f950881db06d97eb03255) reduced the median cost of repeated in-process body reads from 1,766 to 1,286 ns per body. Its loopback result was inconclusive. The second provider was faster in 27 of 28 body trials regardless of which build ran second.

All three variants use [the same base](https://github.com/alt-research/eth-cpp/commit/fa2f34ac922a5243f7472542ab456462d8d80574). The linear variant applies just the measured `Database::peer_body` method to that base. The [timings and digests](peer-body-cache.json) describe the isolated builds, separate from the combined branch at dc2ac00.

## Reuse on an unchanged writer

The peer server can reuse a checked response on the exclusive SQLite writer
when the complete hash matches and the connection's total change count
is unchanged. It records that count only after confirming header presence
and verifying the block row. A write forces another header lookup and
a byte comparison before reuse. Rows with different bytes go through
the complete decoder. An already decoded header alone cannot authorize
a reply for an orphaned block.

Read-only handles, explicit transactions, fixture bases, history overlays
and databases with a retention floor always check the row. Entries
created during a transaction cannot authorize a reply after rollback.
The [regressions](../tests/core.cpp) cover a replaced block, a header
removed by a trigger, an expired read snapshot and a moving floor.

## Why repeated reads cost time

The original cache mapped every hash to a single slot. A second block at that slot replaced the first. In two diagnostic sessions over the [600-block Geth fixture](peer-serving.md), the server decoded all 600 bodies on first access and 264 per repeated pass. Block 14 alone exceeded the admission limit. Its 6,723-byte block and 6,112-byte reply totaled more than 8,192 bytes. The other 263 repeated decodes came from slot conflicts.

The new lookup checks up to eight consecutive slots, wrapping at the end. It replaces the original slot if the search finds neither the key nor an empty slot. Each hit still requires an available block, a matching full hash and an exact match of the SQLite row. A changed row goes through the full decoder. The cache retains at most 1,024 entries and 8 MiB of payload. After the initial 600 decodes, the linear probe needed 17 decodes on the first repeat and 20 per pass for the next nine repeats in both sessions. A separate eight-entry FIFO design needed 66 per repeat and regressed in the overfull case.

## In-process comparison

| Workload | Original ns/body | FIFO ns/body | Linear ns/body | Linear paired ratio | Middle 50% | Linear wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Repeated 600-block pass | 1,766 | 1,382 | 1,286 | 1.374× | 1.370–1.377× | 30/30 |
| Empty body cache each pass | 2,337 | 2,327 | 2,322 | 1.007× | 1.005–1.009× | 29/30 |
| 12 blocks in one FIFO bucket | 2,125 | 2,216 | 1,110 | 1.914× | 1.911–1.918× | 30/30 |
| Nine keys with one original slot | 1,967 | 1,973 | 1,276 | 1.544× | 1.540–1.551× | 30/30 |

The [driver](../tools/peer_body_cache_bench.cpp) checked the canonical RLP and parent links of the pinned chain, then populated a private SQLite memory database without executing transactions. Each of 30 trials measured all three functions in one executable. All six evaluation orders occurred five times. Each variant started with an empty body cache and one untimed pass. Each full-chain measurement ran ten passes. The empty-cache case reset only the body cache outside every timer. SQLite remained warm.

The stress cases ran 600 passes per variant. The overfull set used the largest of the fixture's 128 FIFO buckets. Nine additional rows derived from the first block varied the extra data and recomputed each header hash to exercise one shared slot. Every timed pass included availability checks and database reads. The driver compared every response against the expected bytes after stopping the timer. Times are independent medians. Ratios divide the original elapsed time by the variant's time in each trial. Quartiles use inclusive interpolation.

## Loopback comparison

The original server ran separately against each candidate over ETH/72. Each comparison had two 14-pair sessions with reversed startup order. Each pair alternated the first provider and first workload. Each trial sent ten passes of five header queries and five body queries, 120 blocks per query. Each build returned 2,800 verified responses per comparison, including exact request IDs. The headers used unchanged code.

| Candidate | Workload | Before ms/pass | After ms/pass | Paired ratio | Middle 50% | After wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| FIFO | Headers | 3.369 | 3.492 | 0.959× | 0.691–1.408× | 14/28 |
| FIFO | Bodies | 2.315 | 2.186 | 1.056× | 0.804–1.660× | 14/28 |
| Linear | Headers | 3.694 | 3.350 | 1.102× | 0.688–1.441× | 14/28 |
| Linear | Bodies | 2.663 | 2.038 | 1.315× | 0.842–1.619× | 15/28 |

The second provider won all 28 unchanged-header trials in both comparisons and all 28 FIFO body trials. The large effect of trial order limits what the wire ratios tell us. The wall clock includes the Python reader, local sockets, Go bridges, encryption and compression. It excludes startup, checks and the 1.15-second pause between bursts. The measurements cover a single warm peer on an Apple M3 Pro. They cannot establish mainnet sync speed, cold disk throughput or multi-peer capacity.

## Reproduction

Run from the repository root using pinned dependencies and an `out` directory containing the `eth-rlpx` helper built as in [the peer benchmark](peer-serving.md#reproduction). The [source generator](../tools/peer_body_cache_bench.py) writes only to standard output. The following commands compile the comparison functions in a temporary archive. The combined translation unit adds the test-only mode selector and cache reset. The measured driver used the same loops before formatting and adding argument checks. The original wire driver also sampled process clocks outside the timed exchanges.

```sh
set -eu
base=fa2f34ac922a5243f7472542ab456462d8d80574
change=dc2ac00c148de1120b3f950881db06d97eb03255
pin=3c308e7c515e72f6494fba4326a60fa1e440f7c5
export GOMAXPROCS=2 GOWORK=off GOPROXY=off GIT_NO_LAZY_FETCH=1
work="$(mktemp -d)"
git archive "$base" | tar -x -C "$work"
git show "${base}:src/database.cpp" >"$out/base.cpp"
git show "${change}:src/database.cpp" >"$out/linear.cpp"
cp tools/peer_body_cache_bench.cpp "$work/tools/"
cat >>"$work/CMakeLists.txt" <<'CMAKE'

add_executable(cache-bench EXCLUDE_FROM_ALL tools/peer_body_cache_bench.cpp)
target_link_libraries(cache-bench PRIVATE execution)
CMAKE
cmake -S "$work" -B "$work/build" -GNinja -DCMAKE_BUILD_TYPE=Release \
    -DNATIVE=OFF -DBOGOTA=OFF -DETHCPP_ARCHIVE_REVISION=fa2f34ac -DETHCPP_SCCACHE=ON
for variant in baseline fifo linear combined; do
    if [ "$variant" != baseline ]; then
        python3 tools/peer_body_cache_bench.py source "$variant" "$out/base.cpp" \
            --linear "$out/linear.cpp" >"$work/src/database.cpp"
    fi
    target=eth-cpp
    if [ "$variant" = combined ]; then target=cache-bench; fi
    cmake --build "$work/build" --target "$target" -j2
    cp "$work/build/$target" "$out/$variant"
done
for file in genesis.json chain.rlp; do
    git -C .cache/refs/go-ethereum show "${pin}:cmd/devp2p/internal/ethtest/testdata/$file" >"$out/$file"
done
"$out/combined" "$out/genesis.json" "$out/chain.rlp" 30 >"$out/in-process.json"
for variant in fifo linear; do
    python3 tools/peer_body_cache_bench.py wire "$out/baseline" "$out/$variant" \
        "$out/eth-rlpx" >"$out/$variant-wire.json"
done
```
