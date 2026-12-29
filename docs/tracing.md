# Tracing and simulation

The authenticated JSON-RPC endpoint supports `debug_traceCall`, `debug_traceTransaction`,
`debug_traceBlockByHash` and `debug_traceBlockByNumber`. The default trace contains
opcode steps. Named tracers include `callTracer`, `flatCallTracer`,
`prestateTracer` and `4byteTracer`. Tracing and `eth_simulateV1` currently stop at
the Bogota fork. Historical queries require the corresponding state.

## Choosing a transaction boundary

By default, `debug_traceCall` starts at the end of the selected block. Set
`txIndex` to the zero-based index of a transaction to start immediately before
it. The client runs the block's initial system calls and replays earlier
transactions from the parent state. It applies state overrides after replay.
Index zero also works on empty non-genesis blocks.

This request traces a call immediately before transaction 1 of the latest block.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "debug_traceCall",
  "params": [
    {"to": "0x0000000000000000000000000000000000000004", "input": "0x0102"},
    "latest",
    {"tracer": "callTracer", "txIndex": "0x1", "tracerConfig": {"withLog": true}}
  ]
}
```

| Tracer | Options |
| --- | --- |
| `callTracer` | `onlyTopCall`, `withLog` and Erigon's `includePrecompiles` (default true) |
| `flatCallTracer` | `convertParityErrors` and `includePrecompiles` (default false) |
| `prestateTracer` | `diffMode`, `includeEmpty`, `disableStorage` and `disableCode`. The first two are mutually exclusive. |

Flat traces keep CALLCODE and DELEGATECALL frames targeting precompiles.
The ordinary precompile filter applies to CALL and STATICCALL. A block-number
override of the selected height plus one allows BLOCKHASH to return the
selected block's hash.

## Simulation behavior

* Before Amsterdam, `traceTransfers: true` interleaves synthetic ETH transfer
  events at `0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee` with contract logs.
  Reverted frames lose both kinds of events. Synthetic events leave receipt
  roots and the block bloom unchanged. From Amsterdam the receipts already
  contain native EIP-7708 events.
* `returnTrieLog: true` adds a Besu Bonsai RLP trie log for each simulated
  block. It records account, bytecode and accessed storage changes across the
  block, including state overrides. It is a simulation diagnostic.
* EIP-7702 authorization entries accept `yParity` or `v`. For `eth_simulateV1`
  alone, a caller can supply `authority` in place of the signature fields.
  The address is scoped to the exact authorization in that simulated
  transaction. Chain ID, nonce and delegation checks still apply. The
  simulated wire hash uses Besu's placeholder signature. Normal transactions
  always use signature recovery.
* A `difficulty` block override is valid only before the Merge. The EVM sees
  the override through DIFFICULTY while the header keeps its independent
  mix hash.

## Compatibility settings

Both environment variables are read by the client process. Set them before
launching the client or fixture runner.

| Setting | Default | Effect |
| --- | --- | --- |
| `ETHCPP_RPC_GAS_CAP` | `50000000` | Caps gas for local calls, tracing calls and estimation. In a multi-block simulation the remaining allowance decreases by gas used across all calls and blocks. A higher cap permits more work per request. |
| `ETHCPP_LEGACY_LOGS` | unset | Set to `1` to omit `blockTimestamp` from stored receipt and filtered logs for older RPC consumers. |

Besu's simulation chain uses 75 million gas per block. A 150 million request
allowance covers both blocks in its two-block cases. The cap can affect the
gas encoded for a call with no explicit limit, changing its transaction hash
and all dependent commitments. The default matches the execution-apis suite.

## Reproduce the checks

Run from the repository root with the pinned checkouts under `.cache/refs`.
The [reference downloader](../tools/references.py) uses [references.lock](../references.lock).
The optional Go comparison requires clean Geth and Erigon trees and Go tooling
compatible with their modules.

```sh
cmake --build build --target eth-cpp trace-vectors
ctest --test-dir build -R '^tracing$' --output-on-failure
python3 tools/besu_tests.py build/eth-cpp
python3 tools/besu_tests.py build/eth-cpp --suite testing_buildBlockV1
ETHCPP_RPC_GAS_CAP=150000000 python3 tools/besu_tests.py build/eth-cpp --suite eth/simulateV1
python3 tools/typed_trace_vectors.py build/trace-vectors
bash tools/rpc-spec/run.sh build/eth-cpp
ETHCPP_LEGACY_LOGS=1 ETHCPP_RLPX="$PWD/.cache/rpc-spec/eth-rlpx" \
  .cache/rpc-spec/check build/eth-cpp .cache/rpc-spec/refs-openrpc.json \
  .cache/refs/reth/crates/rpc/rpc-e2e-tests/testdata/rpc-compat
```

The Besu block-building adapter follows the
[upstream Java setup](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/bonsai/TestingBuildBlockJsonRpcHttpBySpecTest.java).
It enables `testPreSlotHeaders` in the isolated fixture schedule to import the ten
historical Amsterdam headers created before EIP-7843. The client preserves their
original RLP and verifies block commitments. New payloads include a slot number.
The adapter seeds the pool through `eth_sendRawTransaction` using the signed
request from `06_with_transaction.json`. The bytes match the transfer created
by the upstream pool mock.

The following comparisons intentionally expose remaining differences and
return nonzero on mismatches.

```sh
python3 tools/trace_vectors.py build/trace-vectors
python3 tools/besu_tests.py build/eth-cpp --suite eth/simulateV1
ETHCPP_RLPX="$PWD/.cache/rpc-spec/eth-rlpx" \
  .cache/rpc-spec/check build/eth-cpp .cache/rpc-spec/refs-openrpc.json \
  .cache/refs/reth/crates/rpc/rpc-e2e-tests/testdata/rpc-compat
python3 tools/reth_logs.py build/eth-cpp
```

| Check | Default or raw comparison | Additional comparison |
| --- | --- | --- |
| Geth and Erigon traces | 128 of 158 | 158 of 158 using upstream Go types |
| Besu simulation | 8 of 17 | 17 of 17 at 150 million gas |
| Reth RPC | 20 of 24 | 24 of 24 with legacy logs |

The [raw trace check](../tools/trace_vectors.py) reports 28 flat traces
whose omitted or explicit zero fields differ and two Geth log fixtures that
omit the first index. The [typed check](../tools/typed_trace_vectors.py)
extracts the original Go test declarations from each pinned checkout and
compiles them in a temporary directory. It decodes both flat trace arrays
through their client-specific structs and marshals expected native call
fixtures through the client test type. It compares the resulting JSON
objects, ignoring object key order. Prestate results stay unchanged.
