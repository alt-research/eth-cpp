#include "node.hpp"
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
Json dispatch(Node &node, const Json &req) {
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
        response["result"] = node.request(str(req.at("method")),
                                          req.contains("params") ? req.at("params") : Json::array());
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
int serve(int argc, char **argv) {
    std::string data, genesis, secret, transport, peers;
    bool orbit = false;
    unsigned jobs = 1;
    int port = 8551;
    for (int i = 2; i < argc; ++i) {
        std::string arg = argv[i];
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
        else if (arg == "--port")
            port = std::stoi(value);
        else if (arg == "--jobs")
            jobs = std::stoul(value);
        else
            throw Invalid("unknown option " + arg);
    }
    require(port >= 0 && port <= 65535 && jobs && jobs <= 64 && !genesis.empty() && !data.empty(),
            "usage: eth-cpp serve --data DIR --genesis FILE [--port PORT] [--jwt FILE] [--jobs N]");
    auto spec = Json::parse(read_file(genesis));
    std::filesystem::create_directories(data);
    require((peers.empty() && transport.empty()) || (orbit && !peers.empty() && !transport.empty()),
            "peer sync requires --orbit, --peers FILE and --transport PATH");
    Node node(data + "/chain.sqlite", spec, jobs, orbit);
    auto key = secret_file(secret.empty() ? data + "/jwt.hex" : secret, secret.empty());
    httplib::Server server;
    server.new_task_queue = [] { return new RpcQueue; };
    server.set_payload_max_length(32 * 1024 * 1024);
    server.set_read_timeout(10, 0);
    server.set_write_timeout(10, 0);
    std::mutex lock;
    std::condition_variable_any ready;
    std::jthread sync;
    if (!peers.empty()) {
        require(std::filesystem::is_regular_file(peers) && std::filesystem::is_regular_file(transport),
                "missing peer list or transport");
        std::signal(SIGPIPE, SIG_IGN);
        sync = std::jthread([&](std::stop_token stop) {
            std::unique_lock guard(lock);
            while (ready.wait(guard, stop, [&] { return node.sync_target() != Hash{}; })) {
                guard.unlock();
                bool retry = false;
                try {
                    node.sync_network(data + "/blocks", peers, transport, lock, stop);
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
    server.Post("/", [&](const httplib::Request &req, httplib::Response &res) {
        if (!authenticated(key, req.get_header_value("Authorization"))) {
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
            std::lock_guard guard(lock);
            if (request.is_array() && !request.empty() && request.size() <= 32) {
                out = Json::array();
                for (auto &item : request)
                    out.push_back(dispatch(node, item));
            } else
                out = dispatch(node, request);
        }
        ready.notify_all();
        res.set_content(out.dump(), "application/json");
    });
    if (port == 0)
        port = server.bind_to_any_port("127.0.0.1");
    else if (!server.bind_to_port("127.0.0.1", port))
        throw Missing("port unavailable");
    if (port <= 0)
        throw Missing("cannot bind");
    std::cout << "listening 127.0.0.1:" << port << std::endl;
    return server.listen_after_bind() ? 0 : 1;
}
} // namespace eth
