# Serving ETH block bodies

Encoding just the body reduced in-process time on the pinned 600-block Geth fixture. **The end-to-end result was inconclusive.** With the new encoder, the server won 15 of 28 paired loopback trials. The two session medians fell on opposite sides of parity at 0.963× and 1.123×.

[The change](https://github.com/alt-research/eth-cpp/commit/07073b2763d8f513471346da5177202aac2692a9) avoids re-encoding a header and stripping it from each response. Both versions still check availability, decode the stored block and verify the embedded header hash against the lookup key.

| Scope | Before, bodies/s | After, bodies/s | Median paired ratio | Middle 50% | After wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Encode decoded blocks | 1,425,350 | 6,657,016 | 4.678× | 4.660–4.714× | 28/28 |
| Read from SQLite in memory, decode and encode | 280,577 | 372,690 | 1.346× | 1.267–1.484× | 28/28 |
| ETH/72 over loopback RLPx | 193,861 | 205,021 | 1.095× | 0.740–1.706× | 15/28 |

[Raw timings, source and binary digests](peer-bodies.json) include every measured pair on 2026-12-30. Rates are medians of individual trials. The paired ratio is the old elapsed time divided by the new time within each pair. Quartiles use inclusive interpolation.

## What each timer measures

The [in-process benchmark](../tools/peer_bodies_bench.cpp) runs both algorithms in one executable linked to the updated library. The old path calls the shared full-block encoder and strips the header. The benchmark checks parent links and canonical RLP before timing. The lookup test uses a private SQLite database and skips transaction execution. Each algorithm warms up for two passes, then alternates first position over 28 pairs. Each trial processes 600 blocks 80 times for encoding alone or 20 times with reads. Every pass checks every resulting body against the original fixture outside the timer.

The [loopback benchmark](../tools/peer_bodies_bench.py) compares separate executables over two independent 14-pair sessions with reversed startup and starting order. Each provider warms up once per session. Each trial sends 20 passes of five requests for 120 bodies each. All 2,800 timed responses per version matched the fixture, and carried the expected request IDs. The timer includes the Python reader, IPC, RLPx bridges and one outstanding request at a time. Connection setup, validation and pauses between trials are excluded.

## Separate comparison with Geth

The updated client also ran the [seven-workload peer benchmark](peer-serving.md) against pinned Geth. All 3,276 timed replies per side matched byte for byte. The updated client served 204,218 bodies/s against Geth's 454,159 (0.452× paired). Across all workloads it delivered 224.81 decoded MiB/s against 311.04 (0.713× paired). Geth won all 28 pairs on each metric. The JSON records both metrics from the same trials. Their ratio uses Geth time divided by updated client time.

These are warm, single-peer measurements on a shared Apple M3 Pro. Scheduling and IPC affect the small requests. Absolute rates across separate runs cannot isolate the effect of this change. The fixture does not establish mainnet sync speed, cold-disk throughput or multi-peer capacity.

## Reproduction

Run from the repository root with the pinned Geth checkout, dependencies and the two Go helpers built as in [the peer benchmark](peer-serving.md#reproduction). Set `out` to that fresh temporary directory. Both client builds use the same archive plus the single change on the second build. The optional benchmark target links the updated execution library. The measured standalone driver used the same timed loops before adding CLI checks and the CMake target.

```sh
set -eu
base=6bdd7a0dd0fa21318b9852b2ecec0dd9048cc249
change=07073b2763d8f513471346da5177202aac2692a9
geth=.cache/refs/go-ethereum
pin=3c308e7c515e72f6494fba4326a60fa1e440f7c5
export GOMAXPROCS=2 GOWORK=off GOPROXY=off GIT_NO_LAZY_FETCH=1
for version in before after; do
    mkdir "$out/$version"
    git archive "$base" | tar -x -C "$out/$version"
done
git diff "$change^" "$change" | patch -d "$out/after" -p1
cp tools/peer_bodies_bench.cpp "$out/after/tools/"
cat >>"$out/after/CMakeLists.txt" <<'CMAKE'

add_executable(peer-bodies-bench EXCLUDE_FROM_ALL tools/peer_bodies_bench.cpp)
target_link_libraries(peer-bodies-bench PRIVATE execution)
CMAKE
for version in before after; do
    cmake -S "$out/$version" -B "$out/$version/build" -GNinja \
        -DCMAKE_BUILD_TYPE=Release -DNATIVE=OFF -DBOGOTA=OFF \
        -DETHCPP_ARCHIVE_REVISION=6bdd7a0d -DETHCPP_SCCACHE=ON
    cmake --build "$out/$version/build" --target eth-cpp -j2
done
cmake --build "$out/after/build" --target peer-bodies-bench -j2
for file in genesis.json chain.rlp; do
    git -C "$geth" show "$pin:cmd/devp2p/internal/ethtest/testdata/$file" >"$out/$file"
done
before="$out/before/build/eth-cpp"
after="$out/after/build/eth-cpp"
python3 tools/peer_bodies_bench.py "$before" "$after" "$out/eth-rlpx" >"$out/wire.json"
python3 tools/peer_serve_bench.py run "$after" "$out/eth-rlpx" "$out/snappeer" >"$out/first.json"
python3 tools/peer_serve_bench.py run "$after" "$out/eth-rlpx" "$out/snappeer" --geth-first >"$out/second.json"
python3 tools/peer_serve_bench.py combine "$out/first.json" "$out/second.json" >"$out/combined.json"
"$out/after/build/peer-bodies-bench" "$out/genesis.json" "$out/chain.rlp" 28 >"$out/micro.json"
```
