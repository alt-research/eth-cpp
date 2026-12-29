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
HIVE_SYNC_CLIENTS=go-ethereum,ethrex,reth,nethermind,besu \
HIVE_SNAP_CLIENTS=go-ethereum,ethrex,nethermind,besu \
bash tools/hive/run.sh .cache/refs/hive build/eth-cpp build/eth-rlpx sync snapsync
```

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
Every pairing involving eth-c++ passed. Ethrex timed out in full sync
from Nethermind. Geth and Nethermind timed out in Snap mode from Besu.
The eth-c++ receiver log again confirmed the full execution fallback
for the unavailable Besu pivot. This counts as successful convergence
in the Hive simulator. It does not establish Snap state transfer from Besu.
