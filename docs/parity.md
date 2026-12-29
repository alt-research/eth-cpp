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

## Replay and simulate

| Method | Parameters |
| --- | --- |
| `trace_replayTransaction` | transaction hash, types |
| `trace_replayBlockTransactions` | block number or tag, types |
| `trace_call` | call object, types, optional block |
| `trace_callMany` | array of `[call object, types]`, optional block |
| `trace_rawTransaction` | signed transaction bytes, types |

Choose up to three entries in the types array. The response includes `output`, `trace`, `stateDiff` and `vmTrace`. An unrequested trace array is empty and the other unrequested components are `null`. Replays include `transactionHash`. Batch methods return one result per transaction.

* `trace` returns flattened call, creation and self-destruct frames. Root gas excludes intrinsic transaction charges. Ordinary calls report execution cost before refunds.
* `stateDiff` compares accounts before and after each execution. It uses `+` for creations, `-` for deletions, `*` for changes and `=` for unchanged fields. Storage reports modified keys. A deleted account does not enumerate its old storage trie.
* `vmTrace` records executed bytecode, opcode costs, remaining gas, stack outputs, affected memory windows, storage writes and nested execution. It omits implicit end-of-code padding. The recorder limits a transaction to 100,000 instructions and 128 nested execution frames.

Calls start from the selected block's post-state, defaulting to `latest`. A raw transaction executes against `latest` with ordinary transaction validation. Up to 1,024 calls in a sequence share a private working state and the configured RPC gas budget. Each successful transition advances that state for the next call. All changes are discarded at the end of the request, including on errors.

Historical replay requires the retained block body and parent state for transaction execution. It applies block-start system calls and replays earlier transactions once. The methods share a five-second request deadline and the existing trace response limit, normally 32 MiB. Bogota execution is currently unsupported by these methods. Use the separate [debug tracing interface](tracing.md) where applicable.

## Reproduce the upstream comparison

```sh
python3 tools/nimbus_trace.py build/eth-cpp --nimbus .cache/refs/nimbus-eth1
```

The adapter reads [Nimbus trace fixtures](https://github.com/status-im/nimbus-eth1/tree/3aff763823ae669b5f832daabe73abe4c985f773/tests/trace_compat) from the revision in `references.lock`. Nimbus identifies their origin as [execution-apis PR 895](https://github.com/ethereum/execution-apis/pull/895). It imports the supplied genesis and 60-block chain, checks the expected tip and compares the entire parsed JSON response to each original expectation. The adapter keeps exact hex strings, error messages, field presence, numeric types and array order. At [029b53e](https://github.com/jiayaoqijia/eth-cpp/commit/029b53ee3a4118af59d8ddd39a53dc1cadfc41d6), both builds on Linux x86-64 and macOS arm64 each passed all 26 cases across the nine methods. The suite exercises a single opcode-level reference trace and does not establish compatibility for every opcode, exceptional halt or fork.
