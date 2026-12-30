# Serving overlapping Snap account and storage ranges

## Account pages at 950e30d

[The account change](https://github.com/alt-research/eth-cpp/commit/950e30d28021f32e7c4aea2baef7154d3c98a3f4)
lets account pages borrow the same verified nodes as storage ranges.
Each request still checks the recent canonical root and constructs its
own proof. Trie node requests bypass this cache.

In a [direct comparison](peer-accounts-950e30d.json) with the storage-only
build, account throughput improved **24.5%**. The three pages together
took 0.643 ms per pass, down from 0.829 ms. The new build won 25 of 28
pairs. Both sessions favored the change, at 1.245× and 1.252×. Storage
throughput was essentially unchanged at 0.998×, with 14 wins per build.
Each side returned 1,120 checked replies.

The [new Geth comparison](client-comparison.md#peer-serving) used the
same 39 queries and 2,184 timed replies per provider. C++ won all 28
account and all 28 storage pairs. The mixed median was **0.996×**
with a middle half of 0.960–1.142×. C++ won 13 of 28 pairs. Geth
served headers, bodies, access lists and bytecodes faster. The modest
mixed lead in the earlier two runs did not persist.

For this comparison the executable was built on `03034f6` with the
source change committed in `950e30d`. Use the commands below with the
storage-only executable as the old build and the account change as the
new build. Run the Geth-first session first for the new build. The
direct test alternates servers on every request and compares both
sets of proof bytes with Geth's digests.

## Storage ranges at d7fb9e7

C++ served the repeated 1,814-slot query faster than Geth in all 56
paired observations across two runs. Previously it lost all 56 on the
same fixture. In the repeat, median C++ time per request fell from
5.42 ms to 1.82 ms. The mixed result is closer. C++ won 18 of 28 pairs
in each run, with the middle half spanning wins and losses.

## Change and limits

Geth [iterates storage](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/handlers.go#L172-L264)
and Ethrex [uses a bounded view of the requested state](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/snap/server.rs#L151-L270).
In C++, each new request used to discard its table of verified trie
nodes, so overlapping ranges paid to read and hash the same rows again.

[The change](https://github.com/alt-research/eth-cpp/commit/d7fb9e7bfd60c194b6ffc0ca8b89994fe8bb0166)
shares the existing [committed read cache](../src/database.cpp) with
storage range requests. The server checks the root against the recent
canonical chain and retention floor on every request. It authenticates
each missing node, walks the range and rebuilds the reply and any proof.
The cache holds up to 4,096 objects and 2 MiB of allocated value buffers.
Writes invalidate reuse. Pending, overlay and in-flight write contexts
bypass it. A failed walk or an oversized set drops the retained nodes.
There is no additional cache budget.

This favors repeated ranges without intervening writes. A new state
or a walk too large for the cache can pay the full read cost. Storage
requests and RPC can evict one another's entries. Measurements here
cover warm peer serving on an unchanged head. They do not determine
cold sync speed, or RPC tail latency during simultaneous peer traffic.

## Results

The [raw observations](peer-storage-d7fb9e7.json) include both C++ builds,
all paired times and request order, executable hashes and reply digests.
Each row below covers two sessions of 14 pairs on a shared Apple M3 Pro.
Rates are independent medians. Speed is the median paired C++ throughput
divided by Geth throughput. The interval shows the 25th and 75th percentiles.

| Run | C++ version | C++ slots/s | Geth slots/s | Speed | C++ wins |
| --- | --- | ---: | ---: | ---: | ---: |
| First | Baseline | 353,330 | 645,223 | 0.525× | 0/28 |
| First | Shared reads | 1,005,247 | 651,761 | 1.523× | 28/28 |
| Repeat | Baseline | 334,636 | 643,173 | 0.546× | 0/28 |
| Repeat | Shared reads | 995,881 | 657,202 | 1.561× | 28/28 |

| Run | C++ version | C++ MiB/s | Geth MiB/s | Mixed speed | Middle half | C++ wins |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| First | Baseline | 263.27 | 279.63 | 0.932× | 0.884–1.017× | 8/28 |
| First | Shared reads | 280.76 | 274.56 | 1.042× | 0.956–1.120× | 18/28 |
| Repeat | Baseline | 260.14 | 266.63 | 0.972× | 0.892–1.017× | 9/28 |
| Repeat | Shared reads | 280.55 | 277.55 | 1.037× | 0.954–1.101× | 18/28 |

Storage replies accounted for 211,898 bytes of the 23,023,858 decoded
bytes per mixed pair per provider. Receipt replies accounted for 92.84%.
The [service breakdown](peer-storage-d7fb9e7.json) still favors
Geth on headers, bodies, access lists and bytecodes. Account rates
dropped from 81,295 to 71,120 per second in the first run and from
76,672 to 70,792 in the repeat. The new client still won 28/28 account
pairs against Geth in each run. The storage change leaves the account
path untouched. These two C++ builds ran in separate sessions against Geth.

We also [paired the C++ binaries directly](peer-storage-direct-d7fb9e7.json)
on one storage query and three account pages, alternating providers and
reversing the order on each of ten passes. Each provider answered 1,120
timed requests over 28 pairs. All four replies, including the account
proofs, matched the pinned Geth digests. Storage throughput improved
2.813× and won all 28 pairs. Account throughput fell 2.33% and won
8 of 28 pairs. Both session medians showed the same direction for each
service. These observations motivated testing the same cache on account
pages.

## Reproduction

We used the [peer benchmark setup](peer-serving.md#reproduction), with
two workers per client. The baseline was `b2d33bf`. The new executable
was built on `96b2344` with exactly the changes committed in `d7fb9e7`.
Both use Release with NATIVE and BOGOTA off. Every pair alternates
providers inside each query, then reverses order on the second pass.
Two sessions per build give 2,184 checked responses per provider per
run. The first eight seconds of the first session overlapped other
local checks. The repeat began after the local tests completed and
reversed the order of builds. All sessions are included.

Set `old`, `new`, `helper` and `snappeer` to the executable paths.

```bash
export GOMAXPROCS=2 GOWORK=off GOPROXY=off
measure_storage() {
    local label=$1 binary=$2
    shift 2
    python3 tools/peer_serve_bench.py run "$binary" "$helper" "$snappeer" \
        --interleave --repetitions 2 "$@" >"$label.json"
}
measure_storage old-a "$old"
measure_storage new-b "$new" --geth-first
measure_storage new-a "$new"
measure_storage old-b "$old" --geth-first
for variant in old new; do
    python3 tools/peer_serve_bench.py combine "$variant-a.json" "$variant-b.json"
done
python3 tools/peer_body_cache_bench.py wire "$old" "$new" "$helper" --interleave --snap
```

The new executable also passed the two Snap suites below, including
shared roots, distinct slot values, restart, pivot rewind and rollback.
[Core tests](../tests/core.cpp) check that missing children discard
a partial walk and that writes and both cache bounds invalidate reuse.

```sh
python3 tests/snap.py "$new" "$helper" --shared-storage
python3 tests/snap.py "$new" "$helper"
```
