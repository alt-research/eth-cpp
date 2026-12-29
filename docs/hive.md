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
