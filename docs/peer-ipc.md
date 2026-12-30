# ETH receipt serving over local RLPx sockets

Increasing the send queue between eth-c++ and its RLPx helper cut the median time for six ETH/72 receipt requests from **30.10 to 19.94 ms**. The updated client was faster in all 28 paired loopback trials on an Apple M3 Pro. The separate comparison with Geth was inconclusive.

Both binaries used [ad84776](https://github.com/alt-research/eth-cpp/commit/ad847766c73e063c57f7118241151fe30916c499). Only the second included the [socket change from 58c4e54](https://github.com/alt-research/eth-cpp/commit/58c4e546ab9f23444f8aad8a330ca022be9af641). Its two changed files match that commit byte for byte. The published branch also includes the archive cache budget and full RPC reply cache from 05e36bd and 03eefe1. Both are absent from this experiment.

## Where the time went

The C++ process hands uncompressed frames to its Go helper over a local socket pair. The [helper](../tools/geth/rlpx/main.go) reads the payload before [Geth compresses and encrypts it](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/p2p/rlpx/rlpx.go#L207-L261). On this Mac the default send and receive buffers were each 8 KiB. A nonblocking 1 MiB send on a fresh pair accepted just 8 KiB. Increasing only the receive buffer made no difference. Increasing only the send buffer to 256 KiB allowed a 256 KiB burst.

In a separate instrumented build, a 10,454,251-byte local send needed 1,277 poll/write iterations at the default size and 12 with the larger buffer. The [transport](../src/peer.hpp) now requests 256 KiB on each local sender with a smaller reported queue. The kernel can adjust or reject that hint. A busy socket can hold more queued data. Remote socket settings, compression, deadlines and validation are unchanged.

## Paired trials

[The raw observations and digests](peer-ipc.json) cover two 14-pair sessions with reversed startup order and alternating first provider. Each fresh memory store imported the same [600-block Geth fixture](peer-serving.md) and warmed up once. Each trial ran four passes. Each pass returned 612 receipts and 10,688,009 decoded RLP bytes in six requests. All 672 timed responses per build matched the Geth oracle byte for byte, including IDs and continuation boundaries.

| Scope | Before ms/pass | After ms/pass | Paired speed ratio | Middle 50% | After wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| First split reply | 27.567 | 17.682 | 1.549× | 1.134–1.877× | 28/28 |
| Continuation | 1.161 | 0.992 | 1.187× | 1.060–1.217× | 27/28 |
| Four smaller replies | 1.344 | 1.330 | 1.017× | 0.959–1.055× | 17/28 |
| All six replies | 30.104 | 19.937 | 1.499× | 1.120–1.787× | 28/28 |
| Combined serving CPU | 16.486 | 6.764 | 2.482× | 1.319–3.434× | 28/28 |

Throughput rose from 338.6 to 511.3 decoded MiB/s. Each wall timer covered a prepared request through the complete reply, one outstanding request at a time, including local IPC, RLPx and the Python reader. Validation followed the timer. CPU measurements used macOS process user and system ticks for the C++ server and its Go helper across each pair, including incidental background work. Multiply ticks by 125/3 for nanoseconds. The client requesting the data is excluded from CPU counts. Each column uses independent medians. Speed ratios divide elapsed time before by elapsed time after within each pair. Quartiles use inclusive interpolation.

## Separate Geth comparison

The [seven-workload benchmark](../tools/peer_serve_bench.py) ran the same updated binary against Geth. The second session reversed the starting order. The first workload rotated between pairs. Every provider returned 3,276 exact responses over 28 pairs, each with three passes of 39 requests. Ratios divide Geth time by eth-c++ time.

| Workload | eth-c++ per second | Geth per second | Paired ratio | Middle 50% | C++ wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Receipts | 29,803 | 27,113 | 1.116× | 0.918–1.311× | 16/28 |
| All exchanges | 1,076 | 1,152 | 0.937× | 0.710–1.165× | 14/28 |

Geth still led in headers, bodies, access lists, bytecodes and storage. The two receipt sessions each had eight C++ wins. This fixture is dominated by one near-limit reply. The result applies to warm single-peer loopback on macOS. Linux socket defaults, cold stores, public peers and mainnet synchronization need separate measurements.

## Reproduction

Start at the repository root with the pinned Geth checkout, dependencies and Go helpers in a fresh `out` directory as in [the peer benchmark](peer-serving.md#reproduction). These commands reproduce the two wall-clock comparisons. The direct comparison uses the shared timer to sum the six exchanges. The original driver additionally recorded each exchange and sampled server process clocks outside the timers.

```sh
set -eu
base=ad847766c73e063c57f7118241151fe30916c499
change=58c4e546ab9f23444f8aad8a330ca022be9af641
export GOMAXPROCS=2 GOWORK=off GOPROXY=off GIT_NO_LAZY_FETCH=1
for version in before after; do
    mkdir "$out/$version"
    git archive "$base" | tar -x -C "$out/$version"
done
git diff "$change^" "$change" | patch -d "$out/after" -p1
for version in before after; do
    cmake -S "$out/$version" -B "$out/$version/build" -GNinja \
        -DCMAKE_BUILD_TYPE=Release -DNATIVE=OFF -DBOGOTA=OFF \
        -DETHCPP_ARCHIVE_REVISION=ad847766 -DETHCPP_SCCACHE=ON
    cmake --build "$out/$version/build" --target eth-cpp -j2
done

PYTHONPATH=tools python3 - "$out" >"$out/direct.json" <<'PY'
from contextlib import ExitStack
from pathlib import Path
import json, select, statistics, subprocess, sys, tempfile, time
import peer_serve_bench as b

out = Path(sys.argv[1]).resolve()
helper, geth = out / 'eth-rlpx', out / 'snappeer'
ref = json.loads(Path('docs/peer-ipc.json').read_text())
assert ref['geth'] == b.g.reference_pins()['ethereum/go-ethereum']
def load(name):
    return b.g.read_blob(Path('.cache/refs/go-ethereum'), ref['geth'],
                         b.g.SOURCE + '/' + name, text=False)

chain, genesis = load('chain.rlp'), load('genesis.json')
assert b.digest(chain) == ref['fixture_sha256'] and b.digest(genesis) == ref['genesis_sha256']
payloads = [p['params'][0] for p in json.loads(load('newpayload.json'))]
head = b.data(ref['head'])
plan, rows = {}, []
with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
    root = Path(tmp)
    (root / 'chain.rlp').write_bytes(chain)
    (root / 'genesis.json').write_bytes(genesis)
    node = stack.enter_context(subprocess.Popen([geth, 'serve', root], text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE))
    stack.callback(node.stdin.close)
    print(json.dumps(dict(Height=600, Missing=[])), file=node.stdin, flush=True)
    assert select.select([node.stdout], [], [], 40)[0]
    replay = json.loads(node.stdout.readline())
    assert b''.join(b.data(r['Block']) for r in replay['blocks']) == chain
    with b.connection(helper, replay['enode'], 600, head) as (sock, status):
        assert status.hex() == ref['status']
        b.plan_receipts(sock, plan, replay['blocks'], payloads)
assert node.returncode == 0
assert [b.digest(q[3]) for q in plan['receipts']] == [
    q['response_sha256'] for q in ref['direct']['queries']]

for first in [('before', 'after'), ('after', 'before')]:
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        spec, fixture = root / 'genesis.json', root / 'chain.rlp'
        spec.write_bytes(genesis)
        fixture.write_bytes(chain)
        flags = ['--testing', '--fixture-chain', fixture, '--transport', helper,
                 '--p2p-port', '0', '--jobs', '2']
        sockets, cache = {}, {}
        for name in first:
            (root / name).mkdir()
            exe = out / name / 'build/eth-cpp'
            rpc = stack.enter_context(b.g.start(root / name, exe, spec, flags, keep_alive=True))
            tip = rpc('eth_getBlockByNumber', 'latest', False)
            assert tip['hash'] == ref['head'] and tip['stateRoot'] == ref['state_root']
            url = rpc('admin_nodeInfo')['enode']
            sockets[name], status = stack.enter_context(b.connection(helper, url, 600, head))
            assert status.hex() == ref['status']
        b.run_trial(sockets, plan, cache, -1, 1, first)
        for i in range(14):
            time.sleep(1.10)
            row = b.run_trial(sockets, plan, cache, i, 4, first[::-1] if i % 2 else first)
            assert row['bytes']['receipts'] == 4 * ref['direct']['reply_bytes_per_pass']
            rows.append(row)
ratios = [r['ns']['before']['receipts'] / r['ns']['after']['receipts'] for r in rows]
print(json.dumps(dict(rows=rows, quartiles=statistics.quantiles(ratios, method='inclusive'))))
PY

after="$out/after/build/eth-cpp"
python3 tools/peer_serve_bench.py run "$after" "$out/eth-rlpx" "$out/snappeer" >"$out/first.json"
python3 tools/peer_serve_bench.py run "$after" "$out/eth-rlpx" "$out/snappeer" --geth-first >"$out/second.json"
python3 tools/peer_serve_bench.py combine "$out/first.json" "$out/second.json" >"$out/mixed.json"
```

The JSON records the SHA-256 digest of the mixed benchmark's `hashes` object serialized with Python `json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode()`. In the mixed arrays, `first` uses `cpp` for the updated client.
