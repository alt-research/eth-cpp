# Transaction and receipt lookup by hash

Caching serialized results cut median paired latency by **14.95% for repeated
transactions** and **19.96% for repeated receipts**. The candidate beat both
the previous build and Geth in every warm round. First lookups cost slightly
more than before, a median paired increase of 0.63% and 0.61% respectively.

| HTTP lookup | Previous µs | Candidate µs | Geth µs | Faster than previous | Faster than Geth |
| --- | ---: | ---: | ---: | ---: | ---: |
| Transaction, repeated | 99.37 | 84.78 | 90.00 | 72/72 | 72/72 |
| Receipt, repeated | 103.90 | 83.00 | 100.28 | 72/72 | 72/72 |
| Transaction, distinct | 102.55 | 103.25 | 127.98 | 25/72 | 41/72 |
| Receipt, distinct | 111.18 | 112.44 | 138.26 | 16/72 | 49/72 |

## What changed

Ethrex [resolves the canonical transaction location](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/storage/store.rs#L6619-L6640)
before [reusing serialized results](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/transaction.rs#L625-L661).
Its [cache](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/cache.rs#L328-L371)
identifies each result by block hash and transaction position.

The C++ implementation retains up to 256 mined transaction IDs and at most
8 KiB each for the transaction and receipt, for a total of 4 MiB of JSON
plus bookkeeping. Every lookup rechecks the canonical owner, the position
when indexed and the receipt retention boundary when applicable. This
allows a transaction to move to another block after a reorg. Pending and
missing results bypass the cache. Single requests supply their own IDs.
Batches still use the ordinary JSON path.

## How to read the measurements

The [driver](../tools/geth_state_bench.py) loaded the same
[600-block chain](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata)
on fresh nodes in all six startup orders on a shared Apple M3 Pro. C++ used
two jobs. Geth used two Go processors and its default cache. For each method
the first pass read 384 distinct hashes in 12 rounds of 32. The driver then
primed 32 hashes spread across the chain and read them in 12 rounds of 96.
It alternated the two methods between rounds and rotated client order
between requests. All 18,432 timed results per client matched exactly
across 770 unique requests.

[Round means and executable digests](rpc-transactions.json) cover all six
starts. The table shows medians of those means. Percent changes use paired
rounds. Each timer covers sending a pre-encoded request through reading
the response body over persistent loopback HTTP. Decoding and validation
run outside the timer. The chain fits in memory and stays fixed. First
lookups can benefit from import and earlier reads. These serial trials
leave concurrent traffic, cold disks and comparisons with Ethrex unmeasured.

## Reproduce

The baseline source was `d61e600220104907884ad4fd310a7e9929289d22`.
The candidate used only the transaction cache change from `447914e8fe5e5a1b2d7528184d5013486f1bad91`.
Both measured executables carry the earlier `d72e7e7c` build label because
the baseline was assembled before its commit. Its source matched the
committed tree. The original candidate diff against that baseline had
SHA-256 `ac973376c9cbc76737ad9d77714273bbcf96a8bd9c21b88c53f21e2f94e97fd6`.

Run from the repository root with the pinned Geth checkout and Go 1.27.4.

```sh
set -eu
base=d61e600220104907884ad4fd310a7e9929289d22
change=447914e8fe5e5a1b2d7528184d5013486f1bad91
tmp=$(mktemp -d)
for name in base fix; do
    mkdir "$tmp/$name"
    git archive "$base" | tar -x -C "$tmp/$name"
done
git diff --binary "$change^" "$change" | (cd "$tmp/fix" && git apply --no-index -)
for name in base fix; do
    cmake -S "$tmp/$name" -B "$tmp/build-$name" -DCMAKE_BUILD_TYPE=Release \
        -DBOGOTA=OFF -DNATIVE=OFF -DETHCPP_ARCHIVE_REVISION=d72e7e7c
    cmake --build "$tmp/build-$name" --target eth-cpp -j2
done
(cd .cache/refs/go-ethereum && GOMAXPROCS=2 go build -mod=readonly -p 2 -o "$tmp/geth" ./cmd/geth)
python3 tools/geth_state_bench.py --transactions "$tmp/build-base/eth-cpp" \
    "$tmp/build-fix/eth-cpp" "$tmp/geth"
```
