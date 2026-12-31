#include "peer.hpp"
#include "cells.hpp"
#include "discovery.hpp"
#include <algorithm>
#include <arpa/inet.h>
#include <atomic>
#include <openssl/rand.h>
#include <thread>
#include <test/state/transaction.hpp>
#include <unordered_set>

namespace eth {
namespace {
using namespace std::chrono_literals;
using wire::Clock;
constexpr size_t soft_limit = 2 << 20;
constexpr size_t max_tx = 4 << 20;
constexpr size_t max_offers = 4096;

uint8_t type(View raw) {
    require(!raw.empty(), "empty network transaction");
    return raw.front() >= 0xc0 ? 0 : raw.front();
}

bool take_first_is_list(View raw) {
    auto body = single_list(raw.substr(1));
    return take(body).is_list;
}

// A shared ETH/72 mask can cover a mixture of transaction types. Only
// the wrapper itself distinguishes an elided frame from a full sidecar.
bool elided_frame(View raw) {
    auto fields = single_list(raw.substr(1));
    if (!take(fields).is_list)
        return false;
    take(fields); // version checked with the sidecar
    return sublist(fields).empty();
}

// Hash the signed payload with its type and proofs. An EIP-7594 sidecar
// is transport data and does not participate in the request key.
Hash network_id(View raw) {
    if (raw.front() == 3 || raw.front() == 6) {
        auto envelope = single_list(raw.substr(1));
        auto body = take(envelope);
        if (body.is_list) {
            bytes signed_tx(1, raw.front());
            signed_tx.append(body.raw);
            return digest(signed_tx);
        }
    }
    return digest(raw);
}

bytes list_prefix(size_t size) {
    return rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(size);
}

// ETH/72 peers can compute their announcement from stored blob metadata.
// Accept only the exact alternate sizes for an elided v1 envelope.
bool alternate_blob_size(View raw, uint64_t announced) {
    auto fields = single_list(raw.substr(1));
    const auto size = fields.size();
    const auto body = take(fields);
    const auto sidecar = fields.size();
    uint64_t version;
    if (!body.is_list || !rlp::decode(fields, version) || version != 1 || !sublist(fields).empty())
        return false;
    // Each commitment is 48 bytes with a one-byte RLP prefix. CellDownload
    // verifies these against the signed blob hashes before requesting cells.
    const auto commitments = sublist(fields);
    if (commitments.empty() || commitments.size() % 49)
        return false;
    // Geth's BlobTxForPool.txSizeWithoutBlob counts the outer list prefix
    // using only the sidecar fields. The signed body can widen that prefix.
    if (raw.front() == 3 &&
        1 + body.raw.size() + list_prefix(sidecar).size() + sidecar == announced)
        return true;
    // Ethrex may announce a full bundle before eliding the blob list.
    const auto blobs = commitments.size() / 49 * (131072 + 4);
    const auto payload = size - 1 + list_prefix(blobs).size() + blobs;
    return 1 + list_prefix(payload).size() + payload == announced;
}

// EIP-7642 transfers an explicit type and omits the bloom. Append directly
// from the stored RLP, so a multi-MiB log is copied only once per receipt.
// ETH/70+ may split a block only between complete receipts.
bool append_receipts(bytes &out, View raw, uint64_t first, bool split, bool &incomplete) {
    const auto start = out.size();
    // Reserve the outer packet, response ID, flag and both list headers.
    // The final response can exceed the soft limit by one block.
    const auto room = wire::max_message - 40 - start;
    // A continuation may need only a few KiB from a multi-MiB block.
    // Size the reservation after skipping the receipts already served.
    auto rows = single_list(raw);
    while (first && !rows.empty()) {
        take(rows);
        --first;
    }
    const auto hint = std::min(rows.size(), room);
    if (hint > soft_limit)
        out.reserve(start + hint + 40);
    out += list_prefix(hint);
    const auto payload = out.size();
    while (!rows.empty()) {
        auto item = take(rows);
        require(item.is_list || !item.payload.empty(), "empty receipt");
        const uint64_t kind = item.is_list ? 0 : item.payload.front();
        auto fields = item.is_list ? item.payload : single_list(item.payload.substr(1));
        View head;
        if (kind != 6) {
            auto original = fields;
            take(fields); // Status or pre-Byzantium state root.
            take(fields); // Cumulative gas.
            head = original.substr(0, original.size() - fields.size());
            require(take(fields).payload.size() == 256, "receipt bloom");
        }
        // Frame receipts already contain [cumulativeGas, payer, results].
        const auto tag = rlp::encode(kind);
        const auto size = tag.size() + head.size() + fields.size();
        auto prefix = list_prefix(size);
        if (prefix.size() + size > room - (out.size() - payload)) {
            if (!split || out.size() == payload) {
                out.resize(start);
                return false;
            }
            incomplete = true;
            break;
        }
        out += prefix;
        out += tag;
        if (!head.empty())
            out.append(head);
        out.append(fields);
    }
    out.replace(start, payload - start, list_prefix(out.size() - payload));
    return true;
}

struct Announcement {
    uint8_t kind;
    uint64_t size;
    Hash id;
    wire::Custody cells;

    bool may_need_cells() const {
        // A frame with even one blob carries 128 proofs and a commitment.
        // Keep small plain frames on the ordinary batched request path.
        return kind == 3 || (kind == 6 && size >= 129 * 48 && cells.count());
    }
};
constexpr size_t max_inbound = 25;
struct InboundSlot {
    unsigned &count;
    std::mutex &lock;
    bool reserved = false;
    ~InboundSlot() {
        if (reserved) {
            std::lock_guard guard(lock);
            --count;
        }
    }
};
struct SessionCount {
    unsigned &count;
    std::mutex &lock;
    std::unordered_set<Hash> &fetching;
    wire::Sessions &sessions;
    std::string name;
    std::shared_ptr<wire::Queries> queries = std::make_shared<wire::Queries>();
    std::deque<Announcement> requested;
    SessionCount(unsigned &n, std::mutex &m, std::unordered_set<Hash> &fetching,
                 wire::Sessions &sessions, std::string name, const wire::Peer &peer, bool inbound)
        : count(n), lock(m), fetching(fetching), sessions(sessions), name(std::move(name)) {
        std::lock_guard guard(lock);
        if (peer.remote) {
            for (const auto &[_, channel] : sessions)
                if (auto other = channel.lock(); other && other->remote == peer.remote)
                    throw Invalid("duplicate RLPx session");
            queries->remote = peer.remote;
            auto caps = Json::array({"eth/" + std::to_string(peer.version)});
            if (peer.snapshot)
                caps.push_back("snap/" + std::to_string(peer.snapshot));
            queries->info = {{"id", hex_data(*peer.remote).substr(2)},
                             {"name", peer.client_name}, {"caps", caps},
                             {"network", {{"inbound", inbound}}},
                             {"protocols", {{"eth", {{"version", peer.version}}}}}};
        }
        queries->range = peer.range;
        sessions[this->name] = queries;
        ++count;
    }
    void release() {
        std::lock_guard guard(lock);
        for (const auto &a : requested)
            fetching.erase(a.id);
        requested.clear();
    }
    ~SessionCount() {
        queries->close();
        release();
        std::lock_guard guard(lock);
        auto it = sessions.find(name);
        if (it != sessions.end() && it->second.lock() == queries)
            sessions.erase(it);
        --count;
    }
};
} // namespace

bytes wire::SyncBlock::headers(View origin, uint64_t count, uint64_t skip, bool reverse) const {
    const auto tip = uint64_t(header.number);
    uint64_t n = 0;
    if (origin.size() == 33) {
        Hash hash;
        require(rlp::decode(origin, hash) && origin.empty(), "bad header hash during sync");
        if (hash != genesis.first) {
            auto it = std::find_if(recent.begin(), recent.end(),
                                   [&](const auto &row) { return row.first == hash; });
            if (it == recent.end())
                return {};
            n = tip - size_t(it - recent.begin());
        }
    } else
        require(rlp::decode(origin, n) && origin.empty(), "bad header origin during sync");
    bytes out;
    for (auto left = std::min<uint64_t>(count, 1024); left && n <= tip; --left) {
        if (n && tip - n >= recent.size())
            break;
        out += n ? recent[tip - n].second : genesis.second;
        // Check the distance before adding one to an arbitrary skip.
        if (out.size() >= soft_limit || skip >= (reverse ? n : tip - n))
            break;
        n = reverse ? n - skip - 1 : n + skip + 1;
    }
    return out;
}

bytes wire::serve_sync_block(uint8_t code, unsigned version, uint64_t id, View fields,
                             const Header &advertised, const SyncBlock *block) {
    const bool split = code == 15 && version >= 70;
    bool incomplete = false;
    uint64_t first = 0;
    if (split)
        require(rlp::decode(fields, first), "bad receipt index");
    auto hashes = single_list(fields);
    bytes out;
    for (unsigned i = 0; i < 128 && !hashes.empty() && out.size() < soft_limit; ++i) {
        Hash hash;
        require(rlp::decode(hashes, hash), "bad request hash");
        if (hash != advertised.hash || (!block && advertised.number))
            break;
        if (code == 5) {
            if (block) {
                if (block->body.size() > max_message - 32 - out.size())
                    break;
                out += block->body;
            } else {
                Block genesis;
                genesis.h = advertised;
                out += genesis.encode_body();
            }
        } else if (block) {
            if (!append_receipts(out, block->receipts, first, split, incomplete) || incomplete)
                break;
            first = 0;
        } else
            out += uint8_t{0xc0};
    }
    auto reply = rlp::encode(id);
    if (split)
        reply += rlp::encode(uint64_t(incomplete));
    return list(reply + list(out));
}

// Both ETH/71 and SNAP/2 require positional BALs, including unknown hashes.
static bytes encode_access_lists(View hashes, uint64_t limit, auto lookup) {
    bytes out;
    limit = std::min<uint64_t>(limit, soft_limit);
    for (size_t i = 0; i < 1024 && !hashes.empty(); ++i) {
        Hash hash;
        require(rlp::decode(hashes, hash), "bad BAL hash");
        auto bal = lookup(hash);
        if (!bal)
            out += uint8_t{0x80};
        else {
            if (bal->size() > wire::max_message - 32 - out.size())
                break;
            out += *bal;
        }
        if (out.size() >= limit)
            break;
    }
    return list(out);
}

bytes Node::serve_access_lists(View hashes, uint64_t limit) {
    return encode_access_lists(hashes, limit, [&](const Hash &id) { return db.peer_access_list(id); });
}

bytes wire::sync_access_lists(View hashes, uint64_t limit, const Header &advertised,
                              const SyncBlock *block) {
    const bytes empty_list{0xc0};
    return encode_access_lists(hashes, limit, [&](const Hash &id) -> std::optional<View> {
        if (id != advertised.hash || advertised.rev < Revision::AMSTERDAM)
            return std::nullopt;
        if (advertised.bal == EmptyListHash)
            return View{empty_list};
        if (block && block->access_list)
            return View{*block->access_list};
        return std::nullopt;
    });
}

// Called with the node lock held. Never block the RPC server on socket I/O.
bytes Node::serve_query(uint8_t code, View data, unsigned version, bytes &prefix) {
    auto fields = single_list(data);
    uint64_t id;
    require(rlp::decode(fields, id), "missing request ID");
    if (code == 20 && version >= 72)
        return wire::answer_cells(id, fields, pool, soft_limit);
    uint64_t first = 0;
    bool split = code == 15 && version >= 70, incomplete = false;
    if (split)
        require(rlp::decode(fields, first), "bad receipt index");
    auto args = single_list(fields);
    if (code == 18)
        return list(rlp::encode(id) + serve_access_lists(args, soft_limit));
    bytes out;
    if (code == 15) {
        // Consume each stored RLP directly while SQLite owns it. The output
        // owns all bytes before releasing the node lock for socket writes.
        const std::function<bool(View)> append = [&](View raw) {
            return append_receipts(out, raw, first, split, incomplete);
        };
        const auto serve = [&](const Hash &hash) {
            if (first) {
                if (auto tail = db.receipt_suffix(hash, first))
                    return append_receipts(out, *tail, 0, split, incomplete);
            }
            return db.visit_receipts(hash, append);
        };
        for (size_t i = 0; i < 128 && !args.empty() && out.size() < soft_limit; ++i) {
            Hash hash;
            require(rlp::decode(args, hash), "bad request hash");
            if (!db.receipts_available(hash) || !serve(hash) || incomplete)
                break;
            first = 0;
        }
    } else if (code == 3) {
        auto origin = take(args);
        uint64_t limit, skip, reverse;
        require(rlp::decode_multi(args, limit, skip, reverse) && args.empty() && reverse <= 1,
                "bad GetBlockHeaders");
        auto start = [&]() -> Hash {
            if (!origin.is_list && origin.payload.size() == 32)
                return fixed<Hash>(origin.payload);
            uint64_t n;
            auto v = origin.raw;
            require(rlp::decode(v, n) && v.empty(), "bad header origin");
            return n <= INT64_MAX ? db.canonical(n) : Hash{};
        }();
        out = db.peer_headers(start, limit, skip, reverse, soft_limit);
    } else {
        // As in Geth, count pooled hash lookups separately from the
        // response byte limit. A long run of misses may precede a hit.
        const size_t cap = code == 9 ? max_offers : 128;
        std::unordered_map<Hash, const PoolTx *> pending;
        if (code == 9) {
            pending.reserve(pool.size());
            for (auto &tx : pool)
                pending.emplace(tx.network_id(), &tx);
        }
        for (size_t i = 0; i < cap && !args.empty() && out.size() < soft_limit; ++i) {
            Hash hash;
            require(rlp::decode(args, hash), "bad request hash");
            const auto room = wire::max_message - 32 - out.size();
            if (code == 9) {
                auto it = pending.find(hash);
                if (it == pending.end())
                    continue;
                bytes scratch;
                auto data = wire::pooled_envelope(*it->second, version, scratch);
                if (data.empty())
                    continue;
                auto item = data.front() >= 0xc0 ? bytes{data} : rlp::encode(bytes{data});
                if (item.size() > room)
                    break;
                out += item;
            } else {
                // A body has no hash or position on the wire. Preserve the
                // contiguous prefix for peers matching replies to headers.
                if (!db.append_peer_body(hash, out, room))
                    break;
            }
        }
    }
    prefix = rlp::encode(id);
    if (split)
        prefix += rlp::encode(uint64_t(incomplete));
    prefix += list_prefix(out.size());
    prefix.insert(0, list_prefix(prefix.size() + out.size()));
    return out;
}

void Node::peer_session(const std::string &binary, const std::string &url, std::mutex &lock,
                        std::stop_token stop, int accepted, View key) {
    std::unique_lock guard(lock);
    auto genesis = db.header(db.canonical(0));
    auto tip = db.header(db.tag("latest"));
    auto announced_reorgs = reorgs;
    // The advertised full block range must include receipts as well as bodies.
    auto first_block = [&]() -> uint64_t {
        auto floor = std::max(db.block_floor, db.receipt_floor);
        return uint64_t(std::min(floor, tip.number));
    };
    auto earliest = first_block();
    if (!cell_cache)
        cell_cache = std::make_shared<wire::CellCache>();
    auto cache = cell_cache;
    bool local = !enr.empty() && !key.empty();
    const auto max_snapshot = accepted < 0 ? snap_version : 2u;
    PeerForks forks;
    db.configuration(&forks);
    guard.unlock();
    InboundSlot slot{inbound_count, lock};
    auto allow = [&](View identity) {
        std::lock_guard read(lock);
        if (named_peers.contains(digest(identity)))
            return true;
        if (inbound_count >= max_inbound)
            return false;
        ++inbound_count;
        slot.reserved = true;
        return true;
    };
    wire::Peer peer(binary, url, genesis, db.chain.id, &tip, accepted, key, forks, max_snapshot, stop,
                    allow, earliest, local);
    SessionCount active(connected, lock, tx_fetching, active_sessions,
                        accepted < 0 ? url : "inbound:" + std::to_string(accepted), peer, accepted >= 0);
    auto &stream = peer.transport;
    // The session owns the descriptor. Sync callers can outlive the
    // session, so only this scoped callback may touch its transport.
    std::stop_callback retire(active.queries->retired.get_token(), wire::Peer::Interrupt{stream});
    struct Seen {
        uint8_t kind;
        bool omitted = false;
    };
    std::unordered_map<Hash, Seen> known;
    std::deque<Announcement> offers;
    bool cell_proofs = tip.rev >= Revision::OSAKA;
    bool requested_cell_proofs = cell_proofs;
    auto update_proof_format = [&](const Header &latest) {
        const bool current = latest.rev >= Revision::OSAKA;
        if (current != cell_proofs) {
            // ETH/69–71 carry either format. An identical transaction hash
            // may now refer to a new wrapper with a different announced size.
            std::erase_if(known, [](const auto &item) { return item.second.kind == 3; });
            std::erase_if(offers, [](const auto &item) { return item.kind == 3; });
            cell_proofs = current;
        }
    };
    std::optional<uint64_t> announced_generation;
    auto &requested = active.requested;
    // An omission releases the download but the peer still knows the hash.
    // Suppress echoes until the peer explicitly offers it again.
    auto omitted = [&](const Announcement &a) {
        if (auto it = known.find(a.id); it != known.end() && it->second.kind == a.kind)
            it->second.omitted = true;
    };
    auto retry_tail = [&](size_t index) {
        // Gaps through the final returned hash are unavailable here. Only
        // a nonempty answer can have stopped early at the provider's limit.
        if (!index) {
            for (const auto &a : requested)
                omitted(a);
            return;
        }
        if (index == requested.size())
            return;
        auto first = requested.begin() + index;
        if (std::any_of(first, requested.end(), [](const auto &a) { return a.kind == 3; })) {
            std::lock_guard read(lock);
            update_proof_format(db.header(db.tag("latest")));
        }
        // Keep the original order through the normal claim and pool checks.
        // ETH/69–71 blob sizes may have changed across Osaka.
        for (auto i = requested.size(); i > index; --i) {
            const auto &a = requested[i - 1];
            if (a.kind != 3 || requested_cell_proofs == cell_proofs)
                offers.push_front(a);
        }
    };
    std::optional<wire::CellDownload> cells;
    std::optional<wire::Queries::Call> sync;
    uint64_t tx_request = 0, sync_request = 0;
    auto next = Clock::now(), range = next + 2min, deadline = Clock::time_point::max();
    auto window = next;
    constexpr unsigned max_packets = 128;
    constexpr size_t max_received = 32 << 20;
    unsigned packets = 0, snapshots = 0;
    size_t received = 0, served = 0;
    while (!stop.stop_requested()) {
        auto now = Clock::now();
        require(now < deadline, "pooled transaction timeout");
        require(known.size() <= 65536, "peer transaction history limit");
        // A fast reply to our own request still counts toward this
        // session's receive limits. Leave room for a full packet before
        // requesting another batch. Keep handling gossip while waiting.
        const bool room = now - window > 1s ||
                          (packets < max_packets && received <= max_received - wire::max_message);
        if (!sync && room && (sync = active.queries->pop())) {
            sync_request = ++peer.request;
            stream.send(sync->code, list(rlp::encode(sync_request) + sync->fields));
        }
        if (!offers.empty() && requested.empty()) {
            bytes query;
            {
                std::lock_guard read(lock);
                if (sync_target() != Hash{})
                    offers.clear();
                std::unordered_set<Hash> local;
                for (auto &tx : pool)
                    local.insert(tx.network_id());
                // Another peer may have this transaction in flight. Keep its
                // alternate offer until that claim is fulfilled or released.
                size_t total = 0;
                for (size_t n = offers.size(); n && requested.size() < 128 && total < soft_limit; --n) {
                    auto a = offers.front();
                    offers.pop_front();
                    if (tx_fetching.contains(a.id)) {
                        offers.push_back(a);
                        continue;
                    }
                    // The chain indexes a frame by its RPC transaction hash.
                    // A type-6 announcement only supplies the payload hash.
                    if (local.contains(a.id) || tx_invalid.contains(a.id) ||
                        (a.kind != 6 && db.transaction_block(a.id) != Hash{}))
                        continue;
                    // A single maximal blob transaction can fill a packet.
                    // Keep its envelope and cell request under one claim.
                    const bool elided = peer.version >= 72 && a.may_need_cells();
                    if (elided && !requested.empty()) {
                        offers.push_front(a);
                        break;
                    }
                    if (elided) {
                        a.cells = cache->missing(a.id, a.cells);
                        if (!a.cells.count()) {
                            known.erase(a.id);
                            continue;
                        }
                    }
                    requested.push_back(a);
                    tx_fetching.insert(a.id);
                    query += rlp::encode(a.id);
                    total += a.size;
                    if (elided)
                        break;
                }
            }
            if (!query.empty()) {
                // Keep an unresponsive provider from blocking a complementary
                // offer. The deadline spans the envelope and all cell replies.
                const bool blob = peer.version >= 72 && requested.front().may_need_cells();
                // Initialize KZG once, outside the node lock and before sending
                // the request. A cold setup can otherwise consume the entire
                // peer deadline before a second batch of cells is requested.
                if (blob)
                    wire::prepare_cell_verifier();
                deadline = Clock::now() + (blob ? 5s : wire::timeout);
                requested_cell_proofs = cell_proofs;
                tx_request = ++peer.request;
                stream.send(9, list(rlp::encode(tx_request) + list(query)));
            }
        }
        if (now >= next) {
            bytes types, sizes, ids, update;
            {
                std::unique_lock read(lock);
                if (now >= range) {
                    auto latest = db.header(db.tag("latest"));
                    if (latest.hash != tip.hash) {
                        tip = latest;
                        update = rlp::encode_tuple(first_block(), uint64_t(tip.number), tip.hash);
                    }
                    range = now + 2min;
                }
                // Withhold nonce gaps. A pool mutation or new head can make
                // a whole prefix executable. Idle peers need no state reads.
                // An empty pool may retain its generation across a reorg.
                if ((announced_generation != pool_generation || announced_reorgs != reorgs) &&
                    sync_target() == Hash{}) {
                    announced_generation = pool_generation;
                    announced_reorgs = reorgs;
                    auto latest = db.header(db.tag("latest"));
                    // Message offsets are fixed by Hello. A rewind behind
                    // Osaka requires renegotiation before relaying full blobs.
                    if (peer.version >= 72 && latest.rev < Revision::OSAKA) {
                        read.unlock();
                        stream.disconnect(0);
                        return;
                    }
                    update_proof_format(latest);
                    for (auto *tx : executable(latest)) {
                        auto kind = type(tx->raw);
                        const auto &id = tx->network_id();
                        if (!known.try_emplace(id, kind).second)
                            continue;
                        bytes scratch;
                        auto data = wire::pooled_envelope(*tx, peer.version, scratch);
                        if (data.empty()) {
                            known.erase(id);
                            continue;
                        }
                        types.push_back(kind);
                        sizes += rlp::encode(uint64_t(data.size()));
                        ids += rlp::encode(id);
                        if (types.size() >= 256) {
                            announced_generation.reset();
                            break;
                        }
                    }
                }
            }
            if (!update.empty())
                stream.send(17, std::move(update));
            if (!types.empty()) {
                auto fields = rlp::encode(types) + list(sizes) + list(ids);
                if (peer.version >= 72) {
                    wire::Custody custody;
                    if (types.find(uint8_t{3}) != bytes::npos)
                        custody.bits.fill(0xff);
                    fields += custody.encode();
                }
                stream.send(8, list(fields));
            }
            next = now + 250ms;
        }
        // A downloader can queue work between pop() and this wait. Wake
        // immediately for it, without letting a second queued request spin
        // the reader while the first reply is outstanding.
        if (!stream.ready(50, !sync && room ? active.queries->dispatch_fd() : -1))
            continue;
        auto [code, data] = stream.read_packet(std::min(deadline, Clock::now() + wire::timeout));
        if (now - window > 1s) {
            window = now;
            served = received = packets = snapshots = 0;
        }
        received += data.size();
        // A single snapshot page can trigger hundreds of short storage queries.
        bool within_rate = code >= wire::snap_base ? ++snapshots <= 2048 : ++packets <= max_packets;
        require(within_rate && received <= max_received, "peer packet rate");
        if (code == 3 || code == 5 || code == 9 || code == 15 || (code == 18 && peer.version >= 71) ||
            (code == 20 && peer.version >= 72) || (code >= wire::snap_base && peer.snapshot)) {
            bytes prefix, result;
            {
                std::lock_guard read(lock);
                result = code >= wire::snap_base
                             ? serve_snap(code - wire::snap_base, data, peer.snapshot)
                             : serve_query(code, data, peer.version, prefix);
            }
            served += prefix.size() + result.size();
            require(served <= 128 * 1024 * 1024, "peer response rate");
            stream.send(code + 1, std::move(result), prefix);
            continue;
        }
        auto fields = single_list(data);
        if (sync && code == sync->code + 1) {
            uint64_t id;
            require(rlp::decode(fields, id) && id == sync_request, "wrong sync response ID");
            sync->response.set_value(bytes{single_list(fields)});
            sync.reset();
        } else if (code == 17) {
            auto available = wire::BlockRange::decode(fields);
            std::lock_guard read(lock);
            active.queries->range = available;
        } else if (code == 8) {
            auto types = take(fields);
            auto sizes = sublist(fields), ids = sublist(fields);
            wire::Custody custody;
            if (peer.version >= 72) {
                // Ethrex also accepts/sends nil on non-blob announcements.
                bool regular = types.payload.find(uint8_t{3}) == View::npos;
                custody = wire::Custody::read(fields, regular);
            }
            require(!types.is_list && types.payload.size() <= max_offers && fields.empty(),
                    "bad transaction announcement");
            bool useful = peer.version < 72 || custody.count();
            // Incoming offers can precede this session's next periodic sweep.
            if (peer.version < 72 && types.payload.find(uint8_t{3}) != View::npos) {
                std::lock_guard read(lock);
                update_proof_format(db.header(db.tag("latest")));
            }
            for (auto kind : types.payload) {
                uint64_t size;
                Hash hash;
                require(rlp::decode(sizes, size) && rlp::decode(ids, hash),
                        "short transaction announcement");
                // Leave room for a size-limited reply's unserved tail.
                if (!size || size > max_tx || kind > 6 || (kind == 3 && !useful) ||
                    offers.size() + requested.size() >= max_offers)
                    continue;
                auto [entry, fresh] = known.try_emplace(hash, kind);
                if (!fresh && (!entry->second.omitted || entry->second.kind != kind))
                    continue;
                entry->second.omitted = false;
                offers.push_back({kind, size, hash, custody});
            }
            require(sizes.empty() && ids.empty(), "extra transaction announcements");
        } else if (code == 2 || code == 10) {
            if (code == 10) {
                uint64_t id;
                require(!cells && !requested.empty() && rlp::decode(fields, id) && id == tx_request,
                        "unsolicited pooled transactions");
                fields = single_list(fields);
            }
            size_t count = 0, index = 0;
            View previous;
            while (!fields.empty()) {
                auto tx = take(fields);
                auto raw = tx.is_list ? tx.raw : tx.payload;
                if (code == 2 && !raw.empty() && raw == previous)
                    continue;
                previous = raw;
                require(++count <= 1024, "oversized transaction list");
                auto kind = type(raw);
                require(tx.is_list == (kind == 0) && raw.size() <= max_tx, "bad wire envelope");
                if (code == 2)
                    require(kind != 3 && (kind != 6 || !take_first_is_list(raw)),
                            "blob broadcast without announcement");
                auto hash = network_id(raw);
                if (code == 10) {
                    // Missing transactions can be omitted, but replies must
                    // remain an ordered subset of the actual request.
                    while (index < requested.size() && requested[index].id != hash)
                        omitted(requested[index++]);
                    if (index >= requested.size() || requested[index].kind != kind ||
                        (requested[index].size != raw.size() &&
                         !(peer.version == 72 &&
                           (kind == 3 || (kind == 6 && requested[index].cells.count())) &&
                           alternate_blob_size(raw, requested[index].size)))) {
                        stream.disconnect(2);
                        throw Invalid("unannounced pooled transaction");
                    }
                    ++index;
                }
                known.try_emplace(hash, kind);
                std::lock_guard write(lock);
                if (sync_target() == Hash{} && !tx_invalid.contains(hash)) {
                    if (peer.version >= 72 && (kind == 3 || (kind == 6 && elided_frame(raw)))) {
                        require(code == 10 && requested.size() == 1 &&
                                    requested.front().may_need_cells(),
                                "unexpected elided sidecar");
                        cells.emplace(hash, raw, requested[index - 1].cells,
                                      db.header(db.tag("latest")), db.chain);
                        continue;
                    }
                    // Only cache gas limits below every fork's minimum.
                    // EIP-2780 permits a 12,000-gas self-transfer, even if
                    // this hash was first received before Amsterdam.
                    if (kind <= 4 && kind != 3) {
                        auto tx = decode_transaction(raw);
                        if (tx && tx->gas_limit < 12000) {
                            if (tx_invalid.size() >= 8192)
                                tx_invalid.clear();
                            tx_invalid.insert(hash);
                            continue;
                        }
                    }
                    try {
                        admit(bytes{raw}, Admission::Normal, PoolOrigin::Remote, &hash);
                    } catch (const RpcError &) {
                        // A different local nonce or base fee is normal.
                    }
                }
            }
            if (code == 10) {
                if (cells)
                    stream.send(20, cells->query(++peer.request));
                else {
                    retry_tail(index);
                    active.release();
                    deadline = Clock::time_point::max();
                }
            }
        } else if (code == 21 && peer.version >= 72) {
            require(cells.has_value(), "unsolicited Cells response");
            bool more;
            auto full = cells->accept(fields, *cache, more);
            if (more) {
                stream.send(20, cells->query(++peer.request));
                continue;
            }
            if (full) {
                std::lock_guard write(lock);
                if (sync_target() == Hash{}) {
                    try {
                        admit(std::move(*full), Admission::Normal, PoolOrigin::Remote, &cells->id);
                        cache->erase(cells->id);
                    } catch (const RpcError &) {
                        // A valid sidecar may have become stale or underpriced.
                    }
                }
            } else
                known.erase(cells->id);
            cells.reset();
            active.release();
            deadline = Clock::time_point::max();
        } else
            throw Invalid("unexpected eth message");
    }
}

void Node::run_peers(const std::string &binary, const std::vector<std::string> &urls, unsigned count,
                     std::mutex &lock, std::stop_token stop, View key) {
    count = std::min<unsigned>(count, urls.size());
    try {
        parallel_for(count, count, [&](size_t t) {
            auto i = t;
            while (!stop.stop_requested()) {
                try {
                    peer_session(binary, urls[i], lock, stop, -1, key);
                } catch (const std::exception &e) {
                    if (!stop.stop_requested())
                        std::cerr << "ETH session: " << e.what() << "\n";
                }
                i = i + count < urls.size() ? i + count : t;
                for (int wait = 0; wait < 20 && !stop.stop_requested(); ++wait)
                    std::this_thread::sleep_for(100ms);
            }
        });
    } catch (const std::exception &e) {
        std::cerr << "peer worker: " << e.what() << "\n";
    }
}
} // namespace eth

namespace eth {
struct PeerListener {
    int fd = -1;
    bytes secret = bytes(32, 0);
    std::vector<std::jthread> workers;
    std::function<void(Hash)> dial;
    std::condition_variable_any changed;
    std::shared_ptr<wire::Discovery> discovery;
    std::unique_ptr<wire::Transport> hive_discovery;
    ~PeerListener() {
        for (auto &worker : workers)
            worker.request_stop();
        workers.clear();
        if (fd >= 0)
            close(fd);
        OPENSSL_cleanse(secret.data(), secret.size());
    }
};
// Keep peer management local. A remote hostname, path, alternate loopback
// spelling, or extra URL parameter must never become a transport argument.
bool Node::add_peer(const std::string &name, std::optional<uint64_t> discovered) {
    auto network = listener.lock();
    if (!network)
        throw RpcError(-32000, "peer listener is disabled");
    auto url = name;
    auto sequence = discovered;
    if (network->discovery && !discovered)
        std::tie(url, sequence) = network->discovery->resolve(name);
    constexpr std::string_view local = "@127.0.0.1:";
    constexpr size_t at = 8 + 128;
    constexpr size_t port = at + local.size();
    require(url.starts_with("enode://") && url.size() > port && url.size() <= port + 5 &&
                url.compare(at, local.size(), local) == 0, "expected loopback TCP enode");
    auto key = unhex(url.substr(8, 128));
    require(key.size() == 64 && key != unhex(enode.substr(8, 128)), "invalid peer public key");
    unsigned number;
    auto end = url.data() + url.size();
    auto [pos, err] = std::from_chars(url.data() + port, end, number);
    require(err == std::errc() && pos == end && number > 0 && number <= 65535,
            "invalid peer port");
    auto id = digest(key);
    auto existing = named_peers.find(id);
    if (existing != named_peers.end()) {
        auto &prior = existing->second;
        // A learned neighbor cannot move an operator-configured destination.
        if (discovered && prior.persistent)
            return false;
        if (prior.sequence && (!sequence || *sequence <= *prior.sequence)) {
            if (prior.url != url)
                return false;
            sequence = prior.sequence;
        }
        if (network->discovery && !discovered &&
            (!prior.persistent || prior.url != url || prior.sequence != sequence))
            network->discovery->remember(url, name);
        auto moved = prior.url != url;
        prior = {std::move(url), sequence, !discovered};
        if (moved)
            network->changed.notify_all();
        return true;
    }
    if (discovered) {
        if (named_peers.size() >= 8)
            return false;
        for (const auto &[_, channel] : active_sessions)
            if (auto peer = channel.lock(); peer && peer->remote == id)
                return true;
    }
    if (named_peers.size() >= 8)
        throw RpcError(-32000, "named peer limit");
    if (network->discovery && !discovered)
        network->discovery->remember(url, name);
    named_peers.emplace(id, NamedPeer{std::move(url), sequence, !discovered});
    try {
        network->dial(id);
    } catch (...) {
        named_peers.erase(id);
        throw;
    }
    return true;
}

std::shared_ptr<PeerListener> Node::listen_peers(const std::string &binary, int port, unsigned count,
                                                 std::mutex &lock, View secret) {
    require(!binary.empty() && count > 0 && count <= 8, "invalid inbound peer settings");
    std::signal(SIGPIPE, SIG_IGN);
    auto network = std::make_shared<PeerListener>();
    listener = network;
    auto p = network.get();
    if (secret.empty())
        require(RAND_priv_bytes(p->secret.data(), 32) == 1, "could not initialize peer key");
    else {
        require(secret.size() == p->secret.size(), "invalid node key");
        std::copy(secret.begin(), secret.end(), p->secret.begin());
    }
    bytes pub;
    {
        wire::Transport identity(binary, "--identity");
        identity.send(255, p->secret);
        pub = identity.receive(255);
        require(pub.size() == 64, "invalid RLPx public key");
    }
    p->fd = socket(AF_INET, SOCK_STREAM, 0);
    require(p->fd >= 0 && fcntl(p->fd, F_SETFD, FD_CLOEXEC) == 0 &&
                fcntl(p->fd, F_SETFL, O_NONBLOCK) == 0,
            "listener socket");
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(uint16_t(port));
    socklen_t length = sizeof(addr);
    require(bind(p->fd, reinterpret_cast<sockaddr *>(&addr), length) == 0 && listen(p->fd, 16) == 0 &&
                getsockname(p->fd, reinterpret_cast<sockaddr *>(&addr), &length) == 0,
            "cannot bind loopback P2P listener");
    // One worker per identity. Keep an authenticated connection through
    // an address change, then use the latest endpoint on the next attempt.
    p->dial = [this, p, binary, &lock](Hash id) {
        p->workers.emplace_back([this, p, binary, &lock, id](std::stop_token stop) {
            std::unique_lock guard(lock);
            while (!stop.stop_requested()) {
                const auto url = named_peers.at(id).url;
                auto already_connected =
                    std::any_of(active_sessions.begin(), active_sessions.end(), [&](const auto &entry) {
                        auto session = entry.second.lock();
                        return session && session->remote == id;
                    });
                if (!already_connected) {
                    guard.unlock();
                    try {
                        peer_session(binary, url, lock, stop, -1, p->secret);
                    } catch (const std::exception &e) {
                        if (!stop.stop_requested())
                            std::cerr << "named peer: " << e.what() << "\n";
                    }
                    guard.lock();
                }
                p->changed.wait_for(guard, stop, 2s, [&] { return named_peers.at(id).url != url; });
            }
        });
    };
    // One acceptor and a bounded number of live sessions. Extra handshakes
    // can reach Hello to identify a named peer or send Disconnect(too many).
    p->workers.emplace_back([this, p, binary, count, &lock](std::stop_token stop) {
        struct Session {
            std::shared_ptr<std::atomic_bool> done;
            std::jthread worker;
        };
        std::vector<Session> sessions;
        sessions.reserve(max_inbound + count + 1);
        while (!stop.stop_requested()) {
            std::erase_if(sessions, [](const Session &s) { return s.done->load(); });
            pollfd fd{p->fd, POLLIN, 0};
            auto n = poll(&fd, 1, 200);
            if (n < 0 && errno == EINTR)
                continue;
            if (n < 0 || fd.revents & (POLLERR | POLLHUP | POLLNVAL))
                break;
            if (!n)
                continue;
            auto client = accept(p->fd, nullptr, nullptr);
            if (client < 0) {
                if (errno != EWOULDBLOCK && errno != EAGAIN && errno != EINTR)
                    std::this_thread::sleep_for(100ms);
                continue;
            }
            if (sessions.size() >= max_inbound + count + 1 ||
                fcntl(client, F_SETFD, FD_CLOEXEC) != 0) {
                close(client);
                continue;
            }
            try {
                auto done = std::make_shared<std::atomic_bool>(false);
                auto serve = [this, p, binary, client, done, &lock](std::stop_token stopped) {
                    try {
                        peer_session(binary, "--accept", lock, stopped, client, p->secret);
                    } catch (const std::exception &e) {
                        if (!stopped.stop_requested())
                            std::cerr << "inbound peer: " << e.what() << "\n";
                    }
                    close(client);
                    done->store(true);
                };
                sessions.push_back({done, std::jthread(std::move(serve))});
            } catch (const std::exception &e) {
                close(client);
                std::cerr << "starting peer session: " << e.what() << "\n";
            }
        }
        for (auto &session : sessions)
            session.worker.request_stop();
    });
    enode = "enode://" + hex_data(pub).substr(2) + "@127.0.0.1:" + std::to_string(ntohs(addr.sin_port));
    std::cerr << "RLPx listening " << enode << "\n";
    return network;
}

void Node::start_hive_discovery(const std::string &binary, std::mutex &lock) {
    std::lock_guard guard(lock);
    auto network = listener.lock();
    require(network && !enode.empty(), "Hive discovery needs a listener");
    PeerForks forks;
    db.configuration(&forks);
    auto helper = std::make_unique<wire::Transport>(binary, "--hive-discovery");
    helper->send(255, bytes{network->secret.begin(), network->secret.end()});
    helper->send(1, bytes{forks.current.begin(), forks.current.end()});
    auto response = helper->receive(1);
    enr = Json::parse(response.begin(), response.end()).get<std::string>();
    require(enr.starts_with("enr:"), "invalid Hive discovery response");
    network->hive_discovery = std::move(helper);
}

Json Node::peer_info() const {
    auto rows = Json::array();
    for (const auto &[_, channel] : active_sessions)
        if (auto peer = channel.lock(); peer && peer->remote)
            rows.push_back(peer->info);
    return rows;
}

std::jthread Node::local_discovery(const std::string &binary, const std::string &data,
                                   const std::string &advertise,
                                   const std::vector<std::string> &seeds, std::mutex &lock) {
    std::lock_guard guard(lock);
    auto network = listener.lock();
    require(network && !enode.empty(), "discovery needs a loopback listener");
    PeerForks forks;
    db.configuration(&forks);
    Json config{{"port", std::stoul(enode.substr(enode.rfind(':') + 1))},
                {"advertise", advertise},
                {"fork", hex_data(forks.current).substr(2)}};
    auto bridge = std::make_shared<wire::Discovery>(binary, network->secret, data, config);
    network->discovery = bridge;
    enr = str(bridge->identity.at("enr"));
    enode = str(bridge->identity.at("enode"));
    // Compare boot seeds against saved signed records before letting
    // dial workers run. An old boot seed cannot roll back the address.
    auto saved = bridge->saved;
    for (const auto &peer : saved)
        add_peer(peer.record.empty() ? peer.url : peer.record);
    for (const auto &name : seeds)
        add_peer(name);
    std::optional<Hash> head = db.tag("latest");
    return std::jthread([this, bridge, &lock, head](std::stop_token stop) mutable {
        try {
            while (!stop.stop_requested()) {
                std::optional<bytes> update;
                {
                    std::lock_guard guard(lock);
                    auto latest = db.tag("latest");
                    if (latest != head) {
                        PeerForks active;
                        db.configuration(&active);
                        update = std::move(active.current);
                        head = latest;
                    }
                }
                // The helper signs the ENR and filters FINDNODE responses using
                // the same fork. Never wait for its IPC while holding the chain lock.
                if (update)
                    bridge->update_fork(*update);
                auto candidates = bridge->candidates();
                if (update || !candidates.empty()) {
                    std::lock_guard guard(lock);
                    if (db.tag("latest") != head) {
                        // The canonical head changed during IPC. Reconcile the
                        // helper again even if a reorg restores the previous hash.
                        head.reset();
                        continue;
                    }
                    if (update)
                        enr = str(bridge->identity.at("enr"));
                    // Existing identities may move even when all eight slots are occupied.
                    for (const auto &candidate : candidates)
                        add_peer(str(candidate.at("url")), candidate.at("seq").get<uint64_t>());
                }
                for (int i = 0; i < 5 && !stop.stop_requested(); ++i)
                    std::this_thread::sleep_for(100ms);
            }
        } catch (const std::exception &e) {
            std::cerr << "Local discovery stopped: " << e.what() << "\n";
        }
    });
}
} // namespace eth
