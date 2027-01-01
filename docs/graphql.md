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

Use a `0x` prefix for `Bytes` and `Bytes32` inputs. Hex digits can mix
upper and lower case in literals and variables. For example, a block hash
with uppercase digits resolves to the same block as its lowercase form.

The supported [Ethereum GraphQL](https://eips.ethereum.org/EIPS/eip-1767)
subset includes named operations, variables, aliases, nested
selections, named and inline fragments, `__typename`, `@include` and `@skip`.
Subscriptions and schema introspection are outside this implementation.
Validation and execution errors return HTTP 400 with an errors array. Limits
include a 512 KiB request, 128 KiB query, 128 blocks per range, 1,024 RPC
reads and eight simulations. Parsing and fragment expansion each have a
4,096 node budget. Expanded selections allow 15 levels, 256 response keys
per selection set and 16 MiB of argument data across the document.

When a document contains multiple operations, give each a unique name
and pass `operationName` in the JSON request, as in
[Geth's HTTP handler](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql/service.go#L52-L108).
The client checks fields, fragment references and variable types in
every operation. Only the selected operation receives the supplied
variables and runs its resolvers. For example, this request reads the
head without requiring a signed transaction or submitting one.

```json
{
  "query": "query Head { block { number } } mutation Send($tx:Bytes!) { sendRawTransaction(data:$tx) }",
  "operationName": "Head"
}
```

Both `logs` and `block.logs` accept a single address or topic in a list
position. For example, `topics: [A, B]` matches two consecutive positions,
while `topics: [[A, B]]` accepts either topic in the first position. Use
`[Address!]` and `[[Bytes32!]!]` for the corresponding variable declarations,
even when supplying a single JSON string. Account addresses are returned in
lowercase.

## Reading errors

The client validates the full document before running any mutation.
Unknown fields, unknown arguments and missing required field arguments
include a one-based source line and column in `errors[].locations`.
For a variable type mismatch the two locations identify its declaration
and the incompatible use, including uses inside fragments and directives.
Null entries in a required list element point to the variable declaration
and name the expected element type.

`Long` accepts unsigned 64-bit integers, decimal strings and canonical
`0x` quantities. Negative block selectors and transaction or ommer indices
return `null`. If a field's `Long` argument fails conversion, the response
omits that field and reports the error alongside any valid sibling data.

During execution, a failing field reports its response path. Each path
uses aliases when present and zero-based indices inside lists. The schema
determines where the result becomes `null`. For example, this query requests
two block identifiers together, which the resolver rejects.

```graphql
{
  head: block(number: 0, hash: "0x0000000000000000000000000000000000000000000000000000000000000000") {
    number
  }
  chainID
}
```

On the supplied development chain the HTTP 400 response preserves `chainID`.

```json
{
  "data": {"head": null, "chainID": "0x7a69"},
  "errors": [{"message": "only one of number or hash must be specified", "path": ["head"]}]
}
```

If a non-null field fails, the error propagates to its nearest nullable
parent. For example, `Block.transactions` allows a null list and requires
non-null entries. If a transaction's required `from.balance` fails, the
list becomes `null` and the block's other fields remain available. A
non-null root failure sets `data` to `null`. A failed root mutation stops
subsequent mutations. Exceeding 32 resolver errors or a query budget
aborts the operation and returns only an error.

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
stops there. A negative `block(number: …)` returns `null`. An unavailable
positive height or unknown block hash yields a null field and a resolver
error with HTTP 400. This follows [Besu](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/resources/org/hyperledger/besu/ethereum/api/graphql/eth_getBlock_byNumberInvalid.json)
and Hive. [EIP-1767](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-1767.md#L317)
allows a nullable block result and leaves the HTTP status unspecified.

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
For an EIP-8141 frame transaction, `gasPrice` reports the price the VM
observed when reserving gas. Once included, `effectiveGasPrice` and
[`effectiveTip`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/schema.graphqls#L482-L485)
use the final fee per gas after refunds and exclude the separate blob burn.

Historical proof-of-work blocks include the headers of their ommers.
Both `ommers` and `ommerAt` expose each header's fields and RLP through
`rawHeader`. The resolver looks up the ommer's own body by hash when
requested. If the body is unavailable, the [six nullable body fields](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/schema.graphqls#L125-L162)
return `null`. An available body with no transactions or ommers returns
empty lists and zero counts.

By default, `pending.transactions`, `pending.transactionCount` and the nonce from
`pending.account(address: …).transactionCount` use the executable pool.
A pending transaction has no block, index or receipt. Its `status` is
`null` and `rawReceipt` is the empty byte string `"0x"`. Legacy transactions
return an empty `accessList`. Negative transaction and ommer indices return
`null`.

Following [Geth's pending resolvers](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql/graphql.go#L1243-L1305),
the first pending balance, code, storage or call query executes a candidate
child of the latest post-Merge block. Transactions that cannot fit in the
candidate may still appear in the pool. The query reuses the resulting state
and discards any writes from each call. The candidate never enters the block
database or Engine payload cache. `pending.estimateGas` uses the latest
canonical block.

The candidate uses local time or the next second after the parent, whichever
is later. It uses a zero fee recipient, randomness and beacon root, no
withdrawals or forced inclusions, and the next slot when available. A
proposer can choose different attributes or transactions. Building the
candidate consumes one simulation from the query budget, accepts up to
16 MiB of selected transactions and makes one execution attempt. If the
block gas limit exceeds `ETHCPP_RPC_GAS_CAP`, selected transaction gas limits
must also fit within that cap. The query returns an error if these bounds
are exceeded or the parent predates the Merge.

GraphQL [`gasPrice`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql/graphql.go#L1463-L1471)
adds the local priority fee suggestion to the current head's base fee.
`nextBaseFeePerGas` returns `null` before activation and the initial
1,000,000,000 wei when the next block activates London.

## Optional historical views

Add `--graphql-legacy` alongside `--graphql` for two older query conventions.
The same option works with `rpc-fixtures`, which already accepts GraphQL.

* `gasPrice` samples each transaction's effective price once across up to 100
  canonical blocks. This follows [OpenEthereum's sample](https://github.com/openethereum/openethereum/blob/6c2d392d867b058ff867c4373e40850ca3f96969/crates/ethcore/src/client/traits.rs#L391-L416)
  and [one-based percentile](https://github.com/openethereum/openethereum/blob/6c2d392d867b058ff867c4373e40850ca3f96969/crates/util/stats/src/lib.rs#L116-L125)
  with rank `floor(transactionCount / 2)`. The scan stops at the oldest
  retained body. It uses the ordinary suggestion for fewer than two samples
  or a window larger than 64 MiB or 100,000 transactions. Blocks containing
  frames need receipts to calculate the effective price. Those receipts
  count toward the byte limit, and missing history triggers the same fallback.
  Aliases share one scan per query, charged as 100 reads. The price may fall
  below the current base fee. JSON-RPC suggestions and transaction fields
  remain unchanged.
* `pending.transactionCount` and `pending.transactions` include queued
  transactions, in local admission order. [Besu's resolver](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/graphql/internal/pojoadapter/PendingStateAdapter.java#L66-L79)
  counts and lists the [whole pool](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/eth/src/main/java/org/hyperledger/besu/ethereum/eth/transactions/layered/AbstractTransactionsLayer.java#L150-L157).
  Queued transactions still wait for missing nonces before they can affect
  pending account state, calls, proposals or peer announcements.

The independent [`--txpool-local-price-bump`](txpool.md#admission-and-block-selection)
option changes admission for local replacements across RPC interfaces.
`--graphql-legacy` alone leaves admission unchanged.

## Reproduce checks

```sh
python3 tests/graphql.py build/eth-cpp
python3 tests/rpc_extra.py build/eth-cpp .cache/refs/execution-apis/tests
python3 tools/graphql_schema.py | diff - src/graphql_schema.inc
python3 tools/geth_graphql.py build/eth-cpp
python3 tools/hive_graphql.py build/eth-cpp
```

The schema generator reads the [pinned execution API schema](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/schema.graphqls).
Both cross-client runners exit nonzero on any difference.
`tools/geth_graphql.py` needs a clean Geth checkout at the revision in
`references.lock` and Go with its module dependencies. The first run can
download modules. It runs four [Geth GraphQL tests](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql/graphql_test.go)
with a temporary Go overlay to export their original requests, expectations,
genesis and RLP chains. The C++ client matched 22 of 24 response bodies and
HTTP status codes, including all transaction, concurrent resolver and
withdrawal cases. Geth returns `null` for a missing positive height where
Hive expects HTTP 400. Its empty creation estimate includes a margin of 793 gas.

The last command runs all 51 [Hive inputs](https://github.com/ethereum/hive/tree/28abc34dfd2a8199560f0faee3a847a411b88ab4/simulators/ethereum/graphql)
in order on a single in-memory chain. The [Docker runner](../tools/hive/run.sh)
also uses a single worker for GraphQL because later queries depend on earlier
submissions.
The default Docker run and local runner each passed 48 cases. Three differences remain.

| Case | Observed behavior |
| --- | --- |
| 07 | Block 34 has a base fee of 876,019,786 wei. The local tip adds 1,000,000,000 wei. Both prices the fixture accepts (1 or 16 wei) fall below the next block's [base fee](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-1559.md#L212) of 767,330,497 wei. |
| 35 | The sender's next nonce is 34, so the nonce 50 transaction submitted in case 34 stays queued. The default pending list omits it. The fixture also expects 21,000 gas for an empty request without a destination. |
| 38 | Cases 36 and 38 use the same sender and nonce 55. The price rises from 100,000,000,000 to 100,000,000,001 wei. The pool enforces a [10% replacement bump](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/txpool/legacypool/legacypool.go#L163). |

The local runner reports the chosen options and keeps the pinned expectations.
The legacy view covers case 07 and the queued entry in case 35. A zero local
price bump covers case 38, following [Hive's Besu configuration](https://github.com/ethereum/hive/blob/28abc34dfd2a8199560f0faee3a847a411b88ab4/clients/besu/besu.sh#L148).
Each option alone passed 49/51. With both, the local replay passed 50/51.

```sh
python3 tools/hive_graphql.py build/eth-cpp --graphql-legacy --txpool-local-price-bump 0
```

Case 35 then differs only on `estimateGas`, so the command still exits nonzero.
Omitting `to` requests contract creation. On this chain [Homestead](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-2.md#L27)
activates at block 33. An empty creation needs 21,000 gas at block 32 and
53,000 gas at blocks 33 and 34. At the head, an `eth_call` with no recipient
and 21,000 gas fails the intrinsic gas check.
[Besu's corresponding test](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/resources/org/hyperledger/besu/ethereum/api/graphql/graphql_pending.json)
also expects 53,000 gas for that call.

A [pinned Geth](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql)
GraphQL test imported the Hive chain through block 34, using Geth's
default Cancun blob schedule for the omitted setting. The genesis and
block 34 hashes matched. Geth's pending estimate for empty creation was
53,793 at the default 1.5% tolerance and 53,000 at zero tolerance.
Both C++ builds rejected the same call at 52,999 and accepted it at
53,000. A transfer with an explicit recipient still needed 21,000 gas.
