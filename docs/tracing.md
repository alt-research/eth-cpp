# Tracing and simulation

The authenticated JSON-RPC endpoint supports `debug_traceCall`, `debug_traceTransaction`,
`debug_traceBlockByHash`, `debug_traceBlockByNumber` and `debug_traceBlock` for raw RLP input.
The default trace contains
opcode steps. Named tracers include `callTracer`, `flatCallTracer`,
`prestateTracer`, `4byteTracer`, `keccak256PreimageTracer`, `opcodeTracer`, `noopTracer`
and `muxTracer`. Historical queries require the corresponding
state. For Bogota, build with `-DBOGOTA=ON` for pinned Ethrex LEVM or set
`ETHCPP_NATIVE_BOGOTA=1` when serving with the experimental
[C++ backend](frames.md) built with `-DBOGOTA=OFF`.

## Account state after a transaction

`debug_accountAt(block, txIndex, address)` returns the balance, nonce,
code hash and storage root, or `null` for a missing account.
`debug_accountInfoAt(block, txIndex, address)` returns the balance, nonce
and bytecode, with zero values and empty bytecode for a missing account.
Use the authenticated endpoint or enable `--rpc-trace`.

As in [Reth](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/debug.rs#L964-L1068),
replay includes the indexed transaction and stops before block finalization.
Index zero selects the state after the first transaction. Even the last
index excludes withdrawals and block rewards. Supply a zero-based JSON
integer or hex quantity. An index outside the block returns `-32602`.
Historical replay requires the block body and retained parent state.
The first method rebuilds only the selected account's modified storage
trie in scratch memory. The bytecode query skips trie reconstruction.
The [regression test](../tests/tracing.py) checks intermediate storage
roots, sender nonces and a withdrawal to an initially absent account.
The [account benchmark](performance.md#reading-one-account-after-a-transaction)
compares the storage work with committing the entire replayed state.

## Storage before a transaction

`debug_storageRangeAt(block, txIndex, address, startKey, maxResult)`
returns contract storage immediately before a transaction. Use the
authenticated endpoint or enable `--rpc-trace`. The index and page size
are JSON integers. As in [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/state_accessor.go#L231-L315),
index zero also works for an empty non-genesis block. The client needs
the block body and retained parent state. It applies the block's initial
system calls and earlier transactions in a private state, discarding the
writes after the query.

Start with `"0x"`. Each page returns up to 1,024 entries ordered by the
Keccak hash of the 32-byte slot. A short start key is a prefix, padded
on the right with zeros. Pass the returned `nextKey` unchanged to include
that key on the next page. A null cursor ends the scan. A page size of
zero returns just the cursor and an empty map for a nonempty trie.

The [result format](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/api_debug.go#L247-L323)
uses the hashed slots as keys in `storage`. Each entry has a 32-byte
`value` and a null `key` because the trie stores no slot preimages.
An account with no storage returns null for both `storage` and `nextKey`.

## Otterscan transaction traces and revert data

`ots_getContractCreator` accepts a contract address and returns the
creation transaction `hash` and immediate `creator`, including a factory
that used `CREATE2`. Use the authenticated endpoint or enable `--rpc-trace`.
Following [Reth](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/otterscan.rs#L312-L392)
and [Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/otterscan_contract_creator.go#L35-L72),
the client searches canonical history and replays one block. It matches
the current runtime and ignores creations under reverted calls. Addresses
without code, delegated accounts and genesis allocations with unchanged
code return `null`. If the code already exists at a nonzero retention
floor, the method reports unavailable history. Binary search assumes a
single transition to the current code hash. Destruction and redeployment
of identical bytecode can make the creator ambiguous.

`ots_traceTransaction` takes a single mined transaction hash and returns
frames in call entry order, starting at depth zero. Each frame contains
`type`, `depth`, `from`, `to`, `value`, `input` and `output`, following
[Reth](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/otterscan.rs#L436-L468).
`STATICCALL` and `DELEGATECALL` have a null value. Child revert bytes
remain visible when the parent succeeds. For a reverted `CREATE` or
`CREATE2`, the trace includes the attempted destination. Ordinary
`callTracer` results still omit that destination. When LEVM omits it,
the client replays from the same prestate and checks the call paths
and failed creation before filling in the address. The method has
the same access controls as `ots_getTransactionError` and uses the
full call trace budget.

`ots_getInternalOperations` uses the same replay and access controls.
It returns an empty array for missing or pending transactions. Following
[Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/otterscan_trace_operations.go#L33-L88),
it omits the outer transaction and emits `type`, `from`, `to` and `value`
for nested value transfers (0), self-destructs (1), CREATE (2) and
CREATE2 (3). Entries describe attempts in execution order, including
reverted transfers and attempted contract deployments.

`ots_getTransactionError` takes one transaction hash. Following
[Reth's Otterscan implementation](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/otterscan.rs#L159-L169),
the client replays the block from its parent through the requested
transaction and returns the outer call's raw `REVERT` bytes. Successful
transactions, including those that catch a child revert, and exceptional
halts return `0x`. An unknown, pending or detached transaction returns
`null`. A replay that needs pruned parent state fails with `-32000`.

This method uses the same limits as a top-level call trace. It requires
authentication unless the operator enables `--rpc-trace` on the local
application port.

## Opcode storage and refunds

An opcode trace associates storage snapshots with the contract whose
storage is in use. A `DELEGATECALL` shares its caller's slots. A call
to a different contract uses that contract's slots. The tracer records
a write only after `SSTORE` succeeds. A write that fails in a static
context or for lack of gas reports an opcode error without a storage
update.

On Prague and Osaka the [authorization tests](../tests/tracing.py)
check the EIP-7702 counter before the first opcode. An accepted
authorization for an existing authority contributes 12,500 even when
the designation is unchanged. The receipt still applies the refund cap.
For an immediate `STOP` with one such authorization the trace starts at
12,500 and the transaction pays 36,800 gas. Reverting the root call
retains the authorization credit. Amsterdam uses state-dependent
charges instead.

The [Bogota trace tests](../tests/bogota_tracing.py) clear a slot before
a child call and another inside it. The child sees the parent's refund
before its first instruction. Only a successful child contributes its
own refund to the caller. An ordinary `REVERT` rolls back the frame
without an opcode error. Its `gasCost` includes memory expansion and
excludes the state gas returned on rollback. If memory expansion runs
out of gas, the same instruction reports an error.

## Revert reasons

For a contract revert, `eth_call`, `eth_estimateGas` and failed calls in
`eth_simulateV1` preserve the raw bytes in `error.data` with code 3. Both
backends decode Solidity `Error(string)` and `Panic(uint256)` for the
message. For example, panic code `0x12` means division or modulo by zero.
Unknown panic codes retain their full hexadecimal value.

`callTracer` exposes a nonempty reason in `revertReason` on the failing
frame, including nested calls in `muxTracer`. Custom errors and malformed
data keep the generic error. String decoding requires the standard ABI
offset of 32 and up to 4096 bytes of valid UTF-8 without embedded NULs.
The original output is available even when the message cannot be decoded.

## Choosing a transaction boundary

The third argument of `debug_traceCall` accepts `stateOverrides` and
`blockOverrides`. The [Ethrex extension](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/tracing.rs#L1246-L1289)
also accepts state overrides as argument four and block overrides as
argument five. Each positional argument applies only when its matching
field is missing or null. A nested empty object takes precedence.
Use `null` for the block to select the latest block or for the trace
options to select the default tracer.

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
| `keccak256PreimageTracer` | Returns a map from each KECCAK256 digest to the bytes read by that opcode. No options. |
| `noopTracer` | Executes and validates the request, then returns an empty object per transaction. |
| `muxTracer` | A map from the supported tracer names above to their option objects. An empty map returns an empty object. |
| `opcodeTracer` | An Ethrex-style standalone opcode trace. Put step capture options inside `tracerConfig`. |

Flat traces keep CALLCODE and DELEGATECALL frames targeting precompiles.
The ordinary precompile filter applies to CALL and STATICCALL. A block-number
override of the selected height plus one allows BLOCKHASH to return the
selected block's hash.

## Inspecting Solidity storage key calculations

Pass `{"tracer":"keccak256PreimageTracer"}` to any of the five trace methods
to see which bytes a contract supplied to KECCAK256. This can help identify
the mapping key and slot used to compute a storage address. Each transaction
returns one entry per distinct digest, including operations inside reverted
calls. A transaction that executes no KECCAK256 returns `{}`.

Like [Geth's native tracer](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/native/keccak256_preimage.go#L60-L87),
the observer reads memory before the instruction runs. It includes zero
padding beyond allocated memory and skips operations with fewer than two
stack arguments or more than [1 MiB of padding](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/internal/util.go#L26-L51).

Bogota LEVM scans up to 4,096 opcode steps per transaction for stack
arguments. When a read includes allocated memory, it replays that transaction
on a separate view of the same state to capture memory. For block traces this
view advances through earlier transactions as needed. [Pinned LEVM](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a519d10958c0822286b0fba4cd/crates/vm/levm/src/vm.rs#L5615-L5622)
copies live memory at every step when enabled, including after a capture
limit. The adapter rejects a memory pass if these copies would exceed
32 MiB per transaction. Exceeding either limit returns `-32000` for the
whole request, including `muxTracer`. The usual deadline and response size
limits apply.

## Time, step and response limits

All five trace methods accept a top-level `timeout` in
[Geth's duration format](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/api.go#L1004).
The default is five seconds. The deadline covers one request, including
prefix replay and all mux children. Raw block replay caps the duration at
30 seconds. The general Bogota limit is 60 seconds
as in [pinned Ethrex](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a519d10958c0822286b0fba4cd/crates/networking/rpc/tracing.rs#L50).
Invalid durations return `-32602`. Non-positive durations and expired requests
return `-32000` with `execution timeout`.

The optional top-level `reexec` budget accepts JSON integers from 0 through
1024, matching [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/tracing.rs#L117-L128).
`null` is equivalent to omitting it. Invalid values return `-32602`.
The client requires retained state and does not rebuild pruned ancestors.
Even with `reexec` set to zero, a trace can replay earlier transactions in
the selected block.

The native tracer checks time every 256 instructions, even after collecting
a requested prefix. LEVM polls its cancellation callback on jumps. Untraced
prefix transactions, system calls, protocol verifiers and precompiles
can finish their current operation
before the timeout is reported. A deadline therefore bounds which results
the server accepts. An individual operation can delay the error response.

This example requests the first 32 opcode steps with memory snapshots.

```json
{
  "timeout": "750ms",
  "tracer": "opcodeTracer",
  "tracerConfig": {"limit": 32, "enableMemory": true, "disableStack": true}
}
```

* For the default opcode logger, put `disableStack`, `disableStorage`,
  `enableMemory`, `enableReturnData` and `limit` at the top level.
  Besu's `disableMemory` is also accepted. An explicit `enableMemory` takes
  precedence. With stack capture disabled the default logger omits the
  field and the named Ethrex tracer returns `"stack": null`.
* For `opcodeTracer` and for Bogota's default logger, `limit` counts steps
  per transaction. The maximum is 4,096 steps, or 64 with memory or return
  data capture. With an explicit positive limit at or below the maximum,
  the VM finishes execution and returns the requested prefix with the final
  gas and status. Without such a limit, exceeding the maximum returns an
  error. Before Bogota, the default logger follows
  [Geth's byte-based limit](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/logger/logger.go#L362)
  and keeps the first step that takes the accumulated size past the limit.
* The compact JSON result has a 32 MiB ceiling. This includes block array
  punctuation, transaction wrappers, all mux results and the final flat
  trace expansion. The outer JSON-RPC envelope is separate. Exceeding the
  ceiling returns `-32000`. Native capture also uses conservative size
  estimates. LEVM limits its serialized intermediate data to 32 MiB per
  trace pass. These limits concern trace data, and peak VM memory can be higher.

## Combining tracers

Use this options object with any of the five trace methods. Each result has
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
requests prestate and KECCAK256 inputs separately against the same parent
when needed. The combined output has a 32 MiB budget. Nested mux requests
and unknown child tracers return an invalid-parameters error. Child
configurations can be empty objects or `null` to use defaults.

## Simulation behavior

* `eth_simulateV1` starts after the selected block. Omitting the second
  argument or passing `null` selects `latest`, as in
  [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L922-L926).
* Each request allows up to 256 blocks, 5,000 calls per block and 10,000
  calls in total. Exceeding a limit returns `-38026`. The node checks the
  submitted counts before looking up the base state, following
  [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L905-L927)
  and [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/simulate.rs#L322-L355).
  Empty blocks inserted to fill a number gap also count toward the 256-block
  limit. The shared RPC gas cap still applies to the calls that execute.
* With `pending`, the node executes a [temporary child](rpc.md#reading-the-pending-block)
  first. The simulation starts from that child's post-state. The first
  simulated block can read both the pending block hash and earlier
  canonical hashes with `BLOCKHASH`. Neither the child nor the simulation
  enters the block database.
* A simulated block without an explicit `time` advances 12 seconds.
  This includes empty blocks inserted for skipped numbers. If the next
  [computed timestamp](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/docs-api/docs/ethsimulatev1-notes.mdx#L101-L103)
  exceeds the unsigned 64-bit range, the request fails with `-38021`.
  Explicit timestamps may advance by less than 12 seconds.
* Simulated Amsterdam and Bogota blocks advance a known parent slot by
  one per block, including blocks inserted to fill a number gap. When
  the parent has no slot, the
  [simulation schema](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/execute.yaml#L143-L146)
  omits `slotNumber`. Each descendant also omits the field from its
  header and `SLOTNUM` reads zero.
* Both validation modes check the
  [call fields](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/execute.yaml#L242-L318)
  in every requested block before executing the first call. Use minimal
  lowercase hex quantities, including for `gas` and `nonce` (up to 64 bits).
  A type hint is a byte such as `0x2` or `0x02`. Omit optional quantities
  to use their defaults. Sending `null` or a padded quantity gives `-32602`.
* With `validation: true`, ordinary calls still allow a contract sender.
  The EVM sees its code. Nonces, funds and gas remain subject to validation.
  A nonce below or above the current simulated nonce gives `-38010` or
  `-38011` respectively. An exhausted account nonce gives `-32603`.
  Oversized creation code gives `-38025`. See the
  [execution API](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/execute.yaml#L194-L244).
* In relaxed simulations the block base fee defaults to zero. An explicit
  `baseFeePerGas` override stays visible to `BASEFEE`, even for a free call
  with `GASPRICE` zero. A nonzero gas price or fee cap below the base fee
  gives `-38012` in either mode. Strict mode also rejects a zero cap below
  the base fee. This follows Geth's
  [simulated block context](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/simulate.go#L354-L375)
  and [fee checks](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/state_transition.go#L611-L625).
  When multiple checks fail, both simulation backends report an insufficient
  execution fee cap before intrinsic gas and sender funds, as in
  [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/state_transition.go#L609-L747).
  Free direct `eth_call` requests still observe a zero base fee.
* For ordinary simulated transactions, both backends use the
  [full 256-bit fee fields](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/execute.yaml#L281-L304)
  in the transaction hash and sender balance check. A sender must cover
  the gas limit times the fee cap, even if the effective price is lower.
  A required balance above `2^256 - 1` gives `-38014`, as in
  [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/state_transition.go#L465-L495).
  EIP-8141 frame transactions keep their separate total fee budget.
* For ordinary transactions `maxUsedGas` is the greater of total gas used
  before refunds and the calldata floor. This follows
  [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/state_transition.go#L1082-L1107)
  and [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/chain/src/execute.rs#L656-L675).
  From Amsterdam the block tracks regular and state gas separately,
  applying the floor to regular gas alone.
* The shared RPC gas allowance decreases by each call's `gasUsed` after
  refunds, as in
  [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/simulate.go#L472-L481).
  From Amsterdam, regular and state gas still count toward the simulated
  block limit before refunds. A block's `gasUsed` can exceed the sum of its
  calls' `gasUsed`.
* From Amsterdam, a strict call can reserve the remaining state gas when
  at least 2^24 execution gas remains. Otherwise the smaller remaining
  pool limits the call. Relaxed calls always use the smaller pool. Both
  modes also respect the shared RPC allowance. See the
  [simulation gas rules](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/docs-api/docs/ethsimulatev1-notes.mdx#L71-L77).
* Relaxed calls can use more than 2^24 execution gas on Osaka and
  later forks. On Amsterdam and Bogota this also applies to the calldata
  floor. The simulator still checks the full gas charge, sender funds,
  block limits and shared RPC allowance. Strict Osaka calls keep the
  EIP-7825 transaction cap. An explicit Osaka gas limit above the cap
  returns `-32602` before the block gas check or the RPC allowance can
  change the outcome. An omitted limit is capped automatically.
  See the [Geth call limits](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/simulate.go#L549-L581).
* From London, both modes return `-32602` when `maxPriorityFeePerGas`
  exceeds `maxFeePerGas` on an ordinary call. The omitted cap defaults to
  [zero](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/docs-api/docs/ethsimulatev1-notes.mdx#L59-L63).
  This check precedes the block base fee check, following
  [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/state_transition.go#L609-L623).
  Bogota frame transactions use their own total fee budget.
* For blob and set-code calls, `gasPrice` sets both `maxFeePerGas` and
  `maxPriorityFeePerGas`, as in
  [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/node/src/calls.rs#L141-L157).
  Combining `gasPrice` with either explicit cap is invalid. The pinned
  Bogota LEVM adapter accepts these caps up to the unsigned 64-bit maximum.
  `maxFeePerBlobGas` remains separate. For ordinary Bogota calls, supplying
  it or `blobVersionedHashes` requires at least one versioned hash.
* From Cancun, in both validation modes, a nonempty `blobVersionedHashes` list on an
  ordinary call requires an explicit [EIP-4844 recipient](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-4844.md#L100-L109).
  Omitting `to`, setting it to `null`, or combining those hashes with
  [`authorizationList`](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/node/src/calls.rs#L134-L148)
  gives `-32602`. A zero address is valid. Bogota frame transactions carry
  their own targets and can include blob hashes without a top-level `to`.
* For ordinary simulated transactions, each blob hash must start with
  [version byte `0x01`](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-4844.md#L268-L279).
  From Osaka, [EIP-7594](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-7594.md#L32)
  also limits each transaction to six blobs. Violating either rule returns
  `-32602` in both modes. The block still has its own blob limit.
* Before Amsterdam, `traceTransfers: true` interleaves synthetic ETH transfer
  events at `0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee` with contract logs.
  A successful `CALLCODE` with nonzero value names the
  [original target](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/simulate.rs#L2307-L2343)
  even when it delegates under EIP-7702. The value stays with the caller.
  `DELEGATECALL` produces no synthetic event of its own.
  Reverted frames lose both kinds of events. Synthetic events leave receipt
  roots and the block bloom unchanged. From Amsterdam the receipts already
  contain native EIP-7708 events.
* `returnTrieLog: true` adds a Besu Bonsai RLP trie log for each simulated
  block. It records account, bytecode and accessed storage changes across the
  block, including state overrides. It is a simulation diagnostic.
* A `difficulty` block override is valid only before the Merge. The EVM sees
  the override through DIFFICULTY while the header keeps its independent
  mix hash.

### EIP-7702 authorizations

The [execution API schema](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/transaction.yaml#L59-L91)
and [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/types/gen_authorization.go#L36-L83)
require the signed tuple with `chainId`, `address`, `nonce`, `yParity`, `r` and
`s`. Calls and simulations also accept `v` as an alias for `yParity`. If
both appear they must agree. The local wallet requires `yParity`.

From Prague, a set-code call in `eth_simulateV1` needs a recipient and a
[nonempty authorization list](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-7702.md#L62-L82).
Both validation modes return `-32602` for a missing or null recipient or
an empty list.

For `eth_simulateV1` only, both backends accept
[Besu's extension](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/core/src/main/java/org/hyperledger/besu/ethereum/transaction/CodeDelegationParameterDeserializer.java#L34-L67).
Supply `authority` in place of all signature fields on a tuple. Signed and
explicit tuples can appear in the same list and execute in order. Each
explicit address applies to one tuple in one call. Chain ID, nonce, code,
delegation and gas checks still apply, including Bogota's EIP-7851 rules.
The simulated transaction hash and full transaction result use
[Besu's placeholder](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/core/src/main/java/org/hyperledger/besu/ethereum/core/SimulationCodeDelegation.java#L35-L51)
(`yParity = 0`, `r = s = 1`). Those values never grant authority.
Calls, traces, wallet operations and real transactions require signatures.

## Bogota execution

The [C++ tracer](../src/trace.cpp) and [LEVM adapter](../bogota/src/trace.rs)
run system calls and preceding transactions on the selected block's parent
trie. `debug_traceCall` uses the selected state or the requested transaction
boundary. It applies overrides to an isolated view. Both backends trace
restricted contract proofs and retain the restrictions during tracing.
Protocol verifiers have no EVM instructions to display. The C++ client
converts LEVM call frames to flat traces or selector counts when requested.

A `time` or `timestamp` override can move a single call from Amsterdam to
Bogota or back. The [trace configuration](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/opcode-tracer.yaml#L329-L356)
allows time to decrease. As in [Ethrex](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a519d10958c0822286b0fba4cd/crates/networking/rpc/tracing.rs#L986-L1019),
the new timestamp determines which instructions, frame fields and precompile
rules apply to the call. The selected block still supplies the state.
With `txIndex`, replay uses the original block's rules. For example, moving
a trace back before activation leaves the effects of earlier Bogota transactions
intact but makes `VOUCH` an invalid opcode for the new call.

EIP-8141 frame transactions use their protocol identifier throughout.
The [LEVM build adapter](../cmake/LevmOverrides.cmake) reads gas and
status from the execution report of the traced transaction. This saves
a separate replay of the prefix for frame accounting. Each transaction
advances the block log index by the number of committed logs, including
protocol transfers that execute no `LOG` instruction.

In both builds `flatCallTracer` uses the [Parity transaction frame paths](parity.md#bogota-execution).
Filtering precompiles preserves direct frame indices and can hide nested
precompile calls. Each direct frame reports the settled state gas. Nested
debug calls omit net state gas because another frame can return it to the
original payer. This follows [Erigon’s nested call test](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/frame_tracing_test.go#L364-L388).
The native `callTracer` and LEVM retain their aggregate call and log layout.
A native `muxTracer` requesting both views shares one execution. The LEVM
build uses a C++ observer for individual frame rows, checking status and
both gas charges against each LEVM frame receipt. When tracing a block,
the observer reuses one isolated state overlay and advances it using
LEVM changes. The [mixed-block regression](../tests/bogota_tracing.py)
compares block and transaction results on two signed frame transactions
separated by a transaction that emits two logs.

The [native simulator](../src/simulate.cpp) and
[LEVM adapter](../bogota/src/simulate.rs) handle `eth_simulateV1` one block
at a time. They execute the start-of-block system calls, assign nonces
against the evolving state, track regular and state gas, process
withdrawals, extract execution requests and record a block access list.
The C++ caller computes the resulting roots and makes them available to
subsequent simulated blocks. The canonical database stays unchanged.

## Estimating gas

For ordinary calls, `eth_call`, `eth_estimateGas`, `eth_createAccessList`
and call traces retain the full 256-bit fee cap and priority fee across
execution attempts. `GASPRICE` uses the smaller of the cap and the base
fee plus the priority fee. The sum can exceed 64 bits even when each
input fits in 64 bits. See [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/transaction_args.go#L487-L516)
and [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/vm/backends/levm/mod.rs#L24617-L24631).

On Amsterdam, an ordinary `eth_call` can use its entire gas allowance for
execution, subject to the request, block and RPC limits. As in
[Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/transaction.rs#L2189-L2233),
`eth_estimateGas` and `eth_createAccessList` retain the EIP-8037 transaction
limit of 2^24 execution gas. A read requiring more can therefore succeed
even when an equivalent transaction would revert.

For a nonzero execution fee cap, `eth_estimateGas` subtracts the transfer
value and maximum blob fees from the sender's available balance before
calculating how much execution gas it can afford. It reads the balance
after state overrides. This follows
[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/gasestimator/gasestimator.go#L77-L114)
and [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/node/src/calls.rs#L370-L391).

Both backends first execute at the allowed ceiling. Each trial starts
from the same state. For ordinary EVM estimates the first trial records
peak gas before refunds and the lower bound from transaction validation.
If that peak equals the lower bound, the client can verify it directly.
For simple calls and deployments the estimator also tests one gas less
before accepting a higher peak. This matters for storage refunds, which
are applied after the operation incurs its gas cost.

Above the lower bound, code that reads remaining gas, invokes other
contracts or uses delegation keeps the binary search. The same applies to
precompiles, paid calls and authorization lists. Bogota retains its separate
transfer check for accounts without code. The result can differ from
clients that stop within a percentage of their upper bound.

For a signed EIP-8141 frame transaction the client executes once and
returns the [declared reservation](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a519d10958c0822286b0fba4cd/crates/common/types/transaction.rs#L4490-L4508)
on success. A caller-supplied gas limit below that reservation fails.
Changing the frame budgets would change the signed message.

### Comparing two builds

Run the two binaries with matching build options on the same machine.

```sh
python3 tools/bench_estimate_gas.py build-before/eth-cpp build/eth-cpp --rounds 15 --calls 1024
```

The [benchmark](../tools/bench_estimate_gas.py) checks each reply against the
first binary, warms both processes and alternates their order each round.
It reports the median microseconds per request including local pipe I/O.
Prague and Amsterdam workloads include storage refunds and a contract that
takes different paths depending on the gas available. The results measure
these requests through `rpc-fixtures` and exclude process startup.

## Creating access lists

For ordinary calls, `eth_createAccessList` deduplicates the supplied entries
before the first execution. It omits a sender, recipient, created contract or
active precompile unless the entry contains a storage key. This follows the
[execution API](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/execute.yaml#L119-L146)
and respects precompile moves. Submitting a transaction still incurs
[EIP-2930](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-2930.md#L72-L80)
charges for every duplicate.

Both backends retain account and storage operands across reverts, including
an instruction that runs out of gas before reading the account or slot.
An explicit `BALANCE(COINBASE)` counts even when the beneficiary is warm.
Fee settlement alone adds no entry. Likewise, the automatic warming of
an [EIP-7702 authority](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L1416-L1436)
adds no entry. Caller-supplied authority entries and explicit EVM accesses
still count. The [native](../src/query.cpp) and
[LEVM](../bogota/levm_access_list.rs) observers use the operand rules in
[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/logger/access_list_tracer.go#L137-L158)
and [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/vm/levm/src/vm.rs#L5600-L5630).

When the caller supplies part of an EIP-1559 price, list generation fills
the missing tip from `eth_maxPriorityFeePerGas` or the missing execution
cap from twice the selected block's base fee plus the tip. A priced blob
call defaults its missing blob cap to twice that block's blob base fee.
These [Geth defaults](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/transaction_args.go#L190-L294)
are resolved once. Explicit zero blob caps and zero legacy gas prices after
London are rejected. Omitting all execution prices leaves execution fees
disabled. The sender must still cover value and any explicit blob charge.

Each pass starts at the same state and uses the same gas limit. When the
list stops growing, `gasUsed` is the post-refund cost with that list. A
gas-sensitive contract can touch new slots on every pass. The client returns
`-32000` after 16 unsuccessful passes.

[Frame transactions](frames.md#calls-estimates-and-access-lists) have no
EIP-2930 field. The method reports only storage keys and charged gas from
one execution, preserving the signed frame budgets.

## Overriding precompiles

`eth_call`, `eth_estimateGas`, `eth_createAccessList`, `debug_traceCall` and
`eth_simulateV1` use the same [state override rules](../src/simulate.cpp).
An override on a precompile address suppresses the built-in implementation
even if it only changes the account balance. Set `movePrecompileToAddress`
on the source to run that implementation elsewhere. A pure move creates
no trie account. Replacement `code` can execute at the original address
while the built-in runs at the destination, including in nested calls.
The mapping lasts for one request or one simulated block. It applies to
each gas trial, access-list pass and trace after any `txIndex` replay.

As in [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/override/override.go#L56)
and [Ethrex](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a5194d10958c0822286b0fba4cd/crates/vm/levm/src/precompiles.rs#L315),
the source must be active at the selected fork. A destination can be a
precompile but cannot have its own override. Conflicts return `-32000`.
If multiple moves share a destination, the numerically highest source
address wins. Warmth and the `4byteTracer` and `flatCallTracer` display
filters still use the fork's original precompile addresses.

## Overriding the blob base fee

`eth_call`, `eth_estimateGas`, `debug_traceCall` and `eth_simulateV1` accept
`blobBaseFee` in the block overrides. Both backends apply its exact unsigned
256-bit value, including zero. As in [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/simulate.go#L364-L375),
this changes the execution context for one call or simulated block.
`excessBlobGas` still follows the parent header. The next simulated block
derives its fee normally. A zero blob fee cap on a relaxed blob call
disables blob fees. Strict simulation checks the cap against the block fee.

The [LEVM build adapter](../cmake/LevmOverrides.cmake) creates private copies
of the two pinned VM crates in the build directory. The request's VM carries
the fee through call setup, frame pricing and validation. Consensus execution
always derives it from the header. This avoids the rounding inherent in
[inverting the blob gas price function](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a5194d10958c0822286b0fba4cd/crates/networking/rpc/types/block_override.rs#L7-L17).

## Bogota limits

* Moving `debug_traceCall`, `eth_call`, `eth_estimateGas`, `trace_call` or
  `trace_callMany` across Bogota requires the same underlying EVM revision
  and blob schedule on both sides.
  Use `eth_simulateV1` to advance across other forks. Its block numbers and
  timestamps must increase.
* Ordinary simulated transactions use zero `r` and `s`. Legacy transactions
  use `v = 0` before Bogota and `v = 27` on Bogota. Requesting full
  transaction objects preserves the same unsigned envelope hashes.
  Signed transaction APIs still reject these unsigned envelopes.
  Supplying all the original fields of a frame transaction can reproduce
  its exact hash.

## Compatibility settings

Both environment variables are read by the client process. Set them before
launching the client or fixture runner.

| Setting | Default | Effect |
| --- | --- | --- |
| `ETHCPP_TRACE_BYTES` | `33554432` | Lower the compact JSON result limit for all trace methods. The accepted range is 1 to 33,554,432 bytes. |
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
It checks trace interruption and recovery on one connection, exact response
size boundaries, 4,096-step and 64-step capture limits, nested calls to a
relocated precompile, conflicts, replacement code, combined block and
state overrides, full-width blob fees and isolation between requests and
simulated blocks. The [frame test](../tests/frame.py) compares explicit and
Geth-signed authorizations for the same gas, state, receipts and block
access list. It verifies that the pool and Engine reject the synthetic
wire and that the signed block imports successfully.

The optional eth-rattle check reads its original `KEY_REQUEST` and
`genesis-1.json`, imports four blocks, and reproduces block four from block
three with `eth_simulateV1`. It checks the full block, transaction identifiers,
logs and gas, plus frame calls, gas estimation and access lists.

```sh
ctest --test-dir build -R '^(bogota-tracing|frames)$' --output-on-failure
# LEVM build
python3 tests/bogota_tracing.py build/eth-cpp --rattle .cache/refs/eth-rattle
# Native build
ETHCPP_NATIVE_BOGOTA=1 python3 tests/bogota_tracing.py build-native/eth-cpp --rattle .cache/refs/eth-rattle
```

The [offline Geth comparison](../tools/geth_preimages.py) runs 160 Bogota
programs in Geth and each supplied binary. It checks overlapping memory
copies, zero padding, duplicate reads and reverts against a byte-array
model, then compares the exact digest maps in standalone and mux traces.

```sh
python3 tools/geth_preimages.py build/eth-cpp build-native/eth-cpp
```

Pass either binary or both. The runner needs a clean pinned Geth checkout,
a compatible local Go toolchain and module archives under
`$GOMODCACHE/cache/download`. Use `--modcache` to select a different module
cache. It builds Geth and starts disposable client chains in a temporary
directory. No module downloads from the network are needed.

The Besu block-building adapter follows the
[upstream Java setup](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/bonsai/TestingBuildBlockJsonRpcHttpBySpecTest.java).
It enables `testPreSlotHeaders` in the isolated fixture schedule to import the ten
historical Amsterdam headers created before EIP-7843. The client preserves their
original RLP and verifies block commitments. New payloads include a slot number.
The adapter seeds the pool through `eth_sendRawTransaction` using the signed
request from `06_with_transaction.json`. The bytes match the transfer created
by the upstream pool mock. The testing RPCs check explicit transaction
envelopes before reading the slot and gas target. Following
[Besu's decoder](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/util/DomainObjectDecodeUtils.java#L28-L39),
invalid hex and malformed outer RLP return distinct messages with code
`-32602`. A well-formed envelope still requires the fork's block fields and
a valid transaction signature.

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
