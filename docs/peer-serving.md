# Serving ETH/72 and Snap/2 requests

This page records the original baseline. See the [interleaved comparison](peer-storage.md)
for the later storage change and the [per-service results](client-comparison.md#peer-serving).

Geth served this mix faster on an Apple M3 Pro. With one outstanding loopback request, eth-c++ delivered **136.85 MiB/s** of decoded replies and Geth delivered **201.38 MiB/s**. Geth was faster in 27 of 28 paired trials. The median paired throughput ratio was 0.717×, with an interquartile range of 0.625–0.778×.

The largest time difference came from receipts. A full pass spent a median 51.65 ms fetching them from eth-c++ and 35.11 ms from Geth. Receipts accounted for 92.84% of the 11,511,929 decoded reply bytes per pass. Block bodies had the largest relative gap. The C++ server was faster on the three account pages, winning 24 of 28 comparisons.

## Measurements

[All paired timings and digests](peer-serving.json) are from 2026-12-30. The columns show median items per second for each provider. The ratio is the median of the 28 individual C++ throughput ratios against Geth. It can differ from the quotient of the two medians.

| Service | Items per pass | Requests per pass | eth-c++ per second | Geth per second | Paired ratio | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| ETH block headers | 600 | 5 | 79,487 | 150,787 | 0.547× | 1 |
| ETH block bodies | 600 | 5 | 97,110 | 209,790 | 0.420× | 0 |
| ETH receipts | 612 | 6 | 11,856 | 17,431 | 0.762× | 2 |
| Snap block access lists | 565 | 18 | 90,021 | 104,858 | 0.834× | 7 |
| Snap contract bytecodes | 21 | 1 | 75,313 | 114,235 | 0.691× | 3 |
| Snap storage slots | 1,814 | 1 | 306,503 | 595,002 | 0.534× | 0 |
| Snap accounts with range proofs | 48 | 3 | 54,228 | 35,517 | 1.598× | 24 |

Both services imported the same [600-block test chain](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata) into fresh in-memory databases. They advertised identical ETH status packets at block 600. The [benchmark](../tools/peer_serve_bench.py) sent the same encoded queries to both peers. All 3,276 timed responses from each provider matched their counterparts byte for byte, including request IDs, split receipt boundaries and account proofs.

The benchmark checks headers and bodies against the imported RLP, block access lists against the execution payloads, and account values, code and storage against the pinned head state. It queries Geth once before warm-up to establish the receipt continuation indices, checking that each block has one receipt per transaction. The [Geth service](../tools/geth/snappeer/main.go) independently re-derives every receipt root. The peers also had to return identical account proof bytes.

## Scope

Two independent sessions each had one warm-up pass per provider followed by 14 paired trials. Each trial contained three complete passes per client. The provider order alternated, the second session reversed the starting order, and the first workload rotated. Every measured pair was retained. The two session medians were 0.656× and 0.741×.

Each timer starts immediately before sending a prepared request and stops after reading the entire response. The elapsed time includes local IPC, the requesting Go RLPx helper, transport compression, encryption, service work and the Python reader. The C++ service uses its own additional RLPx bridge. Handshakes, fixture import, validation and deliberate pauses between trials are outside the timer. MiB counts use decoded RLP payloads. Actual network traffic depends on compression and framing.

This is a warm, single-peer result on a shared Mac. Small requests are sensitive to scheduling and IPC costs. The account workload has just 48 accounts. This experiment does not measure sustained multi-peer capacity, cold-disk serving, mainnet synchronization or execution throughput.

## Reproduction

The measurements used macOS 27.2.1 on an 11-core Apple M3 Pro with 18 GiB of memory, Go 1.27.4 and Python 3.9.6. The [C++ revision](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5) used the portable Release build with the native execution backend. Geth was pinned to `3c308e7c515e72f6494fba4326a60fa1e440f7c5`. The JSON records SHA-256 digests for the exact binaries, fixture and reply bodies. The C++ client had two worker jobs. Each Go process used `GOMAXPROCS=2`.

Use a built C++ binary and the pinned Geth checkout and dependencies. Run from the repository root.

```sh
root="$PWD"
out="$(mktemp -d)"
export GOMAXPROCS=2 GOWORK=off GOPROXY=off
export GIT_NO_LAZY_FETCH=1
(
    cd .cache/refs/go-ethereum || exit 1
    go build -mod=readonly -p 2 -o "$out/eth-rlpx" "$root"/tools/geth/rlpx/*.go
    go build -mod=readonly -p 2 -o "$out/snappeer" "$root/tools/geth/snappeer/main.go"
)
python3 tools/peer_serve_bench.py run build-portable/eth-cpp "$out/eth-rlpx" "$out/snappeer" > "$out/a.json"
python3 tools/peer_serve_bench.py run build-portable/eth-cpp "$out/eth-rlpx" "$out/snappeer" --geth-first > "$out/b.json"
python3 tools/peer_serve_bench.py combine "$out/a.json" "$out/b.json" > "$out/combined.json"
```
