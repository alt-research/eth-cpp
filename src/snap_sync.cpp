#include "snap_sync.hpp"
#include "trie_node.hpp"
#include "access_list.hpp"
#include <fstream>

namespace eth {
namespace {
namespace fs = std::filesystem;
constexpr uint64_t first_page_bytes = 32 << 10;
constexpr uint64_t page_bytes = 256 << 10;
Hash highest() {
    Hash h;
    std::fill_n(h.bytes, 32, 0xff);
    return h;
}
Hash successor(Hash h) {
    for (int i = 31; i >= 0; --i)
        if (++h.bytes[i] != 0)
            return h;
    throw Invalid("snapshot key overflow");
}
Hash slim_hash(View &fields, const Hash &empty) {
    auto item = take(fields);
    require(!item.is_list, "expected slim account hash");
    return item.payload.empty() ? empty : fixed<Hash>(item.payload);
}

// Check the two boundary paths against the header commitment. A subtree fully
// inside the interval is reconstructed from the supplied leaves. Comparing
// its reference detects omissions, duplicates and invented interior data even
// when the first and last leaves have perfectly good proofs.
class RangeVerifier {
    Store proof;
    Store &objects;
    const std::vector<Edit> &entries;
    bytes lower, upper;
    size_t pos = 0;
    bool more = false;

    void subtree(View ref, const bytes &path) {
        if (ref == mpt::nil)
            return;
        const View prefix{path};
        require(prefix.size() <= 64, "overlong trie path");
        auto left = View(lower).substr(0, prefix.size());
        auto right = View(upper).substr(0, prefix.size());
        if (prefix < left)
            return;
        if (prefix > right) {
            more = true;
            return;
        }
        if (prefix > left && prefix < right) {
            std::vector<Edit> batch;
            while (pos < entries.size() && View(entries[pos].path).starts_with(prefix)) {
                auto &entry = entries[pos++];
                batch.push_back({entry.path.substr(prefix.size()), entry.value});
            }
            require(!batch.empty(), "missing snapshot subtree");
            auto hash = update(objects, EMPTY_MPT_HASH, batch);
            auto &raw = objects.get(hash);
            require(raw.size() < 32 ? ref == raw : ref == rlp::encode(hash),
                    "snapshot subtree mismatch");
            return;
        }
        auto raw = mpt::resolve(proof, ref);
        if (raw.size() >= 32 || path.empty())
            objects.save(bytes(raw));
        mpt::TrieNode node(raw);
        if (node.branch) {
            require(path.size() < 64, "bad branch depth");
            for (uint8_t i = 0; i < 16; ++i)
                subtree(node.children[i], path + i);
        } else if (!node.leaf) {
            subtree(node.tail, path + node.path);
        } else {
            auto key = path + node.path;
            require(key.size() == 64, "bad snapshot leaf depth");
            if (key > upper)
                more = true;
            else if (key >= lower) {
                require(pos < entries.size() && entries[pos].path == key &&
                            entries[pos].value == take(node.tail).payload,
                        "wrong snapshot boundary");
                ++pos;
            }
        }
    }

  public:
    RangeVerifier(Store &out, const std::vector<Edit> &leaves, const Hash &start)
        : objects(out), entries(leaves), lower(path_of(start)), upper(leaves.back().path) {}
    bool check(const Hash &root, View nodes) try {
        size_t count = 0;
        while (!nodes.empty()) {
            auto item = take(nodes);
            require(!item.is_list && item.payload.size() <= 1024 && ++count <= 132,
                    "invalid range proof");
            proof.save(bytes(item.payload));
        }
        subtree(rlp::encode(root), {});
        require(pos == entries.size(), "extra snapshot entries");
        return more;
    } catch (const Missing &) {
        throw Invalid("incomplete range proof");
    }
};

struct Page {
    std::vector<Edit> leaves;
    std::vector<std::pair<Hash, Hash>> storage;
    std::vector<Hash> codes;
    Hash last{};
    bool read(Store &objects, const Hash &root, const Hash &start, bool accounts, View rows,
              View proof) {
        while (!rows.empty()) {
            auto fields = sublist(rows);
            Hash key;
            require(rlp::decode(fields, key) && key >= start && (leaves.empty() || key > last),
                    "unordered snapshot range");
            last = key;
            auto value = take(fields);
            require(fields.empty(), "extra snapshot leaf fields");
            if (accounts) {
                auto slim = value.is_list ? value.payload : single_list(value.payload);
                uint64_t nonce;
                uint256 balance;
                require(rlp::decode_multi(slim, nonce, balance), "invalid slim account");
                auto slots = slim_hash(slim, EMPTY_MPT_HASH);
                auto code = slim_hash(slim, evmone::state::Account::EMPTY_CODE_HASH);
                require(slim.empty(), "extra account fields");
                if (slots != EMPTY_MPT_HASH)
                    storage.emplace_back(key, slots);
                if (code != evmone::state::Account::EMPTY_CODE_HASH)
                    codes.push_back(code);
                leaves.push_back({path_of(key), rlp::encode_tuple(nonce, balance, slots, code)});
            } else {
                uint256 number;
                auto raw = value.payload;
                require(!value.is_list && rlp::decode(raw, number) && raw.empty() && number != 0,
                        "bad snapshot storage slot");
                leaves.push_back({path_of(key), bytes(value.payload)});
            }
        }
        require(!leaves.empty(), "no progress downloading state");
        if (proof.empty()) {
            require(start == Hash{} && update(objects, EMPTY_MPT_HASH, leaves) == root,
                    "unproven partial snapshot");
            return false;
        }
        return RangeVerifier(objects, leaves, start).check(root, proof);
    }
};

void advance(Store &objects, const Header &parent, const Header &child, View bal) {
    require(child.parent_hash == parent.hash && child.number > 0 && parent.number == child.number - 1 &&
                child.rev >= Revision::AMSTERDAM && digest(bal) == child.bal,
            "disconnected snapshot access list");
    std::vector<Edit> edits, slots;
    auto write = [&](const uint256 &key, const uint256 &value) {
        slots.push_back({slot_path(intx::be::store<Bytes32>(key)),
                         value != 0 ? rlp::encode(value) : bytes{}});
    };
    auto account = [&](const Address &address, const auto &balance, const auto &nonce,
                       const auto &code) {
        if (!balance && !nonce && !code && slots.empty())
            return;
        auto record = read_account(objects, parent.state_root, address).value_or(Record{});
        if (balance)
            record.info.balance = *balance;
        if (nonce)
            record.info.nonce = *nonce;
        if (code)
            record.info.code_hash = objects.save_code(bytes(*code));
        record.storage = update(objects, record.storage, slots);
        bytes encoded;
        if (record.info.nonce || record.info.balance != 0 || record.storage != EMPTY_MPT_HASH ||
            record.info.code_hash != evmone::state::Account::EMPTY_CODE_HASH)
            encoded = rlp::encode_tuple(record.info.nonce, record.info.balance, record.storage,
                                        record.info.code_hash);
        edits.push_back({path_of(address), std::move(encoded)});
        slots.clear();
    };
    bal::visit(bal, write, account);
    require(update(objects, parent.state_root, edits) == child.state_root,
            "snapshot access list state root mismatch");
}

// An honest peer can lack an older snapshot or a BAL in the requested
// window. That is distinct from serving data that fails verification.
struct Unavailable {};

class DownloadState {
    wire::Peer &peer;
    const NextSnapPeer &next_peer;
    Hash root{};
    fs::path directory;
    std::stop_token stop;
    const std::function<void(const Store &)> &persist;
    Store objects;
    bool cached_only = false;
    void check() {
        if (stop.stop_requested())
            throw Missing("snapshot download interrupted");
    }
    static fs::path cache_file(const fs::path &dir, uint8_t code, const bytes &fields) {
        return dir / (std::to_string(code) + "-" + hex_data(digest(fields)));
    }
    static bytes account_request(const Hash &state, const Hash &origin, uint64_t size) {
        return rlp::encode(state) + rlp::encode(origin) + rlp::encode(highest()) + rlp::encode(size);
    }
    static bytes bal_request(std::span<const Header> headers, std::span<const size_t> indices = {}) {
        bytes hashes;
        if (indices.empty()) {
            for (auto &h : headers)
                hashes += rlp::encode(h.hash);
        } else {
            for (auto i : indices)
                hashes += rlp::encode(headers[i].hash);
        }
        return list(hashes) + rlp::encode(uint64_t{2 << 20});
    }
    // Cache only verified responses. On restart replay their proofs against
    // this exact root and origin, including all code/storage dependencies.
    template <class Verify> void request(uint8_t code, const bytes &fields, Verify verify) {
        check();
        auto file = cache_file(directory, code, fields);
        if (fs::exists(file)) {
            auto size = fs::file_size(file);
            if (size <= wire::max_message) {
                std::ifstream in(file, std::ios::binary);
                bytes data(size, 0);
                if (in.read(reinterpret_cast<char *>(data.data()), size)) {
                    try {
                        verify(data, true);
                        return;
                    } catch (const Invalid &) {
                        // Only the BAL verifier stages the entire packet before
                        // changing progress. Retry a damaged local copy on this
                        // session. Fresh peer replies still fail validation below.
                        if (code != 8) {
                            fs::remove(file);
                            if (cached_only)
                                throw Unavailable{};
                            throw;
                        }
                    } catch (const Unavailable &) {
                        fs::remove(file);
                        throw;
                    }
                }
            }
            fs::remove(file);
        }
        if (cached_only)
            throw Unavailable{};
        auto reply = peer.snap_query(code, fields);
        verify(reply, false);
        // A batch filled from multiple replies need not fit one cache packet.
        if (reply.empty() || reply.size() > wire::max_message)
            return;
        auto part = file.string() + ".part";
        std::ofstream out(part, std::ios::binary | std::ios::trunc);
        out.exceptions(std::ios::badbit | std::ios::failbit);
        out.write(reinterpret_cast<const char *>(reply.data()), reply.size());
        out.close();
        fs::rename(part, file);
    }
    void flush() {
        if (objects.writes.empty())
            return;
        persist(objects);
        objects = {};
    }
    void programs(std::vector<Hash> &codes) {
        std::sort(codes.begin(), codes.end());
        codes.erase(std::unique(codes.begin(), codes.end()), codes.end());
        for (size_t offset = 0; offset < codes.size(); offset += 256) {
            const auto end = std::min(offset + 256, codes.size());
            std::vector<Hash> pending(codes.begin() + offset, codes.begin() + end);
            while (!pending.empty()) {
                bytes hashes;
                for (const auto &id : pending)
                    hashes += rlp::encode(id);
                request(4, list(hashes) + rlp::encode(uint64_t{2 << 20}), [&](View fields, bool) {
                    auto rows = single_list(fields);
                    if (rows.empty())
                        throw Unavailable{};
                    // Snap ByteCodes omits unavailable entries. Match each digest
                    // once in request order, preserving gaps and the unserved tail.
                    std::vector<Hash> missing;
                    auto next = pending.begin();
                    while (!rows.empty()) {
                        auto item = take(rows);
                        require(!item.is_list && !item.payload.empty(), "wrong snapshot bytecode");
                        auto hash = objects.save_code(bytes(item.payload));
                        while (next != pending.end() && *next != hash)
                            missing.push_back(*next++);
                        require(next != pending.end(), "wrong snapshot bytecode");
                        ++next;
                    }
                    missing.insert(missing.end(), next, pending.end());
                    pending.swap(missing);
                });
            }
        }
    }
    // Request many small storage tries together. SNAP permits a proof
    // only on the last range. Continue a split trie on its own next time.
    void storage(const std::vector<std::pair<Hash, Hash>> &accounts) {
        Hash start{};
        for (size_t i = 0; i < accounts.size();) {
            auto end = std::min(accounts.size(), i + (start == Hash{} ? 128 : 1));
            bytes hashes;
            for (size_t j = i; j < end; ++j)
                hashes += rlp::encode(accounts[j].first);
            auto fields = rlp::encode(root) + list(hashes) + rlp::encode(start) +
                          rlp::encode(highest()) + rlp::encode(page_bytes);
            request(2, fields, [&](View payload, bool) {
                auto ranges = sublist(payload);
                auto proof = sublist(payload);
                require(payload.empty(), "extra storage range fields");
                if (ranges.empty() && proof.empty())
                    throw Unavailable{};
                require(!ranges.empty(), "missing storage ranges");
                while (!ranges.empty()) {
                    require(i < end, "unexpected storage range");
                    auto rows = sublist(ranges);
                    Page part;
                    auto more = part.read(objects, accounts[i].second, start, false, rows,
                                          ranges.empty() ? proof : View{});
                    if (more)
                        start = successor(part.last);
                    else {
                        start = {};
                        ++i;
                    }
                }
            });
            if (objects.writes.size() >= 16384)
                flush();
        }
    }
    void accounts() {
        Hash start{};
        bool more;
        // Start with small checkpoints on a new peer. Grow the range as
        // soon as the first MiB of state has passed proof verification.
        size_t verified = 0;
        do {
            const uint64_t budget = verified < (1 << 20) ? first_page_bytes : page_bytes;
            auto fields = account_request(root, start, budget);
            Page page;
            request(0, fields, [&](View response, bool) {
                auto rows = sublist(response);
                auto proof = sublist(response);
                require(response.empty(), "unexpected account range fields");
                if (rows.empty() && proof.empty())
                    throw Unavailable{};
                more = page.read(objects, root, start, true, rows, proof);
                verified += rows.size();
            });
            programs(page.codes);
            storage(page.storage);
            if (objects.writes.size() >= 16384)
                flush();
            if (more)
                start = successor(page.last);
        } while (more);
    }

    void ranges(const Hash &state_root) {
        root = state_root;
        if (root != EMPTY_MPT_HASH)
            accounts();
        flush();
    }

    // A base outside the Snap serving window is usable only with a
    // complete local proof set. Reconstruct it before requesting new BALs.
    bool replay_ranges(const Hash &state_root) {
        cached_only = true;
        try {
            ranges(state_root);
        } catch (const Unavailable &) {
            objects = {};
            cached_only = false;
            return false;
        }
        cached_only = false;
        return true;
    }

    static constexpr size_t batch_size = 32;
    static constexpr size_t max_window = 256;
    // A mixed window can start at the last pre-Amsterdam root.
    static size_t window_size(std::span<const Header> path) {
        size_t count = 0;
        while (count < batch_size && count + 1 < path.size() &&
               path[path.size() - count - 1].rev >= Revision::AMSTERDAM)
            ++count;
        return count;
    }
    static bool has_accounts(const fs::path &dir, const Hash &root) {
        return fs::is_regular_file(cache_file(dir, 0, account_request(root, {}, first_page_bytes)));
    }
    // Resume only an ancestor on this verified branch. A matching state root
    // alone is insufficient: the BAL request binds all hashes through the old
    // pivot. File presence is a scheduling hint; request() rechecks each reply.
    size_t resume(std::span<const Header> path, size_t &count) {
        if (!fs::exists(directory.parent_path()) || has_accounts(directory, path.back().state_root) ||
            has_accounts(directory, path[path.size() - count - 1].state_root))
            return 0;
        // Bound the whole catch-up, including its original prefix. Aged
        // bases must pass replay_ranges before any network extension.
        for (size_t gap = 1; gap < max_window && gap + 1 < path.size(); ++gap) {
            check();
            auto prior = path.first(path.size() - gap);
            auto old = window_size(prior);
            if (!old || old + gap > max_window)
                break;
            auto candidate = directory.parent_path() / hex_data(prior.back().state_root);
            if (!has_accounts(candidate, prior[prior.size() - old - 1].state_root) ||
                !fs::is_regular_file(cache_file(candidate, 8, bal_request(prior.last(old)))))
                continue;
            directory = std::move(candidate);
            count = gap + old;
            return old;
        }
        return 0;
    }

    // Another restart can move the target beyond one or more staged suffixes.
    // Try the longest exact hash sequence first, always on this branch.
    // Limit each search and each new wire request to one batch.
    std::span<const Header> extension_request(std::span<const Header> headers) const {
        for (auto n = headers.size(); n > 0; --n) {
            auto batch = headers.first(n);
            if (fs::is_regular_file(cache_file(directory, 8, bal_request(batch))))
                return batch;
        }
        return headers;
    }

    // Stage each reply until all its commitments and the cumulative byte
    // limit have been checked. Store the 0x80 placeholder as an absent
    // entry. An empty BAL is a real one-byte list (0xc0).
    struct Batch {
        std::vector<bytes> entries;
        size_t encoded_size = 0;
        std::vector<size_t> gaps() const {
            std::vector<size_t> result;
            for (size_t i = 0; i < entries.size(); ++i)
                if (entries[i].empty())
                    result.push_back(i);
            return result;
        }
        bytes packet() const {
            if (encoded_size > wire::max_message)
                return {};
            bytes body;
            body.reserve(encoded_size);
            for (const auto &value : entries)
                body += value;
            return list(body);
        }
    };
    static Batch read_batch(View reply, std::span<const Header> headers, size_t budget,
                            std::span<const size_t> indices = {}) {
        Batch batch;
        const auto count = indices.empty() ? headers.size() : indices.size();
        batch.entries.reserve(count);
        auto rows = single_list(reply);
        while (!rows.empty()) {
            size_t i = batch.entries.size();
            require(i < count, "extra snapshot access list");
            auto item = take(rows);
            if (!item.is_list && item.payload.empty()) {
                batch.entries.emplace_back();
                continue;
            }
            auto &h = headers[indices.empty() ? i : indices[i]];
            require(item.is_list && digest(item.raw) == h.bal, "wrong snapshot access list");
            batch.encoded_size += item.raw.size();
            batch.entries.emplace_back(batch.encoded_size <= budget ? item.raw : View{});
        }
        if (batch.encoded_size > budget)
            throw Unavailable{};
        return batch;
    }

    // Ask each alternative only for unfilled positions. A short response
    // can continue on that peer, but never repeat a hash it declined.
    void fill_gaps(Batch &batch, std::vector<size_t> gaps, std::span<const Header> headers,
                   size_t budget, std::unique_ptr<wire::Peer> &alternate) {
        while (!gaps.empty()) {
            check();
            if (!alternate)
                alternate = next_peer();
            if (!alternate)
                throw Unavailable{};
            try {
                auto pending = std::span(gaps);
                while (!pending.empty()) {
                    check();
                    auto raw = alternate->snap_query(8, bal_request(headers, pending));
                    auto part = read_batch(raw, headers, budget - batch.encoded_size, pending);
                    if (part.entries.empty())
                        break;
                    for (size_t i = 0; i < part.entries.size(); ++i)
                        batch.entries[pending[i]] = std::move(part.entries[i]);
                    batch.encoded_size += part.encoded_size;
                    pending = pending.subspan(part.entries.size());
                }
            } catch (const Invalid &err) {
                std::cerr << "switching BAL peer (" << err.what() << ")\n";
            }
            std::erase_if(gaps, [&](auto i) { return !batch.entries[i].empty(); });
            if (!gaps.empty())
                alternate.reset();
        }
    }

    std::vector<bytes> access_lists(std::span<const Header> headers, size_t prefix) {
        std::vector<bytes> result;
        result.reserve(headers.size());
        size_t budget = 32 << 20;
        std::unique_ptr<wire::Peer> alternate;
        while (result.size() < headers.size()) {
            auto remaining = headers.subspan(result.size());
            // Keep the old request boundaries, including any short replies.
            // The extension shares the same byte budget and root checks.
            if (result.size() < prefix)
                remaining = remaining.first(prefix - result.size());
            else if (prefix)
                remaining = extension_request(remaining.first(std::min(batch_size, remaining.size())));
            request(8, bal_request(remaining), [&](bytes &reply, bool cached) {
                auto batch = read_batch(reply, remaining, budget);
                if (batch.entries.empty())
                    batch.entries.resize(remaining.size());
                if (auto gaps = batch.gaps(); !gaps.empty()) {
                    // The cache only contains completed batches. A missing
                    // entry here is local damage, not a refusal by this peer.
                    require(!cached, "incomplete cached access list reply");
                    fill_gaps(batch, std::move(gaps), remaining, budget, alternate);
                    // Preserve the original request boundary for future
                    // restarts, including a short prefix of that request.
                    reply = batch.packet();
                }
                budget -= batch.encoded_size;
                for (auto &value : batch.entries)
                    result.push_back(std::move(value));
            });
        }
        return result;
    }

  public:
    DownloadState(wire::Peer &peer, fs::path dir, std::stop_token stop,
                  const std::function<void(const Store &)> &save, const NextSnapPeer &next)
        : peer(peer), next_peer(next), directory(std::move(dir)), stop(stop), persist(save) {}
    SnapshotDownload run(std::span<const Header> path, const std::function<bytes(const Hash &)> &load) {
        require(!path.empty() && (peer.snapshot == 1 || peer.snapshot == 2), "snap unavailable");
        SnapshotDownload result{{}, {directory}};
        auto count = peer.snapshot == 2 ? window_size(path) : 0;
        if (count) {
            try {
                auto prefix = resume(path, count);
                if (prefix && directory != result.directories.front())
                    result.directories.push_back(directory);
                // The pivot already trails the anchor by 64 blocks. Peers
                // need serve only their most recent 128 state roots. A BAL
                // request by hash can still span a much longer interval.
                bool replayed = false;
                auto &base = path[path.size() - count - 1];
                if (prefix && (count >= 64 || peer.last >= uint64_t(base.number) + 128)) {
                    replayed = replay_ranges(base.state_root);
                    if (!replayed) {
                        directory = result.directories.front();
                        prefix = 0;
                        count = window_size(path);
                    }
                }
                fs::create_directories(directory);
                auto window = path.last(count + 1);
                auto lists = access_lists(window.subspan(1), prefix);
                if (!replayed)
                    ranges(window.front().state_root);
                for (size_t i = 0; i < lists.size(); ++i) {
                    check();
                    Store delta;
                    delta.load = load;
                    advance(delta, window[i], window[i + 1], lists[i]);
                    if (!delta.writes.empty())
                        persist(delta);
                }
                result.access_lists = std::move(lists);
                return result;
            } catch (const Unavailable &) {
                objects = {};
                directory = result.directories.front();
            }
        }
        fs::create_directories(directory);
        try {
            ranges(path.back().state_root);
        } catch (const Unavailable &) {
            throw SnapshotUnavailable{};
        }
        return result;
    }
};
} // namespace

SnapshotDownload fetch_snapshot(wire::Peer &peer, std::span<const Header> path, fs::path directory,
                                std::stop_token stop, const std::function<bytes(const Hash &)> &load,
                                const std::function<void(const Store &)> &persist,
                                const NextSnapPeer &next_peer) {
    return DownloadState(peer, std::move(directory), stop, persist, next_peer).run(path, load);
}
} // namespace eth
