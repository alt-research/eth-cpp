# Tracing and simulation

The authenticated JSON-RPC endpoint supports `debug_traceCall`, `debug_traceTransaction`,
`debug_traceBlockByHash` and `debug_traceBlockByNumber`. The default trace contains
opcode steps. Named tracers include `callTracer`, `flatCallTracer`,
`prestateTracer`, `4byteTracer` and `muxTracer`. Historical queries require the corresponding
state. For Bogota, build with `-DBOGOTA=ON` for pinned Ethrex LEVM or set
`ETHCPP_NATIVE_BOGOTA=1` when serving with the experimental
[C++ backend](frames.md) built with `-DBOGOTA=OFF`.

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
| `4byteTracer` | Returns selector and trailing input length counts. Contract creations and precompiles are excluded. |
| `muxTracer` | A map from one or more of the four tracer names above to their option objects. An empty map returns an empty object. |

Flat traces keep CALLCODE and DELEGATECALL frames targeting precompiles.
The ordinary precompile filter applies to CALL and STATICCALL. A block-number
override of the selected height plus one allows BLOCKHASH to return the
selected block's hash.

## Combining tracers

Use this options object with any of the four trace methods. Each result has
one key per requested tracer. Block results preserve transaction order and
wrap each combined result in the usual `txHash` and `result` fields.

```json
{
  "tracer": "muxTracer",
  "tracerConfig": {
    "callTracer": {"withLog": true, "onlyTopCall": true},
    "flatCallTracer": {"includePrecompiles": true},
    "prestateTracer": {"diffMode": true},
    "4byteTracer": {}
  }
}
```

The native VM executes each transaction once. The call and flat views share
the complete call tree and apply their options separately. The Bogota LEVM
adapter requests the call tree once for call, flat and selector views. It
requests prestate separately against the same parent when needed. The
combined output has a 32 MiB budget. Nested mux requests and unknown child
tracers return an invalid-parameters error. Child configurations can be
empty objects or `null` to use defaults.

## Simulation behavior

* Before Amsterdam, `traceTransfers: true` interleaves synthetic ETH transfer
  events at `0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee` with contract logs.
  Reverted frames lose both kinds of events. Synthetic events leave receipt
  roots and the block bloom unchanged. From Amsterdam the receipts already
  contain native EIP-7708 events.
* `returnTrieLog: true` adds a Besu Bonsai RLP trie log for each simulated
  block. It records account, bytecode and accessed storage changes across the
  block, including state overrides. It is a simulation diagnostic.
* Before Bogota, EIP-7702 authorization entries accept `yParity` or `v`.
  For `eth_simulateV1` alone, a caller can supply `authority` in place of the
  signature fields.
  The address is scoped to the exact authorization in that simulated
  transaction. Chain ID, nonce and delegation checks still apply. The
  simulated wire hash uses Besu's placeholder signature. Normal transactions
  always use signature recovery.
* A `difficulty` block override is valid only before the Merge. The EVM sees
  the override through DIFFICULTY while the header keeps its independent
  mix hash.

## Bogota execution

The [C++ tracer](../src/trace.cpp) and [LEVM adapter](../bogota/src/trace.rs)
run system calls and preceding transactions on the selected block's parent
trie. `debug_traceCall` uses the selected state or the requested transaction
boundary. It applies overrides to an isolated view. Both backends trace
restricted contract proofs and retain the restrictions during tracing.
Protocol verifiers have no EVM instructions to display. The C++ client
converts LEVM call frames to flat traces or selector counts when requested.

EIP-8141 frame transactions use their protocol identifier throughout. The
pinned LEVM frame path skips the ordinary top-level trace gas finalizer.
For opcode and call traces the adapter runs an additional isolated execution
through the last requested frame transaction to obtain its actual gas spent
and execution status. This adds work on blocks containing frame transactions.
`eth_createAccessList` reports the storage touched by a frame call. A frame
transaction itself has no EIP-2930 field for this list.

The [native simulator](../src/simulate.cpp) and
[LEVM adapter](../bogota/src/simulate.rs) handle `eth_simulateV1` one block
at a time. They execute the start-of-block system calls, assign nonces
against the evolving state, track regular and state gas, process
withdrawals, extract execution requests and record a block access list.
The C++ caller computes the resulting roots and makes them available to
subsequent simulated blocks. The canonical database stays unchanged.

For `eth_simulateV1`, an override on a precompile address suppresses the
built-in implementation for that simulated block. To run the implementation
at a different address, set `movePrecompileToAddress` on the original
address. A move alone creates no trie account. Replacement `code` can
execute at the original address while the built-in runs at the destination,
including in nested calls. Each block resolves its own precompile mapping.
The source must be an active precompile. A destination can be another
precompile but cannot have its own override in the same block.

Current limits apply to the Bogota path.

* Each opcode trace can retain up to 4,096 steps, or 64 with memory or return
  data capture. An explicit smaller `limit` requests a prefix. Otherwise
  exceeding the cap returns an error. LEVM trace data shares a 32 MiB
  serialization allowance across all transactions in a request.
* Precompile overrides are limited to `eth_simulateV1`. Direct
  `blobBaseFee` overrides and unsigned `authority` entries in block
  simulations are unsupported. A trace timestamp override cannot cross
  the Bogota activation. Use a simulated block to execute across that
  fork boundary.
* The simulator uses zeroed signature scalars for ordinary call envelopes.
  Legacy envelopes use `v = 27` so their RLP remains decodable. Their hashes
  differ from signed transactions. Supplying all the original fields of
  a frame transaction can reproduce its exact hash.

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
python3 tools/native_trace_vectors.py build/trace-vectors
python3 tools/native_trace_vectors.py build/trace-vectors --mux
bash tools/rpc-spec/run.sh build/eth-cpp
ETHCPP_LEGACY_LOGS=1 ETHCPP_RLPX="$PWD/.cache/rpc-spec/eth-rlpx" \
  .cache/rpc-spec/check build/eth-cpp .cache/rpc-spec/refs-openrpc.json \
  .cache/refs/reth/crates/rpc/rpc-e2e-tests/testdata/rpc-compat
```

For Bogota, CTest selects the configured backend. The standard test
imports a two-transaction block across the fork boundary and compares the
state, receipt, request and block access list commitments with simulation.
It also checks nested calls to a relocated precompile, address conflicts
and isolation across simulated blocks. The optional eth-rattle check reads its original `KEY_REQUEST` and
`genesis-1.json`, imports four blocks, and reproduces block four from block
three with `eth_simulateV1`. It checks the full block, transaction identifiers,
logs and gas, plus frame calls, gas estimation and access lists.

```sh
ctest --test-dir build -R '^bogota-tracing$' --output-on-failure
# LEVM build
python3 tests/bogota_tracing.py build/eth-cpp --rattle .cache/refs/eth-rattle
# Native build
ETHCPP_NATIVE_BOGOTA=1 python3 tests/bogota_tracing.py build-native/eth-cpp --rattle .cache/refs/eth-rattle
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
| Geth and Erigon stored trace files | 128 of 158 | 158 of 158 using upstream Go types |
| Geth and Erigon native tracer outputs | 158 of 158 | 158 of 158 for the corresponding child in a four-tracer request |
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

The [native check](../tools/native_trace_vectors.py) compares the actual
JSON produced by the pinned [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/internal/tracetest/flat_calltrace_test.go)
and [Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/tracing/tracers/internal/tracetest/flat_calltrace_test.go)
tracer tests. A temporary Go build overlay records the tracer output before
the upstream tests decode it. All upstream assertions still run. The
checkouts and fixture files stay unchanged. Both Go harnesses pass an
empty transaction context, which the isolated C++ driver also supplies.
The comparison includes all fields, including block metadata, with no
zero filling. Geth matched 81 of 81 cases and Erigon matched 77 of 77.
The `--mux` run compares each native result with the corresponding child
in an eth-cpp request for all four views. These are repeated checks of
the same cases. The first Go run may download dependencies from the pinned
modules. Use `GOPROXY=off` once the module cache is populated.
