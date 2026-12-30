# Full blocks and block receipts over HTTP

Reusing serialized replies reduced median paired latency by **16.52% for
repeated full blocks** and **9.72% for repeated block receipts**. The
candidate beat the previous build and Geth in all 72 warm rounds for both
methods. Distinct lookups slowed by 0.82% and 0.74% respectively against
the previous build. That regression appeared in all six startup orders.

| Query | Previous µs | Candidate µs | Geth µs | Faster than previous | Faster than Geth |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full block, repeated | 109.09 | 91.15 | 107.58 | 72/72 | 72/72 |
| Block receipts, repeated | 104.15 | 93.99 | 99.83 | 72/72 | 72/72 |
| Full block, distinct | 108.72 | 109.54 | 134.73 | 22/72 | 57/72 |
| Block receipts, distinct | 104.22 | 105.27 | 149.62 | 17/72 | 72/72 |

## How the lookup stays current

Ethrex resolves block selectors before reusing [serialized full blocks](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/block.rs#L111-L142)
and [block receipts](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/block.rs#L393-L433).
The C++ implementation uses the same approach. It resolves the current block
hash, enforces any canonicality requirement and checks history availability
on every request. It also compares the stored block and sender bytes and,
for receipts, the receipt bytes with the original inputs. A changed row
goes through validation again.

The two kinds of replies occupy separate slots. Each slot holds at most
16 KiB including input rows and serialized JSON. Across 512 slots this
bounds retained payloads to 8 MiB plus bookkeeping. Pending proposals,
hash-only replies, batches and historical archives keep their existing
paths. Regression tests cover equal-height reorgs, explicit detached
hashes, canonical-only queries, changed body headers and receipt counts.

## Measurement and limits

On 2026-12-30, the three clients ran from 12:43:50 to 12:44:20 UTC on a
shared Apple M3 Pro during a reserved benchmark window. C++ used two jobs
and Geth used two Go processors with its default cache. Fresh nodes in all
six startup orders imported the same [600-block Geth fixture](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata).

The first pass per method used 384 distinct populated heights, in 12 rounds
of 32. The driver then warmed 32 heights spread across the chain and
repeated them in 12 rounds of 96 queries. It alternated method order and
rotated client order between calls. All 18,432 timed results per client
matched across 770 unique requests. Each timer covered sending a pre-encoded
request and receiving the full body over persistent loopback HTTP. JSON
decoding and comparison ran outside the timer. Table entries are medians
of round means. Percentages are medians of paired changes per round.

The chain fits in memory and stays fixed. Earlier reads and imports can
warm the disk cache even during the first pass. Large blocks can exceed
the retention limit. These results leave concurrent traffic, live writes,
mainnet state and relative speed against Ethrex unmeasured.

## Reproduce from clean sources

Both binaries started from a private archive of
`ad847766c73e063c57f7118241151fe30916c499` and report that revision.
The candidate added only the block reply patch. The commands below extract
that patch from `03eefe18ec70293e258f19fa2aee99f8819c3d9e`, excluding
the intervening history importer change. We verified that all five
reconstructed files match the measured candidate byte for byte.

[Samples and SHA-256 hashes](rpc-blocks.json) include each executable,
the changed files in both archives, the original patch, benchmark code and
all six upstream fixture files. The original trial supplied the two block
workloads to the transaction benchmark. The [public driver](../tools/geth_state_bench.py)
now exposes them with `--blocks`. An offline replay verified identical
request sequences and round calculations for every startup order.

Run from the repository root with the pinned Geth checkout and Go 1.27.4.

```sh
set -eu
base=ad847766c73e063c57f7118241151fe30916c499
change=03eefe18ec70293e258f19fa2aee99f8819c3d9e
tmp=$(mktemp -d)
for name in base fix; do
    mkdir "$tmp/$name"
    git archive "$base" | tar -x -C "$tmp/$name"
done
git diff --binary "$change^" "$change" | (cd "$tmp/fix" && git apply --no-index -)
python3 - "$tmp" <<'PY'
import hashlib, json, subprocess, sys
from pathlib import Path
report = json.loads(Path("docs/rpc-blocks.json").read_bytes())
source = report["provenance"]
for name, files in source["source_sha256"].items():
    for path, digest in files.items():
        data = (Path(sys.argv[1]) / name / path).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest, path
for name, digest in source["fixture_sha256"].items():
    ref = report["geth_revision"] + ":" + source["fixture_directory"] + "/" + name
    data = subprocess.check_output(["git", "-C", ".cache/refs/go-ethereum", "cat-file", "blob", ref])
    assert hashlib.sha256(data).hexdigest() == digest, name
PY
for name in base fix; do
    cmake -S "$tmp/$name" -B "$tmp/build-$name" -DCMAKE_BUILD_TYPE=Release \
        -DBOGOTA=OFF -DNATIVE=OFF -DETHCPP_ARCHIVE_REVISION=ad847766
    cmake --build "$tmp/build-$name" --target eth-cpp -j2
done
(cd .cache/refs/go-ethereum && GOMAXPROCS=2 go build -mod=readonly -p 2 -o "$tmp/geth" ./cmd/geth)
python3 tools/geth_state_bench.py --blocks "$tmp/build-base/eth-cpp" \
    "$tmp/build-fix/eth-cpp" "$tmp/geth"
```
