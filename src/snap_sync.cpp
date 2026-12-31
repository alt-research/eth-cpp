#include "snap_sync.hpp"
#include "snap_batch.hpp"
#include "trie_node.hpp"
#include "access_list.hpp"
#include <fstream>
#include <numeric>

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

using snap::Batch;
using snap::read_batch;
using snap::Unavailable;

class DownloadState {
    wire::Peer &peer;
    const NextSnapPeer &next_peer;
    // BALs, bytecodes and range repairs share one spare session and dial budget.
    std::unique_ptr<wire::Peer> alternate;
    Hash root{};
    fs::path directory;
    std::stop_token stop;
    const std::function<void(const Store &)> &persist;
    Store objects;
    bool only_cached_ranges = false;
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
    template <class Verify>
    void request(uint8_t code, const bytes &fields, Verify verify, wire::Peer *provider = nullptr) {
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
                        // A rejected local packet changes no progress. Remove
                        // it below and retry on this session if the root is
                        // still available. A fresh invalid reply still fails.
                    } catch (const Unavailable &) {
                        fs::remove(file);
                        throw;
                    }
                }
            }
            fs::remove(file);
        }
        // Old state roots need local proofs, but code is requested by
        // content hash from an already verified account, never by root.
        if (only_cached_ranges && code != 4)
            throw Unavailable{};
        auto reply = (provider ? *provider : peer).snap_query(code, fields);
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
    // Snap omits unavailable codes. A short reply can also be a size
    // limit. Check the ordered subsequence before accepting any entry.
    void read_codes(View fields, bool cached, std::vector<Hash> &pending) {
        auto rows = single_list(fields);
        if (rows.empty()) {
            require(!cached, "empty cached bytecode reply");
            throw Unavailable{};
        }
        Store staged;
        std::vector<Hash> missing;
        auto next = pending.begin();
        while (!rows.empty()) {
            auto item = take(rows);
            require(!item.is_list && !item.payload.empty(), "wrong snapshot bytecode");
            auto hash = staged.save_code(bytes(item.payload));
            while (next != pending.end() && *next != hash)
                missing.push_back(*next++);
            require(next != pending.end(), "wrong snapshot bytecode");
            ++next;
        }
        missing.insert(missing.end(), next, pending.end());
        objects.writes.merge(staged.writes);
        objects.code_writes.merge(staged.code_writes);
        pending.swap(missing);
    }
    // A peer may lose the pivot between pages or lack a page's dependencies.
    // Keep the primary session and retry only the declined request. The
    // alternates share a bounded dial budget with BAL recovery.
    template <class Verify>
    void request_with_spare(uint8_t code, const bytes &fields, bool &use_spare, Verify verify) {
        for (;;) {
            try {
                return request(code, fields, verify, use_spare ? alternate.get() : nullptr);
            } catch (const Unavailable &) {
                // An empty response declines this batch.
            } catch (const Invalid &err) {
                if (!use_spare)
                    throw;
                const char *kind = code == 0 ? "account" : code == 2 ? "storage" : "bytecode";
                std::cerr << "switching " << kind << " peer (" << err.what() << ")\n";
            }
            if (use_spare)
                alternate.reset();
            if (!alternate)
                alternate = next_peer(1);
            if (!alternate)
                throw Unavailable{};
            use_spare = true;
        }
    }
    void programs(std::vector<Hash> &codes, std::unordered_set<Hash> &complete) {
        std::sort(codes.begin(), codes.end());
        codes.erase(std::unique(codes.begin(), codes.end()), codes.end());
        for (size_t offset = 0; offset < codes.size(); offset += 256) {
            const auto end = std::min(offset + 256, codes.size());
            std::vector<Hash> pending(codes.begin() + offset, codes.begin() + end);
            // A contract's code is immutable by hash. Reuse verified dependencies
            // across account pages, including after flushing the object batch.
            auto packet = [](const std::vector<Hash> &ids) {
                bytes hashes;
                hashes.reserve(33 * ids.size());
                for (const auto &id : ids)
                    hashes += rlp::encode(id);
                return list(hashes) + rlp::encode(uint64_t{2 << 20});
            };
            auto known = [&](const Hash &id) { return complete.contains(id); };
            // Keep the primary session for ranges even when a spare
            // provider supplies the missing part of a batch.
            bool use_spare = false;
            while (!pending.empty()) {
                // A sparse reply from an older cache can leave only hashes
                // verified on earlier pages. Recheck before each retry.
                if (std::all_of(pending.begin(), pending.end(), known))
                    break;
                auto fields = packet(pending);
                // Preserve the exact key of any cached mixed batch.
                if (std::any_of(pending.begin(), pending.end(), known) &&
                    !fs::is_regular_file(cache_file(directory, 4, fields))) {
                    std::erase_if(pending, known);
                    fields = packet(pending);
                }
                auto verify = [&](View reply, bool cached) { read_codes(reply, cached, pending); };
                request_with_spare(4, fields, use_spare, verify);
            }
            // Never mark a partially satisfied batch as complete.
            for (auto i = offset; i < end; ++i) {
                if (complete.size() >= 4096)
                    complete.clear();
                complete.insert(codes[i]);
            }
        }
    }
    template <class Read>
    void range_request(uint8_t code, const bytes &fields, bool allow_spare, Read read) {
        bool use_spare = false;
        auto verify = [&](View payload, bool cached) {
            auto rows = sublist(payload);
            auto proof = sublist(payload);
            require(payload.empty(), "extra snapshot range fields");
            if (rows.empty() && proof.empty()) {
                // Unavailability is a peer response, never a cached success.
                require(!cached, "empty cached snapshot range");
                throw Unavailable{};
            }
            // A bad boundary proof can be detected after rebuilding interior
            // subtrees. Keep those writes private until the whole page passes.
            Store staged;
            const bool isolate = cached || use_spare;
            read(isolate ? staged : objects, rows, proof);
            if (isolate)
                objects.writes.merge(staged.writes);
        };
        // A missing local page at an expired root must never go to the wire.
        if (allow_spare && !only_cached_ranges)
            request_with_spare(code, fields, use_spare, verify);
        else
            request(code, fields, verify);
    }
    // Request many small storage tries together. SNAP permits a proof
    // only on the last range. Continue a split trie on its own next time.
    void storage(const std::vector<std::pair<Hash, Hash>> &accounts,
                 std::unordered_set<Hash> &complete) {
        Hash start{};
        std::vector<size_t> owners;
        std::unordered_set<Hash> selected;
        for (size_t i = 0; i < accounts.size();) {
            auto end = std::min(accounts.size(), i + (start == Hash{} ? 128 : 1));
            // Trie nodes are stored by hash, so accounts with identical
            // proven storage roots can share one complete download.
            owners.clear();
            selected.clear();
            for (size_t j = i; j < end; ++j) {
                const auto &trie = accounts[j].second;
                // Finish a split reply even if an older cache included
                // multiple owners. Its cursor belongs to this account only.
                if (start != Hash{} || (!complete.contains(trie) && selected.insert(trie).second))
                    owners.push_back(j);
            }
            auto packet = [&](const std::vector<size_t> &indices) {
                bytes hashes;
                for (auto j : indices)
                    hashes += rlp::encode(accounts[j].first);
                return rlp::encode(root) + list(hashes) + rlp::encode(start) + rlp::encode(highest()) +
                       rlp::encode(page_bytes);
            };
            // Keep original packet boundaries for pre-existing caches,
            // even when the peer can no longer serve this base.
            if (owners.size() < end - i) {
                std::vector<size_t> prior(end - i);
                std::iota(prior.begin(), prior.end(), i);
                if (fs::is_regular_file(cache_file(directory, 2, packet(prior))))
                    owners.swap(prior);
            }
            if (owners.empty()) {
                i = end;
                continue;
            }
            range_request(2, packet(owners), true, [&](Store &out, View ranges, View proof) {
                require(!ranges.empty(), "missing storage ranges");
                size_t next = 0;
                auto origin = start;
                while (!ranges.empty()) {
                    require(next < owners.size(), "unexpected storage range");
                    auto rows = sublist(ranges);
                    Page part;
                    auto more = part.read(out, accounts[owners[next]].second, origin, false, rows,
                                          ranges.empty() ? proof : View{});
                    if (more)
                        origin = successor(part.last);
                    else {
                        origin = {};
                        ++next;
                    }
                }
                // Only publish fully verified tries. A short response or
                // split final trie resumes at the corresponding owner.
                for (size_t j = 0; j < next; ++j) {
                    if (complete.size() >= 4096)
                        complete.clear();
                    complete.insert(accounts[owners[j]].second);
                }
                i = next == owners.size() ? end : owners[next];
                start = origin;
            });
            if (objects.writes.size() >= 16384)
                flush();
        }
    }
    void accounts() {
        std::unordered_set<Hash> complete, verified_codes;
        Hash start{};
        bool more;
        // Start with small checkpoints on a new peer. Grow the range as
        // soon as the first MiB of state has passed proof verification.
        size_t verified = 0;
        do {
            const uint64_t budget = verified < (1 << 20) ? first_page_bytes : page_bytes;
            auto fields = account_request(root, start, budget);
            Page page;
            // Preserve staged work if the first cached page fails its proof.
            // A fresh first-page miss still selects another pivot or provider.
            const bool repair = start != Hash{} || has_accounts(directory, root);
            range_request(0, fields, repair, [&](Store &out, View rows, View proof) {
                Page next;
                more = next.read(out, root, start, true, rows, proof);
                page = std::move(next);
                verified += rows.size();
            });
            programs(page.codes, verified_codes);
            storage(page.storage, complete);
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

    // Outside the Snap serving window, all account and storage
    // proofs must be available locally. Only missing code can be fetched.
    bool replay_ranges(const Hash &state_root) {
        only_cached_ranges = true;
        try {
            ranges(state_root);
        } catch (const Unavailable &) {
            objects = {};
            only_cached_ranges = false;
            return false;
        }
        only_cached_ranges = false;
        return true;
    }

    static constexpr size_t batch_size = 32;
    // Keep both stale-cache probing and the total amount of catch-up work
    // bounded, independently of the one-window memory limit.
    static constexpr size_t max_catch_up = 4 * snap::window_blocks;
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
    static fs::path pivot_marker(const fs::path &dir, const Header &h) {
        return dir / ("pivot-" + hex_data(h.hash));
    }
    // Resume only an ancestor on this branch. The prefix is the original
    // BAL request size, or zero for proofs taken at the pivot itself.
    // A marker selects the candidate but never replaces proof verification.
    std::optional<size_t> resume(std::span<const Header> path, size_t &count) {
        if (!fs::exists(directory.parent_path()) || has_accounts(directory, path.back().state_root) ||
            has_accounts(directory, path[path.size() - count - 1].state_root))
            return {};
        for (size_t gap = 1; gap <= max_catch_up && gap < path.size(); ++gap) {
            check();
            if (path[path.size() - gap].rev < Revision::AMSTERDAM)
                break;
            auto prior = path.first(path.size() - gap);
            auto candidate = directory.parent_path() / hex_data(prior.back().state_root);
            if (!fs::is_directory(candidate))
                continue;
            if (fs::is_regular_file(pivot_marker(candidate, prior.back())) &&
                has_accounts(candidate, prior.back().state_root)) {
                directory = std::move(candidate);
                count = gap;
                return 0;
            }
            // The cached BAL request binds the entire original prefix to
            // this fork. Its size counts toward the total catch-up limit.
            auto old = window_size(prior);
            if (!old || old + gap > max_catch_up ||
                !has_accounts(candidate, prior[prior.size() - old - 1].state_root) ||
                !fs::is_regular_file(cache_file(candidate, 8, bal_request(prior.last(old)))))
                continue;
            directory = std::move(candidate);
            count = gap + old;
            return old;
        }
        return {};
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

    // Ask each alternative only for unfilled positions. A short response
    // can continue on that peer, but never repeat a hash it declined.
    void fill_gaps(Batch &batch, std::vector<size_t> gaps, std::span<const Header> headers,
                   size_t budget) {
        // An expired base can require code before its BAL extension.
        if (alternate && alternate->snapshot != 2)
            alternate.reset();
        while (!gaps.empty()) {
            check();
            if (!alternate)
                alternate = next_peer(2);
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

    template <class Apply>
    std::vector<bytes> access_lists(std::span<const Header> headers, std::optional<size_t> prefix,
                                    Apply apply) {
        std::vector<bytes> result;
        result.reserve(std::min(headers.size(), snap::window_blocks));
        snap::Windows windows{headers.size()};
        while (windows.left) {
            auto pos = headers.size() - windows.left;
            auto remaining = headers.subspan(pos);
            // Keep the old request boundaries, including any short replies.
            // The extension shares the same byte budget and root checks.
            if (prefix && pos < *prefix)
                remaining = remaining.first(*prefix - pos);
            else if (prefix)
                remaining = extension_request(remaining.first(std::min(batch_size, remaining.size())));
            auto budget = windows.packet_budget(remaining.size());
            std::vector<bytes> entries;
            request(8, bal_request(remaining), [&](bytes &reply, bool cached) {
                auto batch = read_batch(reply, remaining, budget);
                if (batch.entries.empty())
                    batch.entries.resize(remaining.size());
                if (auto gaps = batch.gaps(); !gaps.empty()) {
                    // The cache only contains completed batches. A missing
                    // entry here is local damage, not a refusal by this peer.
                    require(!cached, "incomplete cached access list reply");
                    fill_gaps(batch, std::move(gaps), remaining, budget);
                    // Preserve the original request boundary for future
                    // restarts, including a short prefix of that request.
                    reply = batch.packet();
                }
                windows.consume(batch);
                entries = std::move(batch.entries);
            });
            // Only a fully replayed base can reach this loop with multiple
            // windows. Apply older entries outside the cache retry callback.
            // A bad intermediate state root must abort the entire attempt.
            for (auto &value : entries) {
                if (headers.size() - pos > snap::window_blocks)
                    apply(pos, value);
                else
                    result.push_back(std::move(value));
                ++pos;
            }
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
        auto count = window_size(path);
        // A restart can negotiate Snap/1 after a Snap/2 download. Only
        // try the exact pivot's BAL window. Never request lists or older
        // proofs on this path. A gap falls back to direct pivot ranges.
        const bool snap1 = peer.snapshot == 1;
        if (snap1 && count &&
            !fs::is_regular_file(cache_file(directory, 8, bal_request(path.last(count)))))
            count = 0;
        if (count) {
            try {
                only_cached_ranges = snap1;
                auto prefix = snap1 ? std::nullopt : resume(path, count);
                if (prefix && directory != result.directories.front())
                    result.directories.push_back(directory);
                // The pivot already trails the anchor by 64 blocks. Peers
                // need serve only their most recent 128 state roots. A BAL
                // request by hash can still span a much longer interval.
                bool replayed = false;
                auto &base = path[path.size() - count - 1];
                if (prefix &&
                    (*prefix == 0 || count >= 64 || peer.range.last >= uint64_t(base.number) + 128)) {
                    replayed = replay_ranges(base.state_root);
                    if (!replayed) {
                        directory = result.directories.front();
                        prefix.reset();
                        count = window_size(path);
                    }
                }
                fs::create_directories(directory);
                auto window = path.last(count + 1);
                require(replayed || count <= snap::window_blocks, "missing rolling snapshot base");
                auto apply = [&](size_t i, View list) {
                    check();
                    Store delta;
                    delta.load = load;
                    advance(delta, window[i], window[i + 1], list);
                    if (!delta.writes.empty())
                        persist(delta);
                };
                auto lists = access_lists(window.subspan(1), prefix, apply);
                if (!replayed)
                    ranges(window.front().state_root);
                alternate.reset();
                for (size_t i = 0; i < lists.size(); ++i)
                    apply(count - lists.size() + i, lists[i]);
                result.access_lists = std::move(lists);
                return result;
            } catch (const Unavailable &) {
                objects = {};
                only_cached_ranges = false;
                directory = result.directories.front();
            }
        }
        fs::create_directories(directory);
        try {
            ranges(path.back().state_root);
            // This also covers Snap/1 and fallback after a missing BAL.
            // Losing this hint on a crash only costs another download.
            std::ofstream marker(pivot_marker(directory, path.back()), std::ios::app);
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
