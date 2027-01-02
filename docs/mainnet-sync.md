# Extending a mainnet archive from ETH peers

Use `sync --mainnet` to execute a bounded segment from an independently trusted
height and block hash. It initializes an empty archive at the pinned mainnet
genesis or extends the exact tip of a [history import](era1.md).
The command never selects a branch by a peer's announced height or total
difficulty. Choose a trusted canonical checkpoint. After the Merge, obtain
it from the consensus layer, preferably at finality. The archive only grows
forward and cannot unwind an incorrectly chosen checkpoint.

For a [compact local database](era1.md#continue-from-a-compact-checkpoint),
add `--checkpoint-id` with the ID saved at export. This identifies the
local base. The separate `--height` and `--hash` still select the trusted
target to fetch. Pass the same base ID to each `history` command.

An [overlay](era1.md#continue-with-a-read-only-state-source) also requires
`--state-source DIR` on every `sync --mainnet` and `history` invocation.
Point `--db` to the overlay's `chain.sqlite` and `--state-source` to a
stopped full archive or an unextended portable checkpoint at the pinned
height. An overlay can use a fresh peer cache.
The client checks the source tip and the local pin before requesting blocks.

## Run a bounded import

Build the [RLPx transport](peers.md#full-execution) and use the same genesis
JSON for every import. The example uses a new directory. For an existing
archive, substitute its paths and check its tip with `history --status` first.
Stop any writer or archive server using the database. Give `peers.txt` one
TCP enode or ENR per line for providers retaining the requested headers and
bodies. Historical availability varies, especially for proof-of-work blocks.

```sh
mkdir -p .cache/mainnet/db
python3 tools/era1.py --genesis .cache/mainnet/genesis.json
build/eth-cpp sync --mainnet --genesis .cache/mainnet/genesis.json \
    --db .cache/mainnet/db/chain.sqlite --cache .cache/mainnet/blocks \
    --transport build/eth-rlpx --peers peers.txt --jobs 3 --progress \
    --height 275 --hash 0x3b30a4cb7d9174cfa9bff840201c7c4f486edeff3774f0a5fcc0d124d934a4f5
build/eth-cpp history --status --genesis .cache/mainnet/genesis.json --data .cache/mainnet/db
```

The example hash is from the [pinned Nethermind Era1 samples](https://github.com/NethermindEth/nethermind/tree/c53abeaf17c18e16d3fcb19d8d1a3ebc3d5fa878/src/Nethermind/Nethermind.Era1.Test/testdata/mainnet).
A target must equal the current tip or extend it by at most 1,024 blocks
by default. Set `--max-blocks N` to choose a different positive limit
on the extension from the stored head. For example, a new archive can
use `--height 8191 --max-blocks 8191` with the independently checked hash
`0xa6860fefa339c963e1bb622526cc8dd4344eedd2a9b969e74de5cccc445fbed4`.
Older ranges may also be available as [Era1 and ERE files](era1.md).
A repeated tip is idempotent. The command
rejects `--safe` and `--finalized`. It does not implement an ongoing Engine
fork choice, beacon finality verification or a Snap pivot.

## Verification and restart

The [downloader](../src/sync.cpp) advertises a one-block range. Before
dialing, it checks the tip's body and receipt roots and shares an immutable
copy with the workers. They can serve this block while their own requests
are in flight. A fresh checkpoint retains these rows for the anchor even
though its public receipt index starts at the next height. Dedicated
sessions also answer header probes by hash or number using genesis and up
to 512 recent canonical headers (2 MiB). The downloader checks parent links
before sharing this window. A query stops at the first unavailable header
in its requested sequence. For ETH/71–72 and Snap/2 block access list
requests, a dedicated session can return the advertised block's verified
list. It distinguishes a committed empty list from an unavailable list
and preserves the position of each missing hash. The downloader checks
network ID, genesis and [EIP-2124](https://eips.ethereum.org/EIPS/eip-2124)
compatibility. Archive sessions can negotiate ETH/69 through 72 at any
height. They do not relay pending blob transactions. The client follows
parent hashes back to the exact existing tip before importing any children.
It downloads bodies by hash and checks each cached header against that path.
The [history importer](../src/history.cpp) checks the fork schedule, difficulty,
Ethash seals, ommer ancestry, terminal total difficulty and execution roots
as applicable. A new database may contain genesis after a failed attempt.

A peer missing the target header may still have a parent. After the
reverse walk advances by hash, the importer can try each peer that
returned an empty header list once more at an older origin. It tries
unvisited peers first. It then considers all eligible peers together.
Peers that missed a header above their advertised tip get priority,
starting with the highest such tip. This saves a shorter archive's one
retry for an older parent. A peer that missed a header at or below its
tip may still have older headers. Each new connection must pass the same
Status checks. A second empty reply still leaves the peer eligible to
supply bodies.

The advertised history floor applies to bodies and receipts. Headers
can be available below it. When a provider advertises partial history, the
importer requests the intersection of each provider's advertised range
with the missing interval. Each body request uses the anchored header
hashes. An update can narrow the next request or announce older history
or a newer tip. The importer can replan once per provider per window
on the same connection, including after a successful batch. Neither a
peer's status nor an update can change the target.

The last secondary archive may have advanced since its status message.
If the entire missing interval is above its unchanged tip and ends at
most 64 blocks beyond it, the importer asks for the final missing header
by hash on the same connection. It requests the extra bodies only after
the returned header matches the anchored header byte for byte. A range
update takes precedence. Each body still has to match its header.

Use `--connections 1` for serial handoff between providers. With more
slots the importer can keep the header connection open while fetching
older bodies. If parallel downloads leave gaps, the importer retries
serially after all workers finish.

If a connected archive provider loses its TCP connection during a
request, the [RLPx helper](../tools/geth/rlpx/main.go) reports the loss
to the importer. The importer allows one reconnect per configured
endpoint across all workers and windows of that command. It authenticates
the peer again, checks the chain and fork ID and uses the newly announced
range. Previously validated bodies remain in the cache. An explicit
[Disconnect](https://github.com/ethereum/devp2p/blob/42ceb27d730e562009d3a18dd0737e334623f356/transport/rlpx.md#disconnect-0x01),
a timeout or malformed data does not trigger this reconnect. Rebuild
the helper with the client to enable the notification.

[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/eth/handlers.go#L229-L251)
ends a reply at the first unavailable hash. The range planner can try
the next height after an empty reply, even with a single provider.
[Ethrex](https://github.com/lambdaClass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p/rlpx/eth/blocks.rs#L394-L449)
and [Besu](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/eth/src/main/java/org/hyperledger/besu/ethereum/eth/manager/EthServer.java#L234-L258)
can instead skip missing hashes and continue in request order.

The planner handles one such interruption per provider per window.
For a reply with gaps, it keeps the verified prefix and walks the
remaining requested headers once, matching transaction, ommer and
withdrawal commitments. Every body must pass the full block decoding
and commitment checks for its selected header. The importer caches the
remaining bodies only after the entire suffix validates in order.
If the same body could also fill an intervening gap, the planner asks
for that hash alone. A second ambiguity ends the attempt. Other
providers can supply any unresolved heights.

If a gap remains, the affected window stops before import.
Even a single provider can leave a verified suffix in the cache when
it lacks earlier bodies. Keep the cache and retry the same anchor with
a provider that covers the gap. An untrusted or unavailable peer cannot
authorize skipping a height.

For a longer extension, the downloader still checks every parent link
back to the local tip before it imports any child. It keeps up to 1,024
headers in the active window and writes newer windows in RLP to a
temporary file during the reverse walk. Each saved window has an offset,
length and tip hash in memory. The forward pass checks each restored
window against its parent and tip hash before fetching its bodies.
Allow temporary space for the encoded headers of the extension plus
space for the block cache and growing database. An interrupted command
must walk the remaining headers again. It can reuse cached blocks.

On success, standard output contains one JSON history summary. Add
`--progress` to get a JSON line on standard error after each durable
commit, as with [file imports](era1.md#resume-from-a-checked-mainnet-head).
Select lines beginning with `{` to separate these reports from peer and
download diagnostics. Each line has `committed: true` and the same fields
as the summary. Counts accumulate across body windows and reset when you
restart the command. Rechecking an existing tip or rolling back a failed
group emits no checkpoint. If writing a checkpoint fails, the command
exits with an error. Check the durable tip with `history --status` before
resuming because the commit precedes the report.

Set `--min-free-gib N` to [check available database space](era1.md#resume-from-a-checked-mainnet-head)
before opening the archive and before each new group of writes. Zero
disables this check and is the default. Budget separately for downloaded
bodies and temporary headers, especially on other volumes.

Use `--cache-mib N` to set the SQLite writer's page cache target for
this run, between 1 and 16,384 MiB. The default is 64 MiB. The
[`history` importer](era1.md#resume-from-a-checked-mainnet-head) accepts
the same option. The on-disk peer files in `--cache DIR` are separate.

`--commit-interval` selects 1–256 blocks per durable group, default 32.
Large groups also stop after reaching 32 MiB of encoded input. A failed
group rolls back. Earlier verified groups remain committed. Rerun with
the same anchor to resume. The client writes `0x<block-hash>.rlp` files.
When a raw file is absent, the reader also accepts a sibling named
`0x<block-hash>.rlp.gz`. Each compressed file must contain exactly one
gzip member with a valid checksum and no trailing bytes. Both the stored
file and the decoded block must fit in 8 MiB. Compress only closed cache
files while the importer is stopped. Verify each decompressed block against
its original before retiring the raw copy. The client still checks the
block against the anchored header and executes it as usual.

Omit both `--transport` and `--peers`
to replay entirely from that cache. A damaged entry stops offline replay
and leaves the file intact.

### Repairing a damaged cache

Retry the original command with `--transport` and `--peers`. Keep the
same trusted target and give this process exclusive use of the cache.
A malformed or mismatched cached header prompts a new request for that
exact hash. A damaged body prompts a single-hash body request. The client
checks the transaction root, ommers and, where applicable, withdrawals
against the anchored header. It can try another configured peer if the
reply is missing or invalid. Filesystem read errors still stop the import.

An existing file is replaced only after its group passes execution,
consensus checks and the database commit. Missing peers, failed validation
and rolled-back groups leave the corresponding originals intact. Repairs
use an exclusive `.rlp.repair` file and an atomic rename per block.
For a damaged gzip entry, a successful repair publishes the raw `.rlp`
file and leaves the original compressed file in place. The raw file
takes precedence on later reads, even if it too becomes damaged.
If a replacement cannot be published, the error identifies the already
committed height. Check `history --status` and resume from that tip. The
command skips older cache entries, so the unrepaired file may still need
attention before replaying the cache into another archive. Never delete
archive database rows.

## Offline regression

At `214b6d1`, [Geth loopback CI](https://github.com/alt-research/eth-cpp/actions/runs/53238926003)
passed all 24 header orders across 151 sessions and the 2,323-block cache
repair test. A separate [offline replay](gzip-block-replay-214b6d1.json)
used only gzip files from previously captured peers. Native and LEVM
matched the original import and reopened audit rows for 64 Orbit devnet 2
blocks (654 transactions). Native also matched 24 Hegotá devnet 1 blocks
(2,442 transactions). Gzip level 2 reduced the block payloads from 414,535
to 181,694 bytes on Orbit and 1,508,993 to 587,370 bytes on Hegotá.
These sizes exclude database and filesystem overhead.

With the [pinned Geth and Nethermind checkouts](../references.lock) and
the Go module cache populated, run from the repository root.

```sh
python3 tests/mainnet_peer.py build/eth-cpp
```

The test exports blocks 1–275 and starts a [Geth loopback peer](../tools/geth/mainnet_peer/main.go)
with discovery and outbound dialing disabled. It covers ETH/69 and ETH/71,
including a synthetic later BPO2 announcement, incompatible status fields,
mismatched anchors, a bad ommer commitment and an invalid Ethash seal.
It compares every archive key and value to file import after restart and
cache-only replay. This early Frontier sample has 68 ommers and no user
transactions. A second test requests 2,323 blocks from one anchor, rejects
an invalid final seal after restoring two windows, resumes from block 2,304
and compares the complete database with a direct import and cache replay.
It checks all 19 reports against file import and verifies a repeated tip
emits none. A separate SQLite failure during publication checks that no
checkpoint escapes a rolled-back group. The test also checks recovery from
corrupt bodies, truncated RLP and mismatched headers in both restored
windows, rejection of a bad provider, and restart after blocked cache
publication.

For every ordering of four Geth stores with disjoint header ranges, run

```sh
python3 tests/mainnet_peer.py build/eth-cpp --all-header-orders
```

The test alternates one and two connection slots across the 24 orders.
It checks that each provider gets at most two header sessions and no
repeated header origin. It also compares the body requests and every
database row with the expected ranges and file import. Both macOS
builds at `bf2ee76` passed all 24 orders with 223 header requests in
151 sessions per build. The sparse stores simulate missing history
on loopback. These counts measure protocol traffic.

The ETH/71 regression records requested and returned heights from
loopback providers. It covers disjoint ranges, a range rewind during a
short reply, a malformed fallback and a single missing block. Three
providers also serve the 2,323-block import across window boundaries
and repair separate damaged cache entries. The test compares every
database row and committed checkpoint with file import.

The reconnect tests interrupt two providers after 17 bodies each.
Both ranges recover at the first missing body. Controls cover a lost
connection between replies, a changed range, an interrupted header
request, a changed fork, an explicit Disconnect and a second drop.

Another fixture uses Geth's `ServiceGetBlockBodiesQuery` against an
in-memory database missing one body inside its advertised interval.
A second provider holds only that body. Tests cover serial and parallel
downloads, a 64-block window, rejection of an incorrect replacement
and restart using both checked sides of the gap.

Synthetic peers also omit three bodies in one ETH/71 reply and test
the single-hash retry among identical empty bodies. Reordered,
duplicated and malformed suffixes, a wrong transaction root and
premature withdrawals leave only the checked prefix and any independently
retrieved replacements in the cache. A retry completes from that point.

Public network availability and execution through the Merge and current
head remain unverified.

### Peer import from an existing archive

The loopback fixture can serve an interval that begins after genesis.
With `-head N -from-head`, its RLP input must start with the existing
block N, followed by its descendants. The peer uses absolute heights for
the ETH handshake and the fork ID. The requesting client must already
hold the local archive through N and must independently trust the target
hash. The fixture is limited to 3,072 descendants and 16 MiB of input.

The [recorded ETH/71 comparison](mainnet-peer-2048.json) used two
copies of a stopped archive through block 1,442,559. The native build
fetched the next 2,048 mainnet blocks from a local Geth test peer over
one RLPx session. The LEVM build imported the same interval from a
file. Both paths use the C++ historical execution and storage code.
The interval included 12,081 transactions, 146 ommers and 2,194 Ethash
seals. All eight 256-block commit reports from the file importer matched
the source and the two resulting databases.

The comparison matched 84,990,936 original non-label rows and all 125,410
new rows byte for byte. Of the three chain labels, only `latest` changed.
The two databases ended at block 1,444,607 with 85,116,349 rows each.
The archived binaries included the changes committed as `6f9a605` and
reported their build parent `d214f932`. A follow-up using `2171f97` and
the general `-from-head` fixture matched the import summary, audit and
ordered digest of the downloaded blocks.
