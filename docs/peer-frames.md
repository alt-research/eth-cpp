# ETH frame serving on loopback

The [local transport change](https://github.com/alt-research/eth-cpp/commit/242e2ec4f9b5892fe5f861969f646fa4c4a795fe)
improved paired throughput by **1.14% for headers** and **0.81% for bodies**
across four warm ETH/72 sessions. Geth still served both faster.

C++ submits the envelope and payload together with `writev` and polls
the nonblocking descriptor only when it stalls. The Go relay borrows up
to 128 KiB through [Geth's synchronous write](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/p2p/rlpx/rlpx.go#L211-L254).
It groups small requests with their local headers in one write. This
costs about 136 KiB of retained buffer capacity per active relay.
Larger frames use temporary allocations, keeping idle capacity bounded
as in [Ethrex's frame reader](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/connection/codec.rs#L377-L399).

The [peer test](../tests/peers.py)
checks a response over 1 MiB, a queued short reply and shutdown during
a blocked write. The [relay tests](../tools/geth/rlpx/relay_test.go)
cover size boundaries, truncation and send failures.

## Paired comparisons

[Direct trials](peer-frames.json) used the same original requester against
both providers. Each pair ran ten passes of five 120-header queries and
five 120-body queries. Provider order alternated on each query and
reversed on each pass. Sessions reversed startup order. All 4,800 timed
replies per build in the combined comparison matched the
[Geth fixture](peer-serving.md) byte for byte, including request IDs.

| Serving changes | Headers | Wins | Bodies | Wins |
| --- | ---: | ---: | ---: | ---: |
| C++ and Go | 1.0122× | 21/28 | 1.0097× | 22/28 |
| Independent repeat | 1.0093× | 18/20 | 1.0053× | 15/20 |
| Pooled | 1.0114× | 39/48 | 1.0081× | 37/48 |
| C++ only | 0.9983× | 13/28 | 1.0037× | 17/28 |
| Go only | 1.0036× | 20/28 | 1.0010× | 14/28 |

The middle half of the pooled ratios was 1.0017–1.0177× for headers
and 1.0016–1.0194× for bodies. Both isolated controls straddled 1×.
Ratios use the median of baseline time divided by candidate time within
each pair, with inclusive quartiles.

The [separate Geth comparison](peer-frames-geth.json) checked 2,184
timed replies per provider across 28 pairs of two 39-query passes.
Geth served 245,240 headers/s and 387,327 bodies/s, against 193,182
and 258,204 for C++. The paired C++ ratios were 0.768× and 0.678×.
C++ led on storage and accounts and trailed on access lists and bytecodes.
The mixed result was inconclusive at 1.026× with a middle half of
0.912–1.128× and 17 C++ wins. Rates are independent medians.

Timers include local IPC, compression, encryption and the reader through
receipt of each complete reply. Validation followed each timer. These
single-peer measurements used one outstanding query, a warm in-memory
600-block chain and a shared Apple M3 Pro on macOS 27.2.1. They cannot establish cold
import speed, concurrent service capacity or mainnet sync speed.

## Reproduction

Run `python3 tools/peer_frames_bench.py` to check the archived timings,
binary identities across comparisons, trial order and 39 reply digests.

The measured candidate applied only the four files from `242e2ec` to
[50acb7d](https://github.com/alt-research/eth-cpp/commit/50acb7db127840c069af9bb38fcf31b9353cece9).
It excludes the intervening Engine and RPC changes. The published
options reproduce the provider selection and pair counts used by the
isolated drivers. Start in the repository root with the pinned Geth
checkout and dependencies available. The run used Apple Clang 21,
Go 1.27.4 and Python 3.9.6. The C++ processes had two workers and each
Go process used `GOMAXPROCS=2`.

```sh
set -eu
tools=$PWD/tools
geth=$PWD/.cache/refs/go-ethereum
out=$(mktemp -d)
base=50acb7db127840c069af9bb38fcf31b9353cece9
patch=242e2ec4f9b5892fe5f861969f646fa4c4a795fe
export GOWORK=off GOMAXPROCS=2 GOPROXY=off GIT_NO_LAZY_FETCH=1
git archive "$base" | tar -x -C "$out"
git diff "$patch^" "$patch" > "$out/frames.patch"
cd "$out"
cmake -S . -B build -GNinja -DCMAKE_BUILD_TYPE=Release -DETHCPP_SCCACHE=ON \
    -DETHCPP_ARCHIVE_REVISION=50acb7db -DNATIVE=OFF -DBOGOTA=OFF
cmake --build build --target eth-cpp -j2
cp build/eth-cpp baseline
(
    cd "$geth"
    go build -mod=readonly -p 2 -o "$out/eth-rlpx" "$out"/tools/geth/rlpx/*.go
    go build -mod=readonly -p 2 -o "$out/snappeer" "$out/tools/geth/snappeer/main.go"
)
patch -p1 < frames.patch
cmake --build build --target eth-cpp -j2
cp build/eth-cpp candidate
ctest --test-dir build -R '^peers$' --output-on-failure
(
    cd "$geth"
    go test -mod=readonly -p 2 "$out"/tools/geth/rlpx/*.go
    go build -mod=readonly -p 2 -o "$out/relay" "$out"/tools/geth/rlpx/*.go
)
direct_trial() {
    python3 "$tools/peer_body_cache_bench.py" wire ./baseline "./$1" ./eth-rlpx \
        --interleave --pairs "$2" --after-helper "./$3"
}
geth_trial() {
    python3 "$tools/peer_serve_bench.py" run ./candidate ./eth-rlpx ./snappeer \
        --interleave --repetitions 2 --server-helper ./relay "$@"
}
direct_trial candidate 14 relay > combined.json
direct_trial candidate 14 eth-rlpx > cpp.json
geth_trial > first.json
geth_trial --geth-first > second.json
python3 "$tools/peer_serve_bench.py" combine first.json second.json > geth.json
direct_trial baseline 14 relay > go.json
direct_trial candidate 10 relay > repeat.json
python3 "$tools/peer_frames_bench.py" --runs .
```
