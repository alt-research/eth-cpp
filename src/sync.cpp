#include "node.hpp"
#include <array>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <csignal>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <poll.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>
#include <zlib.h>

extern char **environ;
namespace eth {
namespace {
namespace fs = std::filesystem;
using Clock = std::chrono::steady_clock;
constexpr size_t max_message = 10 << 20;
constexpr auto timeout = std::chrono::seconds(20);

// A separate, replaceable RLPx transport handles key management, Snappy,
// encryption and the base protocol. It has no access to the database API.
class Transport {
    int fd = -1;
    pid_t pid = -1;

    void transfer(uint8_t *data, size_t size, bool sending, Clock::time_point until) {
        while (size) {
            auto left = std::chrono::duration_cast<std::chrono::milliseconds>(until - Clock::now());
            pollfd p{fd, short(sending ? POLLOUT : POLLIN), 0};
            require(left.count() > 0, "peer deadline");
            auto ready = poll(&p, 1, int(left.count()));
            if (ready < 0 && errno == EINTR)
                continue;
            require(ready > 0, "peer timeout");
            auto n = sending ? write(fd, data, size) : read(fd, data, size);
            if (n < 0 && errno == EINTR)
                continue;
            require(n > 0, "peer closed");
            size -= n;
            data += n;
        }
    }

  public:
    Transport(const std::string &binary, const std::string &node) {
        int sockets[2];
        require(socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) == 0, "socketpair");
        posix_spawn_file_actions_t actions;
        auto e = posix_spawn_file_actions_init(&actions);
        if (!e) {
            char *args[]{const_cast<char *>(binary.c_str()), const_cast<char *>(node.c_str()), nullptr};
            e = posix_spawn_file_actions_addclose(&actions, sockets[0]) ||
                posix_spawn_file_actions_adddup2(&actions, sockets[1], STDIN_FILENO) ||
                posix_spawn_file_actions_adddup2(&actions, sockets[1], STDOUT_FILENO) ||
                posix_spawn_file_actions_addclose(&actions, sockets[1]) ||
                posix_spawn(&pid, binary.c_str(), &actions, nullptr, args, environ);
            posix_spawn_file_actions_destroy(&actions);
        }
        close(sockets[1]);
        if (e) {
            close(sockets[0]);
            throw Missing("cannot start RLPx transport " + binary);
        }
        fd = sockets[0];
    }
    Transport(const Transport &) = delete;
    ~Transport() {
        close(fd);
        kill(pid, SIGTERM);
        while (waitpid(pid, nullptr, 0) < 0 && errno == EINTR) {
        }
    }
    void send(uint8_t code, bytes data) {
        auto until = Clock::now() + timeout;
        uint8_t frame[5]{code};
        intx::be::unsafe::store(frame + 1, uint32_t(data.size()));
        transfer(frame, 5, true, until);
        transfer(data.data(), data.size(), true, until);
    }
    bytes receive(uint8_t expected) {
        auto until = Clock::now() + timeout;
        for (int packets = 0; packets < 256; ++packets) {
            uint8_t frame[5];
            transfer(frame, 5, false, until);
            auto length = intx::be::unsafe::load<uint32_t>(frame + 1);
            require(length > 0 && length <= max_message, "oversized eth packet");
            bytes data(length, 0);
            transfer(data.data(), length, false, until);
            if (frame[0] == expected)
                return data;
            require(expected != 0, "expected status first");
            switch (frame[0]) {
            case 2:
            case 8:
            case 17: // Transaction and block range announcements.
                break;
            case 3:
            case 5:
            case 9:
            case 15: {
                // A downloader doesn't serve data. Send a well-formed empty reply.
                auto v = single_list(data);
                uint64_t id;
                require(rlp::decode(v, id), "malformed remote request");
                send(frame[0] + 1, list(rlp::encode(id) + list({})));
                break;
            }
            default:
                throw Invalid("unexpected eth message");
            }
        }
        throw Invalid("peer flooded unsolicited messages");
    }
};

struct Peer {
    Transport transport;
    uint64_t request = 0;
    Peer(const std::string &binary, const std::string &url, const Header &genesis, uint64_t network)
        : transport(binary, url) {
        // Every Orbit fork is active at genesis. EIP-2124 skips those forks.
        bytes sum(4, 0);
        intx::be::unsafe::store(sum.data(), uint32_t(crc32(0, genesis.hash.bytes, 32)));
        auto fork = rlp::encode_tuple(sum, uint64_t{0});
        auto status = rlp::encode(uint64_t{69}) + rlp::encode(network) + rlp::encode(genesis.hash) +
                      fork + rlp::encode(uint64_t{0}) + rlp::encode(uint64_t{0}) +
                      rlp::encode(genesis.hash);
        transport.send(0, list(status));
        auto raw = transport.receive(0);
        auto body = single_list(raw);
        uint64_t version, id, first, last;
        Hash chain{}, head{};
        require(rlp::decode_multi(body, version, id, chain) && version == 69 && id == network &&
                    chain == genesis.hash && take(body).raw == View(fork),
                "incompatible peer chain or fork");
        require(rlp::decode_multi(body, first, last, head) && body.empty() && first <= last &&
                    head != Hash{},
                "invalid peer range");
        std::cerr << "eth/69 peer " << url.substr(0, 20) << "... range " << first << "-" << last
                  << "\n";
    }
    bytes query(uint8_t code, bytes request_body) {
        transport.send(code, list(rlp::encode(++request) + request_body));
        auto raw = transport.receive(code + 1);
        auto body = single_list(raw);
        uint64_t reply;
        require(rlp::decode(body, reply) && reply == request, "wrong eth request ID");
        auto items = single_list(body);
        require(!items.empty(), "peer lacks requested data");
        return bytes{items};
    }
};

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
    void load_peers(const std::string &file) {
        if (file.empty())
            return;
        std::ifstream in(file);
        std::string url;
        while (in >> url) {
            require((url.starts_with("enode://") || url.starts_with("enr:")) && url.size() <= 1024,
                    "need one TCP enode or ENR per line");
            peers.push_back(url);
        }
        require(!peers.empty(), "no enodes in peers file");
    }
    template <class F> void attempt(F action) {
        while (current || next < peers.size()) {
            if (stop.stop_requested())
                throw Missing("sync stopped");
            try {
                if (!current)
                    current = std::make_unique<Peer>(binary, peers[next++], genesis, db.chain.id);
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
    void bodies(const std::vector<Header> &path) {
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
        current.reset();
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
                        std::mutex &lock, std::stop_token stop) {
    std::unique_lock guard(lock);
    auto target = sync_target();
    if (target == Hash{})
        return;
    Download dl{db, db.header(db.canonical(0)), cache, binary, {}, 0, {}, &lock, stop};
    guard.unlock();
    fs::create_directories(cache);
    dl.load_peers(peers);
    auto path = dl.headers(-1, target);
    {
        std::lock_guard read(lock);
        if (sync_target() != target)
            return;
        if (!path.empty()) {
            sync_height = path.back().number;
            sync_current = path.front().number - 1;
        }
    }
    dl.bodies(path);
    for (auto &h : path) {
        if (stop.stop_requested())
            return;
        auto b = Block::decode(dl.read_block(h.hash), db.chain);
        require(b.h.hash == h.hash, "cached block hash");
        std::lock_guard write(lock);
        if (sync_target() != target)
            return;
        import_peer_block(b);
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
        else if (key == "--jobs") {
            auto n = decimal(value);
            require(n > 0 && n <= 64, "jobs must be 1..64");
            jobs = unsigned(n);
        } else
            throw Invalid("unknown sync option " + key);
    }
    require(!spec.empty() && !cache.empty() && !db_path.empty() && height >= 0 && target != Hash{} &&
                binary.empty() == peers.empty(),
            "usage: eth-cpp sync --genesis FILE --db DB --cache DIR --height N --hash HASH "
            "[--transport PATH --peers FILE] [--safe HASH --finalized HASH] [--jobs N]");
    fs::create_directories(cache);
    Database db(db_path);
    auto genesis = db.start(Json::parse(read_file(spec)), true);
    require(genesis.hash == orbit_genesis, "orb-devnet-1 genesis allocation mismatch");
    Download dl{db, genesis, cache, binary, {}, 0, {}};
    dl.load_peers(peers);
    auto path = dl.headers(height, target);
    std::cerr << "verified " << path.size() << " headers to " << height << " " << hex_data(target)
              << "\n";
    dl.bodies(path);
    uint64_t gas = 0, txs = 0;
    auto parent = db.header(path.empty() ? target : path.front().parent_hash);
    for (auto &h : path) {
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
            std::cout << h.number << " " << hex_data(h.hash) << " " << b.txs.size() << " " << h.gas_used
                      << " " << hex_data(h.state_root) << "\n";
            if (h.number % 100 == 0)
                std::cout.flush();
        } catch (const std::exception &e) {
            throw Invalid("block " + std::to_string(h.number) + ": " + e.what());
        }
    }
    require(parent.hash == target && parent.number == height, "target mismatch");
    db.choose(parent, safe, finalized);
    std::cerr << "orb-devnet-1 head " << height << " " << hex_data(target) << ", executed "
              << path.size() << " blocks, " << txs << " transactions, " << gas << " gas\n";
    return 0;
}
} // namespace eth
