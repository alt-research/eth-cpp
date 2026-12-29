#include "peer.hpp"
#include <httplib.h>
#include <openssl/hmac.h>
#include <openssl/rand.h>
#include <fcntl.h>
#include <unistd.h>
#include <filesystem>
#include <iostream>
#include <ctime>
#include <thread>
#include <csignal>
#include <condition_variable>

namespace eth {
namespace {
class RpcQueue final : public httplib::TaskQueue {
    std::mutex mutex;
    std::condition_variable ready;
    std::deque<std::function<void()>> tasks;
    bool stopped = false;
    std::deque<Worker> workers;
    void run() {
        for (;;) {
            std::unique_lock guard(mutex);
            ready.wait(guard, [this] { return stopped || !tasks.empty(); });
            if (tasks.empty())
                return;
            auto job = std::move(tasks.front());
            tasks.pop_front();
            guard.unlock();
            job();
        }
    }

  public:
    RpcQueue() {
        try {
            for (int i = 0; i < 2; ++i)
                workers.emplace_back([this] { run(); });
        } catch (...) {
            shutdown();
            throw;
        }
    }
    ~RpcQueue() override { shutdown(); }
    bool enqueue(std::function<void()> fn) override {
        std::lock_guard guard(mutex);
        if (stopped || tasks.size() >= 16)
            return false;
        tasks.push_back(std::move(fn));
        ready.notify_one();
        return true;
    }
    void shutdown() override {
        {
            std::lock_guard guard(mutex);
            stopped = true;
        }
        ready.notify_all();
        workers.clear();
    }
};
bytes secret_file(const std::string &path, bool create) {
    if (create && !std::filesystem::exists(path)) {
        bytes b(32, 0);
        if (RAND_bytes(b.data(), 32) != 1)
            throw Missing("random source unavailable");
        int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0600);
        if (fd < 0)
            throw Missing("could not create JWT file");
        auto text = hex_data(b);
        auto written = write(fd, text.data(), text.size());
        if (close(fd) != 0 || written != ssize_t(text.size()))
            throw Missing("could not write JWT file");
        return b;
    }
    auto text = read_file(path);
    while (!text.empty() && std::isspace(uint8_t(text.back())))
        text.pop_back();
    auto key = unhex(text);
    require(key.size() == 32, "need 32-byte JWT secret");
    return key;
}
bytes base64url(std::string s) {
    require(!s.empty() && s.size() % 4 != 1, "invalid token");
    for (auto &c : s) {
        if (c == '-')
            c = '+';
        else if (c == '_')
            c = '/';
        else
            require(std::isalnum(uint8_t(c)), "invalid token");
    }
    auto padding = (4 - s.size() % 4) % 4;
    s.append(padding, '=');
    bytes decoded(3 * s.size() / 4, 0);
    auto n = EVP_DecodeBlock(decoded.data(), reinterpret_cast<const unsigned char *>(s.data()),
                             int(s.size()));
    require(n >= int(padding), "invalid base64");
    decoded.resize(n - padding);
    return decoded;
}
bool authenticated(const bytes &key, std::string token) try {
    if (!token.starts_with("Bearer ") || token.size() > 4096)
        return false;
    token.erase(0, 7);
    auto dot = token.find('.'), last = token.rfind('.');
    if (dot == last)
        return false;
    auto tag = base64url(token.substr(last + 1));
    unsigned char expected[EVP_MAX_MD_SIZE];
    unsigned len = 0;
    if (tag.size() != 32 ||
        !HMAC(EVP_sha256(), key.data(), int(key.size()),
              reinterpret_cast<const unsigned char *>(token.data()), last, expected, &len) ||
        len != 32 || CRYPTO_memcmp(expected, tag.data(), 32) != 0)
        return false;
    auto header = Json::parse(base64url(token.substr(0, dot)));
    auto claims = Json::parse(base64url(token.substr(dot + 1, last - dot - 1)));
    if (header.at("alg") != "HS256" || !claims.at("iat").is_number_unsigned())
        return false;
    auto now = uint64_t(std::time(nullptr));
    auto issued = u64(claims.at("iat"));
    return issued >= now - 60 && issued <= now + 60 &&
           (!claims.contains("exp") || u64(claims.at("exp")) > now);
} catch (...) {
    return false;
}
// Keep one worker on each listener available for other calls, including
// forkchoice. Release the node lock until new canonical receipts can exist.
struct ReceiptWait {
    std::unique_lock<std::mutex> &lock;
    std::condition_variable_any &ready;
    std::mutex &slot;
    Json submit(Node &node, const Json &params) const {
        require(params.is_array() && (params.size() == 1 || params.size() == 2),
                "expected a transaction and optional timeout");
        std::unique_lock reserve(slot, std::try_to_lock);
        if (!reserve)
            throw RpcError(-32005, "receipt waiter busy");
        uint64_t ms = 2000;
        if (params.size() == 2 && params[1].is_number_unsigned()) {
            auto requested = params[1].get<uint64_t>();
            if (requested && requested <= 10000)
                ms = requested;
        }
        auto id = node.submit_immediate(data_of(params[0]));
        using namespace std::chrono;
        auto end = steady_clock::now() + milliseconds(ms);
        for (;;) {
            auto receipt = node.receipt(id);
            if (!receipt.is_null())
                return receipt;
            auto now = steady_clock::now();
            if (now >= end)
                throw RpcError(4, "transaction receipt timeout", hex_data(id));
            // A background peer import can also advance the canonical head.
            ready.wait_until(lock, std::min(end, now + milliseconds(100)));
        }
    }
};
Json dispatch(Node &node, const Json &req, bool authenticated_api = true,
              const ReceiptWait *wait = nullptr) {
    Json response = {{"jsonrpc", "2.0"}, {"id", nullptr}};
    auto error = [&](int code, const char *msg) {
        response["error"] = {{"code", code}, {"message", msg}};
    };
    try {
        if (!req.is_object() || !req.contains("method") || !req.at("method").is_string() ||
            !req.contains("jsonrpc") || req.at("jsonrpc") != "2.0")
            throw RpcError(-32600, "Invalid request");
        if (req.contains("id"))
            response["id"] = req.at("id");
        auto &method = str(req.at("method"));
        if (!authenticated_api && method != "admin_nodeInfo" && method != "debug_getRawHeader" &&
            method != "debug_getRawBlock" && method != "debug_getRawReceipts" &&
            method != "debug_getRawTransaction" && !method.starts_with("eth_") &&
            !method.starts_with("net_") && !method.starts_with("web3_") &&
            !method.starts_with("txpool_"))
            throw RpcError(-32601, "Method not found");
        if (wait && method == "eth_sendRawTransactionSync")
            response["result"] = wait->submit(node, req.at("params"));
        else
            response["result"] =
                node.request(method, req.contains("params") ? req.at("params") : Json::array());
    } catch (const RpcError &e) {
        error(e.code, e.what());
        if (!e.data.is_null())
            response["error"]["data"] = e.data;
    } catch (const Invalid &e) {
        error(-32602, e.what());
    } catch (const Json::exception &) {
        error(-32602, "Invalid parameters");
    } catch (const std::exception &e) {
        std::cerr << e.what() << '\n';
        error(-32603, "Internal error");
    }
    return response;
}
} // namespace
// Isolated conformance input. The fixture supplies the historical PoW chain
// and merge boundary. Execute every transition and check every commitment.
// This entry point never opens a network listener or a persistent database.
Node::Node(const Json &spec, View chain_rlp, unsigned workers)
    : db(":memory:"), jobs(workers), fixture_mode(true) {
    auto parent = db.start(spec, false, true);
    uint256 total = uint64_t(parent.difficulty);
    while (!chain_rlp.empty()) {
        try {
            auto b = Block::decode(take(chain_rlp).raw, db.chain);
            if (parent.number == 0 && b.h.number == 0) {
                require(b.h.hash == parent.hash && b.txs.empty() && b.uncles.empty(),
                        "genesis does not match test chain");
                continue;
            }
            require(b.h.parent_hash == parent.hash, "disconnected test chain");
            if (parent.rev < Revision::PARIS && spec.at("config").contains("terminalTotalDifficulty")) {
                auto threshold = quantity(spec.at("config").at("terminalTotalDifficulty"));
                require((total >= threshold) == (b.h.rev >= Revision::PARIS), "merge threshold");
            }
            import_peer_block(b);
            total += uint64_t(b.h.difficulty);
            parent = b.h;
        } catch (const std::exception &e) {
            throw Invalid("fixture block " + std::to_string(parent.number + 1) + ": " + e.what());
        }
    }
    db.choose(parent, {}, {});
    std::cerr << "fixture head " << parent.number << " " << hex_data(parent.hash) << "\n";
}
int rpc_fixtures(const std::string &spec, const std::string &blocks, const std::string &transport) {
    auto raw = read_file(blocks);
    Node node(Json::parse(read_file(spec)), {reinterpret_cast<const uint8_t *>(raw.data()), raw.size()},
              2);
    std::mutex lock;
    auto inbound = transport.empty() ? nullptr : node.listen_peers(transport, 0, 1, lock);
    std::string line;
    while (std::getline(std::cin, line)) {
        std::lock_guard guard(lock);
        std::cout << dispatch(node, Json::parse(line)).dump() << std::endl;
    }
    return 0;
}
int serve(int argc, char **argv) {
    std::string data, genesis, secret, transport, peers;
    bool orbit = false, gossip = false;
    unsigned jobs = 1, connections = 3;
    int port = 8551, public_port = -1, peer_port = -1;
    for (int i = 2; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--gossip") {
            gossip = true;
            continue;
        }
        if (arg == "--orbit") {
#ifdef ETHCPP_BOGOTA
            orbit = true;
            continue;
#else
            throw Missing("--orbit server requires -DBOGOTA=ON");
#endif
        }
        require(i + 1 < argc, "missing option value");
        auto value = argv[++i];
        if (arg == "--data")
            data = value;
        else if (arg == "--genesis")
            genesis = value;
        else if (arg == "--peers")
            peers = value;
        else if (arg == "--transport")
            transport = value;
        else if (arg == "--jwt")
            secret = value;
        else if (arg == "--p2p-port") {
            peer_port = std::stoi(value);
            require(peer_port >= 0 && peer_port <= 65535, "invalid P2P port");
        } else if (arg == "--rpc-port") {
            public_port = std::stoi(value);
            require(public_port > 0 && public_port <= 65535, "invalid loopback RPC port");
        } else if (arg == "--port")
            port = std::stoi(value);
        else if (arg == "--connections") {
            auto n = std::stoul(value);
            require(n >= 1 && n <= 8, "connections must be 1..8");
            connections = unsigned(n);
        } else if (arg == "--jobs")
            jobs = std::stoul(value);
        else
            throw Invalid("unknown option " + arg);
    }
    require(port >= 0 && port <= 65535 && jobs && jobs <= 64 && !genesis.empty() && !data.empty(),
            "usage: eth-cpp serve --data DIR --genesis FILE [--port PORT] [--jwt FILE] [--jobs N]");
    auto spec = Json::parse(read_file(genesis));
    std::filesystem::create_directories(data);
    require((peer_port >= 0 && !transport.empty() && peers.empty() && !gossip) ||
                (peer_port < 0 && !gossip && peers.empty() && transport.empty()) ||
                ((orbit || gossip) && !peers.empty() && !transport.empty()),
            "peer mode requires --orbit or --gossip, --peers FILE and --transport PATH");
    Node node(data + "/chain.sqlite", spec, jobs, orbit);
    auto key = secret_file(secret.empty() ? data + "/jwt.hex" : secret, secret.empty());
    httplib::Server server;
    server.new_task_queue = [] { return new RpcQueue; };
    server.set_payload_max_length(32 * 1024 * 1024);
    server.set_read_timeout(10, 0);
    server.set_write_timeout(10, 0);
    std::mutex lock;
    std::condition_variable_any ready;
    auto inbound = peer_port < 0 ? nullptr : node.listen_peers(transport, peer_port, connections, lock);
    std::jthread sync, sessions;
    if (!peers.empty()) {
        require(std::filesystem::is_regular_file(peers) && std::filesystem::is_regular_file(transport),
                "missing peer list or transport");
        std::signal(SIGPIPE, SIG_IGN);
        if (gossip)
            sessions = std::jthread([&, urls = wire::peer_list(peers)](std::stop_token stop) {
                node.run_peers(transport, urls, connections, lock, stop);
            });
    }
    if (!peers.empty()) {
        sync = std::jthread([&](std::stop_token stop) {
            std::unique_lock guard(lock);
            while (ready.wait(guard, stop, [&] { return node.sync_target() != Hash{}; })) {
                guard.unlock();
                bool retry = false;
                try {
                    node.sync_network(data + "/blocks", peers, transport, lock, stop, connections);
                } catch (const std::exception &e) {
                    std::cerr << "peer sync: " << e.what() << "\n";
                    retry = true;
                }
                guard.lock();
                if (retry)
                    ready.wait_for(guard, stop, std::chrono::seconds(5), [] { return false; });
                if (stop.stop_requested())
                    break;
            }
        });
    }
    std::mutex engine_waiter, public_waiter;
    auto handle = [&](const httplib::Request &req, httplib::Response &res, bool engine) {
        if (engine && !authenticated(key, req.get_header_value("Authorization"))) {
            res.status = 401;
            return;
        }
        auto request = Json::parse(req.body, nullptr, false);
        Json out;
        if (request.is_discarded())
            out = {{"jsonrpc", "2.0"},
                   {"id", nullptr},
                   {"error", {{"code", -32700}, {"message", "Parse error"}}}};
        else {
            std::unique_lock guard(lock);
            ReceiptWait wait{guard, ready, engine ? engine_waiter : public_waiter};
            if (request.is_array() && !request.empty() && request.size() <= 32) {
                out = Json::array();
                for (auto &item : request)
                    out.push_back(dispatch(node, item, engine, &wait));
            } else
                out = dispatch(node, request, engine, &wait);
        }
        ready.notify_all();
        res.set_content(out.dump(), "application/json");
    };
    server.Post("/",
                [&](const httplib::Request &req, httplib::Response &res) { handle(req, res, true); });
    if (port == 0)
        port = server.bind_to_any_port("127.0.0.1");
    else if (!server.bind_to_port("127.0.0.1", port))
        throw Missing("port unavailable");
    if (port <= 0)
        throw Missing("cannot bind");
    httplib::Server rpc;
    std::jthread listener;
    if (public_port != -1) {
        rpc.new_task_queue = [] { return new RpcQueue; };
        rpc.set_payload_max_length(8 * 1024 * 1024);
        rpc.set_read_timeout(10, 0);
        rpc.set_write_timeout(10, 0);
        rpc.Post("/", [&](const httplib::Request &req, httplib::Response &res) {
            auto host = req.get_header_value("Host");
            auto port_suffix = ":" + std::to_string(public_port);
            if (req.has_header("Origin") ||
                (host != "127.0.0.1" + port_suffix && host != "localhost" + port_suffix) ||
                !req.get_header_value("Content-Type").starts_with("application/json")) {
                res.status = 403;
                return;
            }
            handle(req, res, false);
        });
        if (!rpc.bind_to_port("127.0.0.1", public_port))
            throw Missing("RPC port unavailable");
        listener = std::jthread([&] { rpc.listen_after_bind(); });
    }
    std::cout << "listening 127.0.0.1:" << port << std::endl;
    auto ok = server.listen_after_bind();
    if (listener.joinable())
        rpc.stop();
    return ok ? 0 : 1;
}
} // namespace eth
