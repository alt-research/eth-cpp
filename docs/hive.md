# Running a C++ client in Docker Hive

Run these commands on Linux with Docker, git, Go, flock and a built client. Keep the
test containers on an isolated bridge. Their standard Hive JWT is public.
The test launcher supports in-memory fixture import, legacy Engine versions,
loopback tracing and a real ETH listener. The adapter forwards requests to
the node and returns its answers unchanged. It passes the simulator's fork
parameters into the genesis configuration and maps `HIVE_BOOTNODE` to static
peers on the private bridge.

```sh
python3 tools/references.py --only ethereum/go-ethereum --only ethereum/hive
root=$PWD
(cd .cache/refs/go-ethereum && CGO_ENABLED=0 go build -mod=readonly \
    -o "$root/build/eth-rlpx" "$root"/tools/geth/rlpx/*.go)
bash tools/hive/run.sh .cache/refs/hive build/eth-cpp build/eth-rlpx rpc-compat graphql
```

Omit the suite names to also run `engine-api`, `engine-auth`,
`engine-exchange-capabilities`, `engine-withdrawals`, `engine-cancun`, `sync` and `snapsync`.
The script makes an isolated git archive of the [pinned simulator](https://github.com/ethereum/hive/tree/28abc34dfd2a8199560f0faee3a847a411b88ab4).
RPC compatibility uses the execution-apis pin from [references.lock](../references.lock).
The launcher uses a file lock during Docker image setup. This prevents
concurrent builds from replacing the same image tag. Simulators run
concurrently once their images are ready. Each has its own timeout, log and result
tree under the printed run directory. The default is four parallel cases per
simulator. Set `HIVE_WORKERS` or `HIVE_TIMEOUT` to adjust resource use. GraphQL
runs in order because mutations affect subsequent requests. Any failing
suite produces a nonzero exit status. Check the case names as Hive also
counts launcher and loader tests.

## Nine-suite Linux run at `681ff9f`

On 29 December 2026 UTC, Hive reported **973/978** passing entries in one
unfiltered run with up to three workers per suite. Removing the five Engine loaders, two
application launchers and eleven sync server checks leaves **955/960**
passing cases. Five failures made the run exit nonzero. The figures below
come from the nine completed suite reports for client
`eth-cpp-03a6e325a213a232`, which reported version `eth-cpp/e29f18285914`.

| Suite | Passed / attempted | Cases excluding setup |
| --- | ---: | ---: |
| Engine API | 119 / 119 | 118 / 118 |
| Engine authentication | 8 / 8 | 7 / 7 |
| Capability exchange | 5 / 5 | 4 / 4 |
| Withdrawals | 35 / 35 | 34 / 34 |
| Cancun | 216 / 216 | 215 / 215 |
| RPC compatibility | 471 / 471 | 470 / 470 |
| GraphQL | 49 / 52 | 48 / 51 |
| Full sync | 42 / 42 | 36 / 36 |
| Snap sync | 28 / 30 | 23 / 25 |

The [GraphQL failures](graphql.md) were `07_eth_gasPrice`,
`35_graphql_pending` and `38_eth_sendRawTransaction_transferEther` (Hive
IDs 8, 36 and 39). Snap cases 27 and 29, `sync go-ethereum from besu`
and `sync nethermind from besu`, each timed out after 60 seconds at
head zero. [The receiver logs](#receiver-paths-at-681ff9f) distinguish
state transfer from full execution in the successful cases.

### Nine-suite retest

Two runs on December 29 UTC at [aa37269](https://github.com/alt-research/eth-cpp/commit/aa3726951ea7c56b8fbe93da25c807d4821ba89d)
and [3172ff7](https://github.com/alt-research/eth-cpp/commit/3172ff7d00843711f70436978d454399e35c8d57)
reproduced every suite count above. In each run all 11 full
sync pairings and all nine Snap-mode pairings involving the C++ client
passed. Each client pair counts once even when both ends run eth-cpp.
The same three GraphQL cases and two Besu-source Snap cases failed, so
the runner exited nonzero. The [results file](conformance.json) records
the executable and transport digests for `3172ff7` under `dockerHiveMatrixRetest`.
The receiver path breakdown below describes the earlier run.

The witness-enabled build at [389ed71](https://github.com/alt-research/eth-cpp/commit/389ed716e79c7e6cfa9c37c6f3201c40b1c542cf)
passed **970/978** entries, or **952/960** without setup. Both peer suites
again reached block 3,000 in all 20 pairings involving eth-cpp. The five
Engine suites and RPC compatibility passed in full. GraphQL had the same
three differences. The other five failures were 60-second timeouts with
the receiver at genesis. The simulator logs identify the following pairs.

| Suite | Passed | Source → receiver for each timeout |
| --- | ---: | --- |
| Full sync | 40 / 42 | Reth → Geth, Nethermind → Ethrex |
| Snap mode | 27 / 30 | Nethermind → Ethrex, Besu → Geth, Besu → Nethermind |

The runner exited nonzero. `dockerHiveWitnessRetest` in the [results file](conformance.json)
records the executable hashes, all nine counts and all eight failures.

The [Bogota trace build](https://github.com/alt-research/eth-cpp/commit/c7346f371dac7c7a902e36f223b875d5b698229b)
passed **972/978** entries, or **954/960** without setup. All 383 Engine
and 471 RPC entries passed, along with 11 full and nine Snap-mode pairings
involving eth-cpp. GraphQL again differed on gas price, pending state and
replacement. The other three failures were one-minute timeouts at genesis.
Nethermind served Ethrex for full sync, and Besu served Geth and Nethermind
in Snap mode. The runner exited nonzero. See `dockerHiveParityRetest` in
the [results file](conformance.json) for suite totals and binary digests.

The [lookup and RLP build](https://github.com/alt-research/eth-cpp/commit/aa74f40536dd8e7bd844550de7630da30f1125d9)
also passed **972/978** entries and all 20 eth-cpp peer pairings. All
full-sync pairs succeeded. The same three external pairs timed out at
genesis, this time all in Snap mode. The three GraphQL differences were
unchanged. See `dockerHiveLookupRetest` for all nine counts.

The [59cf09d run](https://github.com/alt-research/eth-cpp/commit/59cf09d4feb4e3c04bfd5d8cd1fde6311f80b593)
passed **973/978** entries, or **955/960** excluding setup. All 383 Engine
and 471 RPC entries passed. All 20 pairings with eth-cpp passed. Snap
transfers from Besu to Geth and Nethermind timed out at head zero after
one minute. GraphQL still differed on gas price, pending results and
replacement policy. The runner exited nonzero. See `dockerHiveSnapRetest`
in the [results file](conformance.json).

A further [22ccbf9 run](https://github.com/alt-research/eth-cpp/commit/22ccbf96dde088aa02d651e896d8238d09c0622b) repeated all nine counts, all 20 successful eth-cpp peer pairings and the same five failures. This run used the default GraphQL and transaction pool settings.

The [0f0cb98 run](https://github.com/alt-research/eth-cpp/commit/0f0cb98898509b771b4e94d4fe921a69e37f9005)
passed 972/978 entries, or 954/960 excluding setup. It repeated those
five failures. Full sync from Nethermind to Ethrex also timed out after
one minute at head zero. All 20 eth-cpp pairings, 383 Engine entries
and 471 RPC entries passed. See `dockerHiveStorageRetest` in the
[results file](conformance.json).

The [f7f8ceb run](https://github.com/alt-research/eth-cpp/commit/f7f8cebd083705f838775dc8b3aba9806bf3a02f)
passed the same 972/978 entries including setup, with a different mix
of timeouts. Full sync passed 42/42. Snap passed 27/30 after Ethrex
timed out receiving from Nethermind and Geth and Nethermind timed
out receiving from Besu. All three were still at head zero after one
minute. Every eth-cpp pairing passed. The three GraphQL differences
persisted. See `dockerHiveSparseRetest` in the [results file](conformance.json).

The [637ea57 run](https://github.com/alt-research/eth-cpp/commit/637ea57c5688a662d589824ecab09d65f3847984)
passed 971/978 entries including setup, or 953/960 without it.
All 20 eth-cpp pairings, 383 Engine entries and 471 RPC entries passed.
Ethrex timed out receiving from Nethermind in full and Snap mode.
Geth and Nethermind timed out receiving from Besu in Snap mode.
Each timed out at head zero after a minute. The same three GraphQL
differences remained. See `dockerHiveRangesRetest` in the
[results file](conformance.json).

On December 30 the [e11c794 run](https://github.com/alt-research/eth-cpp/commit/e11c7942182effa577fe065ca60a28d6974f0053)
passed 972/978 entries including setup and 954/960 without it. All 20
eth-cpp sync pairings, 383 Engine entries and 471 RPC entries passed.
Ethrex timed out syncing from Nethermind in full mode. Geth and
Nethermind timed out syncing from Besu in Snap mode. Each stayed at
head zero for one minute. The same three GraphQL differences remained.
See `dockerHiveRecoveryRetest` in the [results file](conformance.json).

## Engine reruns

The December 29 Linux rerun at [682bbed](https://github.com/alt-research/eth-cpp/commit/682bbed49740d8890ca64340ccb26150b6051023)
passed **854/854** entries across the five unfiltered Engine suites and RPC
compatibility. Excluding five Engine loaders and the RPC launcher leaves
848 passing cases. This run covered proposal reuse, payload IDs and stricter
payload decoding. It omitted GraphQL and both sync suites. The binary digests and
counts are in [dockerHiveEngineRetest](conformance.json).

For a targeted Engine rerun, set `HIVE_ENGINE_CASE` to a case-insensitive
Go regular expression matching the test name. The runner records the
filter in the result directory and fails if the simulator ran only its loader.
Omit the variable for a complete run.

```sh
HIVE_ENGINE_CASE='^Blob Transaction Ordering, Multiple Clients' \
    bash tools/hive/run.sh .cache/refs/hive build/eth-cpp build/eth-rlpx engine-cancun
```

The two-client Cancun ordering case reproduced a regression on Linux
at `24d7f8e`. The builder received five of six expected blobs in the first
payload. Both nodes negotiated ETH/72, whose [cell protocol](https://eips.ethereum.org/EIPS/eip-8070)
needs proofs unavailable on the Cancun network. At `ee6a2ff` the nodes
negotiated ETH/71 with Snap/2 and the original Hive case passed. The
filtered report lists two tests including its loader. The [loopback
regression](../tests/cells.py) checks all five payloads, the ten pool
entries and the proof formats independently.

The unfiltered Linux rerun at `ee6a2ff` passed **216/216 Cancun** and
**35/35 withdrawals** entries, including one loader per suite. This
covers 249 cases. The [results file](conformance.json) records the
client and RLPx transport digests in `dockerHiveCancunRetest`.
In the later nine-suite run, Cancun case 7 again passed with both nodes
logging ETH/71 and Snap/2.

The fixture entry point verifies execution commitments but accepts simulated
proof of work. It does not populate a persistent archive. Use the [mainnet
history importer](era1.md) to check real PoW seals. For the exact GraphQL
differences see the [GraphQL report](graphql.md).


## Peer sync

```sh
bash tools/hive/run.sh .cache/refs/hive build/eth-cpp build/eth-rlpx sync snapsync
```

The [pinned simulator](https://github.com/ethereum/hive/tree/28abc34dfd2a8199560f0faee3a847a411b88ab4/simulators/ethereum/sync)
imports the 3,000-block fixture into a source node. A separate receiver gets
only the genesis file and the source enode. It opens an empty on-disk database,
receives a head payload and fork choice, and downloads the missing data over
RLPx. The genesis difficulty reaches terminal total difficulty. The receiver
keeps its original header hash and validates PoS descendants.

Both modes reached
`0xd4a8090b9de16baae99540d32b02b4d970428fb1d07b4ea200bc6bb7894034a0`.
Full sync executed from genesis. Snap verified pivot block 2,935 with state root
`0x64db215e5a32957541408398ee0000ed20860f4d0a807a411f7054d238bcb159`
and executed through block 3,000. The source and receiver both ran eth-cpp.

### Cross-client sync

```sh
HIVE_SYNC_CLIENTS=go-ethereum,ethrex bash tools/hive/run.sh \
    .cache/refs/hive build/eth-cpp build/eth-rlpx sync snapsync
```

The optional comma-separated list adds clients to the two sync suites.
The [result checker](../tools/hive/check_sync.py) requires a server test
for every client and one successful sync for each ordered source and
receiver pair, including self-sync. It fails on skipped builds, missing
tests or duplicates. The runner prints the reported client versions.
Set `HIVE_LOGLEVEL=5` for detailed peer logs.

On Linux, eth-cpp, Geth `v1.17.13-unstable-1f7f30ac` and Ethrex
`v35.0.0-main-bf296277` passed all 12 cases per suite, including nine
ordered peer pairings. Run `python3 tests/hive_sync.py` for the local
report checks.

Geth resolves bootnodes over UDP before dialing.
Only the isolated Hive source with an imported fixture starts the
[discovery helper](../tools/geth/rlpx/bridge.go). It uses the RLPx identity
and answers on the private Docker bridge on port 30303, with discovery
traffic restricted to that subnet. The C++ responder supports Geth's
512-header reverse requests and bounds replies at 1,024 headers or a
soft 2 MiB. The normal node's discovery configuration stays unchanged.

Clients can register for full sync only. For example, the pinned Reth
adapter omits the `eth1_snap` role. To use different lists, set
`HIVE_SNAP_CLIENTS` explicitly. An empty override selects only eth-cpp
for Snap. The default uses the full-sync list.

```sh
HIVE_WORKERS=3 HIVE_TIMEOUT=40m \
HIVE_SYNC_CLIENTS=go-ethereum,ethrex,reth,nethermind,besu \
HIVE_SNAP_CLIENTS=go-ethereum,ethrex,nethermind,besu \
bash tools/hive/run.sh .cache/refs/hive build/eth-cpp build/eth-rlpx sync snapsync
```

### Receiver paths at 681ff9f

The two reports contain every ordered pairing exactly once, including
self-sync. All **11/11 full-sync** and **9/9 Snap-mode** pairings involving
eth-cpp reached the expected block 3,000. Seven of those nine Snap-mode
pairings used snapshot transfer. Full sync from Nethermind into Ethrex
also passed in this run.

Of the 25 Snap-mode pairings, 17 receivers logged snapshot verification
or completion. Six used full execution and two timed out. The table
classifies each case by the receiver's client log. All receivers that used
full execution reached the target head.

| Source ↓ / receiver → | eth-cpp | Geth | Ethrex | Nethermind | Besu |
| --- | --- | --- | --- | --- | --- |
| eth-cpp | Snap | Snap | Full | Snap | Snap |
| Geth | Snap | Snap | Full | Snap | Snap |
| Ethrex | Snap | Snap | Full | Snap | Snap |
| Nethermind | Snap | Snap | Full | Snap | Snap |
| Besu | Full | Timeout | Full | Timeout | Snap |

The C++ receiver verified the state root at block 2,935 shown above via
Snap/2 from eth-cpp, Geth and Ethrex, and via Snap/1 from Nethermind.
With Besu it negotiated Snap/1 and logged
`snapshot pivot unavailable, executing from genesis`. All five Ethrex
receivers chose full sync because the fixture head was below their
`MIN_FULL_BLOCKS` threshold of 10,000.

With eth-cpp serving, Geth committed pivot 2,936, Nethermind logged
`Snap sync completed.`, and Besu completed world state sync at pivot 3,000.
The peer versions reported by Hive were Geth `1.17.13-unstable-1f7f30ac`,
Ethrex `35.0.0-main-bf296277`, Nethermind `2.4.0-preview+0b703958`,
Besu `26.12-develop-7c0b305` and Reth `2.12.1+749867fe` (full sync only).

### Earlier peer runs

The first six-client run passed 41/42 full-sync cases, including every
eth-cpp pairing. Ethrex timed out with Nethermind as the source. Among
the five clients registering for Snap, 27/30 cases passed. The three
timeouts involved C++, Geth and Nethermind receiving from Besu. Hive
reports the reached head, so inspect the receiver log to distinguish
snapshot verification from full execution.

In a follow-up with Besu `v26.12-develop-7c0b305`, the C++ downloader
answered Besu's header probe. Besu reported that the requested pivot state
was absent from its world-state cache. For a chain of at most 8,192 peer
headers, eth-cpp can keep that connection while trying other Snap sources.
If none can supply the pivot, it can fetch bodies from the provider that
explicitly reported unavailability and execute from genesis. The retry
from Besu passed via this full execution path. An invalid proof alone
never selects this path. Besu also successfully synced from eth-cpp.

At `825e564` the full matrix passed 41/42 full-sync and 28/30 Snap cases.
Every pairing involving eth-cpp passed. Ethrex timed out in full sync
from Nethermind. Geth and Nethermind timed out in Snap mode from Besu.
The eth-cpp receiver log again confirmed the full execution fallback
for the unavailable Besu pivot. This counts as successful convergence
in the Hive simulator. It does not establish Snap state transfer from Besu.
