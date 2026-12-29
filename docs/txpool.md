# Transaction pool and peer announcements

The [pool](../src/blobs.cpp) journals up to 4,096 signed transactions or 48 MiB of network data, whichever limit comes first. The wire budget includes sidecars and fits 50 six-blob Cancun transactions. The same limits apply when reopening the journal. RPC submission and inbound ETH messages share the same validation path. Blob sidecars must match the signed transaction and pass KZG verification.

## Admission and block selection

* A sender may queue transactions up to 1,024 nonces ahead. Synchronous submission requires all intervening nonces. A same-nonce replacement must increase both the fee cap and tip cap by at least the integer 10% bump and must stay in the same blob or non-blob category.
* For ordinary signed transactions the execution fee cap must cover the lower of the head base fee and the next base fee calculated by EIP-1559. The signed fields are unchanged. Blob fees are checked separately at the head.
* Pending transactions form a contiguous nonce sequence per sender. A gap leaves the later transactions queued. Peer announcements follow that sequence in batches of up to 256 hashes. A peer that already knows a queued hash can request it directly. The client tracks changes to the pool and canonical head so idle peers avoid repeated state reads.
* The builder rechecks actual child fees, sender state and remaining gas during execution. An underpriced transaction and its dependent nonces may remain pending while another sender is included. A transaction reserving a large gas limit releases unused gas to later transactions. Pending status does not guarantee inclusion.
* A Cancun proposal charges blob gas for included transactions. If a sender's next transaction needs more blob gas than remains, its later nonces do not reserve space ahead of another sender.
* An Engine proposal can pick up new pool entries for 12 seconds after the build starts. One worker groups changes for 50 ms, executes the candidate outside the RPC lock and publishes it only if the parent is still canonical at the head and the pool has stayed unchanged. The first successful `engine_getPayload` returns the last completed version immediately and closes that proposal to updates. The cache holds eight proposals.
* [EIP-2780](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/amsterdam/transactions.py#L777) lowers the minimum gas for a self-transfer to 12,000. A peer can resubmit the same hash after activation even if it failed the earlier intrinsic gas check.

The approach follows Geth's [pending transaction announcements](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/sync.go#L26) and [removal of spent nonces](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/txpool/legacypool/legacypool.go#L1508). Pool limits and pricing are local policy.

## Fork choice and restart

Canonical inclusion removes the mined hash from the SQLite journal. A competing transaction or an authorization that consumes the same sender nonce also removes the displaced entry. Until finality, a separate in-memory queue retains the displaced signed bytes, including sidecars, up to 4,096 entries or 16,000,000 bytes. A reorg can change which block consumes a nonce, so expiry follows the new branch. If the nonce becomes available, the client retries ordinary admission and replacement checks. A separate cache holds up to 64 recently mined blobs for reorg recovery.

On restart the client revalidates the journal. Both recovery caches are volatile. A displaced transaction or an orphaned blob sidecar may need to be submitted again after restart or eviction.

## Reproduction

Run these tests with a locally built client. They use temporary databases, loopback RPC, isolated Unix sockets and [public development keys](wallet.md).

```sh
python3 tests/wallet.py build/eth-cpp
python3 tests/peers.py build/eth-cpp
python3 tests/blobs.py build/eth-cpp
python3 tests/engine.py build/eth-cpp
```

The tests cover nonce gaps on ETH/69–71, a change of branch with delayed nonce consumption, finalization, SQLite restart, rising and falling fees, gas accounting, proposal value, the Amsterdam transition and blob recovery.

Run `python3 tests/blobs.py build/eth-cpp --large-pool` to enqueue more than 300 valid Cancun blobs, check the wire limit, reopen the journal and verify that the same proposal is built. The test reuses one deterministic blob and its proof to check capacity and selection.
