# Running a C++ client in Docker Hive

Run these commands on Linux with Docker, git, Go and a built client. Keep the
test containers on an isolated bridge. Their standard Hive JWT is public.
The test launcher enables in-memory fixture import, legacy Engine versions,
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
`engine-exchange-capabilities`, `engine-withdrawals` and `engine-cancun`.
The script makes an isolated git archive of the [pinned simulator](https://github.com/ethereum/hive/tree/28abc34dfd2a8199560f0faee3a847a411b88ab4).
RPC compatibility uses the execution-apis pin from [references.lock](../references.lock).
Suite processes run concurrently. Each has its own timeout, log and result
tree under the printed run directory. The default is four parallel cases per
simulator. Set `HIVE_WORKERS` or `HIVE_TIMEOUT` to adjust resource use. GraphQL
runs in order because mutations affect subsequent requests. Any failing
suite produces a nonzero exit status. Check the case names as Hive also
counts launcher and loader tests.

The fixture entry point verifies execution commitments but accepts simulated
proof of work. It does not populate a persistent archive. Use the [mainnet
history importer](era1.md) to check real PoW seals. For the exact GraphQL
differences see the [GraphQL report](graphql.md).
