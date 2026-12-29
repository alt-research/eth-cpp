#include "peer.hpp"
#include <atomic>
#include <charconv>
#include <filesystem>
#include <span>
#include <sstream>
namespace eth {
namespace {
namespace fs = std::filesystem;
using wire::Peer;

struct Download {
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
    template <class F> void attempt(F action) {
        while (current || next < peers.size()) {
            if (stop.stop_requested())
                throw Missing("sync stopped");
            try {
                if (!current)
                    current = std::make_unique<Peer>(binary, peers[next++], genesis, db.chain.id,
                                                     nullptr, -1, View{}, forks);
                action(*current);
                return;
            } catch (const Invalid &err) {
                std::cerr << "switching peer (" << err.what() << ")\n";
                current.reset();
            }
        }
        throw Missing("no remaining peers for missing blocks");
    }
    fs::path file(const Hash &id) const { return cache / (hex_data(id) + ".rlp"); }
    bytes read_block(const Hash &id) const {
        auto path = file(id);
        auto size = fs::file_size(path);
        require(size <= 8388608, "oversized cached block");
        std::ifstream in(path, std::ios::binary);
        bytes data(size, 0);
        require(bool(in.read(reinterpret_cast<char *>(data.data()), data.size())),
                "short cached block");
        return data;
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
    std::vector<Header> headers(int64_t height, Hash id) {
        std::vector<Header> path;
        std::optional<Header> found;
        while (!(found = known(id))) {
            require(height != 0, "chain does not connect to local genesis");
            if (fs::exists(file(id))) {
                auto data = read_block(id);
                auto fields = single_list(data);
                auto h = Header::decode(take(fields).raw, db.chain);
                if (height < 0)
                    height = h.number;
                require(h.hash == id && h.number > 0 && h.number == height, "wrong cached header");
                path.push_back(h);
                id = h.parent_hash;
                --height;
                continue;
            }
            attempt([&](Peer &peer) {
                auto n = height < 0 ? 1 : std::min<uint64_t>(height, 192);
                auto data = peer.query(3, rlp::encode_tuple(id, n, uint64_t{0}, uint64_t{1}));
                View items{data};
                while (!items.empty()) {
                    require(n-- > 0, "too many headers");
                    auto h = Header::decode(take(items).raw, db.chain);
                    require(h.hash == id && h.number > 0, "unexpected header hash");
                    if (height < 0)
                        height = h.number;
                    require(h.number == height && h.extra_data.size() <= 32, "disconnected header");
                    path.push_back(h);
                    id = h.parent_hash;
                    --height;
                    // A reply can extend beyond the common ancestor on a short catch-up.
                    if (!items.empty() && known(id))
                        break;
                }
            });
        }
        auto parent = *found;
        require(height < 0 || parent.number == height, "wrong anchor height");
        std::reverse(path.begin(), path.end());
        for (auto &h : path) {
            validate_header(h, parent, db.chain);
            parent = h;
        }
        return path;
    }
    void fetch(std::span<const Header> path) {
        size_t i = 0;
        while (i < path.size()) {
            if (fs::exists(file(path[i].hash))) {
                ++i;
                continue;
            }
            attempt([&](Peer &peer) {
                bytes hashes;
                auto end = i;
                while (end < path.size() && end - i < 64 && !fs::exists(file(path[end].hash)))
                    hashes += rlp::encode(path[end++].hash);
                auto data = peer.query(5, list(hashes));
                View bodies{data};
                while (!bodies.empty()) {
                    require(i < end, "too many bodies");
                    auto &h = path[i];
                    auto body = sublist(bodies);
                    auto encoded = h.encode();
                    encoded.append(body);
                    auto raw = list(encoded);
                    auto b = Block::decode(raw, db.chain);
                    require(ordered_root(b.txs) == h.tx_root &&
                                withdrawal_root(b.h.withdrawals) == h.withdrawal_root,
                            "body does not match header");
                    save(h.hash, raw);
                    ++i;
                }
                std::cerr << "downloaded through " << path[i - 1].number << "\n";
            });
        }
    }

    // Headers already bind each body to a unique position on the requested
    // branch. Sessions write disjoint cache files. Only the importer writes DB
    // state, in chain order, after each body has passed the root checks.
    void bodies(std::span<const Header> path, size_t connections) {
        constexpr size_t chunk = 64;
        auto first = current ? next - 1 : next;
        auto workers = std::min({connections, peers.size() - first, (path.size() + chunk - 1) / chunk});
        if (workers < 2) {
            fetch(path);
            current.reset();
            return;
        }
        std::atomic_size_t cursor{};
        std::atomic_bool incomplete{};
        parallel_for(workers, unsigned(workers), [&](size_t t) {
            Download worker{db, genesis, cache, binary, {}, 0, {}, db_lock, stop, forks};
            for (auto i = first + t; i < peers.size(); i += workers)
                worker.peers.push_back(peers[i]);
            if (!t && current) {
                worker.current = std::move(current);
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
            fetch(path);
            current.reset();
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
void Node::sync_from(const std::function<Block(const Hash &, const Chain &)> &source) {
    auto target = sync_target();
    require(target != Hash{}, "no pending forkchoice");
    std::vector<Block> path;
    auto id = target;
    while (!db.has(id)) {
        auto b = source(id, db.chain);
        require(b.h.hash == id && b.h.number > 0 &&
                    (path.empty() || b.h.number == path.back().h.number - 1),
                "disconnected peer branch");
        id = b.h.parent_hash;
        path.push_back(std::move(b));
    }
    for (auto it = path.rbegin(); it != path.rend(); ++it)
        import_peer_block(*it);
    finish_sync(target);
}
void Node::sync_network(const std::string &cache, const std::string &peers, const std::string &binary,
                        std::mutex &lock, std::stop_token stop, unsigned connections) {
    std::unique_lock guard(lock);
    auto target = sync_target();
    if (target == Hash{})
        return;
    Download dl{db, db.header(db.canonical(0)), cache, binary, {}, 0, {}, &lock, stop};
    db.configuration(&dl.forks);
    guard.unlock();
    fs::create_directories(cache);
    dl.peers = wire::peer_list(peers);
    auto path = dl.headers(-1, target);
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
    dl.bodies(path, connections);
    for (auto &h : path) {
        if (stop.stop_requested())
            return;
        auto b = Block::decode(dl.read_block(h.hash), db.chain);
        require(b.h.hash == h.hash, "cached block hash");
        std::lock_guard write(lock);
        if (sync_target() == Hash{})
            return;
        import_peer_block(b);
        if (sync_target() == target)
            sync_current = h.number;
    }
    guard.lock();
    finish_sync(target);
}
// Post-import check in one read-only SQLite snapshot. This verifies the
// persisted canonical indexes and commitments. Full execution is done on
// import and can be repeated from the raw cache into an empty database.
int audit_orbit(const std::string &path, const std::string &genesis) {
    Database db(path, true);
    auto initial = db.start(Json::parse(read_file(genesis)), true);
    require(initial.hash == orbit_genesis, "wrong genesis");
    auto head = db.header(db.tag("latest"));
    auto safe = db.header(db.tag("safe")), finalized = db.header(db.tag("finalized"));
    require(finalized.number <= safe.number && safe.number <= head.number &&
                db.canonical(finalized.number) == finalized.hash &&
                db.canonical(safe.number) == safe.hash,
            "inconsistent checkpoints");
    Header parent;
    uint64_t gas = 0, transactions = 0;
    bytes chain;
    for (int64_t n = 0;; ++n) {
        auto id = db.canonical(n);
        auto block = db.block(id);
        auto &h = block.h;
        require(h.hash == id && h.number == n && db.header(id).hash == id,
                "inconsistent canonical block");
        if (n)
            validate_header(h, parent, db.chain);
        require(ordered_root(block.txs) == h.tx_root &&
                    withdrawal_root(h.withdrawals) == h.withdrawal_root,
                "body root");
        if (n) {
            auto bal = db.access_list(id);
            require(bal && digest(*bal) == h.bal, "stored block access list");
            require(db.senders(block).size() == 20 * block.txs.size(), "stored sender count");
        }
        auto raw = db.receipts(id);
        auto items = single_list(raw);
        std::vector<bytes> receipts;
        while (!items.empty()) {
            auto r = take(items);
            receipts.emplace_back(r.is_list ? r.raw : r.payload);
        }
        require(receipts.size() == block.txs.size() && ordered_root(receipts) == h.receipt_root,
                "stored receipts");
        if (h.state_root != EMPTY_MPT_HASH)
            db.state().get(h.state_root);
        chain.append(id.bytes, 32);
        gas += h.gas_used;
        transactions += block.txs.size();
        parent = h;
        if (n == head.number)
            break;
    }
    require(parent.hash == head.hash, "latest not canonical");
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
                   {"keccak256OfOrderedBlockHashes", hex_data(digest(chain))}};
    std::cout << result.dump(2) << "\n";
    return 0;
}
int sync_chain(int argc, char **argv) {
    std::signal(SIGPIPE, SIG_IGN);
    std::string spec, db_path, cache, peers, binary;
    int64_t height = -1;
    Hash target{}, safe{}, finalized{};
    unsigned jobs = 1;
    size_t interval = 32, connections = 3;
    for (int i = 2; i < argc; ++i) {
        std::string key = argv[i];
        require(i + 1 < argc, "missing sync option value");
        std::string value = argv[++i];
        if (key == "--genesis")
            spec = value;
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
        else if (key == "--hash")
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
            "usage: eth-cpp sync --genesis FILE --db DB --cache DIR --height N --hash HASH "
            "[--transport PATH --peers FILE] [--safe HASH --finalized HASH] [--jobs N] "
            "[--connections N] [--commit-interval N]");
    fs::create_directories(cache);
    Database db(db_path);
    auto genesis = db.start(Json::parse(read_file(spec)), true);
    require(genesis.hash == orbit_genesis, "orb-devnet-1 genesis allocation mismatch");
    Download dl{db, genesis, cache, binary, {}, 0, {}};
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
            for (size_t i = first; i < end; ++i) {
                auto &h = path[i];
                try {
                    auto raw = dl.read_block(h.hash);
                    auto b = Block::decode(raw, db.chain);
                    require(b.h.hash == h.hash, "cached block hash");
                    auto history = db.history(parent);
                    auto state = db.state();
                    auto result = execute(state, history, parent, b, db.chain, jobs);
                    db.save(b, result, state);
                    txs += b.txs.size();
                    gas += h.gas_used;
                    parent = b.h;
                    report << h.number << " " << hex_data(h.hash) << " " << b.txs.size() << " "
                           << h.gas_used << " " << hex_data(h.state_root) << "\n";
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
    std::cerr << "orb-devnet-1 head " << height << " " << hex_data(target) << ", executed "
              << path.size() << " blocks, " << txs << " transactions, " << gas << " gas\n";
    return 0;
}
} // namespace eth
