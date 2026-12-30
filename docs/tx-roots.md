# Transaction trie roots across three clients

On 115 mainnet blocks containing 30,877 transactions, C++ produced and checked transaction roots at **1.030× Erigon’s rate and 2.133× Geth’s rate**. C++ led in all 18 rounds against each reference. These times cover trie construction from signed envelopes in memory. Execution, database writes and initial sync have separate [performance results](client-comparison.md).

## Replay blocks and inline index keys

| Corpus | Passes per sample | C++ ms | Erigon ms | Geth ms | C++ vs Erigon | C++ vs Geth |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mainnet 26,687,151–26,687,265 | 4 | 31.478344 | 32.569531 | 67.465719 | 1.030× (18/18) | 2.133× (18/18) |
| Geth fixture | 500 | 0.136574 | 0.312006 | 0.396613 | 2.258× (18/18) | 2.900× (18/18) |

The [new run](tx-roots-replay.json) used the same Go executables as the earlier CMake comparison. C++ used the source committed as `637f5f2`, built on `b920f87` with the trie changes applied. The CMake target’s trie object matched the direct comparison’s inline variant byte for byte. Every implementation rejected a deliberately incorrect root on a nonempty block from each corpus. We used two untimed passes, then rotated through all six orders three times per corpus.

The 115 blocks came from the [stateless replay witnesses](replay-fa2f34a.json). They contained 26,781,569 bytes of signed transactions, with up to 548 transactions and 569,233 transaction bytes per block. The driver verifies a SHA-256 digest over the concatenated block RLP and checks parent continuity before extracting transactions. When given the witness directory it also verifies the combined digest of all 115 witness files. All three implementations checked every root on every pass.

### Isolating the key changes

The earlier optimized code built a string of nibbles for each transaction index. Following Erigon’s fixed-size index example, C++ now encodes the nibbles into an array inside each leaf. A single transaction can bypass the leaf vector and recursive traversal altogether. Its key is always RLP(0), or `0x80`.

| Corpus | Baseline ms | Singleton only ms | Both changes ms | Both vs baseline | Wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Mainnet 26,687,119–26,687,122 | 0.696410 | 0.696591 | 0.689674 | 1.010× | 17/18 |
| Geth fixture | 0.149303 | 0.136809 | 0.135382 | 1.102× | 18/18 |

The [direct run](tx-roots-keys.json) compared three C++ executables with the same adapter and Release library. Each used its own trie object, compiled with the library flags through sccache. The baseline used `72489d6`. The singleton variant added only the one-element case from `637f5f2`. The inline variant used the whole change. Each process completed eight warmups and then 120 mainnet passes or 500 Geth passes. The singleton shortcut alone gave 1.092× on the Geth fixture, where 553 of 600 blocks have one transaction. All four mainnet blocks have multiple transactions. The singleton-only result there was 1.000×. A [second run](tx-roots-keys-repeat.json) with the same three binaries measured 1.007× and 1.108× for both changes together on four mainnet blocks and the Geth fixture, respectively.

## Direct C++ comparison

| Corpus | Passes per sample | Original ms | Optimized ms | Paired throughput | Optimized wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Geth fixture | 500 | 0.153480 | 0.148708 | 1.023× | 22/24 |
| Mainnet | 120 | 0.738527 | 0.695995 | 1.062× | 24/24 |

The [paired samples](tx-roots-crossover.json) used the same two executables and validated inputs as the original and optimized reference comparisons. Each pair ran one process per executable, alternating which ran first. The ratio is the median of original time divided by optimized time within each pair. With the original executable first, the ratios were 1.021× and 1.062× respectively. With the optimized one first they were 1.033× and 1.065×. Only these 48 pairs directly compare the two C++ executables. They measure the combined changes.

## CMake target against the references

| Corpus | Passes per sample | C++ ms | Erigon ms | Geth ms | C++ vs Erigon | C++ vs Geth |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Geth fixture | 500 | 0.150286 | 0.308480 | 0.387910 | 2.055× (18/18) | 2.592× (18/18) |
| Mainnet | 120 | 0.696616 | 0.718803 | 1.525637 | 1.032× (18/18) | 2.192× (18/18) |

The [CMake run](tx-roots-cmake.json) used the `tx-root-bench` executable from revision `5533284`. Its adapter and trie object files matched the optimized objects byte for byte. The linked executable had a different SHA-256 digest and was measured separately. On mainnet, Erigon beat the original C++ implementation in 33 of 36 rounds. In all three-client rounds with the optimized code, C++ led both references on both corpora.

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

Times are the median milliseconds per pass over the entire corpus. In the three-client tables the last two columns give the median of each round’s reference time divided by C++ time, followed by C++ wins. Ratios above 1 favor C++. The first session used short samples. Every later session used longer loops. The ratio against Geth on its own fixture fell from 3.017× in the longer original session to 2.765–2.769× in the optimized runs and 2.592× in the CMake run. Geth’s own times varied substantially, especially on mainnet. Four blocks on one host provide limited evidence for other workloads.

## Method

Each helper starts with an ordered list of signed transaction envelopes already in memory. It constructs a fresh transaction trie root and checks it against the original block header on every pass. Each number covers one whole corpus. This comparison excludes network, JSON parsing, process startup, transaction decoding, signature verification, EVM execution, state updates and storage. It does not estimate block import or live sync speed.

* C++ calls [ordered_root](../src/trie.cpp). The direct comparison used sccache and the existing AppleClang 21 Release library reporting revision `ee286b1e`, with `-O3 -mcpu=native` and Bogota enabled. The original trie code was unchanged at `8f4b644`. The optimized and CMake runs used the trie code committed as `2fff12c`.
* [Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/types/hashing.go#L36-L43) passes [BinaryTransactions](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/types/transaction.go#L153-L162) to `types.DeriveSha`, which calls its [list-root implementation](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/commitment/trie/list_root.go#L105-L171).
* [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/types/hashing.go#L108-L151) calls `types.DeriveSha` with a resettable StackTrie and an adapter writing the same raw signed bytes. Both Go helpers used Go 1.27.4 defaults on arm64 with `GOMAXPROCS=1`. The C++ routine is single-threaded.

The Apple M3 Pro ran macOS 27.2.1 on a shared machine without CPU affinity. Each round started one process per implementation in sequence. In each three-client session, all six possible orders ran three times per corpus. A process first checked eight untimed passes (two in the 115-block comparison), then measured the complete loop including equality checks with a monotonic clock. The [original](tx-roots.json) and [optimized](tx-roots-optimized.json) samples give all elapsed times in nanoseconds, process orders, input and binary SHA-256 digests. Those two runs used identical corpora, Go binaries and adapter sources.

The Geth fixture covers heights 1–600 and 612 transactions. It includes 45 empty blocks, 553 singletons and two other blocks containing 3 and 56 transactions respectively. The harness compares every block hash and transaction with the pinned `newpayload.json`. The four mainnet blocks 26,687,119–26,687,122 contain 82, 422, 239 and 250 transactions. All four witness files must match [the earlier input digests](native-trie.json). The adapter checks RLP round trips and parent continuity. Each three-client session first requires an intentionally wrong root to fail on every implementation. The direct comparison reused the validated transaction lists and checked the executable and input digests before timing.

## Implementation and build

Erigon’s [list builder](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/commitment/trie/list_root.go#L52-L188) keeps index keys in fixed arrays, computes neighboring prefix depths and recycles bounded leaf buffers with space for the RLP header. The C++ change reuses one encoding buffer per ordered root and appends hashed children directly into the parent. It also emits the compact byte for paths of zero or one nibble and generates index nibbles directly for indices 0 through 127. It retains the recursive traversal, omission of empty values and the 32-byte threshold for hashing child nodes. The timing data cannot isolate which changes matter. No input block reached Erigon’s 1 MiB parallel hashing threshold.

The two C++ executables in the direct comparison used the existing Release library and the Ninja commands for `geth-import-bench`. The original adapter object came from `tools/txroots/main.cpp` with that target’s compile flags. For the optimized executable, the only new object came from `src/trie.cpp`, compiled through sccache with the execution library’s flags. The link command replaced the benchmark’s object with the unchanged adapter object followed by the new trie object, ahead of `libexecution.a`. All other link arguments stayed unchanged. The optimized results record the two objects and archive by SHA-256. The separate CMake run used the Release target through sccache with `NATIVE=ON` and `BOGOTA=ON`.

## Reproduction

Use clean reference checkouts at [the pinned revisions](../references.lock), cached Go modules and a configured Release build with `-DNATIVE=ON -DBOGOTA=ON -DETHCPP_SCCACHE=ON`. Use the `tx-root-bench` target at `608ea88` for the original implementation and `2fff12c` for the optimized one. For the CMake repeat, use `5533284` with just the first optimized session. The target builds the adapter and library together. Set `BLOCKS` to the directory holding the four witness JSON files. Omit `--blocks "$BLOCKS"` for the Geth corpus alone.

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

For the direct comparison set `OLD` and `NEW` to the two C++ executable paths. Run the current [crossover driver](../tools/txroots/crossover.py) from a checkout with both corpora available. It reconstructs the transaction lists before timing and requires the same input digests as the original comparison. Rebuilt executables can have different hashes.

```sh
python3 -B tools/txroots/crossover.py --run "$OLD" "$NEW" --blocks "$BLOCKS" > "$out/crossover.json"
```

For the 115-block run use the CMake target at `637f5f2` and set `REPLAY` to the witness directory or its concatenated block RLP file. To repeat the three-way C++ comparison set `BASE`, `INLINE` and `SINGLETON` to the corresponding benchmark executable paths described above.

```sh
python3 -B tools/txroots/run.py build/tx-root-bench "$out" --replay "$REPLAY" \
    --cycles 3 --warmup 2 --small 500 --large 4 > "$out/replay.json"
python3 -B tools/txroots/check.py --reference docs/tx-roots-replay.json "$out/replay.json"
python3 -B tools/txroots/keys.py --run "$BASE" "$INLINE" "$SINGLETON" --blocks "$BLOCKS" > "$out/keys.json"
python3 -B tools/txroots/keys.py --check "$out/keys.json"
```

To audit all published records with the current checker, run the commands below. The optional reference check compares client pins and corpus metadata while allowing different executable hashes between builds. Reproducing the inputs and compiling the helpers independently remain necessary to establish provenance.

```sh
python3 -B tools/txroots/check.py docs/tx-roots.json
python3 -B tools/txroots/check.py --reference docs/tx-roots.json docs/tx-roots-optimized.json
python3 -B tools/txroots/check.py --reference docs/tx-roots.json docs/tx-roots-cmake.json
python3 -B tools/txroots/crossover.py --check
python3 -B tools/txroots/check.py docs/tx-roots-replay.json
python3 -B tools/txroots/keys.py --check
python3 -B tools/txroots/keys.py --check docs/tx-roots-keys-repeat.json
```
