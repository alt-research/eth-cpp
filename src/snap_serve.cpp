#include "peer.hpp"
#include "storage_rpc.hpp"
#include "trie_node.hpp"

namespace eth {
namespace {
constexpr uint64_t soft_limit = 2 << 20;
constexpr size_t max_lookups = 1024;
constexpr size_t max_leaves = 16384;

// A hash in the content store can be a contract or a storage subtrie. Only
// advertise snapshots anchored in recent canonical execution headers.
bool has_state(Database &db, const Hash &root) {
    auto hash = db.tag("latest");
    for (size_t i = 0; i < 128 && db.has(hash); ++i) {
        auto h = db.header(hash);
        // Earlier roots can have unlinked range or BAL objects left by a
        // bootstrap. Never offer them as a complete historical snapshot.
        if (h.number < db.state_floor)
            break;
        if (h.state_root == root)
            return true;
        if (!h.number)
            break;
        hash = h.parent_hash;
    }
    return false;
}

Hash last_key() {
    Hash hash;
    std::fill_n(hash.bytes, 32, 0xff);
    return hash;
}
Hash bound(View &fields, Hash fallback) {
    auto item = take(fields);
    require(!item.is_list, "bad storage bound");
    return item.payload.empty() ? fallback : fixed<Hash>(item.payload);
}

std::optional<Hash> storage_root(Store &s, const Hash &root, const Hash &account) {
    auto raw = lookup(s, root, path_of(account));
    if (raw.empty())
        return {};
    auto fields = single_list(raw);
    take(fields);
    take(fields);
    Hash storage;
    require(rlp::decode(fields, storage), "bad account storage root");
    return storage;
}

bytes slim_account(View value) {
    auto fields = single_list(value);
    bytes body{take(fields).raw};  // nonce
    body.append(take(fields).raw); // balance
    Hash storage, code;
    require(rlp::decode_multi(fields, storage, code) && fields.empty(), "bad account");
    body += storage == EMPTY_MPT_HASH ? mpt::nil : rlp::encode(storage);
    body += code == evmone::state::Account::EMPTY_CODE_HASH ? mpt::nil : rlp::encode(code);
    return list(body);
}

// Walk only the requested contiguous range. Skip subtrees lexicographically
// before the origin without reading them. The first leaf reaching the end or
// passing the soft byte limit is included even for empty/inverted bounds.
class Range {
    Store &store;
    const Hash root;
    const bytes start, end;
    const uint64_t budget;
    const bool accounts;
    const size_t count_limit;
    bool quota_hit = false;
    bytes path, last;

    bool walk(View raw) {
        mpt::TrieNode node(raw);
        const auto depth = path.size();
        if (node.branch) {
            require(depth < 64, "trie branch too deep");
            auto from = View(start).starts_with(path) ? start[depth] : 0;
            for (auto i = from; i < 16; ++i) {
                auto child = node.children[i];
                if (child == mpt::nil)
                    continue;
                // A storage byte, count or hash limit reached on the last
                // leaf still covers the full trie from a zero origin. Check
                // for a later sibling before resolving any more children.
                if (quota_hit)
                    return true;
                path.push_back(uint8_t(i));
                if (walk(mpt::resolve(store, child)))
                    return true;
                path.resize(depth);
            }
            return false;
        }
        path += node.path;
        require(path.size() <= 64, "trie extension too deep");
        if (path < View(start).substr(0, path.size()))
            return false;
        if (!node.leaf)
            return walk(mpt::resolve(store, node.tail));
        require(path.size() == 64, "bad state key length");
        Hash key;
        for (size_t i = 0; i < 32; ++i)
            key.bytes[i] = uint8_t(path[2 * i] * 16 + path[2 * i + 1]);
        auto value = take(node.tail).payload;
        auto body = accounts ? slim_account(value) : bytes{value};
        size += 32 + body.size();
        entries += list(rlp::encode(key) + (accounts ? body : rlp::encode(body)));
        last = path;
        ++count;
        quota_hit = path >= end || size > budget || count >= count_limit;
        return accounts && quota_hit;
    }

  public:
    bytes entries;
    size_t size = 0, count = 0;
    bool partial = false;

    Range(Store &s, const Hash &root, const Hash &origin, const Hash &limit, uint64_t budget,
          bool accounts, size_t count_limit = max_leaves)
        : store(s), root(root), start(path_of(origin)), end(path_of(limit)), budget(budget),
          accounts(accounts), count_limit(count_limit) {
        if (root != EMPTY_MPT_HASH)
            partial = walk(store.get(root)) || origin != Hash{};
    }
    // The verifier reconstructs interior nodes from the leaves. For an empty
    // suffix the origin's absence proof alone is sufficient.
    bytes proof() const {
        if (!partial)
            return {};
        std::vector<bytes> nodes;
        lookup(store, root, start, &nodes);
        if (!last.empty() && start != last)
            lookup(store, root, last, &nodes);
        std::unordered_set<Hash> seen;
        bytes encoded;
        for (auto &n : nodes)
            if (seen.insert(digest(n)).second)
                encoded += rlp::encode(n);
        return encoded;
    }
};

// GetTrieNodes uses compact paths to nodes, not paths to account values.
// A path ending inside an extension doesn't address a separate node.
bytes node_at(Store &s, const Hash &root, View encoded) {
    if (root == EMPTY_MPT_HASH)
        return {};
    // Geth and Ethrex both accept an empty byte string as the root path
    // alongside compact 0x00. An empty path set is still invalid.
    if (encoded.empty())
        return s.get(root);
    if (encoded.size() > 33 || encoded.front() >= 0x40)
        return {};
    auto path = nibbles(encoded);
    View rest = View(path).substr((path.front() & 1) ? 1 : 2);
    if (rest.size() > 64)
        return {};
    View raw = s.get(root);
    while (!rest.empty()) {
        mpt::TrieNode node(raw);
        if (node.branch) {
            auto child = node.children[rest.front()];
            if (child == mpt::nil)
                return {};
            raw = mpt::resolve(s, child);
            rest.remove_prefix(1);
        } else {
            if (node.leaf || !rest.starts_with(node.path))
                return {};
            rest.remove_prefix(node.path.size());
            raw = mpt::resolve(s, node.tail);
        }
    }
    return bytes{raw};
}
bytes nodes(Store &s, const Hash &root, View groups, uint64_t budget) {
    bytes out;
    size_t count = 0;
    while (!groups.empty() && count < max_lookups) {
        auto group = sublist(groups);
        require(!group.empty(), "empty trie path set");
        auto first = take(group);
        require(!first.is_list, "invalid trie path");
        auto tree = root;
        if (!group.empty()) {
            ++count;
            if (first.payload.size() != 32)
                continue;
            auto storage = storage_root(s, root, fixed<Hash>(first.payload));
            // Snap/1 requires an empty reply for an unavailable account
            // path. An existing account with an empty trie still has a root.
            if (!storage)
                return {};
            tree = *storage;
        } else
            group = first.raw;
        while (!group.empty() && count < max_lookups) {
            auto path = take(group);
            require(!path.is_list, "invalid trie path");
            ++count;
            out += rlp::encode(node_at(s, tree, path.payload));
            if (out.size() > budget)
                return out;
        }
    }
    return out;
}
} // namespace

Json StoragePage::read(Store &store, const Hash &state_root) const {
    Json result{{"storage", nullptr}, {"nextKey", nullptr}};
    const auto record = read_account(store, state_root, account);
    if (!record || record->storage == EMPTY_MPT_HASH)
        return result;
    // Use the same ordered traversal as Snap. One extra leaf supplies an
    // inclusive continuation cursor, including when the requested size is zero.
    Range range(store, record->storage, origin, last_key(), soft_limit, false, limit + 1);
    auto &rows = result["storage"] = Json::object();
    View entries = range.entries;
    while (!entries.empty()) {
        auto pair = sublist(entries);
        Hash key;
        require(rlp::decode(pair, key), "bad storage path");
        if (rows.size() == limit) {
            result["nextKey"] = hex_data(key);
            break;
        }
        auto value = take(pair);
        uint256 word;
        require(!value.is_list && pair.empty() && rlp::decode(value.payload, word) &&
                    value.payload.empty() && word != 0,
                "bad storage value");
        // Hashed tries do not retain slot preimages.
        rows[hex_data(key)] = {{"key", nullptr}, {"value", hex_data(intx::be::store<Bytes32>(word))}};
    }
    return result;
}

// Repeated hashes keep their positions, including after an intervening
// miss. Within a reply, use offsets that survive output reallocations.
bytes Database::snap_bytecodes(View hashes, uint64_t budget) {
    // Only the exclusive writer sees every change in its connection counter.
    // A read-only handle can lose its snapshot after an SQLite error.
    const auto changes = peer_revision();
    const bool reuse = changes >= 0;
    // Pruning can remove just the 'c' marker of an otherwise live object.
    if (reuse && snap_changes != changes) {
        snap_codes.reset();
        snap_changes = changes;
    }
    struct Entry {
        Hash hash;
        size_t offset = bytes::npos, encoded = 0, raw = 0;
    };
    std::array<Entry, 64> recent{};
    bytes out;
    size_t used = 0;
    for (size_t i = 0; i < max_lookups && !hashes.empty(); ++i) {
        Hash hash;
        require(rlp::decode(hashes, hash), "bad code hash");
        const auto room = wire::max_message - 32 - out.size();
        auto &entry = recent[hash.bytes[31] % recent.size()];
        if (entry.offset != bytes::npos && entry.hash == hash) {
            if (!entry.encoded)
                continue;
            if (entry.encoded > room)
                break;
            out.append(out, entry.offset, entry.encoded);
        } else {
            entry = {hash, out.size()};
            auto index = std::hash<Hash>{}(hash) % snap_code_slots;
            const SnapCode *saved = nullptr;
            if (reuse && snap_codes) {
                // As for peer bodies, entries are only replaced or cleared together.
                // Stop at the first vacancy, or replace the home slot on overflow.
                for (size_t offset = 0; offset < 8; ++offset) {
                    const auto probe = (index + offset) % snap_code_slots;
                    const auto &slot = (*snap_codes)[probe];
                    if (slot.raw && slot.id != hash)
                        continue;
                    index = probe;
                    if (slot.raw)
                        saved = &slot;
                    break;
                }
            }
            if (saved) {
                if (saved->encoded.size() > room)
                    break;
                out += saved->encoded;
                entry.raw = saved->raw;
            } else {
                auto value = bytecode(hash);
                if (!value)
                    continue;
                if (value->size() > room)
                    break;
                auto encoded = rlp::encode(*value);
                if (encoded.size() > room)
                    break;
                out += encoded;
                entry.raw = value->size();
                // At most 2 MiB of retained wire buffers per serving DB.
                if (reuse && entry.raw && encoded.capacity() <= (32u << 10)) {
                    if (!snap_codes)
                        snap_codes = std::make_unique<std::array<SnapCode, snap_code_slots>>();
                    (*snap_codes)[index] = {hash, entry.raw, std::move(encoded)};
                }
            }
            entry.encoded = out.size() - entry.offset;
        }
        // The soft budget counts code bytes, excluding RLP framing.
        used += entry.raw;
        if (used > budget)
            break;
    }
    return out;
}

bytes Node::serve_snap(uint8_t code, View data, unsigned version) {
    auto fields = single_list(data);
    uint64_t id, budget;
    require(rlp::decode(fields, id), "missing snap request ID");
    auto response = [&](const bytes &entries, const bytes &proof = {}) {
        auto payload = rlp::encode(id) + list(entries);
        if (code == 0 || code == 2)
            payload += list(proof);
        return list(payload);
    };
    auto size_limit = [&] {
        require(rlp::decode(fields, budget) && fields.empty(), "invalid snap size limit");
        budget = std::min(budget, soft_limit);
    };
    bytes out;
    if (code == 4 || (code == 8 && version == 2)) {
        auto hashes = sublist(fields);
        size_limit();
        if (code == 8)
            return list(rlp::encode(id) + serve_access_lists(hashes, budget));
        return response(db.snap_bytecodes(hashes, budget));
    }
    require(code == 0 || code == 2 || (code == 6 && version == 1), "unexpected snap message");
    Hash root, origin, limit;
    require(rlp::decode(fields, root), "bad snap state root");
    View targets;
    if (code == 0)
        require(rlp::decode_multi(fields, origin, limit), "bad account range");
    else {
        targets = sublist(fields);
        if (code == 2) {
            origin = bound(fields, {});
            limit = bound(fields, last_key());
        }
    }
    size_limit();
    if (!has_state(db, root))
        return response({});
    auto store = db.state();
    try {
        if (code == 6)
            return response(nodes(store, root, targets, budget));

        // Overlapping account and storage ranges revisit hashed children.
        // Check the root first and unwind before catching Missing so a
        // failed walk cannot retain a partial set of committed reads.
        Database::RpcReads reads(db, store, false);
        if (code == 0) {
            Range range(store, root, origin, limit, budget, true);
            return response(range.entries, range.proof());
        }

        // StorageRanges is all-or-empty for missing owners. A response
        // limit stops collecting slots, but the remaining owners in the
        // lookup budget still need to exist at this root.
        bytes proof;
        // A bounded request describes one trie. Even if that trie is empty,
        // the peer would verify a later proof against the original cursor.
        const bool bounded = origin != Hash{} || limit != last_key();
        bool finished = false;
        size_t used = 0, leaves = 0;
        for (size_t i = 0; i < max_lookups && !targets.empty(); ++i) {
            Hash account;
            require(rlp::decode(targets, account), "bad snap account hash");
            auto storage = storage_root(store, root, account);
            if (!storage)
                return response({});
            if (finished)
                continue;
            Range range(store, *storage, origin, limit, budget - used, false, max_leaves - leaves);
            // StorageRanges is positional. An empty trie occupies a list,
            // whereas an empty suffix of a nonempty trie is proof-only.
            if (!range.entries.empty() || *storage == EMPTY_MPT_HASH)
                out += list(range.entries);
            if (range.partial)
                proof = range.proof();
            used += range.size;
            leaves += range.count;
            finished = bounded || range.partial || (used != 0 && used >= budget) ||
                       leaves == max_leaves;
        }
        return response(out, proof);
    } catch (const Missing &) {
        // A retained header may precede the locally available state.
        return response({});
    }
}
} // namespace eth
