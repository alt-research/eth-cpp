#include "history.hpp"
#include "import_cache.hpp"
#include "peer.hpp"
#include "snap_batch.hpp"
#include "snap_sync.hpp"
#include <atomic>
#include <charconv>
#include <cinttypes>
#include <cstdio>
#include <filesystem>
#include <map>
#include <openssl/evp.h>
#include <span>
#include <sstream>
#include <system_error>
#include <thread>
#include <tuple>
#include <unordered_map>
#include <unordered_set>
#include <zlib.h>
namespace eth {
namespace wire {
// ETH supplies each body as a raw RLP list. Replace its outer prefix
// with the block prefix and header, copying the body payload only once.
bytes join_block_body(const Header &h, View &bodies) {
    const auto body = sublist(bodies);
    const auto header = h.encode();
    const auto size = header.size() + body.size();
    const auto prefix = rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(size);
    bytes block;
    block.reserve(prefix.size() + size);
    block += prefix;
    block += header;
    block += body;
    return block;
}
} // namespace wire
namespace {
namespace fs = std::filesystem;
using wire::Peer;

// Walk backwards from one operator-selected mainnet anchor. Keep the oldest
// window in memory and stage newer windows in an anonymous temporary file.
// Only offsets and the trusted hash at each boundary grow with the range.
class MainnetWindows {
    struct Window {
        long offset;
        size_t length;
        Hash tip;
    };
    struct CloseFile {
        void operator()(std::FILE *stream) const noexcept { std::fclose(stream); }
    };
    std::vector<Window> saved;
    std::unique_ptr<std::FILE, CloseFile> file;

  public:
    static constexpr size_t width = 1024;
    bool empty() const { return saved.empty(); }
    size_t count() const { return saved.size() * width; }
    Hash tip() const { return saved.front().tip; }
    void stage(const std::vector<Header> &path) {
        if (!file)
            file.reset(std::tmpfile());
        const auto offset = file ? std::ftell(file.get()) : -1L;
        if (offset < 0)
            throw Missing("cannot open temporary header storage");
        bytes encoded;
        for (auto it = path.rbegin(); it != path.rend(); ++it)
            encoded += it->encode();
        if (std::fwrite(encoded.data(), 1, encoded.size(), file.get()) != encoded.size())
            throw Missing("cannot stage mainnet headers");
        saved.push_back({offset, encoded.size(), path.front().hash});
    }
    void restore(std::vector<Header> &path, const Chain &chain) {
        const auto window = saved.back();
        bytes encoded(window.length, 0);
        if (std::fseek(file.get(), window.offset, SEEK_SET) != 0 ||
            std::fread(encoded.data(), 1, encoded.size(), file.get()) != encoded.size())
            throw Missing("cannot read staged mainnet headers");
        auto parent = path.back();
        path.clear();
        View input{encoded};
        while (!input.empty()) {
            auto h = Header::decode(take(input).raw, chain);
            validate_header(h, parent, chain);
            parent = h;
            path.push_back(std::move(h));
        }
        require(path.size() == width && path.back().hash == window.tip, "staged header mismatch");
        saved.pop_back();
    }
};

struct Download {
    struct NoPeers : Missing {
        NoPeers() : Missing("no remaining peers for missing blocks") {}
    };
    Database &db;
    Header genesis;
    fs::path cache;
    std::string binary;
    std::vector<std::string> peers;
    size_t next = 0;
    std::unique_ptr<Peer> current;

    std::mutex *db_lock = nullptr;
    std::stop_token stop{};
    PeerForks forks{};
    const wire::Sessions *sessions = nullptr;
    std::shared_ptr<wire::Queries> active{};
    bool snap_bootstrap = false;
    unsigned max_snapshot = 2;
    std::vector<std::string> header_misses{};
    std::shared_ptr<const wire::SyncBlock> advertised{};
    wire::PoolReply pool_reply{};
    // One extra dial per configured endpoint for the whole mainnet
    // extension. Parallel workers and subsequent windows share the limit.
    struct Redials {
        std::mutex mutex;
        std::unordered_set<std::string> used;
        bool claim(const std::string &name) {
            std::lock_guard guard(mutex);
            return used.insert(name).second;
        }
    };
    Redials *redials = nullptr;
    // ETH range announcements can lag the actual head. Avoid addition
    // at an untrusted uint64 limit when checking this allowance.
    static constexpr uint64_t slack = 64;
    static constexpr size_t max_cached_block = 8 << 20;
    static constexpr int64_t max_extension = 1024;
    std::unique_lock<std::mutex> guard() const {
        if (stop.stop_requested())
            throw Missing("sync stopped");
        if (db_lock)
            return std::unique_lock<std::mutex>(*db_lock);
        return {};
    }
    std::optional<Header> known(const Hash &id) {
        auto lock = guard();
        if (!db.has(id))
            return {};
        return db.header(id);
    }
    std::unique_ptr<Peer> connect_peer(const std::string &url) const {
        auto tip = advertised ? &advertised->header : &genesis;
        auto peer = std::make_unique<Peer>(binary, url, genesis, db.chain.id, tip, -1, View{}, forks,
                                           max_snapshot, stop, std::function<bool(View)>{},
                                           uint64_t(tip->number));
        peer->sync_block = advertised;
        peer->transport.pool_reply = pool_reply;
        return peer;
    }
    // BAL, code and storage gaps can be provider-specific. Keep the primary and
    // normal failover order. Allow one extra connection, trying at most
    // three subsequent candidates across this snapshot attempt.
    NextSnapPeer snap_peers(bool spare) const {
        auto limit = spare ? std::min(next + 3, peers.size()) : next;
        return [this, cursor = next, limit](unsigned min_version) mutable -> std::unique_ptr<Peer> {
            while (cursor < limit) {
                if (stop.stop_requested())
                    throw Missing("sync stopped");
                auto &url = peers[cursor++];
                if (url.starts_with("inbound:"))
                    continue;
                try {
                    auto candidate = connect_peer(url);
                    if (candidate->snapshot >= min_version)
                        return candidate;
                } catch (const Invalid &err) {
                    std::cerr << "unavailable Snap peer (" << err.what() << ")\n";
                }
            }
            return {};
        };
    }
    // Return false if a reserved interval needs a new plan after redial.
    template <bool reuse = false, class F> bool attempt(F action, bool reserved = false) {
        while (current || active || next < peers.size()) {
            if (stop.stop_requested())
                throw Missing("sync stopped");
            try {
                if (!current && !active) {
                    auto &url = peers[next++];
                    if (reuse && sessions) {
                        auto lock = guard();
                        auto it = sessions->find(url);
                        if (it != sessions->end())
                            active = it->second.lock();
                    }
                    if (!active && url.starts_with("inbound:"))
                        continue;
                    if (!active)
                        current = connect_peer(url);
                }
                if constexpr (reuse) {
                    if (active) {
                        action(*active);
                        return true;
                    }
                }
                try {
                    action(*current);
                    return true;
                } catch (const wire::Interrupted &) {
                    if (!redials || !next || !redials->claim(peers[next - 1]))
                        throw;
                    // Release the old slot first. Authenticate the same
                    // configured peer and check its fresh chain and fork.
                    current.reset();
                    if (stop.stop_requested())
                        throw Missing("sync stopped");
                    std::fprintf(stderr, "reconnecting interrupted mainnet peer\n");
                    current = connect_peer(peers[next - 1]);
                    if (reserved)
                        return false;
                }
            } catch (const Invalid &err) {
                std::fprintf(stderr, "switching peer (%s)\n", err.what());
                current.reset();
                active.reset();
            }
        }
        throw NoPeers{};
    }
    fs::path file(const Hash &id) const { return cache / (hex_data(id) + ".rlp"); }
    // Raw downloads and committed archive repairs take precedence. Keep
    // the chosen path for disposal so a sibling is never removed by mistake.
    struct CachedFile {
        fs::path path;
        uintmax_t size;
        bool gzip;
        explicit operator bool() const { return !path.empty(); }
    };
    CachedFile cached_file(const Hash &id) const {
        // Use the size probe as the existence check. Never carry the
        // metadata across a network request or a later import pass.
        CachedFile entry{file(id), 0, false};
        std::error_code error;
        entry.size = fs::file_size(entry.path, error);
        if (error == std::errc::no_such_file_or_directory) {
            entry.path += ".gz";
            entry.gzip = true;
            entry.size = fs::file_size(entry.path, error);
            if (error == std::errc::no_such_file_or_directory)
                return {};
        }
        if (error)
            throw fs::filesystem_error("cannot size cached block", entry.path, error);
        return entry;
    }
    static bytes read_block(const CachedFile &entry) {
        if (!entry)
            throw Missing("missing cached block");
        const auto size = entry.size;
        require(size <= max_cached_block, "oversized cached block");
        std::ifstream in(entry.path, std::ios::binary);
        bytes data(size, 0);
        if (!in.read(reinterpret_cast<char *>(data.data()), data.size()))
            throw Missing("short cached block");
        if (!entry.gzip)
            return data;
        if (in.peek() != std::char_traits<char>::eof() || in.bad())
            throw Missing("changed cached gzip block");

        // ISIZE is only an allocation bound. Require gzip framing, CRC,
        // exact decoded length and complete consumption of a single member.
        require(size >= 18, "invalid cached gzip block");
        const auto *tail = data.data() + size - 4;
        const auto length = uint32_t(tail[0]) | (uint32_t(tail[1]) << 8) |
                            (uint32_t(tail[2]) << 16) | (uint32_t(tail[3]) << 24);
        require(length <= max_cached_block, "oversized cached gzip block");
        require(length != 0, "invalid cached gzip block");
        bytes raw(length, 0);
        z_stream stream{};
        stream.next_in = data.data();
        stream.avail_in = static_cast<uInt>(data.size());
        stream.next_out = raw.data();
        stream.avail_out = static_cast<uInt>(raw.size());
        if (inflateInit2(&stream, MAX_WBITS + 16) != Z_OK)
            throw Missing("cannot initialize cached gzip reader");
        const int status = inflate(&stream, Z_FINISH);
        const int closed = inflateEnd(&stream);
        if (closed != Z_OK || status == Z_MEM_ERROR || status == Z_STREAM_ERROR)
            throw Missing("cached gzip reader failed");
        require(status == Z_STREAM_END && stream.avail_in == 0 && stream.avail_out == 0,
                "invalid cached gzip block");
        return raw;
    }
    bytes read_block(const Hash &id) const { return read_block(cached_file(id)); }
    Block checked_block(const Hash &id, View raw) const {
        auto b = Block::decode(raw, db.chain);
        require(b.h.hash == id && ordered_root(b.txs) == b.h.tx_root &&
                    (b.h.rev < Revision::SHANGHAI ||
                     withdrawal_root(b.h.withdrawals) == b.h.withdrawal_root),
                "body does not match header");
        return b;
    }
    bytes checked_body(const Header &h, View &bodies) const {
        auto raw = wire::join_block_body(h, bodies);
        checked_block(h.hash, raw);
        return raw;
    }
    struct BodyRoots {
        Hash transactions, ommers;
        std::optional<Hash> withdrawals;
        bool operator==(const BodyRoots &) const = default;
    };
    static BodyRoots roots(const Header &h) {
        return {h.tx_root, h.ommers_hash,
                h.rev >= Revision::SHANGHAI ? std::optional(h.withdrawal_root) : std::nullopt};
    }
    // Only a lookup key. checked_body still decodes the exact block and
    // verifies all commitments and fork-specific rules before staging it.
    static BodyRoots roots(View packet) {
        auto fields = sublist(packet);
        auto root = [](View entries) {
            std::vector<bytes> leaves;
            while (!entries.empty()) {
                auto item = take(entries);
                // Legacy transactions and withdrawals are RLP lists.
                // Typed transactions commit to the unwrapped envelope.
                leaves.emplace_back(item.is_list ? item.raw : item.payload);
            }
            return ordered_root(leaves);
        };
        auto transactions = root(sublist(fields));
        BodyRoots result{transactions, digest(take(fields).raw), {}};
        if (!fields.empty())
            result.withdrawals = root(sublist(fields));
        require(fields.empty(), "block tail");
        return result;
    }
    // Ethrex, Besu and Nethermind omit unavailable hashes in place.
    // Walk this request once in order, never searching beyond its end.
    // Stage the entire shifted suffix before caching any part of it.
    size_t compacted(auto &peer, std::span<const Header> request, size_t first, View suffix) const {
        std::vector<std::pair<size_t, bytes>> staged;
        std::optional<size_t> ambiguous;
        size_t pos = first;
        while (!suffix.empty()) {
            if (pos == request.size())
                return 0;
            const auto key = roots(suffix);
            const auto start = pos;
            while (pos < request.size() && roots(request[pos]) != key) {
                // A preceding body can also fit a missing height, e.g.
                // several empty blocks. Do not guess where the gap was.
                if (start && roots(request[start - 1]) == roots(request[pos])) {
                    if (ambiguous)
                        return 0;
                    ambiguous = pos;
                }
                ++pos;
            }
            if (pos == first || pos == request.size())
                return 0;
            staged.emplace_back(pos, checked_body(request[pos], suffix));
            ++pos;
        }
        if (ambiguous) {
            const auto &h = request[*ambiguous];
            auto reply = peer.query(5, list(rlp::encode(h.hash)), stop);
            View item{reply};
            if (!item.empty()) {
                staged.emplace_back(*ambiguous, checked_body(h, item));
                require(item.empty(), "too many bodies");
            }
        }
        for (const auto &[index, raw] : staged)
            save(request[index].hash, raw);
        return pos;
    }
    // Only the node's disposable cache permits discarding invalid files.
    // A mainnet archive must retain them until a replacement is committed.
    void discard(const Hash &id, const CachedFile &entry, const Invalid &err) const {
        std::cerr << "discarding damaged cached block " << hex_data(id) << " (" << err.what() << ")\n";
        fs::remove(entry.path);
    }
    std::optional<Block> recover(const Hash &id) const {
        // A bad raw entry may hide a valid compressed copy. Check both
        // before requesting a replacement from the network.
        for (auto entry = cached_file(id); entry; entry = cached_file(id)) {
            try {
                return checked_block(id, read_block(entry));
            } catch (const Invalid &err) {
                discard(id, entry, err);
            }
        }
        return {};
    }
    void save(const Hash &id, View data) const {
        auto path = file(id);
        auto temp = path.string() + ".part";
        std::ofstream out;
        out.exceptions(std::ios::failbit | std::ios::badbit);
        out.open(temp, std::ios::binary | std::ios::trunc);
        out.write(reinterpret_cast<const char *>(data.data()), data.size());
        out.close();
        fs::rename(temp, path);
    }

    // Hashes are walked *backwards* from an external forkchoice anchor.
    // No peer can choose the branch by advertising a taller chain.
    std::vector<Header> headers(int64_t height, Hash id, bool defer_validation = false,
                                const Header *ancestor = nullptr, MainnetWindows *windows = nullptr,
                                bool archive = false) {
        std::vector<Header> path;
        const auto first_pass = peers.size();
        std::multimap<uint64_t, std::string, std::greater<>> postponed, eligible;
        auto remember = [&](const Header &h) {
            if (windows && !path.empty()) {
                validate_header(path.back(), h, db.chain);
                if (path.size() == MainnetWindows::width) {
                    windows->stage(path);
                    path.clear();
                }
            }
            path.push_back(h);
        };
        std::optional<Header> found;
        // For a moving Snap target, prove a bounded extension of the exact
        // branch we downloaded. A different branch needs a new pivot.
        auto lookup = [&](const Hash &hash) -> std::optional<Header> {
            if (ancestor && ancestor->hash == hash)
                return *ancestor;
            return known(hash);
        };
        while (!(found = lookup(id))) {
            if (ancestor && !path.empty() &&
                (height <= ancestor->number ||
                 (!windows && path.front().number - ancestor->number > max_extension)))
                return {};
            require(height != 0, "chain does not connect to local genesis");
            if (auto entry = cached_file(id)) {
                std::optional<Header> cached;
                try {
                    auto data = read_block(entry);
                    auto fields = single_list(data);
                    auto h = Header::decode(take(fields).raw, db.chain);
                    require(h.hash == id, "wrong cached header");
                    cached = std::move(h);
                } catch (const Invalid &err) {
                    if (db_lock) {
                        discard(id, entry, err);
                        continue;
                    }
                    if (!archive)
                        throw;
                    // Keep the original. Ask for this exact hash below.
                }
                if (cached) {
                    if (height < 0)
                        height = cached->number;
                    require(cached->number > 0 && (defer_validation || cached->number == height),
                            "wrong cached header");
                    remember(*cached);
                    id = cached->parent_hash;
                    --height;
                    continue;
                }
            }
            auto receive = [&](auto &peer) {
                const auto count = height < 0 ? 1 : height - (ancestor ? ancestor->number : 0);
                auto n = std::min<uint64_t>(count, 192);
                auto request = rlp::encode_tuple(id, n, uint64_t{0}, uint64_t{1});
                auto data = peer.query(3, request, stop);
                // Keep verified progress across intermittent empty replies from
                // the sole live session. Always prefer another peer if available.
                for (unsigned retry = 0; active && data.empty() && next == peers.size() && retry < 16 &&
                                         !stop.stop_requested();
                     ++retry) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(50));
                    data = peer.query(3, request, stop);
                }
                if (data.empty() && (active || archive) && (next < peers.size() || !eligible.empty())) {
                    if (archive && next <= first_pass) {
                        // Prefer shorter peers as we descend through their
                        // advertised tips. A miss at or below the tip is a
                        // weaker lead, but may still cover older ancestry.
                        auto tip = peer.range.last;
                        postponed.emplace(tip < uint64_t(height) ? tip : 0, peers[next - 1]);
                    } else
                        header_misses.push_back(peers[next - 1]);
                }
                require(!data.empty(), "empty header reply");
                View items{data};
                while (!items.empty()) {
                    require(n-- > 0, "too many headers");
                    auto h = Header::decode(take(items).raw, db.chain);
                    require(h.hash == id && h.number > 0, "unexpected header hash");
                    if (height < 0)
                        height = h.number;
                    require(defer_validation || (h.number == height && h.extra_data.size() <= 32),
                            "disconnected header");
                    remember(h);
                    id = h.parent_hash;
                    --height;
                    // A reply can extend beyond the common ancestor on a short catch-up.
                    if (!items.empty() && lookup(id))
                        break;
                }
            };
            try {
                attempt<true>(receive);
            } catch (const NoPeers &) {
                if (eligible.empty())
                    throw;
                // Only consume a retry after all unvisited peers miss.
                // A newly eligible archive may outrank earlier misses.
                auto retry = eligible.extract(eligible.begin());
                peers.push_back(std::move(retry.mapped()));
                continue;
            }
            // First-pass misses become eligible once, only after the
            // reverse walk has advanced to a different parent hash.
            eligible.merge(postponed);
        }
        if (ancestor &&
            (found->hash != ancestor->hash || (!windows && path.size() > size_t(max_extension))))
            return {};
        auto parent = *found;
        require(defer_validation || height < 0 || parent.number == height, "wrong anchor height");
        std::reverse(path.begin(), path.end());
        if (defer_validation)
            return path;
        for (auto &h : path) {
            validate_header(h, parent, db.chain);
            parent = h;
        }
        if (archive && current && next > 1) {
            for (auto &[_, name] : eligible)
                peers.push_back(std::move(name));
            prioritize_header_peer();
        }
        return path;
    }
    // A shorter chain can lack the target header and still serve an
    // earlier body interval. Keep valid misses, excluding malformed
    // responses and failed handshakes, behind the successful provider.
    void prioritize_header_peer() {
        peers.erase(peers.begin(), peers.begin() + (next - 1));
        peers.insert(peers.end(), header_misses.begin(), header_misses.end());
        header_misses.clear();
        next = 1;
    }
    // A live peer missing one hash can still fill a later gap. Remember
    // only valid empty replies, in request order, on the first pass.
    // Retry existing sessions directly without redialing or rescanning peers.
    struct SparseRepair {
        unsigned &remaining;
        std::vector<std::pair<size_t, std::shared_ptr<wire::Queries>>> misses{};
        size_t cursor = 0;

        void miss(size_t pos, const std::shared_ptr<wire::Queries> &channel) {
            if (channel && !cursor && misses.size() < remaining)
                misses.emplace_back(pos, channel);
        }
        std::shared_ptr<wire::Queries> retry(size_t pos) {
            if (!remaining || cursor == misses.size() || misses[cursor].first >= pos)
                return {};
            --remaining;
            return std::move(misses[cursor++].second);
        }
    };
    // A reserved range may shrink between replies, including when the
    // peer returned only part of a batch. Return false to request a replan.
    bool fetch(std::span<const Header> path, size_t limit = 64,
               const wire::BlockRange *reserved = nullptr, bool *deferred = nullptr,
               SparseRepair *repair = nullptr) {
        // A Snap pivot skips execution of older bodies. A dedicated
        // full-sync restart can also encounter the same interrupted cache.
        // Check staged files while the provider can still replace them.
        const bool verify_cache = snap_bootstrap || (db_lock && reserved && current);
        size_t i = 0;
        while (i < path.size()) {
            if (verify_cache ? recover(path[i].hash).has_value() : bool(cached_file(path[i].hash))) {
                ++i;
                continue;
            }
            if (reserved && (active || current)) {
                auto lock = guard();
                const auto &live = active ? active->range : current->range;
                if (live.first > uint64_t(path[i].number) ||
                    (live.last < reserved->last && live.last < uint64_t(path.back().number)))
                    return false;
            }
            bool empty = false;
            // The first missing hash was probed above. A retry after a
            // partial response may start farther along the same range.
            const auto missing = i;
            auto receive = [&](auto &peer) {
                empty = false;
                bytes hashes;
                const auto begin = i;
                auto end = i;
                while (end < path.size() && end - i < limit &&
                       (end == missing || !cached_file(path[end].hash)))
                    hashes += rlp::encode(path[end++].hash);
                auto data = peer.query(5, list(hashes), stop);
                if (repair && data.empty()) {
                    empty = true;
                    repair->miss(i, active);
                }
                // Geth stops at the first unavailable hash. A live session
                // missing even the last body of its batch can still serve
                // another batch or repair a different provider's gap.
                // A dedicated archive dial only needs the suffix retry.
                if (data.empty() && deferred && !*deferred && (active || i + 1 < path.size())) {
                    *deferred = true;
                    ++i;
                    return;
                }
                require(!data.empty(), "empty body reply");
                View bodies{data};
                while (!bodies.empty()) {
                    require(i < end, "too many bodies");
                    auto &h = path[i];
                    auto suffix = bodies;
                    bytes raw;
                    try {
                        raw = checked_body(h, bodies);
                    } catch (const Invalid &) {
                        // Only a scheduler with a separate gap repair pass
                        // can safely defer a hole. Share its single recovery
                        // budget with the empty reply path.
                        if (!deferred || *deferred || i + 1 == end)
                            throw;
                        auto next = compacted(peer, path.subspan(begin, end - begin), i - begin, suffix);
                        if (!next)
                            throw;
                        *deferred = true;
                        i = begin + next;
                        break;
                    }
                    save(h.hash, raw);
                    ++i;
                }
                std::fprintf(stderr, "downloaded through %" PRId64 "\n", path[i - 1].number);
            };
            try {
                if (!attempt<true>(receive, reserved != nullptr))
                    return false;
            } catch (const NoPeers &) {
                // Only a later miss may reactivate an earlier session.
                // Never turn a malformed or interrupted reply into a hit.
                if (!repair || !empty || !(active = repair->retry(i)))
                    throw;
            }
        }
        return true;
    }

    // A dedicated peer can serve all headers but only retain recent bodies.
    // Visit the configured providers once per window, including shorter
    // chains that could not serve the target header.
    bool dedicated_bodies(std::span<const Header> path, size_t connections, bool archive = false) {
        // A sole archive provider can still stage a verified suffix for
        // a restart with a peer that has only the missing prefix or gap.
        if (!current || path.empty() || (!archive && (!db_lock || peers.size() < 2)))
            return false;
        if (sessions) {
            auto lock = guard();
            if (!sessions->empty())
                return false; // No competing dials during persistent sync.
        }
        // With one slot even a full-range archive provider may need a
        // handoff for a hash unavailable inside its advertised interval.
        if ((!archive || connections > 1) && current->range.first <= uint64_t(path.front().number) &&
            current->range.last >= uint64_t(path.back().number))
            return false;
        const auto primary = next - 1;
        auto cached = [&](const Header &h) {
            if (stop.stop_requested())
                throw Missing("sync stopped");
            // MainnetCache rechecks old entries on read and never unlinks
            // a damaged file before its replacement commits.
            return archive ? bool(cached_file(h.hash)) : recover(h.hash).has_value();
        };
        // Trim available edges, leaving interior gaps for later providers.
        auto trim = [&] {
            while (!path.empty() && cached(path.front()))
                path = path.subspan(1);
            while (!path.empty() && cached(path.back()))
                path = path.first(path.size() - 1);
        };
        auto supply = [&](std::unique_ptr<Peer> &source, const std::string &name, bool allow_lag) {
            bool deferred = false;
            for (unsigned plan = 0; plan < 2 && !path.empty(); ++plan) {
                const auto available = source->range;
                auto first = uint64_t(path.front().number), last = uint64_t(path.back().number);
                auto begin = std::max(first, available.first), end = std::min(last, available.last);
                // Only extend an initial estimate. A subsequent update
                // that moved the boundary overrides a stale tip estimate.
                if (allow_lag && !plan && last - end <= slack)
                    end = last;
                if (begin > end)
                    return;
                auto span = path.subspan(begin - first, end - begin + 1);
                Download worker{db, genesis,           cache,   binary, {},
                                0,  std::move(source), db_lock, stop,   forks};
                if (archive) {
                    worker.peers.push_back(name);
                    worker.next = 1;
                    worker.advertised = advertised;
                    worker.max_snapshot = max_snapshot;
                    worker.redials = redials;
                }
                bool complete = false;
                try {
                    complete = worker.fetch(span, 128, &available, archive ? &deferred : nullptr);
                } catch (const NoPeers &) {
                    // Only already checked bodies can survive this failure.
                }
                source = std::move(worker.current);
                if (complete && !deferred && first == begin)
                    path = path.subspan(span.size());
                else if (complete && !deferred && last == end)
                    path = path.first(path.size() - span.size());
                trim();
                if (!source)
                    return;
                // A live peer can backfill older history or advance its
                // tip during a successful batch. Reuse the same connection
                // for one more plan, restricted to the missing interval.
                const bool expanded =
                    source->range.first < available.first || source->range.last > available.last;
                if (complete && !expanded)
                    return;
            }
        };
        trim();
        supply(current, peers[primary], true);
        // Preserve the tip connection for any late fork-choice extension
        // when possible. With a single slot, release it before redialing.
        if (connections == 1 && !path.empty())
            current.reset();
        for (size_t n = 1; n < peers.size() && !path.empty(); ++n) {
            if (stop.stop_requested())
                throw Missing("sync stopped");
            const auto &name = peers[(primary + n) % peers.size()];
            try {
                auto other = connect_peer(name);
                const auto offered = other->range;
                supply(other, name, !archive);
                // Prefer exact archive ranges. The last secondary may have
                // advanced since Status without sending a BlockRangeUpdate.
                // Probe one already anchored header on this same connection
                // before requesting bodies beyond its advertised tip.
                if (!archive || n + 1 != peers.size() || !other || path.empty() ||
                    uint64_t(path.front().number) <= offered.last ||
                    uint64_t(path.back().number) - offered.last > slack)
                    continue;
                auto unchanged = [&] {
                    return other->range.first == offered.first && other->range.last == offered.last &&
                           other->range.head == offered.head;
                };
                if (!unchanged())
                    continue;
                const auto &tip = path.back();
                auto request = rlp::encode_tuple(tip.hash, uint64_t{1}, uint64_t{0}, uint64_t{1});
                auto header = other->query(3, std::move(request), stop);
                if (header.empty())
                    continue;
                require(header == tip.encode(), "unexpected archive tip probe");
                // A range change during the probe overrides any estimate.
                // Bodies still follow the normal commitment checks.
                supply(other, name, unchanged());
            } catch (const Invalid &err) {
                std::fprintf(stderr, "unavailable body provider (%s)\n", err.what());
            }
        }
        if (!current)
            next = primary;
        if (!path.empty())
            throw NoPeers{};
        return true;
    }

    // Headers remain available below the advertised history floor. A
    // channel that served the head may need another peer's older bodies.
    // Snapshot both endpoints under the node lock and plan only disjoint
    // spans. Never hold the node lock while waiting for network traffic.
    bool ranged_bodies(std::span<const Header> path, size_t connections, bool refresh = true) {
        if (!sessions || !active || path.empty())
            return false;
        struct Provider {
            std::string name;
            std::shared_ptr<wire::Queries> channel;
            wire::BlockRange range;
            std::vector<std::span<const Header>> requests;
            bool failed = false, moved = false;
            std::span<const Header> sparse{};
        };
        const auto original = path;
        const auto start = next - 1;
        std::vector<Provider> providers;
        {
            auto lock = guard();
            for (auto i = start; i < peers.size(); ++i) {
                auto it = sessions->find(peers[i]);
                if (it != sessions->end())
                    if (auto q = it->second.lock())
                        providers.push_back({peers[i], q, q->range, {}});
            }
        }
        if (providers.size() < 2)
            return false;
        constexpr size_t batch = 128;
        // Prefer an exact advertised range. If all heads lag, allow the
        // same 64-block delay as Geth. Neither status nor a range update
        // authorizes a block hash. All requests use the anchored headers.
        while (!path.empty()) {
            if (stop.stop_requested())
                throw Missing("sync stopped");
            auto height = uint64_t(path.front().number);
            Provider *best = nullptr;
            std::tuple<bool, size_t, std::ptrdiff_t> priority{};
            auto next_floor = UINT64_MAX;
            for (auto &p : providers) {
                if (height < p.range.first) {
                    next_floor = std::min(next_floor, p.range.first);
                    continue;
                }
                auto last = p.range.last;
                bool exact = height <= last;
                if (!exact && height - last > slack)
                    continue;
                uint64_t remaining = exact ? last - height : slack - (height - last);
                size_t n = std::min(batch, path.size());
                if (remaining < n - 1)
                    n = remaining + 1;
                // For equal coverage prefer the less loaded session.
                auto offer = std::tuple{exact, n, -std::ssize(p.requests)};
                if (offer > priority) {
                    best = &p;
                    priority = offer;
                }
            }
            if (!best)
                return false; // Incomplete coverage. Retain ordinary peer failover.
            auto count = std::get<1>(priority);
            if (height > best->range.last)
                count = std::min<uint64_t>(count, next_floor - height);
            best->requests.push_back(path.first(count));
            path = path.subspan(count);
        }
        parallel_for(providers.size(), unsigned(connections), [&](size_t i) {
            auto &p = providers[i];
            Download worker{db, genesis, cache, binary, {},      0,
                            {}, db_lock, stop,  forks,  nullptr, p.channel};
            try {
                bool deferred = false;
                for (auto request : p.requests) {
                    if (!worker.fetch(request, batch, refresh ? &p.range : nullptr, &deferred)) {
                        p.moved = true;
                        return;
                    }
                    if (deferred && p.sparse.empty())
                        p.sparse = request;
                }
            } catch (const NoPeers &) {
                p.failed = true;
            }
        });
        if (stop.stop_requested())
            throw Missing("sync stopped");
        // A rewind or pruning update during the transfer can move the
        // boundary. Reassign at most once, after every writer has joined.
        bool moved = std::any_of(providers.begin(), providers.end(), [](auto &p) { return p.moved; });
        if (moved && std::none_of(providers.begin(), providers.end(), [](auto &p) { return p.failed; }))
            return ranged_bodies(original, connections, false);
        active.reset();
        // Retain verified cache files. Let ordinary failover handle
        // remaining gaps, excluding failed sessions.
        next = start;
        bool complete = !moved;
        for (auto &p : providers)
            if (p.failed) {
                std::erase(peers, p.name);
                complete = false;
            }
        if (!complete)
            return false;
        // One sparse batch per provider. After the writers join, fetch only
        // the missing hashes from other peers. Two sessions can fill each
        // other's gaps. Repair itself must finish or fail over, never defer.
        // Share the extra attempts across the whole window, even if many
        // providers each left dozens of separate gaps.
        unsigned retries = 4;
        for (const auto &p : providers) {
            if (p.sparse.empty())
                continue;
            Download repair{db, genesis, cache, binary, {}, 0, {}, db_lock, stop, forks, sessions};
            repair.max_snapshot = max_snapshot;
            repair.pool_reply = pool_reply;
            for (auto i = start; i < peers.size(); ++i)
                if (peers[i] != p.name)
                    repair.peers.push_back(peers[i]);
            SparseRepair gaps{retries};
            repair.fetch(p.sparse, batch, nullptr, nullptr, &gaps);
        }
        return true;
    }

    // Headers already bind each body to a unique position on the requested
    // branch. Sessions write disjoint cache files. Only the importer writes DB
    // state, in chain order, after each body has passed the root checks.
    void bodies(std::span<const Header> path, size_t connections, bool keep_session = false,
                bool archive = false) {
        if (active && !header_misses.empty())
            prioritize_header_peer();
        auto plan = [&](size_t slots) {
            // A restored window or a retry after parallel workers have
            // joined may no longer have its header connection.
            if (archive && !peers.empty() && !current)
                attempt([](Peer &) {});
            return dedicated_bodies(path, slots, archive);
        };
        if (plan(connections) || ranged_bodies(path, connections))
            return;
        constexpr size_t chunk = 64;
        auto first = current || active ? next - 1 : next;
        auto workers = std::min({connections, peers.size() - first, (path.size() + chunk - 1) / chunk});
        if (workers < 2) {
            // A small full-range window can fit in a single chunk.
            if (archive && connections > 1 && plan(1))
                return;
            fetch(path);
            if (!keep_session) {
                current.reset();
                active.reset();
            }
            return;
        }
        std::atomic_size_t cursor{};
        std::atomic_bool incomplete{};
        parallel_for(workers, unsigned(workers), [&](size_t t) {
            Download worker{db, genesis, cache, binary, {}, 0, {}, db_lock, stop, forks, sessions};
            worker.max_snapshot = max_snapshot;
            worker.snap_bootstrap = snap_bootstrap;
            worker.advertised = advertised;
            worker.pool_reply = pool_reply;
            worker.redials = redials;
            for (auto i = first + t; i < peers.size(); i += workers)
                worker.peers.push_back(peers[i]);
            if (!t && (current || active)) {
                worker.current = std::move(current);
                worker.active = std::move(active);
                worker.next = 1;
            }
            try {
                while (!stop.stop_requested()) {
                    auto pos = cursor.fetch_add(chunk);
                    if (pos >= path.size())
                        return;
                    worker.fetch(path.subspan(pos, std::min(chunk, path.size() - pos)));
                }
            } catch (const Missing &) {
                // A peer group can be exhausted even if other peers can serve
                // this range. Reassign gaps only after every writer has joined.
                incomplete = true;
            }
        });
        if (stop.stop_requested())
            throw Missing("sync stopped");
        if (incomplete) {
            next = first;
            if (archive && plan(1))
                return;
            fetch(path);
            current.reset();
        }
    }
};

// An operator's archive cache can contain the only copy of a historical
// block. Repair in memory and only replace a file after the containing group
// commits. The reader owns the window. At most two groups of hashes are
// shared between the importer and its one lookahead thread.
class MainnetCache {
    Download &dl;
    std::vector<bool> reused;
    std::mutex lock;
    std::unordered_set<Hash> repairs;

  public:
    explicit MainnetCache(Download &source) : dl(source) {}
    bool online() const { return !dl.peers.empty(); }
    void bodies(const std::vector<Header> &path, size_t connections, bool more) {
        // Fresh downloads already passed checked_body. Only old entries
        // need a separate commitment check to decide whether to retry.
        reused.clear();
        if (online())
            for (const auto &h : path)
                reused.push_back(bool(dl.cached_file(h.hash)));
        if (online() && std::find(reused.begin(), reused.end(), false) == reused.end())
            return;
        // Keep a live provider for late repairs or another body window.
        dl.bodies(path, connections,
                  more || std::find(reused.begin(), reused.end(), true) != reused.end(), true);
    }
    bytes read(const Header &h, size_t index) {
        if (!online() || !reused[index])
            return dl.read_block(h.hash);
        try {
            auto data = dl.read_block(h.hash);
            dl.checked_block(h.hash, data);
            return data;
        } catch (const Invalid &err) {
            std::fprintf(stderr, "retrying cached block %" PRId64 " (%s)\n", h.number, err.what());
        }
        // Providers skipped for an earlier hole may be the only source
        // of this height. Keep the live session first, then try each once.
        if (!dl.current)
            dl.next = 0;
        else if (dl.next > 1) {
            std::rotate(dl.peers.begin(), dl.peers.begin() + (dl.next - 1), dl.peers.end());
            dl.next = 1;
        }
        bytes raw;
        dl.attempt([&](Peer &peer) {
            auto height = uint64_t(h.number);
            if (dl.peers.size() > 1)
                require(height >= peer.range.first &&
                            (height <= peer.range.last || height - peer.range.last <= Download::slack),
                        "peer outside repair range");
            auto packet = peer.query(5, list(rlp::encode(h.hash)));
            View bodies{packet};
            require(!bodies.empty(), "empty body reply");
            raw = dl.checked_body(h, bodies);
            require(bodies.empty() && raw.size() <= Download::max_cached_block,
                    "invalid replacement body reply");
        });
        std::lock_guard guard(lock);
        repairs.insert(h.hash);
        return raw;
    }

    void publish(const std::vector<Block> &group) {
        std::lock_guard guard(lock);
        if (repairs.empty())
            return;
        for (auto &block : group) {
            if (!repairs.erase(block.h.hash))
                continue;
            auto path = dl.file(block.h.hash);
            auto temp = path.string() + ".repair";
            auto data = block.encode();
            // Exclusive creation keeps a pre-existing file or link intact.
            if (auto out = std::fopen(temp.c_str(), "wbx")) {
                auto written = std::fwrite(data.data(), 1, data.size(), out);
                if (std::fclose(out) == 0 && written == data.size() &&
                    std::rename(temp.c_str(), path.c_str()) == 0)
                    continue;
                std::remove(temp.c_str());
            }
            throw Missing("archive committed through " + std::to_string(group.back().h.number) +
                          ", cannot replace cached block " + path.string());
        }
    }
};

int64_t decimal(const std::string &s) {
    int64_t v{};
    auto [p, e] = std::from_chars(s.data(), s.data() + s.size(), v);
    require(e == std::errc() && p == s.data() + s.size() && v >= 0, "bad decimal value");
    return v;
}
} // namespace

Hash Node::sync_target() const {
    return wanted.is_null() ? Hash{} : field<Hash>(wanted.at("headBlockHash"));
}
void Node::import_peer_block(Block &b) {
    if (db.has(b.h.hash))
        return;
    auto parent = db.header(b.h.parent_hash);
    auto history = db.history(parent);
    auto state = db.state();
    auto result = execute(state, history, parent, b, db.chain, jobs);
    db.save(b, result, state);
}
void Node::finish_sync(const Hash &target) {
    if (sync_target() != target)
        return; // A newer FCU superseded this request.
    auto result = choose(Json::array({wanted, nullptr}), wanted_version);
    require(result.at("payloadStatus").at("status") == "VALID", "failed peer forkchoice");
}
Node::SyncAnchor Node::sync_anchor(const Hash &target) {
    // The CL can be several blocks ahead of the peers. Capture only the
    // linked hashes under the node lock. resume_payloads still executes each
    // submitted block and checks its independent inclusion list.
    SyncAnchor anchor{target, {}};
    std::unordered_map<Hash, Hash> parents;
    parents.reserve(waiting.size());
    for (const auto &item : waiting)
        parents.emplace(item.header().hash, item.header().parent_hash);
    while (!parents.empty()) {
        auto it = parents.find(anchor.hash);
        if (it == parents.end() || db.has(anchor.hash))
            break;
        anchor.queued.push_back(anchor.hash);
        anchor.hash = it->second;
        parents.erase(it);
    }
    return anchor;
}
static bool committed_body(const Block &b) {
    return ordered_root(b.txs) == b.h.tx_root &&
           (b.h.rev < Revision::SHANGHAI || withdrawal_root(b.h.withdrawals) == b.h.withdrawal_root);
}
// Called under the node lock after all prior blocks were accepted.
void Node::reject_branch(std::span<const Header> path) {
    auto parent = path.front().parent_hash;
    if (db.header(parent).difficulty != 0)
        parent = {};
    for (const auto &h : path) {
        if (rejected.size() == 1024)
            rejected.pop_front();
        rejected.emplace_back(h.hash, parent);
    }
    // A buffered newPayload can extend the rejected branch. Resolve
    // those descendants and clear the corresponding pending forkchoice.
    resume_payloads();
}
void Node::sync_from(const std::function<Block(const Hash &, const Chain &)> &source) {
    auto target = sync_target();
    require(target != Hash{}, "no pending forkchoice");
    std::vector<Block> path;
    auto id = sync_anchor(target).hash;
    while (!db.has(id)) {
        auto b = source(id, db.chain);
        require(b.h.hash == id && b.h.number > 0 &&
                    (path.empty() || b.h.number == path.back().h.number - 1),
                "disconnected peer branch");
        id = b.h.parent_hash;
        path.push_back(std::move(b));
    }
    for (auto it = path.rbegin(); it != path.rend(); ++it) {
        try {
            import_peer_block(*it);
        } catch (const Invalid &err) {
            if (!committed_body(*it))
                throw;
            db.record_bad(*it, err.what());
            std::vector<Header> bad;
            for (; it != path.rend(); ++it)
                bad.push_back(std::move(it->h));
            reject_branch(bad);
            return;
        }
    }
    resume_payloads();
    if (sync_target() == target && db.has(target))
        finish_sync(target);
}
void Node::recover_snapshot_prefix(const std::string &cache) {
    if (use_snap || initialized() || db.state_floor)
        return;
    auto staged = db.staged_snapshot();
    if (!staged)
        return;
    require(staged->size() % 32 == 0, "corrupt snapshot plan");
    auto parent = db.header(db.canonical(0));
    Download dl{db, parent, cache, {}, {}, 0, {}};
    View path{*staged};
    while (!path.empty()) {
        auto id = fixed<Hash>(path.substr(0, 32));
        path.remove_prefix(32);
        auto b = dl.recover(id);
        if (!b)
            break;
        require(b->h.parent_hash == parent.hash, "bad snapshot cache branch");
        import_peer_block(*b);
        parent = b->h;
    }
    if (parent.number) {
        db.choose(parent, db.tag("safe"), db.tag("finalized"));
        pool_remove();
        std::cerr << "re-executed cached snapshot prefix through " << parent.number << "\n";
    }
}
// Recover the executable interval below the Snap pivot from genesis or
// a verified BAL base, without moving the head.
bool Node::restore_snapshot(const Hash &target, const SyncAnchor &anchor, std::span<const Header> path,
                            std::mutex &lock, std::stop_token stop) {
    std::unique_lock guard(lock);
    if (!db.state_floor)
        return true;
    const auto junction = db.header(path.empty() ? anchor.hash : path.front().parent_hash);
    if (junction.number >= db.state_floor)
        return true;
    if (sync_target() != target)
        return false;
    const auto choice = wanted;
    const auto finalized = db.header(db.tag("finalized"));
    require(db.canonical(finalized.number) == finalized.hash, "noncanonical finalized checkpoint");
    const auto safe_id = field<Hash>(choice.at("safeBlockHash"));
    const auto final_id = field<Hash>(choice.at("finalizedBlockHash"));
    // This is an error in a particular FCU, not proof of invalid execution.
    // Report it on resubmission without poisoning later payloads for this hash.
    auto refuse = [&](int code) {
        refused_choice = RefusedChoice{target, safe_id, final_id, finalized.hash, code};
        wanted = nullptr;
        return false;
    };
    const auto start = db.snapshot_replay_floor();
    if (junction.number < finalized.number || junction.number < start)
        return refuse(-38006);
    if (db.canonical(junction.number) != junction.hash)
        return refuse(-38002);
    // Compare safe and finalized positions by ancestry, without trusting
    // the advertised heights of as-yet unexecuted Engine submissions.
    const auto height = junction.number + int64_t(path.size()) + int64_t(anchor.queued.size());
    auto checkpoint = [&](const Hash &id, int64_t fallback) -> int64_t {
        if (id == Hash{})
            return fallback;
        if (id == target)
            return height;
        auto queued = std::find(anchor.queued.begin(), anchor.queued.end(), id);
        if (queued != anchor.queued.end())
            return height - (queued - anchor.queued.begin());
        if (db.has(id)) {
            auto n = db.header(id).number;
            if (n <= junction.number && db.canonical(n) == id)
                return n;
        }
        for (const auto &h : path)
            if (h.hash == id)
                return h.number;
        return -1;
    };
    const auto next_final = checkpoint(final_id, finalized.number);
    if (next_final < finalized.number || checkpoint(safe_id, next_final) < next_final)
        return refuse(-38002);
    sync_start = start;
    const auto pivot = db.state_floor;
    sync_height = pivot;
    const auto pivot_hash = db.canonical(pivot);
    for (;;) {
        if (stop.stop_requested() || wanted != choice || db.tag("finalized") != finalized.hash ||
            db.state_floor != pivot || db.canonical(pivot) != pivot_hash)
            return false;
        sync_current = db.replay_snapshot_batch(jobs, stop);
        if (sync_current == pivot)
            break;
        guard.unlock();
        std::this_thread::yield();
        guard.lock();
    }
    std::cerr << "verified retained snapshot blocks " << start + 1 << " through " << pivot << "\n";
    return true;
}
void Node::sync_network(const std::string &cache, const std::string &peers, const std::string &binary,
                        std::mutex &lock, std::stop_token stop, unsigned connections) {
    std::unique_lock guard(lock);
    auto target = sync_target();
    if (target == Hash{})
        return;
    Download dl{db, db.header(db.canonical(0)), cache, binary, {}, 0, {}, &lock, stop};
    // Only live downloaders have a pool. Its contents can change between an
    // envelope request and GetCells. Restrict workers to in-memory replies
    // and return owned buffers before any socket I/O. All workers join here.
    dl.pool_reply = [this, &lock, stop](uint8_t code, View data, unsigned version, bytes &prefix) {
        require(code == 9 || (code == 20 && version >= 72), "unexpected sync pool request");
        std::lock_guard read(lock);
        if (stop.stop_requested())
            throw Missing("sync stopped");
        return serve_query(code, data, version, prefix);
    };
    db.configuration(&dl.forks);
    const bool bootstrap = use_snap && !db.state_floor && !initialized();
    // A provider that requires a Snap/1-only Hello also needs it on
    // subsequent ETH downloads, including after a persisted pivot.
    dl.max_snapshot = snap_version;
    dl.snap_bootstrap = bootstrap;
    if (bootstrap) {
        if (peers.empty())
            dl.peers = dns_bootstrap;
    } else {
        dl.sessions = &active_sessions;
        if (peers.empty()) {
            // Prefer sessions advertising newer data. Ranges are only
            // scheduling hints. The forkchoice hash still binds every result.
            std::vector<std::pair<uint64_t, std::string>> candidates;
            for (auto &[name, session] : active_sessions)
                if (auto active = session.lock())
                    candidates.emplace_back(active->range.last, name);
            std::sort(candidates.begin(), candidates.end(), [](auto &a, auto &b) {
                if (a.first != b.first)
                    return a.first > b.first;
                return a.second.starts_with("inbound:") < b.second.starts_with("inbound:");
            });
            for (auto &[last, name] : candidates)
                dl.peers.push_back(name);
            // For a live session, reuse the channel that served the headers.
            // Other sessions remain available on a failed request.
            connections = 1;
        }
    }
    const auto anchor = sync_anchor(target);
    guard.unlock();
    fs::create_directories(cache);
    if (!peers.empty())
        dl.peers = wire::peer_list(peers);
    // Only anchored headers can establish that a branch is invalid. An
    // unavailable peer or a mismatched body is retryable on another peer.
    auto path = dl.headers(-1, anchor.hash, true);
    size_t valid_headers = 0;
    if (!path.empty()) {
        auto parent = dl.known(path.front().parent_hash);
        if (!parent)
            throw Missing("unknown peer anchor");
        for (const auto &h : path) {
            try {
                validate_header(h, *parent, db.chain);
            } catch (const Invalid &) {
                // Import the valid prefix first to establish latestValidHash.
                break;
            }
            ++valid_headers;
            *parent = h;
        }
    }
    if (!restore_snapshot(target, anchor, path, lock, stop))
        return;
    auto prefix = std::span(path).first(valid_headers);
    {
        std::lock_guard read(lock);
        if (sync_target() == Hash{})
            return;
        // A consensus client can advance the target every slot. Finish
        // verifying the already requested ancestors so a changing target
        // cannot keep us stuck in header retrieval. Only the current FCU
        // can make a branch canonical in finish_sync().
        if (sync_target() == target && !path.empty()) {
            sync_height = path.back().number;
            sync_current = path.front().number - 1;
        }
    }
    constexpr size_t tail = 64;
    size_t pivot =
        bootstrap && valid_headers == path.size() && path.size() > tail && path.front().number == 1
            ? path.size() - tail
            : 0;
    SnapshotDownload snapshot;
    if (pivot) {
        auto pages = fs::path(cache).parent_path() / "snap" / hex_data(path[pivot - 1].state_root);
        // Staged objects are immutable and have no canonical pointers.
        // A newer FCU can reuse the same pivot, subject to the ancestry
        // check immediately before installation.
        auto stopped = [&] {
            return stop.stop_requested() || sync_target() == Hash{} || db.state_floor || initialized();
        };
        auto load = [&, read_object = db.state().load](const Hash &id) {
            std::lock_guard read(lock);
            if (stopped())
                throw Missing("superseded snapshot target");
            return read_object(id);
        };
        auto save = [&](const Store &objects) {
            snap::stage_objects(objects, [&](auto rows) {
                std::lock_guard write(lock);
                if (stopped())
                    throw Missing("superseded snapshot target");
                db.save_snapshot_objects(rows, objects.code_writes);
            });
        };
        // A short chain may have only a recent state and no pivot in the
        // server's cache. Prefer another Snap provider. Only an explicit
        // unavailable response can authorize a bounded full replay. If
        // another candidate needs the only connection, remember this
        // provider's position for redial outside the node lock.
        std::unique_ptr<wire::Peer> full;
        size_t fallback = 0;
        try {
            dl.attempt([&](wire::Peer &peer) {
                try {
                    const bool spare = connections > (full ? 2u : 1u);
                    snapshot = fetch_snapshot(peer, std::span(path).first(pivot), pages, stop, load,
                                              save, dl.snap_peers(spare));
                } catch (const SnapshotUnavailable &) {
                    if (!fallback && path.size() <= 8192 &&
                        (peer.range.first <= 1 || dl.peers.size() > 1)) {
                        fallback = dl.next;
                        if (connections > 1 || dl.next == dl.peers.size())
                            full = std::move(dl.current);
                    }
                    throw;
                }
            });
        } catch (const Download::NoPeers &) {
            if (!fallback || stop.stop_requested())
                throw;
            {
                std::lock_guard read(lock);
                if (sync_target() != target)
                    return;
            }
            dl.next = fallback;
            dl.current = full ? std::move(full) : dl.connect_peer(dl.peers[fallback - 1]);
            pivot = 0;
            std::cerr << "snapshot pivot unavailable, executing from genesis\n";
        }
    }
    if (pivot) {
        auto &h = path[pivot - 1];
        const size_t first = pivot > snap_history ? pivot - snap_history - 1 : 0;
        if (!first) {
            std::lock_guard write(lock);
            if (sync_target() == Hash{} || stop.stop_requested())
                return;
            if (sync_target() == target)
                db.stage_snapshot(path);
        }
        // Reuse the Snap session. A single remote may not accept two dials.
        auto bodies = std::span(path).subspan(first);
        if (!dl.dedicated_bodies(bodies, connections))
            dl.fetch(bodies);
        std::unique_lock write(lock);
        auto confirmed = target;
        auto parent = path.back();
        for (unsigned round = 0; sync_target() != confirmed; ++round) {
            auto head = sync_target();
            if (head == Hash{} || stop.stop_requested() || round == 4)
                return;
            // New payloads may have arrived from the CL before peers serve
            // them. Copy the contiguous buffered tail while holding the lock.
            std::vector<Header> buffered;
            auto cursor = head;
            while (cursor != parent.hash) {
                auto it = std::find_if(waiting.begin(), waiting.end(), [&](const Waiting &item) {
                    return item.header().hash == cursor;
                });
                if (it == waiting.end())
                    break;
                buffered.push_back(it->header());
                cursor = buffered.back().parent_hash;
                if (buffered.size() > waiting.size())
                    return;
            }
            write.unlock();
            if (cursor != parent.hash) {
                auto extension = dl.headers(-1, cursor, false, &parent);
                if (extension.empty())
                    return;
                parent = extension.back();
            }
            for (auto it = buffered.rbegin(); it != buffered.rend(); ++it) {
                validate_header(*it, parent, db.chain);
                parent = *it;
            }
            require(parent.hash == head, "disconnected snapshot target");
            confirmed = head;
            write.lock();
        }
        if (stop.stop_requested() || db.state_floor || initialized())
            return;
        db.install_snapshot(
            path, pivot, first ? path[first].number : 0, [&](auto hash) { return dl.read_block(hash); },
            snapshot.access_lists);
        sync_current = h.number;
        write.unlock(); // Only the sync worker owns the disposable page cache.
        std::cerr << "verified snapshot at " << h.number << " " << hex_data(h.state_root) << " ("
                  << snapshot.access_lists.size() << " access lists)\n";
        std::error_code ignored;
        for (const auto &dir : snapshot.directories)
            fs::remove_all(dir, ignored);
    } else
        dl.bodies(prefix, connections);
    for (size_t pos = pivot; pos < valid_headers; ++pos) {
        const auto &h = path[pos];
        if (stop.stop_requested())
            return;
        Block b;
        const auto entry = dl.cached_file(h.hash);
        try {
            b = Block::decode(dl.read_block(entry), db.chain);
            require(b.h.hash == h.hash, "cached block hash");
        } catch (const Invalid &err) {
            dl.discard(h.hash, entry, err);
            throw;
        }
        std::lock_guard write(lock);
        if (sync_target() == Hash{})
            return;
        try {
            import_peer_block(b);
        } catch (const Invalid &err) {
            // A corrupted cache entry must never poison a legitimate hash.
            // Verify the body independently of the execution failure.
            if (!committed_body(b)) {
                dl.discard(h.hash, entry, err);
                throw;
            }
            db.record_bad(b, err.what());
            reject_branch(std::span(path).subspan(pos));
            return;
        }
        if (sync_target() == target)
            sync_current = h.number;
    }
    // Release the node before Download tears down its peer helper and waits
    // for the child process. This also applies to errors and early returns.
    std::lock_guard finalize(lock);
    if (valid_headers < path.size()) {
        reject_branch(std::span(path).subspan(valid_headers));
        return;
    }
    resume_payloads();
    if (sync_target() == target && db.has(target))
        finish_sync(target);
}
static void import_row(std::ostream &out, const Header &h, size_t count) {
    out << h.number << " " << hex_data(h.hash) << " " << count << " " << h.gas_used << " "
        << hex_data(h.state_root) << "\n";
}

// Post-import check in one read-only SQLite snapshot. This verifies the
// persisted canonical indexes and commitments. Full execution is done on
// import and can be repeated from the raw cache into an empty database.
int audit_orbit(int argc, char **argv) {
    constexpr auto usage = "usage: eth-cpp audit DB GENESIS [--network DEVNET] [--rows] [--jobs N]";
    require(argc >= 4, usage);
    bool rows = false;
    std::optional<std::string_view> network;
    unsigned jobs = 0;
    for (int i = 4; i < argc; ++i) {
        std::string_view option{argv[i]};
        if (option == "--rows" && !rows)
            rows = true;
        else if (option == "--network" && !network && i + 1 < argc)
            network = argv[++i];
        else if (option == "--jobs" && !jobs && i + 1 < argc) {
            const auto n = decimal(argv[++i]);
            require(n >= 1 && n <= 64, "jobs must be 1..64");
            jobs = unsigned(n);
        } else
            throw Invalid(usage);
    }
    if (!jobs)
        jobs = 1;
    Database db(argv[2], true);
    auto initial = start_public_devnet(db, Json::parse(read_file(argv[3])),
                                       network.value_or("orb-devnet-1"));
    auto head = db.header(db.tag("latest"));
    auto safe = db.header(db.tag("safe")), finalized = db.header(db.tag("finalized"));
    require(finalized.number <= safe.number && safe.number <= head.number &&
                db.canonical(finalized.number) == finalized.hash &&
                db.canonical(safe.number) == safe.hash,
            "inconsistent checkpoints");
    Header parent;
    uint64_t gas = 0, transactions = 0;
    bytes chain;
    // Include the identifiers served over RPC, including proof-aware frame IDs.
    // Stream the fixed-width values so memory use is independent of the tx count.
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> ids{EVP_MD_CTX_new(), EVP_MD_CTX_free};
    if (!ids || !EVP_DigestInit_ex(ids.get(), EVP_sha256(), nullptr))
        throw Missing("audit SHA-256 unavailable");
    // A single reader owns the SQLite snapshot. Workers receive only
    // immutable input and write their own transaction identifiers. Bound
    // the batch by both height count and bytes, allowing one whole block
    // to cross the target. Publish rows and consume hashes in chain order.
    struct Record {
        Block block;
        bytes receipts, access_list;
        std::vector<Hash> hashes;
    };
    std::vector<Record> batch;
    const size_t limit = jobs == 1 ? 1 : std::min(4u * jobs, 64u);
    batch.reserve(limit);
    size_t buffered = 0;
    auto verify = [&](size_t i) {
        auto &record = batch[i];
        const auto &b = record.block;
        const auto &h = b.h;
        verify_stored_roots(b, record.receipts);
        if (h.number) {
            require(digest(record.access_list) == h.bal, "stored block access list");
            record.hashes.reserve(b.txs.size());
            for (const auto &tx : b.txs)
                record.hashes.push_back(transaction_id(tx));
        }
    };
    for (int64_t n = 0;; ++n) {
        const auto id = db.canonical(n);
        auto &record = batch.emplace_back();
        auto &block = record.block;
        block = db.block(id);
        const auto &h = block.h;
        require(h.hash == id && h.number == n && db.header(id).hash == id,
                "inconsistent canonical block");
        if (n) {
            validate_header(h, parent, db.chain);
            auto bal = db.access_list(id);
            require(bal.has_value(), "stored block access list");
            record.access_list = std::move(*bal);
            require(db.senders(block).size() == 20 * block.txs.size(), "stored sender count");
        }
        record.receipts = db.receipts(id);
        if (h.state_root != EMPTY_MPT_HASH)
            db.state().get(h.state_root);
        chain.append(id.bytes, 32);
        gas += h.gas_used;
        transactions += block.txs.size();
        parent = h;
        if (jobs > 1) {
            buffered += record.receipts.size() + record.access_list.size();
            buffered += h.withdrawals.size() * sizeof(Withdrawal);
            for (const auto &tx : block.txs)
                buffered += sizeof(bytes) + sizeof(Hash) + tx.size();
        }
        if (n != head.number && batch.size() < limit && buffered < (16u << 20))
            continue;
        parallel_for(batch.size(), jobs, verify);
        static_assert(sizeof(Hash) == 32);
        for (const auto &entry : batch) {
            const auto &v = entry.hashes;
            if (!v.empty() && !EVP_DigestUpdate(ids.get(), v.data(), v.size() * sizeof(Hash)))
                throw Missing("cannot hash audit transaction ID");
            if (rows && entry.block.h.number)
                import_row(std::cout, entry.block.h, entry.block.txs.size());
        }
        batch.clear();
        buffered = 0;
        if (n == head.number)
            break;
    }
    require(parent.hash == head.hash, "latest not canonical");
    Hash ordered_ids;
    if (!EVP_DigestFinal_ex(ids.get(), ordered_ids.bytes, nullptr))
        throw Missing("cannot finalize audit transaction IDs");
    auto summary = [](const Header &h) {
        return Json{{"number", qty(h.number)},
                    {"hash", hex_data(h.hash)},
                    {"stateRoot", hex_data(h.state_root)},
                    {"slotNumber", qty(*h.slot_number)}};
    };
    Json result = {{"chainId", db.chain.id},
                   {"genesis", hex_data(initial.hash)},
                   {"latest", summary(head)},
                   {"safe", summary(safe)},
                   {"finalized", summary(finalized)},
                   {"blocksAfterGenesis", head.number},
                   {"transactions", transactions},
                   {"gasUsed", gas},
                   {"sha256OfOrderedTransactionHashes", hex_data(ordered_ids)},
                   {"keccak256OfOrderedBlockHashes", hex_data(digest(chain))}};
    if (rows)
        require(std::cout.flush().good(), "cannot write canonical rows");
    auto &report = rows ? std::cerr : std::cout;
    report << result.dump(2) << "\n";
    require(report.flush().good(), "cannot write audit report");
    return 0;
}
int sync_chain(int argc, char **argv) {
    std::signal(SIGPIPE, SIG_IGN);
    std::string spec, db_path, cache, peers, binary, source_dir;
    std::string network = "orb-devnet-1";
    int64_t height = -1;
    int64_t max_blocks = Download::max_extension;
    uint64_t min_free_gib = 0;
    std::optional<unsigned> cache_mib;
    std::optional<Hash> checkpoint_id;
    Hash target{}, safe{}, finalized{};
    unsigned jobs = 1;
    size_t interval = 32, connections = 3;
    std::set<std::string> options;
    bool duplicate = false;
    for (int i = 2; i < argc; ++i) {
        std::string key = argv[i];
        duplicate |= !options.insert(key).second;
        if (key == "--mainnet" || key == "--progress")
            continue;
        require(i + 1 < argc, "missing sync option value");
        std::string value = argv[++i];
        if (key == "--genesis")
            spec = value;
        else if (key == "--network")
            network = value;
        else if (key == "--db")
            db_path = value;
        else if (key == "--cache")
            cache = value;
        else if (key == "--transport")
            binary = value;
        else if (key == "--peers")
            peers = value;
        else if (key == "--height")
            height = decimal(value);
        else if (key == "--max-blocks")
            max_blocks = decimal(value);
        else if (key == "--min-free-gib")
            min_free_gib = uint64_t(decimal(value));
        else if (key == "--cache-mib")
            cache_mib = parse_history_cache_mib(value);
        else if (key == "--checkpoint-id")
            checkpoint_id = parse_checkpoint_id(value);
        else if (key == "--state-source") {
            require(!value.empty(), "expected --state-source directory");
            source_dir = value;
        } else if (key == "--hash")
            target = fixed<Hash>(unhex(value));
        else if (key == "--safe")
            safe = fixed<Hash>(unhex(value));
        else if (key == "--finalized")
            finalized = fixed<Hash>(unhex(value));
        else if (key == "--connections") {
            auto n = decimal(value);
            require(n >= 1 && n <= 8, "connections must be 1..8");
            connections = size_t(n);
        } else if (key == "--commit-interval") {
            auto n = decimal(value);
            require(n > 0 && n <= 256, "commit interval must be 1..256");
            interval = size_t(n);
        } else if (key == "--jobs") {
            auto n = decimal(value);
            require(n > 0 && n <= 64, "jobs must be 1..64");
            jobs = unsigned(n);
        } else
            throw Invalid("unknown sync option " + key);
    }
    require(!spec.empty() && !cache.empty() && !db_path.empty() && height >= 0 && target != Hash{} &&
                binary.empty() == peers.empty(),
            "usage: eth-cpp sync [--mainnet | --network DEVNET] --genesis FILE --db DB --cache DIR "
            "--height N --hash HASH "
            "[--transport PATH --peers FILE] [--safe HASH --finalized HASH] [--jobs N] "
            "[--connections N] [--commit-interval N] [--max-blocks N] [--min-free-gib N] [--progress] "
            "[--cache-mib N] [--checkpoint-id HASH [--state-source DIR]]");
    const bool mainnet = options.contains("--mainnet");
    if (options.contains("--network")) {
        require(!mainnet, "--network cannot be used with --mainnet");
        require(!duplicate, "duplicate devnet sync option");
    }
    const bool progress = options.contains("--progress");
    require(!progress || mainnet, "--progress requires --mainnet");
    require(!cache_mib || mainnet, "--cache-mib requires --mainnet");
    require(!options.contains("--min-free-gib") || mainnet, "--min-free-gib requires --mainnet");
    require(!checkpoint_id || mainnet, "--checkpoint-id requires --mainnet");
    require(source_dir.empty() || checkpoint_id, "--state-source requires --checkpoint-id");
    require(!checkpoint_id || fs::is_regular_file(db_path), "mainnet checkpoint database missing");
    const HistorySpace space{db_path, min_free_gib};
    require(!options.contains("--max-blocks") || (mainnet && max_blocks > 0),
            "--max-blocks requires --mainnet and a positive limit");
    if (mainnet) {
        require(!duplicate, "duplicate mainnet sync option");
        require(!options.contains("--safe") && !options.contains("--finalized"),
                "mainnet archive sync does not set forkchoice labels");
        space.check();
    }
    auto config = Json::parse(read_file(spec));
    auto source = open_history_source(source_dir, db_path, config, checkpoint_id);
    fs::create_directories(cache);
    Database db(db_path, false, mainnet ? Database::Layout::History : Database::Layout::Default);
    if (mainnet) {
        // An archive can only be extended. Prove the whole bounded header path from
        // the operator's hash back to the exact checked tip before importing anything.
        const auto head = open_mainnet_sync(db, config, checkpoint_id, source.get());
        if (cache_mib)
            db.set_history_cache(*cache_mib);
        if (height < head.number || height - head.number > max_blocks)
            throw Invalid("mainnet target must be within " + std::to_string(max_blocks) +
                          " blocks ahead of the archive head");
        Download dl{db, db.header(db.canonical(0)), cache, binary, wire::peer_list(peers), 0, {}};
        db.configuration(&dl.forks);
        // Archive downloads never accept or relay pooled blob transactions.
        // ETH/72 uses the same history messages even before Osaka. Keep the
        // local fork ID and advertised tip tied to the checked archive head.
        dl.forks.max_eth = 72;
        Download::Redials redials;
        dl.redials = &redials;
        MainnetCache files(dl);
        std::vector<Header> path;
        MainnetWindows windows;
        if (height == head.number) {
            require(target == head.hash, "mainnet target disagrees with archive head");
            path.push_back(head); // Recheck the existing block without dialing a peer.
        } else {
            // Checkpoints retain the anchor's body and receipts for validation,
            // even though the public receipt index begins at the next height.
            if (files.online() && head.number) {
                auto block = db.block(head.hash);
                auto receipts = db.receipts(head.hash);
                verify_stored_roots(block, receipts);
                auto snapshot = std::make_shared<wire::SyncBlock>();
                snapshot->header = head;
                snapshot->body = block.encode_body();
                snapshot->receipts = std::move(receipts);
                if (head.rev >= Revision::AMSTERDAM)
                    snapshot->access_list = db.peer_access_list(head.hash);
                snapshot->genesis = {dl.genesis.hash, dl.genesis.encode()};
                // A checkpoint retains the anchor and its 255 predecessors.
                // Follow verified parent links before any worker is started.
                const auto floor = std::max<int64_t>(1, db.state_floor - 255);
                auto id = head.hash;
                size_t size = 0;
                for (auto n = head.number; n >= floor && snapshot->recent.size() < 512; --n) {
                    auto h = db.header(id);
                    auto raw = h.encode();
                    require(h.number == n && db.canonical(n) == id && digest(raw) == id &&
                                (n != 1 || h.parent_hash == dl.genesis.hash),
                            "inconsistent sync header window");
                    size += raw.size();
                    if (size > (2u << 20))
                        break;
                    snapshot->recent.emplace_back(id, std::move(raw));
                    id = h.parent_hash;
                }
                dl.advertised = std::move(snapshot);
            }
            auto staging = height - head.number > Download::max_extension ? &windows : nullptr;
            path = dl.headers(height, target, false, &head, staging, files.online());
            require(!path.empty() && path.size() + windows.count() == size_t(height - head.number) &&
                        (windows.empty() ? path.back().hash : windows.tip()) == target &&
                        path.front().parent_hash == head.hash,
                    "mainnet target does not extend archive head");
            files.bodies(path, connections, !windows.empty());
        }
        size_t next = 0;
        auto read = [&](bytes &raw) {
            if (next == path.size()) {
                if (windows.empty())
                    return false;
                windows.restore(path, db.chain);
                if (!dl.current)
                    dl.next = 0;
                files.bodies(path, connections, !windows.empty());
                next = 0;
            }
            const auto &h = path[next];
            raw = height == head.number ? db.block(h.hash).encode() : files.read(h, next);
            ++next;
            // The cache may have changed since the reverse walk.
            auto fields = single_list(raw);
            require(digest(take(fields).raw) == h.hash, "cached block hash");
            return true;
        };
        const auto result = import_mainnet_blocks(
            db, head, read, jobs, interval, jobs > 1, progress, space,
            [&](const auto &group) { files.publish(group); });
        std::cout << result.dump() << '\n';
        return 0;
    }
    auto genesis = start_public_devnet(db, config, network);
    Download dl{db, genesis, cache, binary, {}, 0, {}};
    // Hegotá advertises a post-genesis timestamp fork. Negotiate with
    // peers on either side using our actual verified head and schedule.
    db.configuration(&dl.forks);
    dl.peers = wire::peer_list(peers);
    auto path = dl.headers(height, target);
    std::cerr << "verified " << path.size() << " headers to " << height << " " << hex_data(target)
              << "\n";
    dl.bodies(path, connections);
    uint64_t gas = 0, txs = 0;
    auto parent = db.header(path.empty() ? target : path.front().parent_hash);
    for (size_t first = 0; first < path.size(); first += interval) {
        const auto end = std::min(path.size(), first + interval);
        std::ostringstream report;
        db.import_group([&] {
            ImportCache verified;
            for (size_t i = first; i < end; ++i) {
                auto &h = path[i];
                try {
                    auto raw = dl.read_block(h.hash);
                    auto b = Block::decode(raw, db.chain);
                    require(b.h.hash == h.hash, "cached block hash");
                    auto history = db.history(parent);
                    auto state = db.state();
                    verified.attach(state);
                    auto result = execute(state, history, parent, b, db.chain, jobs);
                    db.save(b, result, state);
                    if (i + 1 < end)
                        verified.remember(state);
                    txs += b.txs.size();
                    gas += h.gas_used;
                    parent = b.h;
                    import_row(report, h, b.txs.size());
                } catch (const Invalid &e) {
                    throw Invalid("block " + std::to_string(h.number) + ": " + e.what());
                }
            }
        });
        // A stopped sync may replay an incomplete group, never a reported row.
        std::cout << report.str() << std::flush;
    }
    require(parent.hash == target && parent.number == height, "target mismatch");
    db.choose(parent, safe, finalized);
    std::cerr << network << " head " << height << " " << hex_data(target) << ", executed "
              << path.size() << " blocks, " << txs << " transactions, " << gas << " gas\n";
    return 0;
}
} // namespace eth
