# Transaction pool and peer announcements

For [EIP-8141 peer handling](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#peer-handling),
the 128 KiB signed envelope limit and available pool capacity are local
admission rules. A valid frame that exceeds either limit stays out of the
pool and the connection remains open. The node still checks the payload
hash, static rules, protocol proofs and any blob sidecar. Invalid payloads
disconnect the peer. RPC submissions retain the size limit.

The [pool](../src/blobs.cpp) journals up to 4,096 signed transactions or 48 MiB of network data, whichever limit comes first. The wire budget includes sidecars and fits 50 six-blob Cancun transactions. The same limits apply when reopening the journal. RPC submission and inbound ETH messages share the same validation path. Blob sidecars must match the signed transaction and pass KZG verification.

## Admission and block selection

* A funded account with nonce zero and no code can [deploy and verify itself](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#structural-rules) in a frame transaction. The pool checks the EIP-7997 factory runtime and derives the sender from the salt and initcode. Deployment counts toward the prefix limits of 100,000 execution gas and 500,000 state gas. The [regression test](../tests/frame.py) checks both boundaries and shows why a constructor reading the timestamp can execute in a block but cannot enter the pool. The pinned LEVM parser expects VERIFY directly after the optional expiry check. For deployment, that build runs its static transaction checks, uses the C++ interpreter for prefix admission, and executes the block with LEVM.
* A sender may queue transactions up to 1,024 nonces ahead. Synchronous submission requires all intervening nonces. Same-nonce replacements must stay in the same blob or non-blob category. Both the fee cap and tip cap must strictly increase and each increase must reach the configured percentage of its old value, rounded down. The default is 10%, following [Geth's two price checks](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/txpool/legacypool/list.go#L410-L427).
* `--txpool-local-price-bump N` accepts a decimal percentage from 0 to 100 on `serve` and `rpc-fixtures`. It applies only when a direct local submission replaces another local transaction. At 0%, both caps must still rise by at least one wei. Any submission through a local application RPC port, including GraphQL, counts as local even without authentication. A lower threshold can increase replacement traffic. Peer transactions in either direction, blob and frame transactions, journal recovery and reorg reinsertion keep the default threshold.
* For two [EIP-8141 frames](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#replacement-and-eviction), the pool compares the total `maxFee` and the per-gas `maxPriorityFeePerGas`. Both must meet the default increase even if the replacement declares a smaller gas budget. When only one transaction is a frame, the pool converts its total fee to a per-gas cap for comparison.
* For two type-3 transactions at the same nonce, the replacement must also offer at least twice the old `maxFeePerBlobGas`. This pool policy follows [Besu’s blob fee check](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/eth/src/main/java/org/hyperledger/besu/ethereum/eth/transactions/TransactionReplacementByFeeMarketRule.java#L81-L104) and its [100% default](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/eth/src/main/java/org/hyperledger/besu/ethereum/eth/transactions/TransactionPoolConfiguration.java#L109). It applies across Cancun blob proofs and Osaka cell proofs, including after journal recovery. The local price bump setting leaves this threshold unchanged.
* For ordinary signed transactions the execution fee cap must cover the lower of the head base fee and the next base fee calculated by EIP-1559. The signed fields are unchanged. Blob fees are checked separately at the head.
* Pending transactions form a contiguous nonce sequence per sender. A gap leaves the later transactions queued. Peer announcements follow that sequence in batches of up to 256 hashes. A peer that already knows a queued hash can request it directly. The client tracks changes to the pool and canonical head so idle peers avoid repeated state reads.
* The builder rechecks actual child fees, sender state and remaining gas during execution. An underpriced transaction and its dependent nonces may remain pending while another sender is included. A transaction reserving a large gas limit releases unused gas to later transactions. Pending status does not guarantee inclusion.
* If LEVM rejects a multi-transaction Bogota pool proposal, the builder tries one ordered selection pass on temporary state. It checks the current nonce after each execution, including EIP-7702 authorizations, and tracks both pre-refund gas dimensions. The builder then executes the selected bytes from the original parent with all block checks enabled. An invalid candidate can still trigger shorter prefix retries. Explicit transaction lists and imported blocks keep their original checks.
* When the initial Bogota candidate reaches the blob or encoded size limit, LEVM retains the first excluded nonce per sender for that recovery pass, up to 8 MiB of signed envelopes in total. It copies no sidecars. Entries compete in the original pool order and consume capacity only when included. A later nonce or an entry that would exceed the reserve may wait for a subsequent proposal. The native builder accounts for size and blob use as it executes each accepted transaction.
* Starting at Osaka, [EIP-7934](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-7934.md#L30-L46) caps the encoded execution block at 8 MiB. The builder counts RLP framing, withdrawals and the header, reserving the encoded width of the gas limit for gas used. It can skip an entry and still fit a smaller independent transaction. The [boundary test](../tests/block_size.py), based on [Ethrex’s proposal cases](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/blockchain/payload.rs#L7589-L7891), checks the exact limit on Osaka and Bogota, rejection one byte over it, and inclusion of the skipped nonce sequence in the next block.
* A Cancun proposal charges blob gas for included transactions. If a sender's next transaction needs more blob gas than remains, its later nonces do not reserve space ahead of another sender.
* [`engine_getInclusionListV1`](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/bogota.md#engine_getinclusionlistv1) selects up to 8,192 bytes of signed transaction data. The local policy preserves nonce order for each sender. If a blob, a frame or a transaction that exceeds the remaining budget blocks a sender, other senders can still use the space. This selection leaves the pool unchanged. The [EIP-7805 payload check](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-7805.md#specification) evaluates each omitted transaction independently.
* Following the [Paris payload building rules](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md#payload-building), a repeated forkchoice request with the same parent and decoded attributes returns the existing eight-byte payload ID. The client still applies forkchoice and validates the inputs. It skips transaction selection and execution on a cache hit. Two gas targets that clamp to the same limit get different IDs, as do different Bogota inclusion lists, even when filtering produces the same block.
* An Engine proposal can pick up new pool entries for 12 seconds after the build starts. One worker groups changes for 50 ms, executes the candidate outside the RPC lock and publishes it only if the parent is still canonical at the head and the pool has stayed unchanged. The first successful `engine_getPayload` returns the last completed version immediately and closes that proposal to updates. The cache holds eight proposals in creation order. Repeating a request leaves its update deadline and position unchanged. Rebuilding after eviction allocates a new ID.
* [EIP-2780](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/amsterdam/transactions.py#L777) lowers the minimum gas for a self-transfer to 12,000. A peer can resubmit the same hash after activation even if it failed the earlier intrinsic gas check.

The approach follows Geth's [pending transaction announcements](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/sync.go#L26) and [removal of spent nonces](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/txpool/legacypool/legacypool.go#L1508). Pool limits and pricing are local policy.

## Short replies on ETH/69–72

A [pooled transaction response](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md#L550-L581) may skip unavailable transactions or stop early when the peer reaches a serving limit. As in [Geth's fetcher](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/fetcher/tx_fetcher.go#L933-L970), the client immediately retries only the hashes after the last returned transaction. Earlier gaps and an empty response release the hashes for other providers. If the original peer offers a missing transaction again, the client can request it on the same connection. It still suppresses outbound echoes and duplicate offers while a request is pending. A concurrent broadcast can satisfy an outstanding request.

Each session tracks at most 4,096 queued and in-flight offers combined. It requests up to 128 hashes at once with a 2 MiB soft target. A continuation uses a fresh request ID and checks the original transaction type and size. When Osaka changes the proof format, older ETH/69–71 wrapper sizes expire and the peer can announce the updated blob transaction again.

## ETH/72 blob relay

For incoming type-3 announcements the receiver accepts the exact elided size and two sizes derived from the wrapper. [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/eth72/transactions.rs#L139-L153) can announce the size of a stored full bundle and send only commitments and proofs with the signed transaction. The receiver calculates the full size from the commitment count and RLP lengths without allocating blob contents.

[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/txpool/blobpool/blobpool.go#L210-L221) estimates the outer RLP prefix from the sidecar fields alone. Including the signed transaction can widen that prefix. The [cell relay test](../tests/cells.py) crosses the 64 KiB boundary with 60,000 calldata bytes. It recovers the blob and proofs for the exact estimate and rejects three incorrect sizes before requesting cells.

The [cell handler](../src/cells.cpp) implements full-provider relay for Osaka type-3 transactions following [EIP-8070](https://eips.ethereum.org/EIPS/eip-8070) and the pinned [Geth wire types](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/protocol.go). On ETH/72 the announcement carries a 16-byte little-endian mask. All 128 columns are offered for a transaction with verified cell proofs. The announced size is the length of the typed envelope with an empty blob list. `PooledTransactions` carries the signed transaction, version, empty list, commitments and proofs. ETH/69–71 keep the full wrapper. Pre-Osaka wrappers without cell proofs are omitted on ETH/72.

[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141#networking) wraps blob-carrying frames like other blob transactions. EIP-8070 specifies elision for type 3 and the request carries no type-6 capability flag. The client continues to send full type-6 wrappers on ETH/72. As a compatibility extension, it also answers explicit `GetCells` requests for blob frames and can reconstruct an incoming type-6 wrapper with an empty blob list when its peer advertised cells. For this elided response the client accepts either the exact elided size or the exact size of the full version-1 wrapper. The Geth type-3 metadata estimate does not apply to frames. Both messages use the frame payload hash, including proofs and excluding the wrapper. A mask shared with other transactions does not change how a plain frame or a complete wrapper is validated.

The [negotiated ETH version](peers.md) is capped at 71 until Osaka. The proof format changes at Osaka even though the transaction hash stays the same. At a fork transition the pool removes incompatible sidecars from the pending journal. The sender or a peer can resubmit the same signed transaction with proofs for the new head. Peer sessions forget old blob announcements so they can exchange the updated wrapper. A rewind can restore a displaced wrapper from the bounded in-memory reorg cache after revalidation.

The peer requests columns using `GetCells` (`0x14`). A `Cells` reply (`0x15`) groups each transaction's data by blob and then by ascending column index. The server examines the first 64 hash positions, counting misses and duplicates. It returns each available transaction once, in first-seen order, and applies a 2 MiB soft limit between transaction groups. This preserves repeated blobs within a transaction and avoids duplicate transaction groups that [Ethrex rejects](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/cells.rs#L190-L215). Each connection downloads one elided transaction at a time. It accepts up to eight partial replies within a five-second deadline. A timeout or failed verification releases the claim so another peer's queued offer can be used.

When a transaction disappears, [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/cells.rs) can return its hash with a zero bitmap and one empty group. The client releases the request and accepts a later announcement on the same connection. A missing group or any cell under that zero bitmap still causes a disconnect.

The client checks request IDs, hashes, masks, cell count and width. It verifies partial cell proofs against the commitments bound to the signed transaction before sharing them across connections. Peers can supply complementary columns. Later requests omit already verified columns. Once the client has 64 distinct columns per blob it reconstructs the full transaction using c-kzg and checks any additional columns. Only a full transaction passing ordinary admission and sidecar verification enters the journal, Engine API or gossip path.

On the first usable ETH/72 blob offer the node loads the shared KZG setup
outside the node lock. It then requests the envelope and starts one
five-second deadline for the envelope and all its cell replies. Sending
a partial batch does not reset that deadline. To test a cold node with a
slow first reply, run `python3 tests/cells.py build/eth-cpp --slow-split`.
The peer waits 3.65 seconds, then returns the envelope and two batches of
32 columns. The transaction must remain out of the pool until recovery
and proof verification finish.

The in-memory partial cache holds up to 32 transactions and 64 incomplete blobs. Each incomplete blob has at most 63 cells of 2 KiB each, keeping the retained cell payload below 8 MiB. Entries expire 60 seconds after the first verified delivery, and the oldest entry is evicted when either limit is reached. An interrupted process discards partial state. The client always uses the [full-blob strategy](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md#L157-L169) with probability one.

[Amsterdam FCU V4](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/amsterdam.md#engine_forkchoiceupdatedv4) and [Bogota FCU V5](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/bogota.md#engine_forkchoiceupdatedv5) accept an omitted or null `custodyColumns`, or exactly 16 bytes encoded as `0x` followed by 32 hex digits. Invalid values return `-32602` before fork choice can change. The obligation to adopt a consensus client's custody set applies to samplers. This full provider retains and advertises all verified columns regardless of the mask. `engine_getBlobsV4` requires the same 16-byte encoding and returns the requested subset in ascending index order.

## Checking blob availability

The authenticated Engine endpoint advertises [Reth’s `engine_hasBlobs`
extension](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/rpc/rpc-engine-api/src/engine_api.rs#L1128-L1137).
Pass one array of up to 128 versioned hashes. Each result is a boolean in
request order, including repeated hashes. A complete verified sidecar in
the pool or recently mined cache counts as available with either proof
format. Partial cell deliveries count only after successful reconstruction
and admission. The query does not serialize the blobs or proofs. Oversized
requests return `-38004` and malformed hashes return `-32602`.

## Fork choice and restart

Canonical inclusion removes the mined hash from the SQLite journal. A competing transaction or an authorization that consumes the same sender nonce also removes the displaced entry. Until finality, a separate in-memory queue retains the displaced signed bytes, including sidecars, up to 4,096 entries or 16,000,000 bytes. A reorg can change which block consumes a nonce, so expiry follows the new branch. If the nonce becomes available, the client retries ordinary admission and replacement checks. A separate cache holds up to 64 recently mined blobs for reorg recovery.

On restart the client revalidates the journal. Both recovery caches are volatile. A displaced transaction or an orphaned blob sidecar may need to be submitted again after restart or eviction.

## Reproduction

Run these tests with a locally built client. They use temporary databases, loopback RPC, isolated Unix sockets and [public development keys](wallet.md).

```sh
python3 tests/wallet.py build/eth-cpp
python3 tests/peers.py build/eth-cpp
python3 tests/cells.py build/eth-cpp
python3 tests/blobs.py build/eth-cpp
python3 tests/engine.py build/eth-cpp
```

The tests cover nonce gaps on ETH/69–72, a change of branch with delayed nonce consumption, finalization, SQLite restart, rising and falling fees, gas accounting, proposal value, the Amsterdam transition and blob recovery. The [cell test](../tests/cells.py) checks ETH/71 fallback, column order for multiple blobs, full and partial replies, retries, invalid proofs and unsolicited data. A five-peer case combines complementary offers after one bad delivery and one timeout, with an observer checking gossip isolation. A capacity test checks eviction at both cache limits. Add the [loopback flags](peers.md#reproduce-on-loopback) for a live RLPx relay and independent [Geth packet decoding, proof verification and blob recovery](../tools/geth/cells/main.go).

Run `python3 tests/blobs.py build/eth-cpp --large-pool` to enqueue more than 300 valid Cancun blobs, check the wire limit, reopen the journal and verify that the same proposal is built. The test reuses one deterministic blob and its proof to check capacity and selection.
