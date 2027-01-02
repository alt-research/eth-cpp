# Chain sync, Snap and retention

## Full execution

Use [the Orbit procedure](orbit.md) to verify every block from genesis. A consensus client supplies fork choice to the running node. The one-shot import command takes explicit checkpoints. The client checks its network and genesis, checks fork compatibility, follows the target hash backwards, validates the header chain, downloads bodies and executes them in order. Downloaded bodies are bound to their headers by transaction and withdrawal commitments. The head advances after verification.

[The transport](../tools/geth/rlpx) uses Geth's RLPx and discovery implementations. Rebuild it whenever updating the C++ client. From the repository root, with Go installed and the [pinned references](../references.lock) available, run

```sh
python3 tools/references.py --only ethereum/go-ethereum
root="$PWD"
(cd .cache/refs/go-ethereum && go build -mod=readonly \
    -o "$root/build/eth-rlpx" "$root"/tools/geth/rlpx/*.go)
```

Use `--gossip --peers FILE --transport build/eth-rlpx` for persistent outbound sessions. Supply one enode or ENR per line. An optional `--p2p-port 0` binds an ephemeral TCP port on loopback. Read `admin_nodeInfo.enode` for its address. The identity persists in `nodekey.hex`. The listener can serve requests and fetch missing ancestors through established sessions. [Discovery options](rpc.md#loopback-discovery-and-reproduction) are for local networks. The Orbit wrapper can separately obtain peers from the devnet directory and published bootnodes.

The [ETH handler](../src/peers.cpp) negotiates versions 69 through 72. It supports header and body retrieval, transaction announcements, pooled transactions and blob wrappers, range updates, split receipt responses on ETH/70+, access lists on ETH/71+ and [blob cell relay](txpool.md#eth72-blob-relay) on ETH/72. The [Snap handler](../src/snap_serve.cpp) serves account and storage ranges with proofs, bytecodes, Snap/1 trie nodes and Snap/2 access lists. The node limits state serving to recent canonical roots.

For [storage ranges](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L201-L258), a nonzero start or a finite upper bound restricts the response to the first account, as in [Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/snap/server.rs#L194-L204). If that account has empty storage, the reply contains one empty list. Moving to a second account could produce a proof starting below the cursor that [Geth checks](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L2810-L2834). The server still checks the remaining account hashes within its lookup budget and declines the batch if any are missing.

For [EIP-8141 frames](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#networking),
peer announcements, requests and replies use the Keccak-256 hash of the
type byte and the complete transaction payload, including its proofs.
The hash excludes any blob wrapper. RPC, receipts and the pending journal
use the [transaction ID](frames.md#execution-and-pool-policy), which can
remain the same when proof bytes change. This follows
[eth-rattle’s Bogota1 rules](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/chain/src/transaction.rs#L90-L137).
The [local relay tests](../tests/peers.py) check both a signed frame and
a frame with a blob sidecar through Engine import and receipt lookup.
When the local fork, account state or pool policy prevents admission, the
node still checks the frame's encoding, chain ID, protocol proofs and blob
sidecar. A valid payload rejected for a local reason leaves the connection
open. Malformed payloads and invalid protocol proofs close it.

Frame receipts carry the type inside the peer list, followed by cumulative
gas, payer and the frame results. Each frame retains its status, execution
and state gas, and logs. The [peer tests](../tests/peers.py) compare these
fields with the stored receipt and check continuation offsets. The
transaction's `gasPrice` uses the signed reservation. The receipt's
`effectiveGasPrice` and the rewards in `eth_feeHistory` use the actual
charge per gas after excluding blob fees, following
[eth-rattle's settlement calculation](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/crates/chain/src/frames.rs#L267-L282).

[GetBlockHeaders](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md#L469-L488) by number follows the canonical chain. An unavailable origin returns an empty list. Like [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/handlers.go#L175-L214) and [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/blocks.rs#L118-L187), the client also serves a retained side branch by exact hash. A reverse request follows its parents. A forward request from a side branch returns just the requested header because it has no unique canonical child.

The server limits a reply to 1,024 headers with a 2 MiB soft target. With a nonzero skip, it follows at most [100 side-branch links](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/headerchain.go#L352-L382) per request. It can jump by height after confirming an ancestor on the canonical chain. Serving headers never changes fork choice or the range advertised to peers.

The handshake uses [EIP-2124](https://eips.ethereum.org/EIPS/eip-2124)
and [Geth's timestamp extension](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/forkid/forkid.go).
The checksum includes each distinct activated block fork and then the
activated timestamp forks. A peer with the current checksum may advertise
an unknown future fork. A lagging peer must name the next local fork
after its checksum. An ahead peer must have a checksum reachable on the
local schedule. Header and execution checks still apply to every import.

The RLPx helper reserves 18 ETH message codes for versions 69 and 70, 20 for version 71 and 22 for version 72. The negotiated Snap range follows the ETH range. The helper translates these offsets for the C++ client. The standalone helper profiles exercised below offer ETH/69 alone, ETH/69–71 with Snap/1 (`--mux-one`) or all implemented versions (`--mux`).

Before Osaka, inbound and outbound node sessions cap ETH at version 71 so Cancun and Prague blob transactions can propagate with their original KZG proofs. The dedicated [mainnet archive downloader](mainnet-sync.md) can negotiate ETH/72 at any height because it does not relay pending transactions. The helper's `--eth71` modifier works with both `--mux` and `--mux-node` and leaves Snap/2 available. Rebuild the helper with the client when upgrading.

During live sync, a dedicated connection can answer `GetPooledTransactions`
and ETH/72 `GetCells` while waiting for its own response. The node reads
the current pool for each request and releases the lock before sending.
The original download deadline still applies. The [range regression](../tests/body_ranges.py)
requests cells 0 and 127 before and after a fee replacement with the
same header request outstanding. Offline archive connections have no pool.

New node connections offer ETH/72 once the canonical head reaches Osaka. Existing ETH/71 sessions can still send complete Osaka wrappers. The wire version stays fixed for the life of a connection. If fork choice rewinds behind Osaka, an active ETH/72 gossip session disconnects and configured peers can reconnect using ETH/71.

## Body downloads across history ranges

When a sync worker uses an existing gossip session, the session owns the
socket and handles one sync request at a time. The worker allows four
seconds for the response. If that expires, the client interrupts the
transport and retires the session, including when a reply has only partly
arrived. The downloader can try another peer. A later response cannot
satisfy a new request. [Loopback tests](../tests/peers.py) exercise a
silent peer, a partial packet and shutdown with a pending response.

[ETH/69–72](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md#L616-L635) peers advertise inclusive body and receipt ranges. Headers can extend below the history floor. Both persistent and dedicated sessions reject reversed ranges and a zero latest hash, matching [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/handshake.go#L154-L163). The consensus client's fork choice still selects the branch. A peer missing that tip may have bodies for the common prefix.

With at least two persistent sessions, the [full downloader](../src/sync.cpp) splits the verified header chain into disjoint body requests. Each request holds at most 128 hashes, matching [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/downloader/downloader.go#L44-L46) and [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/snap/constants.rs#L139-L144). The scheduler prefers advertised coverage. A stale announcement can trail by up to [64 blocks](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/downloader/peer.go#L165-L191) when no peer advertises that height. A rewind or pruning update can reassign outstanding batches once per download. If the ranges cannot cover the chain, the client uses ordinary peer failover. A bad reply leaves verified bodies available for retry. Execution still follows chain order.

During each scheduling pass a persistent provider can leave gaps in one batch.
[Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/blocks.rs#L399-L456)
skips unavailable hashes, while
[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/handlers.go#L229-L248)
stops at the first missing body.
The downloader checks every shifted body against the requested headers in order
before saving the shifted suffix. An empty reply at a gap allows one request
past it. Once all workers finish, other peers supply just the missing hashes.
A session that returned an empty list at one gap may still have a later
body. After making progress, the downloader can revisit up to four such
sessions across the whole window. It requires every body before beginning
execution.

An empty reply for the **last hash** in a batch also keeps the live
session eligible for other requests. In the [ETH/70 regression](../tests/body_ranges.py),
one peer lacks block 128 and the other lacks block 256. Each supplies the
other's missing body, and the first peer also serves blocks 257–270.
The test checks both request sequences and confirms that the canonical
head stays at genesis during repair.

Run the deterministic ETH/69–72 tests and the two Geth seed orders with the pinned checkout and cached Go modules.

```sh
ctest --test-dir build -R '^body-range-sync$' --output-on-failure
python3 tools/geth_ranges.py build/eth-cpp --geth .cache/refs/go-ethereum
python3 tools/geth_ranges.py build/eth-cpp --geth .cache/refs/go-ethereum --older-first
```

The [loopback test](../tools/geth_ranges.py) starts two real Geth ETH services. One replays through block 306. The other replays through 600 with a custom history cutoff at 307. To model missing history, the test removes earlier non-genesis bodies from its disposable database and checks that Geth's normal lookup misses. It records the ETH requests and replies without rewriting them. After a full sync and restart, the test compares all 600 raw blocks, the Amsterdam access lists, the head state root and the pinned account and storage values. The providers negotiate ETH/71 because the replica starts before Osaka. The [deterministic test](../tests/body_ranges.py) covers all four versions, including updates during header and body download.

### Dedicated downloads and restart

To let an Engine fork choice trigger downloads from a static list without enabling persistent gossip, use `serve --sync full --peers FILE --transport build/eth-rlpx`. Use `--sync snap` for a verified state pivot. A static peer file by itself does not enable networking. Both modes need the matching genesis and data directory. The [sync options](../src/server.cpp) keep `--snap-version` and `--history` specific to Snap.

A Snap provider can prove a recent state while retaining only newer bodies. If its range covers just part of the chain, the dedicated [downloader](../src/sync.cpp) asks it for the overlapping segment and visits other configured sources for the remaining heights. This includes shorter peers that lacked the tip header. It handles an updated boundary during a partial reply and limits a stale upper estimate to 64 blocks. With `--connections 1`, it releases the current session before switching providers. A higher limit lets it keep the tip session for a late fork-choice change.

If a dedicated provider [announces](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md#L616-L635) older history or a later tip while delivering a successful batch, the downloader can reuse that connection for one more request plan. It asks only for missing bodies along the verified header chain. The [range tests](../tests/body_ranges.py) cover a backfill during full sync and a later tip during fallback from Snap.

The client checks cached bodies against their headers on restart and can replace a damaged body independently. An explicit unavailable-state reply can still trigger full execution on a chain of up to 8,192 blocks when no Snap provider succeeds. Multiple providers may supply that history. Missing bodies prevent completion. A malformed proof alone cannot trigger fallback.

Run the following [Geth checks](../tools/geth_ranges.py) with the same prerequisites as above. Each command has a 180-second deadline. The interrupted runs stage a batch, damage one body and then verify the exact replacement request and every retained block. The full restart executes from genesis. The limited-history run keeps bodies from block 280 onward and checks the earlier headers.

```sh
python3 tools/geth_ranges.py build/eth-cpp --snap --restart --connections 1
python3 tools/geth_ranges.py build/eth-cpp --snap --restart --connections 1 --older-first
python3 tools/geth_ranges.py build/eth-cpp --snap --restart full --connections 1 --older-first
python3 tools/geth_ranges.py build/eth-cpp --snap --history 256
```

## ETH packet checks

The [downloader](../src/sync.cpp) matches block bodies to consecutive headers. The server stops at the first unavailable body, following [Geth's gap cases](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/handler_test.go#L426-L447). [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/blocks.rs#L429-L455) skips the gap. Missing pooled transactions can safely be skipped because the recipient can identify each signed transaction. The [recommended request size](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md#L547-L581) is 256 hashes. Like [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/handler.go#L65-L69), the server examines at most 4,096 hashes, subject to the 2 MiB soft response limit.

Run the sparse request tests and the [Geth packet replay](../tools/geth_packets.py) from the repository root with the pinned Geth checkout, Go toolchain and module cache available locally.

```sh
python3 tests/peers.py build/eth-cpp
python3 tools/geth_packets.py build/eth-cpp --geth .cache/refs/go-ethereum
python3 tools/geth_packets.py build/eth-cpp --version 72 --rounds 8
```

Each version imports Geth's 600-block test chain into a temporary database. The replay compares the raw body RLP for all 600 blocks. It uses [Geth's receipt decoders and trie calculation](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/suite.go#L617-L690) to check the roots against the pinned payloads, including genesis. On ETH/70–72 the verifier reconstructs all 601 roots, resuming block 14 at receipt index 55. ETH/69 cannot split the oversized block. The check requires an empty reply to that request and verifies the other 600 roots. ETH/71–72 also compare 565 access lists byte for byte and check the [empty-string placeholder](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md#L636-L660) at 36 earlier heights and for unknown hashes.

The optional timing measures repeated requests for the first large partial reply. It includes database access, C++ serving and transfer through the local Unix socket test transport. It excludes fixture import, trie verification and live RLPx encryption.

## Initial state download

For a new database, add `--sync snap` to the server flags above. The consensus client must provide a trusted fork-choice target. Snap is a different validation mode from the full [Orbit replay](orbit.md). The node verifies state against a header in that branch and executes the tail. It cannot attest to execution before the pivot. Use a separate data directory for each mode when comparing them.

The default `--snap-version 2` allows both Snap/1 and Snap/2. For peers that require a Snap/1-only offer, use `--sync snap --snap-version 1`. Outbound connections then advertise ETH/69–71 and Snap/1 during bootstrap, subsequent downloads and persistent gossip, including after a restart. The transport uses `--mux-one` or `--mux-node --snap1` for a local discovery session with a persistent identity. Inbound serving still offers both Snap versions.

* The [downloader](../src/sync.cpp) selects a pivot 64 blocks behind the requested peer anchor. If the node already has the last payload buffered from the Engine API, that anchor is its parent. Short chains execute from genesis.
* RLPx negotiates Snap/2 or Snap/1. Both use the same [range verifier](../src/snap_sync.cpp). It checks strict key order, proves boundary paths and reconstructs each interior subtree from the provided leaves. Storage roots come from verified accounts. Bytecode must match the committed hash. Multiple small storage tries can share a request. A partial final trie continues at the successor key.
* Fresh Snap/1 downloads and pre-Amsterdam pivots use direct range proofs at the pivot. On a fresh Snap/2 bootstrap, the downloader can start up to 32 blocks earlier. It requests EIP-7928 block access lists (BALs) for the Amsterdam or later blocks between that base and the pivot. Each request uses the ordered block hashes on the authenticated branch. It checks every BAL against the corresponding header before using any post-values.
* The client applies final balances, nonces, code and storage writes in block order. A zero slot deletes that key. Each resulting trie root must match its own header. These checks establish consistency with the selected headers. They do not validate historical transaction execution. The last 64 blocks still undergo execution.
* Verified replies are staged by root and request. After interruption the downloader checks cached proofs and BALs again. Until installation, downloaded trie nodes and code have no new chain pointers. The pivot metadata, headers, retained bodies and verified BALs are installed together in SQLite after a final target check. A restart in full mode with a peer file can execute the contiguous cached prefix of an interrupted, untrimmed bootstrap.
* After an interrupted Snap/2 download, a Snap/1 peer can finish the same pivot using a cached window of up to 32 BALs. The downloader rechecks the range proofs, every list and each intermediate state root. It can fetch missing bytecode by hash. A damaged or missing proof or list triggers direct pivot proofs. [BAL messages require Snap/2](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L410-L418) and are never sent to the Snap/1 peer.
* Snap/2 can resume on the same branch across one or more restarts. It can recheck up to 1,024 BALs from the original proved state through the new pivot. Each window contains up to 256 BALs and 32 MiB of encoded lists. There can be up to four windows of verified replies on disk for a single catch-up. A cached reply can span two windows when the pivot moves. The downloader verifies the whole reply and charges every list to the corresponding window.
* The first account page and an exact BAL request through the earlier pivot identify possible cached work. The downloader rechecks the proofs, matches the longest cached request for up to 32 ordered hashes and advances by the verified response length. It fetches missing suffixes and checks every intermediate root. It applies older entries as packets arrive and keeps just the last 256 BALs for installation. At a gap over 1,024 lists it uses a fresh base.
* A completed set of range proofs at the pivot can also seed a Snap/2 restart. This covers a prior Snap/1 download and a direct fallback after the peer declined the older base. A marker records the exact pivot hash. The downloader checks its ancestry, replays every cached range proof and requests BALs starting with the next block. Missing proofs or a marker for a different branch force a fresh window. This follows the [Snap retention rules](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L122-L129) for older state and [Geth’s approach to advancing a verified pivot](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L559-L651).
* A fork-choice update during a range or body download can advance the head without invalidating the pivot. Before installing state, the node links the new head to the downloaded branch using buffered payloads and up to 1,024 peer headers per check. It validates each link in order. If the head changes again it retries the check up to four times. A competing branch, rewind or unproven extension needs a fresh request. The old head cannot become canonical through an obsolete fork choice.
* The running node verifies staged block files against the requested hash and body commitments. It reads raw `.rlp` files first and accepts [single-member `.rlp.gz` files](mainnet-sync.md#repairing-a-damaged-cache) when the raw file is absent. A live node can discard a malformed entry in its disposable cache and retry from a sibling or peer. New downloads always use raw RLP. Execution failures with matching commitments still go through invalid-block handling. Offline `sync --cache` imports leave damaged input files untouched and report an error. Online mainnet archive repairs publish raw replacements only after commit.
* Optional `--history N` keeps bodies back to pivot minus N, with N at least 256. Genesis remains available. State starts at the pivot and receipts start at the following block. Use `eth_capabilities` to read these bounds. Older headers can be available independently of bodies. Bootstrap does not backfill historical receipts. A [reorg below the pivot](#reorgs-below-the-snap-pivot) can recover an earlier interval.

Both Snap versions recheck cached [account and storage ranges](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L150-L258) before advancing the cursor. If a cached packet fails verification, the downloader discards the whole packet and retries that request on the same connection. Expired roots still require local proofs. A fresh empty reply signals unavailable state, and an invalid proof fails that peer. See [Geth’s storage proof checks](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L2780-L2834).

Accounts with the same authenticated storage root can share one trie download because the database stores nodes by hash. Each storage packet requests one owner per distinct root. A split trie keeps its original owner until its last page verifies. The downloader remembers up to 4,096 completed roots during one state download and starts fresh when the base changes. Older cache packets with multiple owners remain usable after their proofs are rechecked. See also [Ethrex's grouping by storage root](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/snap/client.rs#L918-L956).

For both [Snap/1](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/archive/snap.1.md#L242-L258)
and [Snap/2](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L218-L234),
the server checks storage owners up to its 1,024-account lookup limit.
A missing owner makes the whole reply empty, even if an earlier account
already filled the byte budget. After the cutoff, the server checks only
the remaining accounts and skips their storage tries.

When a storage slot reaches the requested end hash or crosses the soft
byte budget, the server checks whether any later subtree remains. A [complete storage trie](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L268-L278)
needs no boundary proof. Reaching the end hash still stops the reply
before another account. Split replies and nonzero cursors still include
proofs. The [range tests](../tests/peers.py) compare those nodes with
`eth_getProof` on Snap/1 and Snap/2.

If the first account page verifies but the provider later returns empty account and proof lists, the downloader retries that page on another Snap/1 or Snap/2 connection. It keeps the same root, cursor, end key and byte budget. The [integration test](../tests/snap.py) checks that a second refusal and an invalid boundary proof leave the cursor unchanged. A Snap/1 peer proves the missing page, the original peer supplies the bodies and a restart reuses the verified pages. A first-page miss still triggers pivot or provider fallback. Expired roots require cached proofs.

If a peer declines a storage range with empty slot and proof lists, the downloader asks another Snap/1 or Snap/2 peer for that exact range. It keeps the original account session and any verified BALs. A split storage trie resumes at the same key. An alternate must prove the entire reply before any of its trie writes are merged. If no candidate succeeds, the usual pivot and provider fallback still applies.

Both versions allow gaps in [ByteCodes replies](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L299-L332). The downloader matches each returned code by hash in request order, as [Geth does](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L2661-L2684). It retries only skipped hashes and any unserved suffix. Each successful reply removes at least one of the batch's 256 or fewer distinct hashes. An empty reply ends that attempt as unavailable. Placeholders, duplicates, reordered entries and unknown codes invalidate the reply.

When serving code, the node examines at most 1,024 requested hashes. It follows [Geth's soft limit](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/handlers.go#L348-L375) and counts raw bytecode, stopping after the first contract that exceeds the remaining budget. The wire limit still covers the encoded response. Repeated requests within a packet can reuse one of 64 recent lookups, including misses. The node checks the full hash before reuse and discards these entries after each reply. The [inbound test](../tests/inbound.py) checks these responses over both Snap versions.

Across requests, the exclusive writer can reuse up to 64 verified, nonempty code replies while in autocommit mode. Each entry stores the full hash, raw length and encoded bytes. The cache retains at most 2 MiB of encoded buffers per database, plus table and allocator overhead. Replies that need more than 32 KiB per entry are served without caching that entry. A write invalidates the cache before its next use, including when pruning removes only a code marker. Read-only handles, fixture bases, history overlays and open write transactions bypass this cache.

A [Snap bytecode reply](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L281-L331) omits unavailable contracts. The downloader matches the supplied hashes in request order before storing any code. It retries just the gaps and unserved suffix. An empty reply sends those hashes to another configured Snap/1 or Snap/2 peer when possible. This keeps the original range proofs and session. See also [Geth's bytecode verification](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L2646-L2696).

For [Snap/1 trie node requests](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/archive/snap.1.md#L384-L393), a missing storage owner discards the whole reply, including nodes collected earlier in the request. A known account with an empty storage trie retains its position. The inbound test covers both orders of a mixed request over RLPx.

For both account and storage tries, an empty byte string and compact
`0x00` identify the root, as in
[Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/common/trie/trie.rs#L1680-L1686)
and [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/trie/encoding.go#L82-L88).
An empty path set remains invalid. Both root encodings count toward the
same lookup and byte limits.

Snap/2 uses messages `0x08` and `0x09` for BALs. A truncated prefix continues with a request for the remaining hashes. The [Snap specification](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L367-L405) assigns `0x80` to a missing entry at that position. The empty list `0xc0` is a real BAL with its own commitment.

When a peer lacks some BALs, the client keeps the verified entries and asks another configured Snap/2 peer only for the missing hashes. The original session still serves ranges. BAL, code, account and storage requests share one spare connection within `--connections` and can try up to three more endpoints in total per snapshot attempt. A short reply can continue on the same peer. A hash declined with `0x80` passes to the next candidate. See [Geth’s handling of missing entries](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L1173-L1214).

Each packet must pass all its commitment checks before contributing any entries. The client caches completed batches under the original ordered request and rechecks them on restart. A damaged cached packet is requested again from the primary peer. If a gap remains, the earlier state is unavailable or a window exceeds its 32 MiB BAL budget, the client requests range proofs at the pivot. Setting `--connections 1` disables the shared spare connection. Snap/1 trie-node requests are never sent on Snap/2.

The [Snap retention rules](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md#L122-L129) cover 128 recent state roots and a longer period for BALs. If the earlier base trails the target anchor or the peer’s advertised head by at least 128 blocks, the downloader must reconstruct that base using local account and storage proofs before requesting further BALs. A missing or damaged proof starts a fresh window on the same connection. If only a code packet is missing or damaged, the verified account provides the code hash. The downloader can fetch the bytes by hash without querying an expired state root. This trades local proof verification for fewer range downloads. The catch-up and batch limits are local choices. Compare [Geth’s catch-up windows](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go#L48-L74) and [Ethrex’s BAL batches](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/snap/constants.rs#L197-L214).

[Bidirectional Snap/2 with Geth](geth-snap.md) covers both roles on a 600-block loopback chain through Amsterdam. Both C++ builds resumed at block 313 without repeating state requests. When the C++ node served a new Geth downloader, Geth advanced its pivot by 60 blocks using BALs. Each run checked all block encodings and rederived receipt roots against an independent replay.

This bounded bootstrap still walks headers back to a known anchor. Public mainnet bootstrap, sustained pivot rotation and live cross-client Snap/2 healing remain unverified. The implementation follows the pinned [Snap specification](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md), [Geth pivot advancement](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/syncv2.go) and [Ethrex state updates](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/sync/bal_healing/apply.rs).

## Live Orbit Snap/2

### Orbit devnet 2

Two fresh replicas downloaded state from public Snap/2 peers and reached
[the independently replayed block 557](orb-devnet-2-peer-557.json).
The [native build](orb-devnet-2-snap-native-557.json) used pivot 493 and
executed 12,430 transactions in the final 64 blocks. The
[LEVM build](orb-devnet-2-snap-levm-557.json) started at target 553.
When the target advanced to 557 it retained pivot 489, switched peers
after a disconnect and executed 13,091 transactions across 68 blocks.
After restarting offline, both replicas matched the full database byte
for byte on 32 access lists through their respective pivots and all
access lists and receipts after the pivot.

Use the directory from a completed `--verify-with` peer run. The two
Orbit networks share chain ID 708091751, so the test also checks the
network name when present, the genesis hash and the genesis file digest.

```sh
dir=.cache/orb-devnet-2-node
python3 tests/orbit_live_snap.py build/eth-cpp --network orb-devnet-2 \
    --verified "$dir" --full-db "$dir/chain.sqlite" --genesis "$dir/genesis.json" \
    --transport build/eth-rlpx --peers "$dir/peers.txt" --advance 4
```

### Historical Orbit devnet 1

At [Orbit head 18,438](orbit-snap-18438.json), a Linux replica recovered
two damaged pages from public peers. The test stopped the download at
18,435, truncated a cached account page and a storage page, then stopped
it again at 18,437. Each repaired packet matched its original SHA-256.
The replica installed pivot 18,374 with 35 pre-pivot access lists and
executed 18,631 transactions in the final 64 blocks. After an offline
restart, all 99 retained access lists and 64 receipt lists matched the
full execution database byte for byte. The [dual replay](orbit.md)
independently checked the sampled fork choice and the full chain.

The [moving-head run](orbit-snap.json) started with a fresh database and
an empty block cache. An Orbit peer negotiated ETH/72 and Snap/2. The
test sent a fork-choice target at 8,156. Once the headers were linked,
it advanced the target to 8,160. The node retained the original pivot
at 8,092, verified 32 block access lists through the pivot and executed
the next 68 blocks containing 20,620 transactions.

The test restarted the replica offline. The block hashes, parent links,
state roots, transaction counts and header gas matched [both full
executions](orbit.md) from pivot to head. The 100 stored access lists and
68 blocks of encoded receipts matched the unpruned full node byte for
byte. Each receipt's cumulative gas was checked separately. The
[Bogota specification](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/bogota/fork.py)
uses the larger of execution and state gas for header gas, while receipts
accumulate transaction charges.

A [repeat on Orbit](orbit-snap-8797.json) with the LEVM build of
`3172ff7` advanced the head from 8,793 to 8,797. The replica verified
32 lists through pivot 8,729, executed 20,345 transactions across the next
68 blocks and passed the same offline comparisons after restarting.

Use the [dual verification command](orbit.md#run-the-client) first.
Select a recent head because peers can evict old state. The test
creates and removes its own temporary node and reads the full database
in read-only mode. The recorded hashes pin one run. A later run will
use the newer verified head.

```sh
python3 tests/orbit_live_snap.py build/eth-cpp --advance 4 \
    --transport build/eth-rlpx --peers .cache/orbit-node/peers.txt
```

When the independent replay takes long enough for a peer to discard the
original state root, add `--stage-snap /path/to/new-target.json` to the
dual verification command. Once this file appears, run the public test
concurrently with `--during-audit /path/to/new-target.json --advance 3
--restart-every 2 --repair-pages`. Use a new file for each run. The first
target is provisional. The replica can download and repair pages while
the second execution runs, but the test requires a matching completed
`synced.json` and `verified.rows` before offline checks. It compares all
three fork choice labels and the hash and state root at each sampled
height, including the first pivot and each interruption. A replay that
switches targets cannot validate the earlier replica.

Add `--restart-every 2` to test interrupted downloads with a four-block
advance. The first node stops after staging verified state and starting
the body download. Its replacement must stage additional lists in the
same cache as the target moves forward. Each interruption must leave
genesis canonical. After the final restart the test requires an advanced
pivot and compares all 36 retained lists to the full archive.

Use `--advance 3 --restart-every 2 --repair-pages` to test recovery
from local cache damage. After the first stop, the test truncates one
account packet and one storage packet in its temporary replica. It
requires both replacements before the second stop and records the
original and recovered packet digests. Peers can choose different
valid page boundaries, so the full state and history comparisons
remain the correctness checks.

In the [live restart test](orbit-snap-restarts.json), the LEVM build of
`a1b85ec` stopped at targets 8,845 and 8,847 before publishing any new
canonical block. At target 8,849 the node verified the new pivot at
8,785 and executed 18,692 transactions in 64 blocks. All 100 access
lists and 64 receipt lists matched the full node byte for byte after
the final offline restart.

A [Linux x86-64 run](orbit-snap-linux.json) on `029b53e` stopped at
9,054 and 9,056. At 9,058 it verified 36 access lists through pivot 8,994
and executed 19,556 transactions in 64 blocks. An offline restart
reproduced the canonical head, safe and finalized hashes. All 100 access
lists and 64 receipt lists matched the corresponding rows copied from
the macOS full node. The pivot and every subsequent block agreed with
both full executions through that height.

The [native macOS run](orbit-snap-resume.json) on `22ccbf9` used
`--advance 4 --restart-every 4`. The client stopped with state staged
at target 9,370. After restart it verified 36 access lists through pivot
9,310, then executed 19,000 transactions in the next 64 blocks through
9,374. All 100 retained access lists and 64 receipt lists matched the
full node byte for byte. The offline restart reproduced the same head,
safe and finalized hashes.

The [macOS LEVM retest](orbit-snap-9742.json) on `e11c794` used
`--advance 6 --restart-every 3` and interrupted the download at
targets 9,736 and 9,739. On restart the replica verified 38 access
lists through pivot 9,678 and executed the next 64 blocks through
9,742, covering 19,954 transactions. All 102 retained access lists
and 64 receipt lists matched the full node byte for byte. The offline
restart reproduced the recorded head and both checkpoints.

A later interruption test at head 9,946 failed to reuse its staged
range. The first requested state was block 9,842. The provider already
advertised 9,976, a gap of 134 blocks. On the second start the replica
installed pivot 9,878 with zero pre-pivot access lists. It could no
longer interrupt the original range, so the test was stopped and
excluded from the successful counts. The [live check](../tests/orbit_live_snap.py)
now reports early publication instead of polling for the removed files
until timeout. Use a fresh head when exercising this path.

At head 10,116, a separate run on `f469515` reached both planned
interruptions at 10,114 and 10,115. After a peer reconnect the local
`eth_blockNumber` request timed out. That attempt has no verified
pivot or receipt result. The cause of the timeout remains open.

A [fresh macOS LEVM run](orbit-snap-10180.json) on `cd710de` interrupted
the replica at targets 10,178 and 10,179 with `--advance 2 --restart-every 1`.
After recovering its staged state, the replica installed pivot 10,116
and executed 64 blocks through 10,180, covering 19,288 transactions.
The offline restart verified the head, safe and finalized checkpoints.
All 98 block access lists and 64 receipt lists matched the full node
byte for byte.

The [native macOS replica](orbit-snap-10239.json) on `63da349` used
`--advance 5 --restart-every 2`. The download stopped at 10,234, 10,236
and 10,238 before the replica installed pivot 10,175 and executed
19,620 transactions in the next 64 blocks. After an offline restart,
the head at 10,239, safe and finalized checkpoints matched full
execution. All 101 access lists and 64 receipt lists matched byte
for byte.

On `4f74fd3`, the [native macOS replica](orbit-snap-10370.json) staged
up to 16,384 verified objects per transaction, targeting 4 MiB of
values. It skipped identical writes on resume. The test used
`--advance 5 --restart-every 2`. The download stopped at 10,365, 10,367
and 10,369 before the replica installed pivot 10,306 and executed
18,953 transactions in the next 64 blocks. After an offline restart,
the head at 10,370, safe and finalized checkpoints matched full
execution. All 101 access lists and 64 receipt lists matched byte
for byte.

The [native recovery run](orbit-snap-10487.json) on `0443ced` stopped at
10,484 and damaged one cached account page and one cached storage
page in the temporary replica. At the second stop, 10,486, both
recovered packets matched the original SHA-256 digests. The next
restart installed pivot 10,423 and executed 19,253
transactions through 10,487. After an offline restart, all 99 access lists
and 64 receipt lists matched the full database byte for byte.

At [Orbit head 18,076](orbit-snap-loopback-18076.json), a Linux replica
used a local peer serving the audited Orbit database. It stopped at targets
18,073 and 18,075. After deliberate damage, both the account and storage
pages recovered their original SHA-256 digests. It installed pivot 18,012,
applied 35 pre-pivot access lists and executed 19,592 transactions in 64
blocks. After both nodes stopped, the test compared 99 access lists and
64 receipt lists byte for byte against the full database. The
[public peer run](orbit.md) at this height still failed to reach the
second interruption.

Use a stopped full node with its verified report, rows and genesis in the
same directory. The loopback test opens that node for serving, which can
create its node key and JWT file. All page damage occurs in a temporary
replica. The test closes the provider before offline checks.

```sh
python3 tests/orbit_live_snap.py build/eth-cpp --loopback \
    --advance 3 --restart-every 2 --repair-pages
```

## Reorgs below the Snap pivot

The running peer sync service can recover a fork whose branch joins the canonical chain below the installed pivot. It requires complete post-Merge body history from genesis and no prior pruning. The branch must respect the previous finalized checkpoint.

* Through block 8,192 the client can replay from genesis. Successful recovery restores state and receipts through the pivot and removes the snapshot limit.
* Above block 8,192 a new Snap/2 installation records the parent of its verified BAL suffix. This state can be up to 32 blocks before a fresh pivot or up to 256 blocks before a resumed pivot. The installation transaction binds the parent height and hash to the pivot hash. Recovery checks these against canonical headers and checks the retained root object against the parent header. It executes the blocks after that parent through the pivot. State then starts at the parent and receipts start at its first child.
* On a higher pivot, a junction before that parent requires an independent resync. This also applies when the parent record is unavailable, including older databases, Snap/1 and direct range downloads at the pivot. Pruning discards any recovery record and staged work. Cached trie nodes alone cannot authorize a rewind.

The [downloader](../src/sync.cpp) checks the proposed ancestry and checkpoint labels for a rewind, a buffered Engine payload or missing ancestors retrieved by hash. The [database](../src/database.cpp) fully executes the retained canonical interval, checking each block and its result. Every eight blocks it saves the verified outputs and checkpoint in a private key range. Between batches, sync rechecks the fork choice and previous finalized checkpoint. A restart can resume the saved work when the consensus client resubmits its target.

One SQLite transaction publishes state, receipts, access lists and the new history bounds together. Publication failure leaves the old limits intact. Staging requires additional disk space until publication or pruning. The original canonical head stays in place until ordinary execution validates the replacement branch and fork choice selects it. An invalid replacement can leave a recovered interval on the original chain.

The initial Engine response may be `SYNCING`. A repeated choice can report `-38006` for a fork beyond finality or the replay limit, or `-38002` for inconsistent checkpoint labels. These conditions do not mark the block itself invalid. See the [Engine fork-choice specification](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/paris.md), [Geth’s pivot and state checks](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/blockchain.go#L896-L1024) and [Ethrex reorg handling](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/sync/snap_sync.rs#L6798-L6810).

## State retention

The default keeps all locally executed states. For automatic pruning use [state retention](retention.md). For peer bootstrap from signed DNS trees see [discovery](dns.md). To opt into manual pruning, start the server with `--retain-states N` and invoke `admin_prune` with empty parameters on the JWT-authenticated Engine listener. Back up a valuable database first. The operation permanently removes state objects and code outside the retained roots. It preserves block and receipt history.

The [pruner](../src/prune.cpp) keeps the most recent N block heights and never advances the retention floor above the finalized checkpoint. It also retains side-branch roots in that interval. Marking, deletion and the new floor share a SQLite transaction. A missing or corrupt reachable object aborts the operation. The call holds the node lock while running. SQLite may reuse freed pages without reducing the file size. Evaluate disk space and pauses before considering a large deployment.

## Reproduce on loopback

```sh
ctest --test-dir build -R '^(peers|ancestor-sync)$' --output-on-failure
python3 tests/inbound.py build/eth-cpp build/eth-rlpx
python3 tests/cells.py build/eth-cpp --helper build/eth-rlpx --geth .cache/refs/go-ethereum
python3 tests/snap.py build/eth-cpp build/eth-rlpx
python3 tests/snap_recovery.py build/eth-cpp build/eth-rlpx
python3 tests/snap.py build/eth-cpp build/eth-rlpx --geth .cache/refs/go-ethereum --long-resume
python3 tests/snap.py build/eth-cpp build/eth-rlpx --geth .cache/refs/go-ethereum --sparse-bal
python3 tests/snap.py build/eth-cpp build/eth-rlpx --geth .cache/refs/go-ethereum --sparse-code
python3 tests/snap.py build/eth-cpp build/eth-rlpx --geth .cache/refs/go-ethereum --shared-storage
python3 tests/snap.py build/eth-cpp build/eth-rlpx --geth .cache/refs/go-ethereum --repeat-interruptions
python3 tests/prune.py build/eth-cpp
python3 tests/discovery.py build/eth-cpp build/eth-rlpx
```

The [inbound test](../tests/inbound.py) connects two clients over loopback RLPx. A fresh replica follows fork choice to a retained branch at height 7 while the provider advertises heights 0–6. It then switches to the provider's canonical branch at the shared finalized block and verifies both tips after restart.

The [Snap integration test](../tests/snap.py) builds a disposable 384-block chain crossing Amsterdam. It checks the exact hashes retried after sparse bytecode replies on both versions and tests provider failover and genesis execution after empty replies. It exercises Snap/1 fallback, truncated and missing BALs, unavailable base state, invalid proofs and an incorrect intermediate state root with valid BAL hashes. It checks contract creation and storage deletion during advancement, isolation before installation, resume after interruption and full execution of cached blocks. A [separate Geth checker](../tools/geth/snap/main.go) decodes the captured range and BAL packets, verifies range proofs and checks all 32 BALs against the source headers.

A second run interrupts the downloader at heads 376, 378 and 380 before finishing at 384. The first extension includes a short reply. At 380 the peer receives only two new hashes and at 384 only four. Geth checks all 40 BALs and rejects three incorrect replies. The test also damages a local packet, checks recovery without reconnecting and exercises missing-list fallback. Two forks preserve every state root while replacing the original pivot or part of the extension. The first requires a fresh download. The second requires only six replacement hashes.

With `--repeat-interruptions`, the test stops a disposable Snap/1 replica with SIGKILL 18 times. Twice it stops before the first body reply. The next 16 runs each receive eight more bodies. The canonical head must remain at genesis after each interrupted download, and the peer must never resend proven state ranges. The test then damages two cached blocks, resumes independent copies in full and Snap modes, checks the head at 383 and downloads block 384. After reopening, a persistent outbound connection must still negotiate Snap/1.

The optional `--long-resume` run interrupts at head 128, advances to 352 and checks that the replica requests only the missing 224 BALs. A separate replica resumes at 353, 609 and 1,120. Geth checks the proofs and each extension, covering 1,024 distinct BALs. The replica must retain the latest 256 through the pivot and all 64 executed lists. The test rejects a false intermediate root in the earlier window. It also checks interrupted progress at 165, a damaged local BAL, missing storage, a damaged account proof, a mismatched request key and a fresh base at the 1,025-list boundary.

The same test interrupts both a Snap/1 download and a Snap/2 direct fallback at pivot 64. After the peer stops serving that state, each replica advances to pivot 101 and then 288 using only the 37 and 187 new BALs. After restart the test checks every retained list against its source. It also removes a storage proof, substitutes a different pivot marker and checks the direct path at both 1,024 and 1,025 new blocks.

At head 353 on the 8,192-account allocation with 8,192 storage slots, the earlier native downloader fetched fresh state in 24 replies totaling 694,280 decoded Snap bytes. The rolling download used eight BAL replies totaling 45,054 bytes, a 93.51% reduction. This comparison excludes the initial download and transport overhead. Long extensions can cost more bandwidth than new proofs for a small state.

The `--sparse-bal` test checks missing entries at the beginning, middle and end of a batch. It covers short alternate replies, a second partial provider, invalid packets, empty replies, a Snap/1 peer, connection limits, direct pivot fallback and local cache repair. It also checks a split storage trie after two empty replies and a corrupt page. A Snap/1 peer proves the missing suffix. Restart must recover all 32 BALs without a new state or BAL request. The [core tests](../tests/core.cpp) check the 10 MiB encoded cache packet and 32 MiB BAL window limits one byte below, at and one byte above each boundary.

The `--sparse-bal` test also damages the first cached account page.
If the primary declines the repair, a Snap/1 peer proves that same
range. The replica then reopens and checks every access list in the
original window. An expired root still requires locally available proofs.

The `--shared-storage` test covers 128 proxy contracts with identical storage, one with a changed slot, and two accounts sharing an 8,192-slot trie. It checks the requested owners and continuation, then restarts and compares storage values for all 131 accounts and proofs for five of them.

Within one account traversal, the downloader remembers up to 4,096 code
hashes from fully verified batches. It can reuse the code across pages
even after the corresponding writes reach the database. A mixed batch
from an older cache still uses its original key so the node can verify
the staged reply offline.

On the Linux `--shared-storage` fixture, this reduced requested code
hashes from 146 to 134, one per distinct hash. The total response count
stayed at 27 and response bytes fell from 719,814 to 719,770. The fixture
uses short contracts, so the byte savings are small. A replica interrupted
on the earlier build resumed on the new build without requesting any
additional Snap packets.

The `--sparse-code` test checks short replies, duplicates, reordering, placeholders and an incorrect final contract. It repairs code during replay of an expired base using a Snap/1 peer and then fills BAL gaps with a Snap/2 peer. The [Geth adapter](geth-snap.md) also supports two-provider runs with `--sparse` and `--sparse-code`.

On macOS arm64 the first restart took seven Snap replies totaling 44,849 decoded RLP bytes on each backend. The earlier native downloader needed 24 replies totaling 694,280 bytes to reach the same pivot root. That is a 93.54% reduction in Snap response bytes in this loopback fixture. The count excludes the initial download, ETH messages, compression and transport overhead. With a missing storage page or damaged account proof, both updated clients fetched fresh state and received 694,280 bytes. When only the largest cached bytecode reply was deleted, the updated native client requested the matching hashes and seven batches of BALs, totaling 44,931 bytes. The previous native build fetched 694,280 bytes in the same case.

The standard test also interrupts a Snap/1-only downloader after 64 and 128 cached bodies, truncates block 17 and changes a withdrawal in block 99. A full-mode restart executes through block 16 before connecting. A Snap-mode restart reuses the proved ranges. Both recover the original block bytes and match the source head and balance at block 384.

The pivot regression starts with block 298 finalized and a pivot at 320. It forces publication to fail, verifies old query bounds and resumes from block 312 after a restart. Separate replicas rewind to 300, select a buffered payload at 301 and follow a two-block peer fork to 302. The test also checks rejection across finality, invalid execution and cleanup after pruning.

The [high-pivot regression](../tests/snap_recovery.py) downloads 8,513 local Amsterdam blocks. It interrupts publication at pivot 8,449, resumes from block 8,441 and checks the recovered receipts against full execution. Other replicas exercise a corrupt root, malformed metadata, pruning, finality, invalid execution and a two-block fork at block 8,417. A separate restart rolls forward 257 BALs. It recovers state from 8,193 and refuses a rewind to 8,192 even though that earlier root is still present.

With the [Orbit cache](orbit.md) and genesis already on disk, run the following comparison on loopback. The source executes blocks 1–201 from genesis. A fresh replica downloads state at 105, advances through 137 with 32 BALs, then executes blocks 138–201. The test compares the BALs and verifies matching headers, proofs and sampled receipts after restart.

```sh
python3 tests/sync.py build/eth-cpp --cache .cache/sync/rlp \
    --genesis .cache/orbit/genesis-spec.json --transport build/eth-rlpx --snap
```

Peer message formats are defined by the [ETH specification](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md) and [Snap specification](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md).

## Receipt serving measurements

In five paired sessions on a shared arm64 Mac, the median time to serve
Geth's first 10,452,638-byte partial receipt reply fell from 25.09 ms to
18.49 ms. The server now writes the receipt fields directly into the reply
buffer and fills in its list length once. Each session used eight requests
with `--version 72 --rounds 8` in the [packet replay](../tools/geth_packets.py).
The candidate was faster in each pair. This test includes the local test
transport, with no network latency or RLPx encryption.
