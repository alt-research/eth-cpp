# GraphQL queries and submission

Add `--graphql` to a server with an application RPC port. Both HTTP listeners
remain on loopback. Origin and Host checks also apply to GraphQL.

```sh
build/eth-cpp serve --genesis tests/genesis.json --data data/graph \
    --rpc-port 8545 --port 8551 --graphql
```

From another terminal, query the canonical head and an account at that height.

```sh
curl -sS -H 'Content-Type: application/json' http://127.0.0.1:8545/graphql \
  --data '{"query":"query Head($who:Address!) {block{number hash account(address:$who){balance transactionCount}}}","variables":{"who":"0x0000000000000000000000000000000000000000"}}'
```

The [resolver](../src/graphql.cpp) uses the node's selected chain, transaction
pool, receipts, calls and fee suggestions. The `sendRawTransaction` mutation
submits signed bytes under the same [admission policy](txpool.md) as JSON-RPC.
Enabling this endpoint allows any local application with access to the port
to submit signed transactions. Signing keys stay behind the Engine JWT.

The supported [Ethereum GraphQL](https://eips.ethereum.org/EIPS/eip-1767)
subset includes one operation per request, variables, aliases, nested
selections, named and inline fragments, `__typename`, `@include` and `@skip`.
Subscriptions and schema introspection are outside this implementation.
Validation and execution errors return HTTP 400 with an errors array. Limits
include a 512 KiB request, 128 KiB query, 128 blocks per range, 1,024 RPC
reads and eight simulations. Parsing and fragment expansion each have a
4,096 node budget. Expanded selections allow 15 levels, 256 response keys
per selection set and 16 MiB of argument data across the operation.

## Reusing selections

This example selects the header once at each height. Set `withParent` to
`true` to read the same fields for each parent.

```graphql
query Recent($withParent: Boolean = false) {
  blocks(from: 0, to: 2) {
    ...Header
    ... on Block @include(if: $withParent) {
      parent { ...Header }
    }
  }
}
fragment Header on Block { number hash timestamp }
```

Named fragments can appear before or after the operation. A fragment's
type must match the object where it is used. The resolver checks skipped
selections, unused definitions, cycles and argument conflicts before
executing any mutation. Selections that share a response key must use the
same field and arguments. Their subfields merge, and a repeated mutation
under that key executes once. Distinct aliases execute separately and
retain their individual execution cost.

## Block and pending queries

As in [Geth's range resolver](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql/graphql.go#L1348-L1392),
`blocks` requires `from` and includes both endpoints. Omit `to` to read
through the current head. An explicit range that extends beyond the head
stops there. A negative `block(number: …)` returns `null`. Unavailable
positive block numbers and unknown block hashes return HTTP 400, following
the pinned Hive cases.

The [pinned Geth schema](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql/schema.go#L279-L283)
adds two nullable Amsterdam fields. `slotNumber` is the consensus slot and
`blockAccessListHash` is the EIP-7928 commitment. Each returns `null` when
absent from the header. This query reads both fields at the head and its parent.

```graphql
{
  block {
    number slotNumber blockAccessListHash
    parent { number slotNumber blockAccessListHash }
  }
}
```

When selecting a block by hash, its transaction receipts and the transactions
referenced by its logs follow that block even before fork choice selects it.
The resolver reuses the most recent block's receipts within a query.

`pending.account(address: …).transactionCount` includes executable pool
transactions. Balance, code, storage and simulations use the latest canonical
state. A pending transaction has no receipt, so `status` is `null` and
`rawReceipt` is the empty byte string `"0x"`.

## Reproduce checks

```sh
python3 tests/graphql.py build/eth-cpp
python3 tools/graphql_schema.py | diff - src/graphql_schema.inc
python3 tools/hive_graphql.py build/eth-cpp
```

The schema generator reads the [pinned execution API schema](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/schema.graphqls).
The last command runs all 51 [Hive inputs](https://github.com/ethereum/hive/tree/28abc34dfd2a8199560f0faee3a847a411b88ab4/simulators/ethereum/graphql)
in order on a single in-memory chain and exits nonzero on any difference.
The Docker run and local runner each passed 48 cases. Three differences remain.

| Case | Observed behavior |
| --- | --- |
| 07 | The local gas price suggestion uses the next base fee and a gas-weighted tip. The fixture accepts 1 or 16 wei. |
| 35 | Estimating an empty creation on the pending chain costs 53,000 gas. The fixture expects 21,000. |
| 38 | The second transaction with nonce 55 increases the gas price by one wei. The pool enforces a 10% replacement bump. |
