# Parity trace RPC

These methods replay retained Ethereum history or simulate transactions against local state. Use the JWT-authenticated port by default. To expose them on the loopback application port, start the node with `--rpc-port PORT --rpc-trace`. Tracing can occupy the node for several seconds. The read-only mainnet archive server excludes tracing.

## Look up a call

| Method | Parameters | Result |
| --- | --- | --- |
| `trace_transaction` | transaction hash | All frames in execution order, or `null` for an unknown transaction |
| `trace_get` | transaction hash, trace address | One frame, or `null` if either lookup misses |
| `trace_block` | block number or tag | All frames and any proof-of-work rewards |
| `trace_filter` | filter object | Matching frames and rewards in chain order |

A trace address records successive zero-based child indices. Pass `[]` for the root and `["0x0"]` for the first child. Each returned frame contains numeric indices. Transaction lookups follow the current canonical index. An explicit `blockHash` in a filter can still select a retained side branch.

For example, this filter skips one matching row and returns at most two.

```json
{"jsonrpc":"2.0","id":1,"method":"trace_filter","params":[{"fromBlock":"0x3","toBlock":"0x5","after":1,"count":2}]}
```

Use either a single `blockHash` or an inclusive range of up to 1,024 blocks. Each omitted endpoint defaults to `latest`. A reversed range returns an empty array. `after` and `count` are nonnegative JSON integers, applied after matching.

`fromAddress` and `toAddress` each accept up to 1,024 addresses. The default `mode` of `intersection` requires both supplied lists to match. Use `union` to accept either list. Destinations include created contracts, self-destruct beneficiaries and reward recipients. Genesis has no traces. Pre-Merge block rewards include the ommer inclusion bonus, followed by the ommer rewards in body order.

## Opcode gas

The [Reth extensions](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/docs/vocs/docs/pages/jsonrpc/trace.mdx#L594-L650) take one parameter each. Both use the same listener permissions, five-second deadline and response limit as the other trace methods.

| Method | Parameter | Result |
| --- | --- | --- |
| `trace_transactionOpcodeGas` | transaction hash | `transactionHash` and `opcodeGas`, or `null` for a transaction outside the canonical index |
| `trace_blockOpcodeGas` | block number, tag or hash | `blockHash`, numeric `blockNumber` and one report per transaction in block order |

`opcodeGas` contains an entry such as `{"opcode":"ADD","count":2,"gasUsed":6}` for each known opcode that executed. Read entries by name. A plain transfer has an empty array. Block lookup supports retained branches by hash and a local `pending` candidate. An unknown block returns `-32001`.

[The inspector](https://docs.rs/crate/evm2-inspectors/1.0.0/source/src/opcode.rs) counts executed instructions at every depth, including calls that revert. A CALL or CREATE pays its own cost. Its child's consumption and any free stipend are excluded. An ordinary out-of-gas instruction consumes the remaining grant. The SSTORE reentrancy check costs zero when it rejects a write. On other exceptional halts the native observer can report only the fixed cost if the dynamic charge is unavailable.

Bogota reports include executed bytecode from all EIP-8141 frames. They omit skipped frames. Both backends use the pinned evm2 opcode names, including `DIFFICULTY` for byte `0x44`, and omit bytes absent from that table. They measure decreases in execution gas, including state charges paid from execution gas. A separate state grant does not contribute and a refill cannot produce a negative cost. A Bogota transaction over 4,096 steps rejects the entire request with `-32000`.

[The regression suite](../tests/opcode_gas.py) ports [four upstream tests](https://docs.rs/crate/evm2-inspectors/1.0.0/source/tests/it/opcode.rs) to signed Cancun and Bogota transactions. Run `ctest --test-dir build -R opcode-gas --output-on-failure` for either build.

## Replay and simulate

| Method | Parameters |
| --- | --- |
| `trace_replayTransaction` | transaction hash, types |
| `trace_replayBlockTransactions` | block number or tag, types |
| `trace_call` | call object, types, optional block, state overrides, block overrides |
| `trace_callMany` | array of `[call object, types]`, optional block, state overrides, block overrides |
| `trace_rawTransaction` | signed transaction bytes, types, optional block |

Choose up to three entries in the types array. The response includes `output`, `trace`, `stateDiff` and `vmTrace`. An unrequested trace array is empty and the other unrequested components are `null`. Replays include `transactionHash`. Batch methods return one result per transaction.

* `trace` returns flattened call, creation and self-destruct frames. Before Bogota, root gas excludes intrinsic transaction charges and ordinary calls report execution cost before refunds.
* `stateDiff` compares accounts before and after each execution. It uses `+` for creations, `-` for deletions, `*` for changes and `=` for unchanged fields. Storage reports modified keys. A deleted account does not enumerate its old storage trie.
* `vmTrace` records executed bytecode, opcode costs, remaining gas, stack outputs, affected memory windows, storage writes and nested execution. It omits implicit end-of-code padding. The recorder limits a transaction to 100,000 instructions and 128 nested execution frames.

Use `pending` with `trace_block` or `trace_replayBlockTransactions` to replay the [local candidate](rpc.md#reading-the-pending-block) from its parent. Both return an empty array for an empty candidate. Block hashes in the response describe that request's candidate. Hash lookups and `trace_filter` still require stored history. See how [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/api_backend.go#L147-L155) and [Reth](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-eth-api/src/helpers/block.rs#L175-L194) select pending blocks.

Calls and signed transactions start from the selected block's post-state. Omit the block or pass `null` to use `latest`. Selecting `pending` builds one candidate and applies its transactions before tracing. Signed transactions use ordinary transaction validation and accept no overrides. Up to 1,024 calls in a sequence share a private working state and the configured RPC gas budget. Each successful transition advances that state for the next call. All changes are discarded at the end of the request, including on errors.

The [Reth positional arguments](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-api/src/trace.rs#L18-L51) apply account overrides once before the first call. Each `stateDiff` describes the next transition from that point. Block overrides apply to the whole sequence. Use `null` to skip an optional argument. The same fields as `eth_call` apply, including precompile relocation and a 256-bit `blobBaseFee`.

Both methods also accept [Erigon’s configuration object](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc.go#L102-L147)
in place of the account map. It supports `stateOverrides`,
`blockOverrides` and `tracerConfig`. A separate block argument is allowed when the
object omits block overrides or sets them to `null`. Mixing account
addresses and configuration fields, specifying block overrides twice
or using unknown options returns `-32602`.

For `trace_call` and `trace_callMany`, pass
[`{"tracerConfig":{"includePrecompiles":true}}`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc_test.go#L3973-L3985)
to include nested precompile calls in the flat `trace` for every call in
the request. By default the tracer omits ordinary nested `CALL` and
`STATICCALL` rows targeting precompiles and numbers the remaining
children consecutively. Top-level calls remain visible in both modes.

This call returns the overridden block number, 999, as a 32-byte word.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "trace_call",
  "params": [
    {"to": "0x00000000000000000000000000000000cafe0002"},
    ["trace"],
    "latest",
    {
      "stateOverrides": {
        "0x00000000000000000000000000000000cafe0002": {"code": "0x4360005260206000f3"}
      },
      "blockOverrides": {"number": "0x3e7"}
    }
  ]
}
```

A `time` or `timestamp` override selects the execution rules once for the entire sequence, including precompile moves and frame calls. This follows the order in Erigon’s [single-call](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc.go#L1424-L1454) and [multi-call](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc.go#L1676-L1684) handlers. Calls can cross Bogota in either direction while retaining the selected post-state. Changing the underlying EVM revision or blob schedule returns `-32000`.

The following pair returns the values 42 and 43 as 32-byte words. A separate request sees the original account.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "trace_callMany",
  "params": [
    [
      [{"to": "0x0000000000000000000000000000000000000043"}, ["stateDiff"]],
      [{"to": "0x0000000000000000000000000000000000000043"}, ["stateDiff"]]
    ],
    "latest",
    {
      "0x0000000000000000000000000000000000000043": {
        "code": "0x6000546001018060005560005260206000f3",
        "stateDiff": {
          "0x0000000000000000000000000000000000000000000000000000000000000000": "0x0000000000000000000000000000000000000000000000000000000000000029"
        }
      }
    }
  ]
}
```

Historical replay requires the retained block body and parent state for transaction execution. It applies block-start system calls and replays earlier transactions once. The methods share a five-second request deadline and the existing trace response limit, normally 32 MiB.

### Reth call batches

```sh
python3 tools/reth_trace.py build/eth-cpp --reth .cache/refs/reth
```

[The adapter](../tools/reth_trace.py) reads the bytecode, addresses and overrides from [four pinned Reth scenarios](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/trace.rs#L964-L1197). It runs them through JSON-RPC at height one on a local Cancun chain. Both builds passed the default and pending block checks, overrides, deployment over seeded storage and the shared recording limit.

Each request now shares one instruction recording budget across all calls or block transactions. A separate size check covers the compact JSON response. The fixture's 100,000-gas loop produced a 1,939,540-byte result. Its smallest passing power-of-two recording budget was 4 MiB. Before the fix, two recordings fit because each received a fresh budget. The batch now fails with `-32000` and a subsequent single call succeeds.

## Bogota execution

For type 6, the block limit applies to the execution reservation and the
state reservation separately. A [regression test](../tests/frame.py)
replays a transaction with a 3 million execution grant and a 12 million
state grant in a 12 million gas block. An explicit call allowance or
operator RPC gas cap still limits the combined reservation.

The eleven methods support Bogota on the configured Hegotá devnet 1 chain, including `trace` and `stateDiff` for signed EIP-8141 frame transactions. A type-6 call uses its supplied approval program and frame gas budgets. Its nonce keys and access list must be empty on this devnet. The top-level gas limit and gas used follow the Bogota [debug call tracer](tracing.md), including the receipt charge across both gas dimensions. Both builds support `vmTrace` for ordinary and EIP-8141 transactions.

In the LEVM build, a request for `vmTrace` or individual EIP-8141
frame rows also runs the C++ observer on the same private pre-state.
LEVM supplies the output, receipt charges and the state for later
transactions. The client checks the aggregate gas, call outcome, return
data and any requested state diff. For frames it also compares each
status, execution gas charge and state gas charge with the corresponding
LEVM receipt, in order. A disagreement returns `-32000`. Both passes
share the request deadline and consume one transaction gas allowance.
Ordinary call trees and state-only requests skip the observer.

For EIP-8141, `trace` in both builds follows [Erigon’s synthetic root and frame paths](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/frame_tracing_test.go#L682-L706). The root at `[]` calls the entry point `0x00000000000000000000000000000000000000aa` from the sender. Its children preserve the original frame indices, including native proofs, default approvals, precompiles and skipped frames. Proof inputs contain the resolved claim. For example, the signed KEY_REQUEST queue call is at `[2]`. Use `trace_get` with that path or filter by the queue address.

The synthetic root reports the total gas limit and charged receipt gas. Its `action.stateGasReservoir` sums the state grants. Its `result.stateGasUsed` reports final state gas. Each transaction frame separates the execution grant and cost in `gas` and `gasUsed` from the state grant and cost in `stateGasReservoir` and `stateGasUsed`. [Final receipts](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc.go#L507-L534) account for refunds to earlier frames and atomic rollback. A skipped frame has error `frame skipped` and a null result. The root retains its result even when a frame fails.

EIP-8141 `vmTrace` in both builds follows [Erigon’s frame tests](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/frame_tracing_test.go#L571-L595). The synthetic root has `code: "0x"`. Each operation identifies an executed frame by its original zero-based `pc`, omits `op` and stores the bytecode trace in `sub`. A precompile has an empty subtrace. Skipped frames, native proofs, default approvals and other frames that enter neither bytecode nor a precompile have no operation. The instruction and response budgets apply across siblings.

Only synthetic operations combine the execution and state grants in `cost`. Their `ex.used` is the grant minus the final frame receipt charge, after refills and atomic rollback. When one frame clears a slot created by another, the clearing instruction has negative `stateGasCost` and the earlier frame receives the credit.

For Bogota opcode traces, the [Erigon gas fields](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc.go#L193-L209) distinguish execution and state charges. `cost` records execution gas. `stateGasCost` records a signed state charge, including any amount covered by execution gas when the reservoir is empty. A refill appears as a negative charge. `ex.used` and `ex.stateUsed` give the remaining execution and state gas just after the instruction. Zero-valued state fields are omitted.

For example, a cold first write of a new storage slot costs 12,100 execution gas and 97,920 state gas. With an empty reservoir, the remaining execution gas falls by 110,020. Nested calls report the child's storage charges in `sub`. A `REVERT` step shows the meters before rollback. Use `trace` or the receipt to check the transaction charge. Summing opcode costs across frames would count forwarded gas twice.

A faulting instruction has `ex: null`. The recorder preserves the attempted charge for a failed storage allocation. For other exceptional halts it can report only the known base or access cost if the dynamic charge is unavailable.

Historical replay runs the system calls at the start of the selected block and advances from the parent state through the requested transaction. `trace_call`, `trace_callMany` and `trace_rawTransaction` start at a block's post-state without running system calls again. A raw transaction traced at the head before inclusion can have a different fee debit from historical replay because the base fee or fee recipient may change in the next block.

The signed [eth-rattle KEY_REQUEST](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/bin/client/tests/engine.rs) regression checks the transaction, receipt, queue storage and fee changes in both execution configurations. In both builds it also compares the queue frame’s opcode trace across raw execution, call, call batch, transaction replay and block replay. With the pinned checkout available locally, run the command for your build.

```sh
ETHCPP_NATIVE_BOGOTA=1 python3 tests/bogota_tracing.py build-native/eth-cpp --backend native --rattle .cache/refs/eth-rattle
python3 tests/bogota_tracing.py build-levm/eth-cpp --backend levm --rattle .cache/refs/eth-rattle
```

## Reproduce the upstream comparison

```sh
python3 tools/nimbus_trace.py build/eth-cpp --nimbus .cache/refs/nimbus-eth1
```

The adapter reads [Nimbus trace fixtures](https://github.com/status-im/nimbus-eth1/tree/3aff763823ae669b5f832daabe73abe4c985f773/tests/trace_compat) from the revision in `references.lock`. Nimbus identifies their origin as [execution-apis PR 895](https://github.com/ethereum/execution-apis/pull/895). It imports the supplied genesis and 60-block chain, checks the expected tip and compares the entire parsed JSON response to each original expectation. The adapter keeps exact hex strings, error messages, field presence, numeric types and array order. At [029b53e](https://github.com/alt-research/eth-cpp/commit/029b53ee3a4118af59d8ddd39a53dc1cadfc41d6), both builds on Linux x86-64 and macOS arm64 each passed all 26 cases across the nine methods. The suite exercises a single opcode-level reference trace and does not establish compatibility for every opcode, exceptional halt or fork.

### Erigon instruction tests

The [override adapter](../tools/erigon_trace_overrides.py) reads the
[pinned input and expectation tables](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc_test.go#L3828-L3904)
for `TestTraceCallOverrideForms`. It runs seven successful cases and
six expected errors for each of `trace_call` and `trace_callMany`.
The checks cover returned words, result counts, error codes and the
message fragments asserted by Erigon.

```sh
python3 tools/erigon_trace_overrides.py build/eth-cpp --erigon .cache/refs/erigon
```

The [Erigon adapter](../tools/erigon_vm_trace.py) reads four [pinned Go tests](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/trace_adhoc_test.go#L1541-L2041). Each case installs the supplied bytecode in a fresh genesis and invokes `trace_call` over the fixture RPC. The adapter compares the same ordered `vmTraceSteps` fields or individual assertions as Erigon. A rejected opcode or stack operation is absent from the list. An instruction that ran and halted exceptionally remains with null effects. The overflow test compares the length and last two steps.

The subcall tests distinguish an attempted call from entry into a child. An endowment or nonce failure before entry has `sub: null`. Calls to empty code and creation collisions reach the host and keep a subtrace with an empty instruction list.

The native build matched all 21 Osaka cases and six Amsterdam cases, up from ten of 27 before the fault and subcall fixes. The same inputs passed on Bogota with both engines. These runs repeat the same inputs on a later fork. These comparisons check execution order, opcode names, push values, memory windows, storage changes and subcalls. The independent gas checks are in [bogota_tracing.py](../tests/bogota_tracing.py).

```sh
python3 tools/erigon_vm_trace.py build/eth-cpp --erigon .cache/refs/erigon
ETHCPP_NATIVE_BOGOTA=1 python3 tools/erigon_vm_trace.py build-native/eth-cpp --bogota
python3 tools/erigon_vm_trace.py build-levm/eth-cpp --bogota
```
