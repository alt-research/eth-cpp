# Local RPC, witnesses and peer discovery

Start a disposable Cancun chain from a normal [build](../README.md#build-and-test).

```sh
build/eth-cpp serve --genesis tests/genesis.json --data data/rpc \
  --port 8551 --rpc-port 8545
```

The Engine listener requires JWT. The optional application listener accepts HTTP POST and WebSocket upgrades at `127.0.0.1:8545/`. It rejects requests with an Origin header. Host defaults to `localhost` or `127.0.0.1`. The `--hosts` option adds a comma-separated list. Local applications can submit transactions.

For parallel development servers, use `--port 0 --rpc-port auto`.
The kernel assigns both loopback ports. The server prints the Engine
address first and the application address on a second line beginning
with `rpc listening`. The read-only mainnet archive still requires an
explicit application port.

[`eth_protocolVersion`](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-1474.md#L1788-L1800)
takes no parameters. It returns the highest ETH version supported for new
inbound connections at the canonical head, `0x47` (71) before Osaka and
`0x48` (72) from Osaka onward. This also works without connected peers
and on the read-only archive listener. Individual sessions can negotiate
a lower version.

The [client and network queries](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/client.yaml)
`eth_chainId`, `eth_syncing`, `eth_blockNumber`, `net_version`, `net_listening`
and `net_peerCount` take no arguments. The same applies to
[`eth_capabilities`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/capabilities.yaml)
and [`web3_clientVersion`](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-1474.md#L131-L139).
Omit `params` or send `[]`. Extra positional arguments, including a single
`null` in the array, return `-32602`.

While a forkchoice update is waiting for an unknown head, `eth_syncing`
reports the local height as `highestBlock` until headers establish the
target height. All three [sync progress fields](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/client.yaml)
are hexadecimal quantities. Equal heights can occur during this wait.
The method returns `false` once the pending choice clears.

## JSON-RPC notifications and batches

The HTTP and WebSocket listeners follow [JSON-RPC 2.0 notification rules](https://www.jsonrpc.org/specification#notification).
Omit `id` to execute a request without receiving a result or method error.
For example, an `eth_uninstallFilter` notification removes the filter.
An explicit `"id": null` still gets a reply. Engine requests require a
valid JWT in both cases.

Each batch accepts 1–32 entries. Only calls and malformed entries appear
in the reply. A single notification or a batch of only notifications
returns HTTP 200 with an empty body, or no WebSocket response frame.
See the [Besu HTTP tests](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/JsonRpcHttpServiceTest.java#L1153-L1176)
and [Geth batch test](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/rpc/testdata/reqresp-batch.js#L1-L3).

A request needs `"jsonrpc": "2.0"` and a nonempty method name. If supplied,
`id` must be a string, number or null, and `params` must be an array or object.
An invalid request returns [`-32600`](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-1474.md#L28-L42)
with the supplied valid ID or null. Method-level parameter checks still
apply, including the requirement to pass positional parameters in an array.

## Engine parameter validation

The authenticated listener checks forkchoice hashes, payload attributes and payload body requests against the Engine [DATA and QUANTITY formats](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/common.md). For example, a 32-byte hash needs its `0x` prefix, and the quantity zero is `"0x0"`.

The V1 and V2 payload body methods accept up to 1,024 hashes or a range
count of 1,024, matching [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/payload.rs#L49)
and [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/node/src/answer.rs#L68).
Hash requests preserve order and return `null` for missing bodies. The
server reads each distinct body once. Ranges end at the canonical tip.
For results longer than 64 entries, the server also estimates the JSON
size, counting repeated entries and V2 access lists. A request above the
count limit or the 256 MiB estimate returns `-38004`. Retry in smaller batches.

The [Amsterdam V2 payload body methods](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/amsterdam.md#engine_getpayloadbodiesbyhashv2)
check each stored block access list against its header before returning
it. Both hash and range requests preserve the body with a null
`blockAccessList` for pre-Amsterdam blocks and for missing or mismatched
lists. An unavailable body still returns a null entry.

[`engine_getClientVersionV1`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/identification.md#clientversionv1)
accepts any two ASCII letters as the client code, including mixed-case
and unregistered codes. As in the [Ethrex tests](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/test/tests/rpc/client_version_tests.rs#L111-L163),
the name and version must be strings and the commit must be four bytes
of `0x`-prefixed DATA. A malformed identity returns `-32602`.

For older consensus clients the Engine listener advertises
[`engine_exchangeTransitionConfigurationV1`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md#engine_exchangetransitionconfigurationv1).
It validates the three fields and returns the local terminal total
difficulty or `2^256 - 2^10` when the setting is absent. This client has no
terminal block override, so the returned hash and number are zero.
Like [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/exchange_transition_config.rs#L152-L175),
it warns on a difficulty or hash mismatch and ignores a difference in
the number alone. [Cancun deprecated this exchange](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/cancun.md#L212-L220).
The node never requires polling.

For `engine_forkchoiceUpdatedV1` through `V5`, the
[second parameter](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/openrpc/methods/forkchoice.yaml)
can be absent, `null` or an object. Other types, malformed forkchoice hashes
and duplicate forkchoice state fields return `-32602` before the head,
checkpoints or sync target can change.

A correctly encoded all-zero `headBlockHash` returns `INVALID` with
null `latestValidHash` and `payloadId`, including on witness requests.
Like [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/fork_choice.rs#L1247-L1254),
the client leaves any pending sync target in place. Zero remains valid
for an unspecified safe or finalized hash.

The node checks fields inside the attributes object after applying a valid
choice. Malformed or duplicate fields, including withdrawal fields, then
return `-38003` and leave the new head in place. An unknown head can return
`SYNCING` without checking these fields. This ordering follows
[Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/fork_choice.rs#L468-L536).
The [Engine tests](../tests/engine.py) cover both error paths and mixed
batches.

A pending sync target survives an invalid safe or finalized checkpoint,
a rejected reorg and an ignored update to a finalized ancestor. A
[committed forkchoice](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md#L217-L243)
replaces that target even if its proposal attributes subsequently fail.
If a deferred choice itself proves inconsistent when its head arrives,
the node stops pursuing it. The valid block stays available for a fresh
choice. The [Besu comparison](upstream-vectors.md#besu-engine-acceptance)
covers the checkpoint errors and payload parameter diagnostics.

The client checks proposal attributes in the order specified for
[Amsterdam](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/amsterdam.md#L222-L226)
and [Bogota](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/bogota.md#L163-L167).
Known fields from a newer version cause `-38003` when non-null. This
includes an inclusion list sent to V4, even an empty list. A well-formed
request outside its fork window returns `-38005` before the node compares
its timestamp to the parent. Within the window the timestamp must advance
or the request returns `-38003`. Forkchoice V2 still accepts V1 attributes
before Shanghai. The version checks follow
[eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/engine/src/lib.rs#L409-L451)
and the timestamp ordering matches
[Ethrex V3](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/fork_choice.rs#L1288-L1316).

When building or refreshing a Bogota proposal, the client checks ordinary
pool transactions against the proposed block's gas limit, base fee and
blob base fee before reserving space. If a transaction no longer fits,
it and its higher nonces stay in the pool. The builder can still include
transactions from other senders. The [proposal tests](../tests/inclusion.py)
cover all three limits, including a fee change between parent and child.

The V1 and V2 `newPayload` methods validate the single payload argument
before reporting an unsupported fork, following the
[Ethrex V2 handler](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/payload.rs#L149-L174).
At a Cancun timestamp a missing state root, malformed withdrawal or extra
argument returns `-32602`. A well-formed older payload returns `-38005`,
even when its base fee exceeds this execution backend's range.

V1 also rejects non-null `withdrawals`, `blobGasUsed` or `excessBlobGas`
with `-32602` at any timestamp. These fields are outside the
[Paris payload](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md#L41-L58).
The validation order follows [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/payload.rs#L1567-L1580)
and [eth-rattle](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/engine/src/lib.rs#L234-L244).
For V2, a well-encoded Cancun payload reaches the
[timestamp check](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/cancun.md#L222-L235)
and returns `-38005`. The [transition tests](../tests/engine.py) exercise
both cases as well as the V1 witness and stateless methods.

Before returning `SYNCING` for an unavailable parent or pruned parent
state, the client checks the signed transaction encodings committed by
the header. A malformed transaction returns `INVALID` with a null
`latestValidHash` and never enters the deferred queue. This follows
[Paris step 6](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md#L164-L179)
and [Ethrex's payload decoding](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/payload.rs#L1957-L1974).
The separate V6 inclusion list still tolerates malformed entries.

After parent state pruning, a repeated `newPayload` for a canonical block
can still return `VALID` across a restart. The client checks the payload
commitments and blob hashes, requires the parent header and retained
block history, then verifies the receipt root against the stored receipts.
This follows the known-block handling in
[Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/payload.rs#L2806-L2824)
and [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/api.go#L1083-L1092).
A Snap header alone cannot establish that the block was executed.
Generating a witness or evaluating a new V6 inclusion list still requires
the parent state. The [restart test](../tests/engine.py) also checks
that a sibling with an unavailable parent state returns `SYNCING`.

For a [Bogota V6 retry](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/bogota.md#L103-L109)
after pruning, the client can reuse the cached `inclusionListSatisfied`
value if the block hash and ordered eligible transactions match.
The stored fork-choice result alone cannot identify the list. After
a restart or cache eviction, V6 returns `SYNCING` with a null inclusion
result if the parent state is unavailable. The [retry tests](../tests/inclusion.py)
cover both outcomes, reordered lists, duplicates and witness requests.

If a queued Bogota payload fails to save after its parent commits,
a successful `engine_newPayloadV6` retry replaces the queued inclusion
list for that block. The client then processes waiting descendants.
The [recovery test](../tests/inclusion.py) checks that
`engine_forkchoiceUpdatedV5` reports the retry's inclusion result
both immediately and after restart.

For [Cancun `engine_newPayloadV3`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/cancun.md#engine_newpayloadv3), a malformed envelope takes precedence over an unsupported timestamp. For instance, a missing state root or malformed withdrawal returns `-32602` even before activation. A well-encoded payload outside Cancun returns `-38005` without executing its transactions.

From V3 through V6 the [field check](../src/node.cpp) rejects unexpected
populated members in the payload or a withdrawal with `-32602`. This
applies even when the parent is missing or the block is cached. A null
field counts as absent. The [Engine tests](../tests/engine.py) cover
both retries and first submissions.

On the active fork, the Engine also checks wire encodings before narrowing
block numbers, gas quantities and base fees to the execution backend's
limits. For example, a V5 request with a gas limit of `2^63` and a
one-byte [execution request](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/prague.md#engine_newpayloadv4)
returns `-32602`. With otherwise valid parameters that gas limit alone
returns `INVALID` with a null `latestValidHash`.

When execution rejects a payload, [Paris](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md#payload-validation)
uses a zero `latestValidHash` if the last valid ancestor is a proof-of-work
block. The client returns that same value for the rejected block, its
descendants and subsequent forkchoice calls, following [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/api.go#L1296-L1311).
A valid proof-of-stake parent contributes its actual hash.

For an incorrect payload block hash, [Paris V1](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md#L176)
returns `INVALID_BLOCK_HASH`. [Shanghai V2](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/shanghai.md#L105-L113)
and later methods return `INVALID`, including when V2 carries a Paris
payload. Both responses have a null `latestValidHash`. A mismatched
envelope leaves a previously stored valid block with that hash intact.

[Cancun’s ordered blob hash check](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/cancun.md#L115-L119)
applies to every V3 through V6 submission. If the supplied hashes differ
from those in the transactions, the result is `INVALID` with a null
`latestValidHash`, even for a previously rejected block or its child.
A retry with the correct hashes still reports any underlying block
failure. The [signed blob tests](../tests/blobs.py) cover both orders.

V4 through V6 also check the common payload fields, execution requests,
and any required slot and inclusion list fields before returning
`-38005`. This checks their encoding without running the transactions.
As in [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/engine/payload.rs#L573-L589),
V5 and V6 check that a supplied `blockAccessList` is hex DATA before
the fork check. A boolean, odd-length hex string or non-hex digit yields
`-32602`. The fork check still precedes the presence and RLP checks,
so an absent list or `"0x01"` on an unsupported fork yields `-38005`.
[Engine requests](../src/rpc_input.hpp) reject duplicate JSON members
with `-32602`, except for the deferred forkchoice attribute checks described above.
As with [Ethrex's authenticated request decoder](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/rpc.rs#L477-L501),
two `params` fields cannot select a payload. An ambiguous `engine_getPayload`
request leaves the proposal open to incoming transactions. The parser
compares decoded names, including escaped spellings, and handles each
member of a batch independently. See the
[eth-rattle request checks](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/engine/src/lib.rs#L219-L337)
and [Engine regression tests](../tests/engine.py).

For [Amsterdam `engine_newPayloadV5`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/amsterdam.md#L124-L126)
and Bogota V6, a malformed RLP block access list returns `INVALID` with
a null `latestValidHash`, even if the parent is missing. This check also
applies to witness requests. Malformed submissions stay out of the deferred
queue and bad-block diagnostics. A well-encoded list that differs from
execution is a separate block validity failure. The Engine and Snap paths
share the [list decoder](../src/access_list.hpp).

The deferred queue holds up to 128 payloads and 32 MiB of accounted
payload data. Under pressure it keeps the requested forkchoice head
and as many consecutive parents as fit. Other entries leave in arrival
order. A new parent can join two waiting segments. The [Bogota inclusion
tests](../tests/inclusion.py) check both arrival orders and the saved
inclusion result after competing payloads fill the queue.

## Wallets and events

```sh
curl -s http://127.0.0.1:8545/ -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"eth_newBlockFilter","params":[]}'
```

Pass the resulting ID to `eth_getFilterChanges`, then `eth_uninstallFilter`. Log filters use `eth_newFilter` and can also query history with `eth_getFilterLogs`. Pass `true` to `eth_newPendingTransactionFilter` to receive full transactions. Polling filters expire after five idle minutes. After a journal overrun, recreate the filter and backfill from the last known block.

For subscriptions, send a JSON text frame on the application WebSocket.

```json
{"jsonrpc":"2.0","id":1,"method":"eth_subscribe","params":["logs",{}]}
```

Additional streams include `newHeads`, `newPendingTransactions`, `transactionReceipts` and `syncing`. Reorgs emit removed logs before replacement logs. Use `eth_unsubscribe` on the same connection. There are four socket slots and 128 subscriptions per socket. Slow readers can be disconnected.

With `--rpc-trace`, the same socket supports
[Geth's `traceChain`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/api.go#L207-L233)
subscription. For example, this request traces canonical blocks after genesis
through the head at registration.

```json
{"jsonrpc":"2.0","id":3,"method":"debug_subscribe","params":["traceChain","0x0","latest",{"tracer":"callTracer"}]}
```

Each `debug_subscription` notification contains the subscription ID and a
result with `block`, `hash` and the `traces` array from `debug_traceBlockByHash`.
Empty intermediate blocks are skipped. The last block is always sent, even
when its array is empty. Pass the ID to `debug_unsubscribe` on the same socket
to cancel or release a completed stream.

Use canonical block numbers or `earliest`, `latest`, `safe` and `finalized`.
The start must precede the end and its state must still be available.
[Trace options](tracing.md) are optional and limited to 16 KiB. Each block
has its own replay deadline and response budget. Streams take turns one block
at a time and share the socket's 8 MiB notification limit. If a reorg removes
the selected end block, pruning overtakes the replay or a block fails to trace,
the server closes the socket with code 1011. Resume from the last confirmed
canonical block on a new connection.

For full pending transactions on the WebSocket, send this request.

```json
{"jsonrpc":"2.0","id":2,"method":"eth_subscribe","params":["newPendingTransactions",true]}
```

Both pending APIs return hashes when the flag is omitted, `false` or `null`. Full events keep `blockHash`, `blockNumber`, `blockTimestamp` and `transactionIndex` null, including when a transaction has already been mined by the time you poll.

* Events begin at registration. Use `txpool_content` for existing pending and queued entries.
* A nonce gap keeps later transactions queued. Closing it through a new transaction or a canonical block publishes the newly pending entries in sender nonce order. A queued replacement supersedes its predecessor before publication.
* An accepted replacement of a pending transaction generates its own event. A duplicate, rejection, drop or inclusion generates none. A rollback can return a transaction to pending and publish it again. The client checks the final pool after reinsertion, including any higher-priced local alternatives retained across the reorg.

These rules follow the [Geth transaction feed](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/txpool/legacypool/legacypool.go#L1257) and its [subscription API](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/filters/api.go#L181). The [comparison script](../tools/geth_pending.py) uses a temporary Go overlay on the pinned checkout. It runs Geth's own pool and filter tests, captures the pool feed for legacy and EIP-1559 transactions, and checks both polling and WebSocket results. The reference test uses Geth's in-memory test chain with a simulated nonce change. The C++ test executes the signed transaction in a local block and rolls it back.

`eth_fillTransaction` returns an unsigned envelope and transaction object for types 0 through 4. Blob transactions must fit the current block's blob schedule even when the caller supplies `gas`. On mainnet that permits six blobs in Cancun and nine in Prague. From Osaka, [EIP-7594](https://eips.ethereum.org/EIPS/eip-7594) caps individual transactions at six even as block limits increase. Sign in your wallet before submission.

The [transaction input](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/transaction.yaml#L519-L600)
uses minimal lowercase hex quantities such as `"0x1"`. The byte fields
`type` and `yParity` accept one or two hex digits. Addresses may use mixed
case. Prefix every hex value with `0x`. Supply bytes and storage keys in
lowercase. Each access list entry contains only `address` and `storageKeys`.
The client also accepts `data` for `input` and `v` for authorization
`yParity`. Supplying both spellings requires matching values.

For type 3, supply either `blobVersionedHashes` or an array of 131,072-byte
hex strings in `blobs`. When you provide blobs, the client derives any
missing hashes and generates KZG commitments and proofs. If you already
have `commitments` and `proofs`, provide both. The client verifies them
and checks any supplied hashes before returning the transaction.

The [execution API](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/transaction.yaml#L158-L187)
uses one proof per blob through Prague and 128 consecutive cell proofs per
blob from Osaka. As in [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/transaction_args.go#L300-L405),
the client upgrades legacy input to cell proofs on Osaka. It also checks
the original proof before upgrading. With blobs, `raw` carries the network
wrapper and `tx` includes the three sidecar arrays. The hash still identifies
the canonical transaction without the wrapper.

`txpool_inspect` groups descriptions by pending or queued status, sender and nonce.

By default `eth_accounts` returns an empty array. [Development wallet mode](wallet.md) adds `eth_sign`, `eth_signTransaction` and `eth_sendTransaction` to the JWT-authenticated Engine port only. For externally signed transactions use `eth_sendRawTransaction`. The fee recipient comes from the consensus client per proposal, so `eth_coinbase` returns the zero address. The block's `miner` field identifies the actual recipient.

Use `--rpc-trace` to expose `debug_traceCall`, `debug_traceTransaction`, `debug_traceBlock`, `debug_traceBlockByHash`, `debug_traceBlockByNumber`, [post-transaction account queries](tracing.md#account-state-after-a-transaction) and the [Parity trace methods](parity.md) on the local application port. The default permits those calls only with an Engine JWT. `--graphql` independently enables [GraphQL](graphql.md). Both options require `--rpc-port`. Tracing can tie up the server while execution runs.

## Simulating signed transaction bundles

`eth_callBundle` executes up to 256 signed transaction envelopes in order
on a temporary copy of a selected state. It neither submits transactions
to the pool nor persists the simulated state. The [RPC tests](../tests/call_bundle.py)
use a local chain to exercise the [Ethrex fee and revert cases](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/call_bundle.rs#L1412-L1490).

Pass one object with `txs` (an array of signed hex envelopes),
`stateBlockNumber` (a height or block tag) and `blockNumber` (the positive
height visible to the simulated transactions). A state tag of `pending`
selects the locally built candidate. The default timestamp is 12 seconds
after the state block. Base fee and excess blob gas advance one step.

* Override the environment with `coinbase`, `timestamp`, `gasLimit`,
  `baseFee` or `difficulty`. The corresponding `blockOverrides` keys
  are `coinbase`, `time`, `gasLimit`, `baseFeePerGas` and `difficulty`.
  It also accepts `prevRandao` and a matching `number`. Conflicting
  values fail the request. `stateOverrides` supports balance, nonce,
  code, full storage and individual storage slots.
* The block gas limit defaults to the smaller of the parent gas limit
  and the RPC gas cap. Explicit limits must fit the cap. Timeout is in
  milliseconds, defaults to 5,000 and is capped at 10,000. Cancellation
  is cooperative and shares the execution tracer's limits.
* A reverted transaction pays gas, consumes its nonce and returns
  `error` and `revert`. Processing continues with the next transaction.
  `revertingTxHashes` is checked for well-formed hashes only. Invalid
  transactions fail the request. Successful rows include `value` with
  return data. Wei amounts are decimal strings. Each row's `gasPrice`
  is the effective tip. `bundleGasPrice` divides the recipient's net
  balance increase by total gas used, rounding down.

To simulate a bundle partway through a mined block, set
[`transactionIndex`](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/call_bundle.rs#L2486-L2590)
to the number of canonical transactions to replay. The block at
`blockNumber` must be a child of the selected state block. Zero runs only
the child's block-start calls. The transaction count replays every
transaction, excluding withdrawals and block finalization. Replay uses
the canonical header before applying bundle overrides. Only bundle
transactions contribute to the returned fees, hashes and gas use.
The index accepts JSON integers and decimal or hexadecimal strings.
Omitting it or passing `null`, an empty string or a negative integer
skips replay. In that case the simulation applies state overrides, then
runs [Ethrex's block-start calls](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/call_bundle.rs#L2294-L2330)
before the first signed transaction. From Cancun, EIP-4788 uses the
selected state's parent beacon block root when present. Supply a 32-byte
`blockOverrides.beaconRoot` to replace it. The aliases `BeaconRoot`,
`parentBeaconBlockRoot` and `ParentBeaconBlockRoot` are also accepted.
From Prague, EIP-2935 stores the selected state block's hash. These calls
affect only the temporary state and add no gas to bundle totals.

An indexed bundle runs the mined child's block-start calls once, before
replay and state overrides. A beacon root override conflicts with any
nonnegative index, including zero.

Both replay and bundle execution cover pre-Amsterdam transactions.
Sidecar wrappers, withdrawals and block hash overrides are unsupported.
RPC error codes can differ from Ethrex.

## Balance changes in a block

[Reth’s `reth_getBalanceChangesInBlock(block)`](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/reth.rs#L94-L133)
maps changed addresses to their **final balances** in wei. A balance reduced
to zero appears as `"0x0"`. An account whose balance ends unchanged is omitted.
Use the authenticated endpoint or enable `--rpc-trace` on the application port.

Supply a height, mined block tag, hash or EIP-1898 selector. The result
includes withdrawals and fee payments. A retained side branch can be queried
by hash unless `requireCanonical` is true.
Genesis, pending blocks and the separate historical archive endpoint are
unsupported. Retain the body and parent state. A pruned parent returns
error `4444`.

Reth uses account changesets to narrow the search. Starting with Amsterdam,
this client uses the stored block access list to find candidate addresses.
It checks the list against the header, verifies the body and receipt roots,
then reads the actual parent and child account records. Applying the
candidate leaves to the parent trie must reproduce the child state root.
For earlier forks, missing data or failed checks, the client falls back to
replaying the block. This shortcut only serves queries on imported blocks.

In a [five-block check on stored Hegotá devnet 1 data](hegota-devnet-1-balances-23891.json),
native execution and LEVM returned identical maps by height and canonical
hash. Across blocks 23,887–23,891, we compared parent and child balances
for 1,166 address entries in the block access lists. Of those, 699 changed.

We [timed the same five queries](hegota-devnet-1-balance-bench-23891.json)
against the replay implementation at `a5a3215`. Eight pairs per build
alternated order on the same four CPUs and SQLite database in tmpfs. Each
fresh process warmed up by hash before the timed loopback RPC calls by
number. Every response matched the saved balance digest.

| Build | Replay, median ± sample SD | Access list, median ± sample SD | Median peak RSS, KiB (replay → access list) |
| --- | ---: | ---: | ---: |
| Native | 317.8 ± 7.8 ms | 104.7 ± 3.2 ms | 38,242 → 22,312 |
| LEVM | 331.6 ± 6.8 ms | 106.4 ± 2.2 ms | 52,490 → 24,424 |

These timings cover the five calls together, including JSON decoding.
They measure the change within eth-cpp. Reth did not participate in this run.

## Trace a rejected block

[Geth's `debug_traceBadBlock(blockHash, options)`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/api.go#L470-L479)
looks up a hash only in the retained bad-block index. Use `debug_getBadBlocks`
to find candidates. An unknown hash or a hash found only in normal block
storage returns `-32000`. Use the authenticated endpoint or enable `--rpc-trace`.

Replay requires the parent state and applies the same body checks and
30-second timeout ceiling as `debug_traceBlock`. Omit the options or pass
`null` for opcode logs, or pass a configuration such as `{"tracer":"callTracer"}`.
[Each transaction](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/api.go#L562-L615)
produces a `txHash` and a `result` in block order. A bad post-state root can
still yield complete traces. An invalid transaction such as a duplicate
sender nonce fails the request. Replay leaves the canonical state unchanged.

## State roots after each transaction

[Geth's `debug_intermediateRoots(blockHash, options)`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/api.go#L494-L550)
returns the state root after each transaction in block order. Use the
authenticated endpoint or enable `--rpc-trace`. The optional second
argument accepts `null` or a trace configuration such as `{"timeout":"10s"}`.
An empty block returns `null`. Genesis and unknown hashes return an error.

Replay starts with the selected block's parent state and runs the opening
system calls once. Each transaction contributes one root, including a
transaction that reverts. Withdrawals, mining rewards and end-of-block
system calls come later, so the last root can differ from the header's
`stateRoot`. Replay requires the parent state and leaves the chain unchanged.

The method also checks the retained bad-block index. If ordinary transaction
validation fails during native replay of a rejected block, it returns only
the roots completed before that transaction. Malformed bodies, unavailable
state, LEVM execution errors and trace budget failures can still return
errors. See the [Geth test](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/api_test.go#L1884-L1995)
and the [local sibling-block and duplicate-nonce tests](../tests/rpc_extra.py).

## Tracing a raw block

[Geth's `debug_traceBlock`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/tracers/api.go#L450-L458)
takes a `0x`-prefixed RLP block and optional [trace options](tracing.md).
Use the bytes returned by `debug_getRawBlock` or supply an unimported block.
The result is one `txHash` and `result` row per transaction in execution order.
Replay starts at the exact parent hash, even on a detached branch, and leaves
the chain and pool unchanged. The parent state must be available. Genesis
and file-based replay are unsupported.

For a new header the block number must follow the parent's and the timestamp
must be at least the parent's. The [Reth gas bound](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/debug.rs#L425-L462)
is the higher of `ETHCPP_RPC_GAS_CAP` and the parent gas limit plus its
integer quotient by 1,024. The client checks the supplied transaction,
ommer and withdrawal commitments even for a known header. Tracing does
not verify consensus or recompute the post-state and receipts roots.

The RPC accepts up to 8 MiB of decoded RLP and 65,536 entries each for
transactions and withdrawals. The public port's 8 MiB request limit includes
hex expansion and JSON. Use the authenticated Engine endpoint for larger
requests. The default timeout is five seconds. Raw traces have a thirty-second
ceiling and share the block trace response budget.

## Log ranges

`eth_getLogs` supports one explicit `blockHash` or up to 2,048 consecutive canonical blocks via `fromBlock` and `toBlock`. Both bounds default to `latest`. Results are ordered by block, transaction and log index, with a limit of 10,000 logs. An invalid range returns `-32602`. A range starting before the log history shown by `eth_capabilities` returns [error 4444](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/filter.yaml#L151-L169), even for a filter that would match nothing.

Use a [range tag](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/block.yaml#L230-L245)
(`earliest`, `safe`, `finalized`, or `latest`) or a minimal lowercase hex
quantity for each endpoint. The range is inclusive. A future endpoint,
a reversed range, and `pending` all return `-32602`. To select one specific
block, supply `blockHash` without range fields. Log filters also accept
[`blockhash` from EIP-1474](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-1474.md#L959-L961).
Using both spellings or combining either with a range returns `-32602`.
A hash passed as a range endpoint cannot select a block.

For an unknown hash, `eth_getLogs` and `eth_getFilterLogs` return
[`-32000` with the requested hash in `error.data`](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-234.md#test-cases).
A known block with retained history and no matching logs returns `[]`.

`eth_getLogs` takes exactly one [filter object](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/filter.yaml#L13-L87).
Prefix addresses, topics and hashes with `0x`. Addresses can use mixed
case. Topics and block hashes take 64 lowercase hex digits. A null topic
matches any value at that position, including a null in a list of
alternatives. All concrete alternatives must still be valid. The client
checks them without computing bloom hashes for a wildcard position.
As in [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/logs.rs#L4888-L4901),
a wildcard keeps its position. For example, `[null, [null, A]]` requires
at least two topics even though both positions match any value.

Log watchers installed with `eth_newFilter` or `eth_subscribe` use the same
criteria syntax. A watcher can specify future heights. `eth_getFilterLogs`
reads the available history up to the head and leaves the poll cursor
unchanged. Filter identifiers are minimal hex quantities.

For repeated scans the client keeps up to 2,048 verified header hashes, parent links and log blooms in memory. [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/cache.rs#L400-L410) also caches log headers by hash. The C++ scan starts at the requested canonical endpoint, checks each cached hash against the expected parent and decodes matching receipts in ascending order. After a reorg the new branch replaces stale entries. A query by explicit hash can still read the detached block.

The [range benchmark](../tools/log_range_bench.py) builds a disposable chain with two signed calls emitting four logs, then starts the two binaries against identical database copies. It alternates requests and checks each response against the original receipts. The first scan uses a fresh process with a warm OS file cache. Subsequent scans cover hits, misses, a shifted range and a single block.

```sh
python3 tools/log_range_bench.py build/eth-cpp /path/to/baseline --blocks 2048 --rounds 11 --repeat 16
```

On macOS arm64 the command above compared the change against [5666d0e](https://github.com/alt-research/eth-cpp/commit/5666d0e8e71f8496205eaffb8493af73ef160946). Each cell gives the previous and updated median time in milliseconds. The first scan runs once per process. The other samples each average 16 requests before taking the median of 11 rounds. Both builds ran with background work on the host.

| Query | LEVM enabled | Native |
| --- | ---: | ---: |
| First 2,048 blocks | 15.54 → 8.74 | 14.99 → 8.03 |
| Same range, four logs | 14.55 → 0.31 | 13.97 → 0.29 |
| Same range, no matches | 14.48 → 0.24 | 13.88 → 0.24 |
| Range shifted one block | 14.40 → 0.26 | 14.13 → 0.26 |
| Latest block only | 0.19 → 0.18 | 0.18 → 0.17 |

The sparse chain exercises header filtering. A dense filter still pays for receipt decoding and JSON serialization.

## Block timestamps and headers

[`erigon_blockNumber`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/erigon_system.go#L31-L121)
returns the executed head for an omitted argument, null, `latest`,
`latestExecuted` or `pending`. A proposed payload advances the head only
after fork choice. `earliest` selects the oldest retained body height.
`safe` and `finalized` return error `-39001` until those tags are set.
An integer or hex quantity through 2⁶³−1 returns its hex quantity even
above the head. This conversion does not establish block availability.

`erigon_forks` takes no arguments and returns the genesis hash and the
configured `heightForks` and `timeForks` arrays. Each list is sorted and
deduplicated. The result excludes height zero and times through genesis.
An absent schedule is null. A height schedule containing only zero
produces an empty array.

[`erigon_getBlockByTimestamp`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/erigon_block.go#L39-L189)
returns the first canonical block at or after a Unix timestamp in seconds.
It accepts an unsigned integer, decimal string or hex quantity. The second
argument is a boolean that selects full transactions or transaction hashes.
Times outside the chain clamp to genesis or the current head. A time that
selects a discarded body returns error 4444.

`erigon_getHeaderByHash` and `erigon_getHeaderByNumber` return a header
without transactions. Unknown headers return error `-32000`. For the
number lookup, `earliest` selects the oldest retained body height and
`latestExecuted` selects the current head. The
[Otterscan method](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-api/src/otterscan.rs#L15-L26)
`ots_getHeaderByNumber` returns `null` for an unknown height.

## Erigon log queries

The HTTP and WebSocket listeners and the read-only archive listener support
three Erigon methods. All include `blockTimestamp` even in legacy log mode.
For either range method, an explicit [`earliest`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/eth_api.go#L348-L361)
means the oldest block advertised by `eth_capabilities`. Receipt history
can start later. Omitting the lower bound requests history from genesis.

[`erigon_getLogs`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/erigon_receipts.go#L132-L175)
takes one filter. Results are ordered by ascending block, transaction
and log index. The range defaults to genesis through the current head.
Use `earliest`, `latest` or numeric heights up to `0xffffffff`, or supply
a single canonical `blockHash`. A future end includes only the available
portion of the range. The client accepts up to 1,024 addresses and 1,024
topic alternatives. A range over 2,048 heights or a result over 10,000
logs returns `-32602`.

[`erigon_getLogsByHash`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/erigon_receipts.go#L43-L95)
takes one canonical block hash. Each transaction has an array in block
order, including an empty array for a transaction with no events. An
empty block returns `[]`. An unknown hash returns `null` and a known
noncanonical hash returns `-32603`. The response allows up to 10,000
transaction groups and 10,000 logs.

[`erigon_getBlockReceiptsByBlockHash`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/erigon_receipts.go#L405-L451)
accepts one lowercase 32-byte block hash. It returns receipts in
transaction order, or `[]` for an empty block. Each log includes
`blockTimestamp` even with `ETHCPP_LEGACY_LOGS=1`. Fork choice is checked
before serving a cached response. Unknown and noncanonical hashes return
`-32000`, and pruned history returns `4444`. To query a retained side
branch, use `eth_getBlockReceipts` with a `blockHash` selector instead.

[`erigon_getLatestLogs`](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/erigon_receipts.go#L192-L403)
takes a filter and an [options object](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/filters/api.go#L73-L85).
Use a canonical `blockHash` or an inclusive range of heights, `earliest`
or `latest`. The default range runs from genesis to the head. An explicit
future upper bound includes only the available portion of the range.

```json
{"jsonrpc":"2.0","id":1,"method":"erigon_getLatestLogs","params":[{},{"logCount":5}]}
```

* Set one positive JSON integer, either `logCount` for individual events
  or `blockCount` for blocks with matches. Zero or omitted counts default
  to one matching block when neither count is positive.
* The newest block and transaction come first. Within a transaction,
  events keep their emission order. A partial transaction contributes
  its last matching events. For two transactions with four events each,
  the request above returns log indices `4, 5, 6, 7, 3`.
* Set `ignoreTopicsOrder` to `true` to match any supplied topic in any
  position. Address filtering still applies. Each request accepts up to
  1,024 addresses and 1,024 topic alternatives.
* The client caps a page at 10,000 events and scans at most 2,048 block
  heights. A wider range needs a positive count, which selects its newest
  2,048 heights. A page completed before reaching pruned history succeeds.
  A scan requiring unavailable history returns `4444`.

## Transaction pool origins

Two read-only Besu methods take no parameters. Both include pending and queued transactions. Use `txpool_status` for the breakdown by readiness.

* [`txpool_besuStatistics`](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/jsonrpc/internal/methods/TxPoolBesuStatistics.java) returns numeric `localCount`, `remoteCount` and `maxSize`. This client limits the pool to 4,096 entries and 48 MiB of wire data. Its `maxSize` is 4096. Besu's [layered pool](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/eth/src/main/java/org/hyperledger/besu/ethereum/eth/transactions/layered/LayeredPendingTransactions.java#L378-L380) returns -1.
* [`txpool_besuTransactions`](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/jsonrpc/internal/results/PendingTransactionResult.java) lists `hash`, `isReceivedFromLocalSource` and UTC `addedToPoolAt` in admission order.

RPC submissions count as local. Transactions received from peers count as remote. Duplicates retain the original source and time. An accepted replacement gets its own source and time. The source has no effect on priority or validation.

Pending entries keep their source on restart. Older journals have no source markers and load as local. Recovery and reorgs record fresh admission times. For detached blocks the client remembers up to 4,096 recently mined local hashes in memory, alongside its bounded sidecar cache. A transaction with no retained origin counts as remote when restored from a block.

## Reading the pending block

Use `eth_getBlockByNumber("pending", true)` to inspect the next block the
local node can build. Each request executes a fresh child of the post-Merge
head using the [GraphQL selection rules and budgets](graphql.md#block-and-pending-queries).
The node discards that state after the request. The parent, transaction pool
and clock can change between requests. A sample that exceeds the byte or
gas budget returns `-32005`. The read-only historical archive cannot build a
sample.

* Block transaction counts, indexed transactions, block receipts and the
  raw header, block, transactions and receipts describe this child.
* `debug_traceBlockByNumber`, `trace_block`, `trace_blockOpcodeGas` and
  `trace_replayBlockTransactions` accept `pending`. They replay the
  selected transactions in order from the parent. These reads leave
  the canonical chain, transaction index and pool unchanged.
* Balance, account, storage, code, proof, call, gas estimation and access
  list queries use the child's resulting state. A `debug_traceCall` with
  `txIndex` replays only transactions before that index on the parent.
* `eth_getTransactionCount` returns the next nonce from the executable
  pool, which may contain more transactions than fit in one block.
  Transaction lookup by hash still reports a pending transaction with
  null block metadata. Receipt lookup by transaction hash stays null
  until inclusion.

The [block schema](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/block.yaml)
requires a concrete hash, miner and nonce. The sample includes all three.
[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L530-L540)
sets them to null. The [header and access list methods](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/block.yaml)
explicitly return null for `pending`.

To compare against the pinned OpenRPC schemas and Geth, run the following
with the pinned source trees and their Go modules available locally.

```sh
python3 tools/pending_rpc.py build/eth-cpp --geth .cache/refs/go-ethereum
```

On the fixed-time Shanghai fixture both C++ builds passed 92 request and
response checks. Geth's builder produced identical header, block and receipt
bytes. Geth also verified the account and three storage proofs against its
own state root. Of 25 pending calls, 14 returned identical RPC replies.
Three fee history calls agreed on every value but serialized zero ratios
as `0.0` and `0`. Eight others differed across the two block responses,
raw access list availability,
raw header, block and receipts, proof availability and gas estimation.
The C++ estimate was 23,150 gas and Geth returned 23,487. Add
`--strict-geth` to fail on any RPC difference. The [Engine regression](../tests/rpc_extra.py)
also checks reorgs, and the [Bogota test](../tests/bogota_tracing.py)
submits a signed eth-rattle frame before comparing its pending and mined gas.

## Filtered pending transactions

[`txpool_besuPendingTransactions`](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/jsonrpc/internal/methods/TxPoolBesuPendingTransactions.java) lists pending and queued entries in admission order. It works on the authenticated and application listeners. The read-only mainnet archive has no `txpool_` namespace.

The first argument limits the number of matches. Omit it or pass `null` for all matches. Otherwise supply an integer from 0 to 2,147,483,647. The optional second argument combines [filters](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/jsonrpc/internal/results/transaction/pool/PendingTransactionFilter.java) with logical AND. For example, this request returns up to ten transactions with positive value and a gas price below 4 gwei.

```json
{"jsonrpc":"2.0","id":1,"method":"txpool_besuPendingTransactions","params":[10,{"value":{"gt":"0x0"},"gasPrice":{"lt":"0xee6b2800"}}]}
```

* Use `eq` with a 20-byte address for `from` or `to`. Use `{"to":{"action":"contract_creation"}}` to select contract creation. As in Besu, the action operand is ignored.
* Use `eq`, `lt` or `gt` with hex quantities for `gas`, `gasPrice`, `nonce` and `value`. For dynamic fees, `gasPrice` is the pending transaction's fee cap.
* Use at most one operator per field. Unknown fields and empty predicates are ignored. Invalid limits or operators return `-32602`.

Each entry adds the pooled `raw` bytes, including any blob sidecar, to the pending transaction fields. Ordinary transactions include the 64-byte `publicKey`. Type 6 frames have no single signing key or destination. They omit `publicKey` and never match a `to` filter. Results over 16 MiB of encoded JSON return `-32005`. Reduce the limit or narrow the filters to retrieve smaller results.

## Fee history and estimates

`eth_feeHistory` returns up to 1,024 blocks of header data, or up to 128 blocks with reward percentiles. Both fee arrays include one extra value for the next block.

The newest block accepts a [height or tag](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/fee_market.yaml#L65-L95).
A block hash or EIP-1898 object returns `-32602`. Use a minimal lowercase
hex quantity for the block count. The client also accepts decimal counts,
as do [Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/types.go#L430-L449)
and [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/common/math/integer.go#L26-L47).
A [zero count](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/eth_system_test.go#L853-L866)
returns `{"oldestBlock":"0x0","baseFeePerGas":[],"gasUsedRatio":[]}`.
Omit the percentile array, pass `null` or use `[]` to request headers alone.

For repeated queries the node retains up to 1,024 header summaries and
128 blocks of sorted, gas-weighted tips. The canonical end hash and each
parent hash select the entries, including after a same-height reorg.
Transactions paying the same effective tip share one cumulative weight.
For blocks with more than 512 distinct tips, the node computes all rewards
and discards the weights after the request. Pending results are computed
from the current sample each time. See [Ethrex's sorted fees](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/fee_market.rs#L225-L256)
and [Erigon's history cache](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/gasprice/feehistory.go#L50-L98).

The [fee history benchmark](../tools/fee_history_bench.py) creates 1,025
local blocks including 260 signed transfers. It alternates requests to the
two binaries against copies of the same database and checks every response
against the block headers and known transfer weights. The first scan starts
a new process. Later scans shift the range or change the percentiles.

```sh
python3 tools/fee_history_bench.py build/eth-cpp /path/to/baseline --rounds 9 --repeat 8
```

* `eth_baseFee` matches the last entry of `baseFeePerGas` for `latest`. The first London block has a base fee of 1 gwei per gas regardless of parent utilization, following [Geth's height check](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/gasprice/feehistory.go#L92).
* `eth_blobBaseFee` matches the last entry of `baseFeePerBlobGas` for `latest`. The [execution API](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/fee_market.yaml#L29-L38) projects using the newest requested block's timestamp. When the blob schedule changes at the child, its actual fee can differ. A historical query ending at the parent still returns the original projection.
* With `pending` on a post-Merge node the newest entry covers the [temporary child](#reading-the-pending-block), as in [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/gasprice/feehistory.go#L184-L195). Reward percentiles use the child's receipts. The historical archive and pre-Merge heads keep the latest canonical header as their upper bound.
* After Snap sync, rewards start at the earliest retained block with both a body and receipts. Check `oldestBlock` for a shortened result. If the entire range predates available receipts, the RPC returns error `4444`, consistent with [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/fee_market.rs#L722-L742). Pass `[]` for the percentiles to request just header data across the pivot.

`eth_maxPriorityFeePerGas` uses the gas-weighted median tip of the most recent nonempty block with receipts in the last 20 blocks, or zero when none qualifies. `eth_gasPrice` adds this suggestion to `eth_baseFee`.

## Batched storage reads

`eth_getStorageValues` reads up to 1,024 slots across accounts at a
single block. Omit the block for `latest`. The key format matches
[`eth_getStorageAt`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/state.yaml#L34-L44)
and [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/account.rs#L1000-L1052).
Use `0x` followed by up to 64 hex digits, including odd lengths and
leading zeros. The first three slots in this request all refer to slot
zero. The last one refers to slot 16.

```json
{"jsonrpc":"2.0","id":1,"method":"eth_getStorageValues","params":[{"0x0909090909090909090909090909090909090909":["0x","0x0","0x00","0x10"]}]}
```

Each account gets one 32-byte value per requested slot in input order.
Repeated keys count toward the batch limit. An account may have an
empty slot list if another account supplies a key. A request with
[no slots](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/state.yaml#L61-L82)
or a malformed key returns `-32602`. Exceeding the slot limit returns
`-32005`.

[`eth_getProof`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/state.yaml#L165-L204)
accepts up to 1,024 keys and returns `-32602` for a malformed key or a longer
list. It preserves order and duplicates. Keys with 63 or 64 hex digits
come back as 32 bytes. Shorter keys come back as minimal quantities.
A known block below the retained state floor returns `4444`
(`Pruned history unavailable`), including after a Snap sync. An unknown
block returns `-32001`.

## Selecting a state by number or hash

For `eth_getBalance`, `eth_getCode`, `eth_getTransactionCount`, `eth_getStorageAt`
and `eth_getProof`, supply an [address](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/base-types.yaml#L1-L4)
with a lowercase `0x` prefix and 40 hex digits. Mixed-case digits are valid.
A malformed address returns `-32602` before the block lookup.

State reads, simulations, block receipts and access lists share the
[execution API block selector](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/block.yaml#L246-L276).
For an EIP-1898 object pass either `{"blockNumber":"0x1"}` or
`{"blockHash":"…","requireCanonical":true}` with a full 32-byte hash.
The optional flag defaults to false and only applies to a hash.
Use a minimal lowercase hex quantity for the block number. Pass
`latest`, `safe`, `finalized`, `earliest` or `pending` as a string
outside the object.

Malformed selectors return `-32602` even for unknown hashes. A
well-formed hash can select a retained side branch. An explicit
canonicality requirement on that branch returns `-32000`. Unknown
state yields `-32001`. A missing block yields `null` for
`eth_getBlockReceipts` and `eth_getBlockAccessList`.

The [block getters](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/block.yaml)
that specify `ByNumber` accept only a minimal hex number or a tag.
Use the corresponding `ByHash` method with a 32-byte lowercase hex hash.
For `eth_getBlockByNumber` and `eth_getBlockByHash`, pass a second boolean
argument to select transaction hashes (`false`) or full transactions
(`true`). Transaction and uncle indices are minimal 64-bit hex quantities.

## Reth block access list methods

The application and authenticated listeners also support three
[Reth EIP-7928 extensions](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-eth-api/src/core.rs#L446-L465).

* `eth_getBlockAccessListByBlockHash` takes one 32-byte lowercase hex hash.
* `eth_getBlockAccessListByBlockNumber` takes one minimal 64-bit hex quantity or tag.
* `eth_getBlockAccessListRaw` takes the same block selector as `eth_getBlockAccessList`
  and returns the verified RLP bytes as hex.

The first two methods return the same decoded list as `eth_getBlockAccessList`
and return `null` for a missing block. The number method also returns `null`
for `pending`. The raw method follows `debug_getRawBlockAccessList` here,
including `-32001` for unknown and pending blocks. All three methods require
Amsterdam or later and use the same retention and replay checks as the
standard method.

## Account and transaction lookups

These read-only [Reth extensions](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-eth-api/src/core.rs) work on the Engine, application and mainnet archive listeners.

* `eth_getAccount(address, block)` returns `nonce`, `balance`, `storageRoot` and `codeHash`. A missing account gives `null`.
* `eth_getAccountInfo(address, block)` returns `nonce`, `balance` and `code`. A missing account gives zero nonce, zero balance and empty code.
* `eth_getMultiProof(targets, block)` returns an EIP-1186 proof for each target in request order. Supply up to 1,024 pairs of address and slot list, with up to 1,024 slots **in total**. Use 32-byte storage keys. The optional block defaults to `latest`. Each proof uses the same state root, with shared trie reads. The response keeps repeated targets and slots.
* `eth_getTransactionBySenderAndNonce(address, nonce)` searches the local pool, then uses canonical state history to find the mined transaction. Supply a 20-byte address with a `0x` prefix and a canonical hexadecimal nonce such as `0x0`. Decimal numbers and padded quantities such as `0x00` return `-32602`. An authorization under EIP-7702 can consume a nonce without a transaction from that sender. Such a lookup returns `null`. If the search needs pruned history, it returns `-32000`.
* [Reth's Otterscan API](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/otterscan.rs#L298-L310) uses `ots_getTransactionBySenderAndNonce(address, nonce)` with an unsigned JSON integer such as `0`. It returns the canonical mined transaction hash or `null`. Pending replacements are excluded. The same history requirements apply.
* `ots_hasCode(address, block)` returns a boolean for the selected state. Omitting the block or passing `null` selects `latest`. It accepts `pending` and EIP-1898 selectors and counts EIP-7702 delegation designators as code.
* [`ots_getBlockDetails(block)` and `ots_getBlockDetailsByHash(hash)`](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/otterscan.rs#L55-L104) return a block with `transactionCount` in place of its transaction list, `issuance` and `totalFees`. The first method accepts a height or tag, including `pending`. The second uses the exact stored block, including retained side branches. Fees sum each receipt's gas delta times its effective execution price, including base fees and tips. Blob fees are separate and excluded. Proof-of-work issuance includes the miner's inclusion bonus and ommer rewards. Genesis and post-Merge blocks report zero issuance.
* [`ots_getBlockTransactions(block, page, size)`](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/otterscan.rs#L203-L275) returns `fullblock` and `receipts`. Page and size are unsigned JSON integers. Page zero ends at the last transaction. Each page preserves execution order and original indices. A zero size or a page past the start returns empty arrays. The block includes the total `transactionCount`. The transaction input contains at most the first four bytes. Receipts include a numeric block timestamp and omit logs and blooms.
* [`debug_getRawTransactions(block)`](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/debug.rs#L1331) returns signed transaction bytes in block order, including EIP-2718 type prefixes. It returns an empty array for an empty block or missing body.
* [`debug_getRawExecutionRequests(block)`](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/jsonrpc/internal/methods/DebugGetRawExecutionRequests.java#L80-L123) returns nonempty EIP-7685 request groups in Engine order. It replays the block against its own parent's state and checks the result against the header. This requires a retained body and parent state. A pre-Prague block returns `null`, a Prague genesis returns `[]`, and `pending` selects the latest mined block. [Tests](../tests/engine.py) exercise side branches, canonical selection, restart and pruning.

On the authenticated Engine listener,
[`debug_chainConfig`](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/debug/chain_config.rs#L7-L24)
takes no parameters and returns the configured genesis fields. Use
`eth_config` to inspect derived fork IDs and active rules. The client
recognizes [Ethrex’s five activation names](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/types/genesis.rs#L1730-L1749)
and reports the time as `bogotaTime`. Use exactly one spelling when
scheduling the fork. The other accepted spellings are `hegotaTime`,
`hezeTime`, `heze_time` and `bogota_time`. They select the same fork ID
and database fingerprint. If a prior release ignored an alias, opening
that database now fails the configuration check. Replay the corrected
schedule in a fresh directory and keep the old data for comparison.

By default, `eth_config` uses the canonical head. Passing `null` has the
same effect. The optional [Erigon timestamp extension](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/eth_system.go#L591-L666)
accepts a hexadecimal uint64 quantity in Unix seconds. For example,
`eth_config("0x67800000")` projects the current, next and last scheduled
forks without changing forkchoice or peer negotiation. The projection
uses Erigon’s fork list and treats all block-height forks as passed.
Before the first timestamp fork, `activationTime` holds the last fork
height or zero. Queries at or before genesis start from time zero and
include positive genesis-time transitions in the schedule. Later queries
omit those transitions. After the final fork, `next` and `last` are null.

The authenticated Engine listener also accepts Reth’s
[`debug_codeByHash(hash, block)`](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc/src/debug.rs#L1073-L1085).
Supply a 32-byte code hash. Omitting the block or passing `null` selects
`latest`. The node checks the block selector and state retention before
looking up the original bytes. It returns `null` for unknown hashes and
`0x` for the empty code hash. The `pending` selector includes code created
by pending transactions. Stored code is shared across retained blocks, so
a hit alone does not show that an account used that code at a given height.
Use `eth_getCode` for an account at a particular block.

This request reads slot zero at one address and requests only the account proof at another.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "eth_getMultiProof",
  "params": [
    [
      ["0x0909090909090909090909090909090909090909", ["0x0000000000000000000000000000000000000000000000000000000000000000"]],
      ["0x0000000000000000000000000000000000000042", []]
    ],
    "latest"
  ]
}
```

The [pinned Reth implementation](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-eth-types/src/logs_utils.rs#L62) and eth-c++ both include `blockTimestamp` in logs. To reproduce Reth's [older archived fixtures](conformance.md#rpc-tracing-and-node-behavior), set `ETHCPP_LEGACY_LOGS=1` when starting the checker or the client.

## Temporary call overrides

The three public call methods use [GenericTransaction](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/transaction.yaml#L519-L599).
Use minimal lowercase hex quantities such as `0x1` and whole bytes for
`input` or its `data` alias. Addresses may use mixed-case checksums.
The optional type hint takes one or two hex digits. On ordinary calls
the fields determine the transaction type and the selected account
supplies the nonce. The client validates both hints before looking up
the block. Bogota frame calls use their own field rules.

Bogota frame calls and simulations preserve both
[`maxFee` and `maxPriorityFeePerGas` through 128 bits](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#constraints).
The total budget can limit the effective gas price. The full priority fee
still contributes to the transaction hash. For a simulated frame, a nonce
of `0xffffffffffffffff` returns `-38011`. A fee above the 128-bit limit or
an explicit gas limit below the frame reservation returns `-32602`.

`eth_simulateV1` accepts the [Ethrex simulation options](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/simulate.rs#L56-L78)
and Besu's `returnTrieLog`. Unknown plan and per-block fields or nonboolean
flags return `-32602`. A null `stateOverrides` or `blockOverrides` has
the same effect as omitting that object.
The client resolves [block override aliases](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/types/block_override.rs#L50-L120)
before inserting gap blocks and selecting fork rules. For example,
`{"blockNumber":"0x2","timestamp":"0x19"}` and
`{"number":"0x2","time":"0x19"}` schedule the same block. Supplying
both names for one field returns `-32602`.

For direct frame calls, an invalid encoded transaction returns `-32000`
even when the RPC gas allowance exceeds the block gas limit. The LEVM
build checks the separate regular and state gas pools before entering
the VM. This check now reports the same transaction errors as native
execution. The [differential test](../tests/frame_compat.py) compares
successful responses and error codes across 2,673 requests.

Both builds also returned identical responses to all 109 requests in
the [execution-apis simulation fixtures](https://github.com/ethereum/execution-apis/tree/074c220c6a19b89f5c75642c23a44e036c35a60c/tests/eth_simulateV1).
Of the 107 files, 83 matched upstream exactly after JSON parsing. The
other 24 differed only in the text of `error.message`.

In `eth_simulateV1`, a Bogota frame transaction with an omitted or zero
`maxFee` runs at zero base fees when validation is disabled. Its reported
`gasPrice` is zero. The simulated block and other transactions retain
their own fees. An insufficient reservation for block gas returns `-38015`.
An insufficient fee budget returns `-38012`. A low or high sender nonce
returns `-38010` or `-38011`, respectively, following the
[simulation errors](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/execute.yaml#L223-L234).

The [frame comparison](../tests/frame_compat.py) runs 2,673 requests against
each of two disposable nodes. It compares successful JSON results and error
codes across calls, simulations and traces. It also checks gas estimates,
log order and unchanged account nonces. Diagnostic text can vary by VM.
Pass a native build (`BOGOTA=OFF`) first and an LEVM build (`BOGOTA=ON`) second.

```sh
python3 tests/frame_compat.py build-native/eth-cpp build/eth-cpp
```

`eth_call` and `eth_estimateGas` accept `[transaction, block, stateOverrides, blockOverrides]`. For `eth_createAccessList` the last supported argument is `stateOverrides`. These optional positional arguments follow the [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L881) and [Reth](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-eth-api/src/core.rs#L259) extensions. Pass `null` for an omitted argument before another override. The default block is `latest`.

Account override field names accept any ASCII letter case, following
[Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/types/state_override.rs#L125-L178).
For example, `StateDiff` and `stateDiff` refer to the same field.
The client rejects two spellings of the same field in one account with
`-32602`. Storage keys and values still require 32 bytes. This also
applies to the account fields supported by bundle simulation.

For `eth_call`, `eth_estimateGas`, `debug_traceCall`, `trace_call` and
`trace_callMany`, the block override object accepts the following
[Ethrex field names](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/types/block_override.rs#L50-L101).
Use one spelling per row. Combining aliases returns `-32602`, even for equal values.

| Field | Other accepted spellings |
| --- | --- |
| `number` | `Number`, `blockNumber`, `BlockNumber` |
| `time` | `Time`, `timestamp`, `Timestamp` |
| `gasLimit` | `GasLimit` |
| `feeRecipient` | `FeeRecipient`, `coinbase`, `Coinbase` |
| `prevRandao` | `PrevRandao`, `random`, `Random` |
| `baseFeePerGas` | `BaseFeePerGas`, `baseFee`, `BaseFee` |
| `blobBaseFee` | `BlobBaseFee`, `blobBaseFeePerGas` |
| `difficulty` (before the Merge) | `Difficulty` |

The aliases use the same fork and value checks. Overriding the height to
the next block makes the selected block's hash available to `BLOCKHASH`.
The exact blob fee applies to every call in a trace sequence.

`eth_estimateGas` treats a `gas` value below the base cost of any ordinary
transaction as omitted. The threshold is [21,000 before Amsterdam](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/gasestimator/gasestimator.go#L58-L71)
and [12,000 from Amsterdam](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-2780.md#L38-L41).
Larger limits and limits equal to the threshold remain binding. The
estimate still respects the block limit, RPC gas cap, fork transaction
limit and sender funds. Frame budgets, calls and access-list requests
always keep their supplied limits.

An explicit [`chainId`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/transaction.yaml#L593-L596)
must match `eth_chainId` for ordinary calls, estimates, access lists, call
traces and `eth_simulateV1`. This applies to unsigned legacy envelopes too,
even with simulation validation disabled. Omitting the field uses the
selected chain. A mismatch returns `-32000`.

This call temporarily installs a contract that returns the simulated timestamp as a 32-byte word ending in `07`. The stored code and header stay unchanged.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "eth_call",
  "params": [
    {"to": "0x0000000000000000000000000000000000000042"},
    "latest",
    {"0x0000000000000000000000000000000000000042": {"code": "0x425f5260205ff3"}},
    {"time": "0x7"}
  ]
}
```

* Override an account's `balance`, `nonce` or `code`. Use `state` to replace storage or `stateDiff` to patch individual slots. Storage keys and values are 32-byte hex strings. Providing both maps for one address returns `-32602`.
* Header fields include `number`, `time`, `gasLimit`, `feeRecipient`, `prevRandao`, `baseFeePerGas` and `blobBaseFee`. The next block number makes the selected block available to `BLOCKHASH`. Supply a nonzero gas price to observe `BASEFEE` in a priced call.
* To [replace or relocate a precompile](tracing.md#overriding-precompiles), override its code or set `movePrecompileToAddress`. An inactive source or an overridden destination returns `-32000`.
* Call and estimate overrides can [cross Bogota](tracing.md#bogota-execution) in either direction when the EVM revision and blob schedule stay the same. Other fork changes return `-32000`. Both Bogota backends accept an [exact `blobBaseFee` override](tracing.md#overriding-the-blob-base-fee) up to 256 bits.

For [EIP-1898 state reads](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/block.yaml#L246-L276), use `{"blockHash":"0x…"}` to query a known side block. Adding `"requireCanonical":true` returns `-32000` for a known side block. An unknown hash in this object returns `-32001`, including for `eth_simulateV1`. A future block number still returns `-32000` on that method.

`eth_call`, `eth_estimateGas`, `eth_createAccessList` and `eth_simulateV1` check canonicality before state availability. A selected block below `eth_capabilities.state.oldestBlock` returns `-32000` with `historical state unavailable` even if a newer block shares its state root. The oldest retained block itself remains usable.

## Block diagnostics

* `web3_sha3` computes Ethereum Keccak-256 on `0x`-prefixed bytes, including the empty string `0x`.
* `eth_getUncleCountByBlockNumber` and `eth_getUncleCountByBlockHash` return zero for known post-Merge blocks and null for unknown blocks. Historical bodies support `eth_getUncleByBlockNumberAndIndex` and `eth_getUncleByBlockHashAndIndex`.

* Amsterdam and later support `eth_getBlockAccessList` and `debug_getRawBlockAccessList`. Each takes one [block selector](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/block.yaml#L246-L276). Supply a tag, a minimal hex quantity, a 32-byte hash or an EIP-1898 object such as `{"blockNumber":"0x1"}` or `{"blockHash":"0x…","requireCanonical":true}`. Use lowercase `0x` hex. Only a hash object accepts `requireCanonical`, which must be boolean. A missing or malformed selector, including an object with extra fields, returns `-32602` with [Besu’s error message](upstream-vectors.md#besu-block-access-lists) `Invalid block param (block not found)`.
* For unknown or pending blocks the decoded getter returns `null` and the raw getter returns `-32001`. A known block before Amsterdam gives `-32001` for either getter. A pruned list gives `4444`. A retained empty list gives `[]` or the RLP bytes `0xc0`.
* If a local list is missing or disagrees with its block header, these two getters can [replay that block](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/block_access_list.rs#L118-L180) when both its body and parent state are retained. The client checks the reconstructed list against the header commitment and discards all execution writes. A stored list that matches the commitment needs no replay, even after state pruning.
* `debug_executionWitness` by number or tag and `debug_executionWitnessByBlockHash` return RLP headers. The original `debug_executionWitness(hash)` extension keeps decoded headers for replay. Authenticated `engine_newPayloadWithWitnessV1` through `V6` follow their matching fork rules and attach a witness on successful validation.
* The [Ethrex range form](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/debug/execution_witness.rs) `debug_executionWitness(from, to)` accepts two block numbers or tags. For example, `["0x3","0x4"]` replays blocks 3 and 4 from the state of block 2. The range includes both endpoints, spans at most 32 canonical blocks and excludes genesis. Here `pending` means the latest canonical block. The client follows the selected tip's parents and keeps intermediate writes private. It returns a single witness with RLP headers ordered from the earliest required ancestor through the tip's parent. Pruned bodies or missing retained parent state give `4444`. Multi-block requests check a 120-second deadline between blocks and enforce memory and response limits.
* [`engine_forkchoiceUpdatedWithWitnessV1` through `V4`](stateless.md#building-a-payload-with-a-witness) request a proposal whose `getPayload` envelope includes the RLP witness.
* [`engine_executeStatelessPayloadV1` through `V5`](stateless.md) recompute state and receipt roots from an RLP witness on the authenticated endpoint. The caller checks those roots against the original block. The client leaves its canonical state unchanged.
* `debug_getBadBlocks` returns recent decodable invalid Engine blocks. The database retains ten entries. Reason files live under `bad/` in the data directory.

## Checking traceChain against Geth

The [offline comparison](../tools/geth_trace_chain.py) needs a clean Geth checkout
at the revision in `references.lock`, the matching Go toolchain and local Go
module archives for `eth/tracers`. Use `--geth` and `--modcache` to change the
source and module cache paths.

```sh
python3 tools/geth_trace_chain.py build/eth-cpp build-native/eth-cpp
```

The tool enables `--rpc-trace` and `--testing` on disposable loopback nodes.
It submits the same 1,276 signed transfers to Geth and each C++ client.
Geth's WebSocket client reads three ranges and compares every transaction
hash and default trace result with Geth's in-memory chain. The two chains
use different header schedules, so each block hash is checked against the
local commit. The tool also checks cancellation, an empty end block and
socket closure with a 64-byte trace budget.

Add `--raw-blocks` to compare `debug_traceBlock` for all 53 blocks after
the subscription checks. Each client decodes its own RLP headers and executes
the same ordered transaction bytes. The comparison includes the full default
trace results and the empty blocks.

## Loopback discovery and reproduction

Build the optional RLPx helper from the Go helper sources against the pinned Geth checkout. No extra CMake flags are required for local discovery or RPC.

```sh
python3 tools/references.py --only ethereum/go-ethereum
root="$PWD"
(cd .cache/refs/go-ethereum && go build -mod=readonly \
  -o "$root/build/eth-rlpx" "$root"/tools/geth/rlpx/*.go)
python3 tests/rpc_extra.py build/eth-cpp
python3 tests/wallet.py build/eth-cpp
python3 tools/geth_pending.py build/eth-cpp
python3 tests/discovery.py build/eth-cpp build/eth-rlpx
```

To include the pre-Merge ommer regression, fetch the pinned chain with `python3 tools/references.py --only ethereum/execution-apis` and run `python3 tests/rpc_extra.py build/eth-cpp .cache/refs/execution-apis/tests`.

Add `--transport build/eth-rlpx --p2p-port 30303 --local-discovery` to the server command to enable local discv5. Supply up to eight `--local-seed` values as loopback enodes or signed ENRs with matching TCP and UDP ports. The node saves explicit peers in `nodes`. The optional `--advertise IP[:PORT]` changes its advertised address only. The `--allow-loopback-admin` flag enables `admin_addPeer` and `admin_peers` on the application listener. Omit this flag to keep peer management behind JWT.

When a local node changes port, pass its [updated signed ENR](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/discovery/discv5/discv5-theory.md#L27-L30) to `admin_addPeer` or `--local-seed`. The existing discovery and reconnect workers follow the new address. A healthy RLPx session stays open. The next dial uses the latest endpoint. Once an explicit record has been signed, a different endpoint requires a higher signed sequence for the same identity. A stale or unsigned move returns `false` from `admin_addPeer` and is ignored at startup. Malformed or non-loopback records are rejected.

The `nodes` file remains a list of explicit loopback enodes. Its optional `nodes.enr` companion holds their signed records. A signed move publishes both the previous record and the new record before replacing the address list. If the process stops between those writes, the previous address retains its sequence. On restart the helper verifies each signature again and applies a record only to the matching saved address. Learned neighbors can move within the eight-peer limit on a newer record. They cannot override explicit destinations and are kept in memory only.

Local discv5 polls the canonical head every 500 ms. A fork change or rewind
refreshes the signed ENR and its neighbor filter. Importing a payload before
fork choice leaves the advertised fork unchanged. A same-fork extension
preserves the ENR sequence. Explicit seeds and connected peers remain in
place. Rebuild `eth-rlpx` with the client to use this update.

For the Hegota integration tests, use a build with `-DBOGOTA=ON` and install Go and Rust.

```sh
python3 tools/references.py --only alt-research/eth-rattle
ETHCPP_RLPX="$PWD/build/eth-rlpx" bash tools/rattle_tests.sh build/eth-cpp --all \
  shows_lists_and_bad_blocks tells_users_the_news speaks_the_newer_discovery
```

The pinned upstream `finds_other_nodes` test checks for the exact peer name prefix `eth-rattle/`. This client advertises `eth-cpp/`. The local discovery test verifies that identity, a three-peer mesh, ENR handling, advertised addresses and restart persistence.
