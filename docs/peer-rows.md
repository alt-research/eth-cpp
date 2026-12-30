# Serving verified header and body RLP

On a shared Apple M3 Pro, the updated C++ client served **9.8% more headers and 2.5% more bodies per second** than the previous C++ build in a paired ETH/72 loopback test. Geth still served both faster in all 28 pairs of a separate comparison.

See the [subsequent frame measurements](peer-frames.md) for the effect of local transport changes.

## Loopback results

The [direct observations](peer-rows.json) cover two sessions of 14 pairs with opposite server startup order. Each trial alternated providers on every query and reversed the first provider on each of ten passes. A pass requested five groups of 120 headers and five groups of 120 bodies. All 2,800 timed replies per build matched the Geth fixture, including the expected request IDs. Both sessions favored the change. The session medians were 1.080× and 1.113× for headers and 1.033× and 1.019× for bodies.

| ETH/72 workload | Old ms per 600 | Updated ms per 600 | Paired speed | Middle half | Updated wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Headers | 3.642 | 3.271 | 1.098× | 1.081–1.113× | 28/28 |
| Bodies | 2.533 | 2.481 | 1.025× | 1.018–1.033× | 25/28 |

In the [comparison with Geth](peer-rows-geth.json), each provider served 2,184 checked replies across seven workloads. The client served 207,975 headers/s against Geth's 274,687, a paired ratio of 0.754×. It served 290,573 bodies/s against 432,709, a ratio of 0.674×. The mixed result was inconclusive at 1.029× with a middle half of 0.897–1.189× and 16 C++ wins. Receipts accounted for 92.8% of the mixed reply bytes.

All measurements used warm, single-peer sessions with one outstanding query. The timer includes IPC, RLPx, compression, encryption and the local reader. It excludes startup, pauses between bursts and response checks. Rates and times are independent medians. Speed is the median ratio of old or Geth time to updated C++ time within each pair. Quartiles use inclusive interpolation. The trials do not measure cold disk performance, concurrent public peers or full sync.

## What changed

Geth serves [raw header ranges](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/headerchain.go#L436-L470) and [caches encoded bodies](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/blockchain_reader.go#L126-L145). Ethrex [checks the requested hash before switching to canonical height](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/blocks.rs#L120-L156). The C++ changes preserve the current canonical lookup at each height and the reverse parent walk for retained branches.

* Each decoded header slot can retain up to 1,024 bytes of verified RLP for peer queries. The original 512 slots held at most 512 KiB of extra payload. The [Linux follow-up](client-comparison.md#linux-header-cache-at-b329710) increased that bound to 1 MiB across 1,024 slots, plus decoded headers, hash hints and allocator overhead. A canonical scan checks the full hash in the known height slot before consulting the hash hints. Header misses still decode the full canonical RLP and check its hash. Eviction and rollback discard both representations together. Oversized headers use the original encoder.
* A body miss still validates the complete stored block, including the embedded header hash. The server removes that header and replaces the outer RLP list prefix. The transaction, ommer and optional withdrawal lists are already canonical. Every hit still needs the full hash and an exact match of the backing block row. The existing 8 MiB payload cap is unchanged.
* With no pruning floor and no cached header, a single indexed SQLite statement checks header presence and loads the block row. A left join distinguishes an unknown hash, which ends the reply prefix, from a missing body for a known header, which remains an error. The existing floor and genesis checks apply when history is pruned.

Core and peer tests passed. The regression cases include rollback, wrong hashes, row replacement, legacy stores without rowids, missing rows, oversized headers, withdrawals, typed transactions and the pruning boundary.

## Isolating the work inside the client

The [driver](../tools/peer_rows_bench.cpp) checks parent links and canonical RLP, then saves the 600 blocks in a private SQLite memory database without executing transactions. It compares every response against the original fixture bytes after the timer. Each method has one warm-up pass and eight measured passes per trial. The six orderings of the three body variants each run five times. Header queries skip the intermediate body variant.

| In-process query | Old ns/item | Updated ns/item | Paired speed | Middle half | Updated wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Forward headers, empty cache | 2,312 | 1,879 | 1.231× | 1.229–1.236× | 30/30 |
| Forward headers, warm | 1,628 | 1,194 | 1.362× | 1.360–1.366× | 30/30 |
| Reverse headers, warm | 1,582 | 1,128 | 1.401× | 1.393–1.408× | 30/30 |
| Sparse headers, warm | 1,679 | 1,214 | 1.372× | 1.355–1.382× | 30/30 |
| Bodies, empty cache | 2,347 | 1,948 | 1.206× | 1.200–1.210× | 30/30 |
| Bodies, warm | 1,312 | 1,016 | 1.292× | 1.284–1.298× | 30/30 |
| Bodies after header reads, warm | 958 | 878 | 1.092× | 1.086–1.095× | 30/30 |
| Bodies with pruning floor, empty cache | 3,525 | 3,409 | 1.033× | 1.031–1.039× | 30/30 |
| Bodies with pruning floor, warm | 1,738 | 1,738 | 1.001× | 0.998–1.003× | 16/30 |

Empty-cache trials clear the header slots, hash hints and body responses before each pass. SQLite stays warm. The cases with prior reads look up each header before warming or measuring the body cache. Rewrapping alone reduced body time to 2,231 ns on an empty cache and 1,304 ns on a warm one. Most of the warm gain came from the indexed lookup. With a nonzero floor, that lookup is bypassed and the warm improvement disappears.

## Reproduction

The baseline was [8f4b644](https://github.com/alt-research/eth-cpp/commit/8f4b6441cabbbd93a701c6f7d871d1fddde064f4), with the same client sources as 950e30d. The other binary applied just the [peer change](https://github.com/alt-research/eth-cpp/commit/f98c2bba122717648845274af680ae61c3262a7c) to that baseline. The results apply to this isolated build. The [raw data](peer-rows.json) include source and executable hashes.

Run the audit without starting either client. It checks fixture identities, the 39 Geth reply digests, timings and paired summaries.

```sh
python3 tools/peer_rows_bench.py audit
```

For a fresh run, use the pinned Geth checkout and set `helper` and `snappeer` to absolute paths built as in [peer serving](peer-serving.md#reproduction). Run from the repository root with the CMake dependencies available.

```sh
set -eu
root=$PWD
base=8f4b6441cabbbd93a701c6f7d871d1fddde064f4
change=f98c2bba122717648845274af680ae61c3262a7c
pin=3c308e7c515e72f6494fba4326a60fa1e440f7c5
geth=$root/.cache/refs/go-ethereum
work=$(mktemp -d)
export GIT_NO_LAZY_FETCH=1 GOWORK=off GOMAXPROCS=2 GOPROXY=off
git archive "$base" | tar -x -C "$work"
git diff "$change^" "$change" -- include/node.hpp src/database.cpp src/peers.cpp tests/core.cpp > "$work/peer.patch"
cd "$work"
cp src/database.cpp base.cpp
cmake -S . -B build -GNinja -DCMAKE_BUILD_TYPE=Release -DETHCPP_SCCACHE=ON \
    -DETHCPP_ARCHIVE_REVISION=8f4b6441 -DNATIVE=OFF -DBOGOTA=OFF
cmake --build build --target eth-cpp -j2
cp build/eth-cpp baseline
git apply peer.patch
cmake --build build --target eth-cpp core-tests -j2
cp build/eth-cpp candidate2
ctest --test-dir build -R '^(core|peers)$' --output-on-failure
python3 tools/peer_body_cache_bench.py wire ./baseline ./candidate2 "$helper" \
    --geth "$geth" --interleave >wire.json
python3 tools/peer_serve_bench.py run ./candidate2 "$helper" "$snappeer" \
    --geth "$geth" --interleave --repetitions 2 >first.json
python3 tools/peer_serve_bench.py run ./candidate2 "$helper" "$snappeer" \
    --geth "$geth" --interleave --repetitions 2 --geth-first >second.json
python3 tools/peer_serve_bench.py combine first.json second.json >geth.json
```

The [source generator](../tools/peer_rows_bench.py) inserts the old method bodies and the intermediate body variant into the new database translation unit. All three use the updated header slot layout. Only this temporary benchmark build contains a mode selector and cache reset. The measured executable linked that translation unit separately with the same release library and a driver before formatting and comments. Continue in the same temporary directory.

```sh
python3 "$root/tools/peer_rows_bench.py" source base.cpp src/database.cpp >combined.cpp
mv combined.cpp src/database.cpp
cp "$root/tools/peer_rows_bench.cpp" tools/
cat >>CMakeLists.txt <<'CMAKE'

add_executable(peer-rows-bench EXCLUDE_FROM_ALL tools/peer_rows_bench.cpp)
target_link_libraries(peer-rows-bench PRIVATE execution)
CMAKE
cmake --build build --target peer-rows-bench -j2
for file in genesis.json chain.rlp; do
    git -C "$geth" show "$pin:cmd/devp2p/internal/ethtest/testdata/$file" >"$file"
done
build/peer-rows-bench genesis.json chain.rlp 30 8 >micro.json
```
