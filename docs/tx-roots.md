# Transaction trie roots across three clients

C++ led on the 600 mostly empty or single-transaction blocks. Erigon led in 33 of 36 rounds on four busier mainnet blocks. Geth took longer than C++ on both corpora in every measured round.

| Session | Corpus | Passes per sample | C++ ms | Erigon ms | Geth ms | C++ vs Erigon | C++ vs Geth |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Geth fixture | 150 | 0.165559 | 0.319331 | 0.508187 | 1.879× (18/18) | 3.032× (18/18) |
| 2 | Geth fixture | 500 | 0.168058 | 0.339197 | 0.526350 | 1.988× (18/18) | 3.017× (18/18) |
| 1 | Mainnet | 40 | 0.848953 | 0.761008 | 2.340428 | 0.931× (3/18) | 2.796× (18/18) |
| 2 | Mainnet | 120 | 0.754570 | 0.720383 | 1.538064 | 0.965× (0/18) | 2.056× (18/18) |

Times are the median milliseconds per pass over the entire corpus. The last two columns give the median of each round’s reference time divided by C++ time, followed by C++ wins. Ratios above 1 favor C++. The first session had short samples, so the second repeated the comparison with longer loops. Geth’s mainnet times varied substantially across sessions. Four blocks on one host provide limited evidence for other workloads.

## Method

Each helper starts with an ordered list of signed transaction envelopes already in memory. It constructs a fresh transaction trie root and checks it against the original block header on every pass. Each number covers one whole corpus. This comparison excludes network, JSON parsing, process startup, transaction decoding, signature verification, EVM execution, state updates and storage. It does not estimate block import or live sync speed.

* C++ calls [ordered_root](../src/trie.cpp). The adapter was compiled with sccache against the existing AppleClang 21 Release library reporting revision `ee286b1e`, with `-O3 -mcpu=native` and Bogota enabled. The measured trie code was unchanged at `8f4b644`.
* [Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/types/hashing.go#L36-L43) passes [BinaryTransactions](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/types/transaction.go#L153-L162) to `types.DeriveSha`, which calls its [list-root implementation](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/commitment/trie/list_root.go#L105-L171).
* [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/types/hashing.go#L108-L151) calls `types.DeriveSha` with a resettable StackTrie and an adapter writing the same raw signed bytes. Both Go helpers used Go 1.27.4 defaults on arm64 with `GOMAXPROCS=1`. The C++ routine is single-threaded.

The Apple M3 Pro ran macOS 27.2.1 on a shared machine without CPU affinity. Each round started one process per implementation in sequence. Each of the six possible orders ran three times. A process first checked eight untimed passes, then measured the complete loop including equality checks with a monotonic clock. The [samples](tx-roots.json) give all elapsed times in nanoseconds, process orders, input and binary SHA-256 digests.

The Geth fixture covers heights 1–600 and 612 transactions. It includes 45 empty blocks, 553 singletons and two blocks with 3 and 56 transactions each. The harness compares every block hash and transaction with the pinned `newpayload.json`. The four mainnet blocks 26,687,119–26,687,122 contain 82, 422, 239 and 250 transactions. All four witness files must match [the earlier input digests](native-trie.json). The adapter checks RLP round trips and parent continuity. An intentionally wrong root must fail on each implementation before measurement.

## What to investigate

Erigon’s [list builder](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/commitment/trie/list_root.go#L52-L188) keeps index keys in fixed arrays, computes neighboring prefix depths and recycles bounded leaf buffers with space for the RLP header. The measured C++ code creates a path per entry and recursively returns encoded child nodes. Two candidates for separate tests are fixed storage for index nibbles and appending hashed child references directly into a branch buffer. Preserve empty-value handling, the position of index zero between 127 and 128, and the 32-byte boundary for embedded nodes. The timing data cannot isolate which design differences matter. No input block reached Erigon’s 1 MiB parallel hashing threshold.

## Reproduction

Use clean reference checkouts at [the pinned revisions](../references.lock), cached Go modules and a configured Release build with `-DNATIVE=ON -DBOGOTA=ON`. For the measured C++ code, apply the benchmark files to `8f4b644`. The original adapter used the compiler and link flags of `geth-import-bench` against the prebuilt library. The separate target below links the same library. Set `BLOCKS` to the directory holding the four witness JSON files. Omit `--blocks "$BLOCKS"` for the Geth corpus alone.

```sh
cmake --build build --target tx-root-bench -j2
out=$(mktemp -d)
src="$PWD/tools/txroots"
export GOWORK=off GOPROXY=off GOTOOLCHAIN=local GOMAXPROCS=2
for name in erigon geth; do
    repo=erigon
    if [ "$name" = geth ]; then repo=go-ethereum; fi
    (cd ".cache/refs/$repo" && go build -mod=readonly -buildvcs=false -p 2 \
        -o "$out/$name" "$src/main.go" "$src/$name.go")
done
python3 -B tools/txroots/run.py build/tx-root-bench "$out" --blocks "$BLOCKS" \
    --cycles 3 --warmup 8 --small 150 --large 40 > "$out/short.json"
python3 -B tools/txroots/run.py build/tx-root-bench "$out" --blocks "$BLOCKS" \
    --cycles 3 --warmup 8 --small 500 --large 120 > "$out/long.json"
python3 -B tools/txroots/check.py "$out/short.json" "$out/long.json"
python3 -B tools/txroots/check.py docs/tx-roots.json
```
