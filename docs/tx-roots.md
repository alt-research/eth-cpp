# Transaction trie roots across three clients

On four mainnet blocks, Erigon beat the original C++ implementation in 33 of 36 rounds. After the C++ changes, the median paired throughput ratio against Erigon reached 1.031× in both follow-up sessions. C++ led both references in all 36 follow-up rounds on each corpus. The mainnet margin over Erigon is small and the two builds ran in separate sessions, so these data cannot establish a direct C++ speedup.

## Optimized C++ against the references

| Session | Corpus | Passes per sample | C++ ms | Erigon ms | Geth ms | C++ vs Erigon | C++ vs Geth |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Geth fixture | 500 | 0.139584 | 0.289617 | 0.386863 | 2.072× (18/18) | 2.765× (18/18) |
| 2 | Geth fixture | 500 | 0.139708 | 0.289561 | 0.386896 | 2.073× (18/18) | 2.769× (18/18) |
| 1 | Mainnet | 120 | 0.649242 | 0.669575 | 1.522843 | 1.031× (18/18) | 2.346× (18/18) |
| 2 | Mainnet | 120 | 0.649532 | 0.669476 | 1.523784 | 1.031× (18/18) | 2.345× (18/18) |

## Original C++ against the references

| Session | Corpus | Passes per sample | C++ ms | Erigon ms | Geth ms | C++ vs Erigon | C++ vs Geth |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Geth fixture | 150 | 0.165559 | 0.319331 | 0.508187 | 1.879× (18/18) | 3.032× (18/18) |
| 2 | Geth fixture | 500 | 0.168058 | 0.339197 | 0.526350 | 1.988× (18/18) | 3.017× (18/18) |
| 1 | Mainnet | 40 | 0.848953 | 0.761008 | 2.340428 | 0.931× (3/18) | 2.796× (18/18) |
| 2 | Mainnet | 120 | 0.754570 | 0.720383 | 1.538064 | 0.965× (0/18) | 2.056× (18/18) |

Times are the median milliseconds per pass over the entire corpus. The last two columns give the median of each round’s reference time divided by C++ time, followed by C++ wins. Ratios above 1 favor C++. The first session used short samples. Every later session used longer loops. The ratio against Geth on its own fixture fell from 3.017× in the longer original session to 2.765–2.769× in the follow-ups. Geth’s own times varied substantially, especially on mainnet. Four blocks on one host provide limited evidence for other workloads.

## Method

Each helper starts with an ordered list of signed transaction envelopes already in memory. It constructs a fresh transaction trie root and checks it against the original block header on every pass. Each number covers one whole corpus. This comparison excludes network, JSON parsing, process startup, transaction decoding, signature verification, EVM execution, state updates and storage. It does not estimate block import or live sync speed.

* C++ calls [ordered_root](../src/trie.cpp). The adapter was compiled with sccache against the existing AppleClang 21 Release library reporting revision `ee286b1e`, with `-O3 -mcpu=native` and Bogota enabled. The original trie code was unchanged at `8f4b644`. Both follow-ups used the trie code committed as `2fff12c`.
* [Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/types/hashing.go#L36-L43) passes [BinaryTransactions](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/types/transaction.go#L153-L162) to `types.DeriveSha`, which calls its [list-root implementation](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/commitment/trie/list_root.go#L105-L171).
* [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/types/hashing.go#L108-L151) calls `types.DeriveSha` with a resettable StackTrie and an adapter writing the same raw signed bytes. Both Go helpers used Go 1.27.4 defaults on arm64 with `GOMAXPROCS=1`. The C++ routine is single-threaded.

The Apple M3 Pro ran macOS 27.2.1 on a shared machine without CPU affinity. Each round started one process per implementation in sequence. Each of the six possible orders ran three times. A process first checked eight untimed passes, then measured the complete loop including equality checks with a monotonic clock. The [original](tx-roots.json) and [optimized](tx-roots-optimized.json) samples give all elapsed times in nanoseconds, process orders, input and binary SHA-256 digests. The corpora, Go binaries and adapter sources were identical across builds.

The Geth fixture covers heights 1–600 and 612 transactions. It includes 45 empty blocks, 553 singletons and two other blocks containing 3 and 56 transactions respectively. The harness compares every block hash and transaction with the pinned `newpayload.json`. The four mainnet blocks 26,687,119–26,687,122 contain 82, 422, 239 and 250 transactions. All four witness files must match [the earlier input digests](native-trie.json). The adapter checks RLP round trips and parent continuity. An intentionally wrong root must fail on each implementation before measurement.

## Implementation and build

Erigon’s [list builder](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/commitment/trie/list_root.go#L52-L188) keeps index keys in fixed arrays, computes neighboring prefix depths and recycles bounded leaf buffers with space for the RLP header. The C++ change reuses one encoding buffer per ordered root and appends hashed children directly into the parent. It also emits the compact byte for paths of zero or one nibble and generates index nibbles directly for indices 0 through 127. It retains the recursive traversal, omission of empty values and the 32-byte threshold for hashing child nodes. The timing data cannot isolate which changes matter. No input block reached Erigon’s 1 MiB parallel hashing threshold.

The measured C++ helpers used the existing Release library and the Ninja commands for `geth-import-bench`. The original adapter object came from `tools/txroots/main.cpp` with that target’s compile flags. For the follow-ups, the only new object was `src/trie.cpp`, compiled through sccache with the execution library’s flags. The link command replaced the benchmark’s object with the unchanged adapter object followed by the new trie object, ahead of `libexecution.a`. All other link arguments stayed unchanged. The optimized results record the two objects and archive by SHA-256. A clean build of the later commit can produce a different executable.

## Reproduction

Use clean reference checkouts at [the pinned revisions](../references.lock), cached Go modules and a configured Release build with `-DNATIVE=ON -DBOGOTA=ON`. Use the `tx-root-bench` target at `608ea88` for the original implementation or `2fff12c` for the optimized one. The target builds the adapter and library together. Set `BLOCKS` to the directory holding the four witness JSON files. Omit `--blocks "$BLOCKS"` for the Geth corpus alone.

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
# Set variant to original or optimized for the build under test.
variant=optimized
case "$variant" in
    original) small=150; large=40 ;;
    optimized) small=500; large=120 ;;
esac
python3 -B tools/txroots/run.py build/tx-root-bench "$out" --blocks "$BLOCKS" \
    --cycles 3 --warmup 8 --small "$small" --large "$large" > "$out/first.json"
python3 -B tools/txroots/run.py build/tx-root-bench "$out" --blocks "$BLOCKS" \
    --cycles 3 --warmup 8 --small 500 --large 120 > "$out/second.json"
python3 -B tools/txroots/check.py "$out/first.json" "$out/second.json"
```

To audit both published records with the current checker, run the commands below. The optional reference check compares client pins and corpus metadata while allowing different executable hashes between builds. Reproducing the inputs and compiling the helpers independently remain necessary to establish provenance.

```sh
python3 -B tools/txroots/check.py docs/tx-roots.json
python3 -B tools/txroots/check.py --reference docs/tx-roots.json docs/tx-roots-optimized.json
```
