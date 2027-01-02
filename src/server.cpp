#include "peer.hpp"
#include "history.hpp"
#include "rpc_input.hpp"
#include "rpc_fields.hpp"
#include "filters.hpp"
#include "parity.hpp"
#include "wallet.hpp"
#include "graphql.hpp"
#include <atomic>
#include <charconv>
#include <httplib.h>
#include <openssl/hmac.h>
#include <openssl/rand.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sstream>
#include <set>
#include <unistd.h>
#include <filesystem>
#include <iostream>
#include <ctime>
#include <thread>
#include <csignal>
#include <signal.h>
#include <stop_token>
#include <condition_variable>

namespace eth {
namespace {
// Only serve installs these handlers. Keep SIGTERM unblocked for spawned
// peer transports. The handler only sets a guaranteed lock-free flag.
std::atomic_flag stopping{};
extern "C" void stop_serve(int) noexcept {
    stopping.test_and_set(std::memory_order_relaxed);
}

struct ServeSignals {
    struct sigaction interrupt{}, terminate{};
    ServeSignals() {
        stopping.clear();
        struct sigaction action{};
        action.sa_handler = stop_serve;
        action.sa_flags = SA_RESTART;
        sigemptyset(&action.sa_mask);
        if (sigaction(SIGINT, &action, &interrupt) != 0)
            throw Missing("installing SIGINT handler");
        if (sigaction(SIGTERM, &action, &terminate) != 0) {
            sigaction(SIGINT, &interrupt, nullptr);
            throw Missing("installing SIGTERM handler");
        }
    }
    ~ServeSignals() {
        sigaction(SIGTERM, &terminate, nullptr);
        sigaction(SIGINT, &interrupt, nullptr);
    }
};

// Both queues belong to one invocation of serve and stop together.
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
    explicit RpcQueue(int count = 2) {
        try {
            for (int i = 0; i < count; ++i)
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
        // An accept loop can also exit on an I/O error. Let pending receipt
        // waits finish before joining the workers in either listener.
        stopping.test_and_set();
        {
            std::lock_guard guard(mutex);
            stopped = true;
        }
        ready.notify_all();
        workers.clear();
    }
};
// All requested ports are bound. Keep the listener threads inside this call
// so that even startup failures unwind before any captured state is destroyed.
int listen_http(httplib::Server &primary, httplib::Server *secondary,
                std::condition_variable_any &ready, std::ostream &log, int port, int assigned_rpc = 0) {
    std::atomic_bool finished{};
    bool secondary_ok = !secondary;
    std::jthread listener;
    if (secondary)
        listener = std::jthread([&](std::stop_token stop) {
            std::stop_callback close(stop, [&] { secondary->stop(); });
            try {
                secondary_ok = secondary->listen_after_bind();
            } catch (const std::exception &e) {
                std::cerr << "RPC listener: " << e.what() << '\n';
            }
            finished = true;
            stopping.test_and_set();
        });
    bool ok;
    {
        std::jthread watcher([&](std::stop_token stop) {
            while (!stop.stop_requested()) {
                // A stop between bind and listen would report a startup
                // failure. Wait for each loop to start or finish first.
                if (stopping.test() && primary.is_running() &&
                    (!secondary || secondary->is_running() || finished)) {
                    ready.notify_all();
                    if (secondary)
                        secondary->stop();
                    primary.stop();
                    return;
                }
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
            }
        });
        log << "listening 127.0.0.1:" << port << std::endl;
        if (assigned_rpc)
            log << "rpc listening 127.0.0.1:" << assigned_rpc << std::endl;
        ok = primary.listen_after_bind();
    }
    if (listener.joinable()) {
        listener.request_stop();
        listener.join();
    }
    return ok && secondary_ok ? 0 : 1;
}

bytes secret_file(const std::string &path, bool create) {
    if (create && (!std::filesystem::exists(path) || std::filesystem::file_size(path) == 0)) {
        bytes b(32, 0);
        if (RAND_bytes(b.data(), 32) != 1)
            throw Missing("random source unavailable");
        int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0600);
        // An interrupted first start can leave a zero-length file. Check
        // the opened inode before writing and never truncate a nonempty key.
        if (fd < 0 && errno == EEXIST) {
            fd = open(path.c_str(), O_WRONLY | O_NOFOLLOW | O_NONBLOCK);
            struct stat st{};
            if (fd >= 0 && (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_nlink != 1 ||
                            st.st_size != 0 || fchmod(fd, 0600) != 0)) {
                close(fd);
                throw Missing("cannot initialize existing key file");
            }
        }
        if (fd < 0)
            throw Missing("could not create key file");
        auto text = hex_data(b);
        auto written = write(fd, text.data(), text.size());
        const auto synced = fsync(fd);
        if (close(fd) != 0 || synced != 0 || written != ssize_t(text.size()))
            throw Missing("could not write key file");
        return b;
    }
    auto text = read_file(path);
    while (!text.empty() && std::isspace(uint8_t(text.back())))
        text.pop_back();
    auto key = unhex(text);
    require(key.size() == 32, "need 32-byte secret");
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
    uint32_t default_ms, max_ms;
    Json submit(Node &node, const Json &params) const {
        require(params.is_array() && (params.size() == 1 || params.size() == 2),
                "expected a transaction and optional timeout");
        std::unique_lock reserve(slot, std::try_to_lock);
        if (!reserve)
            throw RpcError(-32005, "receipt waiter busy");
        // EIP-7966 falls back to the default for invalid timeouts, even above the cap.
        uint64_t ms = default_ms;
        if (params.size() == 2 && params[1].is_number_unsigned()) {
            auto requested = params[1].get<uint64_t>();
            if (requested && requested <= max_ms)
                ms = requested;
        }
        if (stopping.test())
            throw RpcError(-32000, "server shutting down");
        auto id = node.submit_immediate(rpc_data(params[0]));
        using namespace std::chrono;
        auto end = steady_clock::now() + milliseconds(ms);
        for (;;) {
            auto receipt = node.receipt(id);
            if (!receipt.is_null())
                return receipt;
            auto now = steady_clock::now();
            if (now >= end)
                throw RpcError(4, "transaction receipt timeout", hex_data(id));
            if (stopping.test())
                throw RpcError(-32000, "server shutting down", hex_data(id));
            // A background peer import can also advance the canonical head.
            ready.wait_until(lock, std::min(end, now + milliseconds(100)));
        }
    }
};
bool archive_method(std::string_view method) {
    // Enumerate reads explicitly. In particular, account signing, filter
    // state, simulation and fork choice are not part of archive browsing.
    static constexpr std::string_view reads[] = {"web3_clientVersion",
                                                 "web3_sha3",
                                                 "net_version",
                                                 "net_peerCount",
                                                 "net_listening",
                                                 "eth_chainId",
                                                 "eth_capabilities",
                                                 "eth_protocolVersion",
                                                 "eth_blockNumber",
                                                 "erigon_blockNumber",
                                                 "erigon_forks",
                                                 "eth_syncing",
                                                 "eth_getBalance",
                                                 "eth_getAccount",
                                                 "eth_getAccountInfo",
                                                 "eth_getCode",
                                                 "eth_getStorageAt",
                                                 "eth_getStorageValues",
                                                 "eth_getTransactionCount",
                                                 "eth_getProof",
                                                 "eth_getMultiProof",
                                                 "eth_getBlockByNumber",
                                                 "eth_getBlockByHash",
                                                 "eth_getHeaderByHash",
                                                 "eth_getHeaderByNumber",
                                                 "erigon_getBlockByTimestamp",
                                                 "erigon_getHeaderByHash",
                                                 "erigon_getHeaderByNumber",
                                                 "ots_getHeaderByNumber",
                                                 "eth_getBlockTransactionCountByNumber",
                                                 "eth_getBlockTransactionCountByHash",
                                                 "eth_getTransactionByBlockNumberAndIndex",
                                                 "eth_getTransactionByBlockHashAndIndex",
                                                 "eth_getTransactionByHash",
                                                 "eth_getTransactionBySenderAndNonce",
                                                 "ots_getTransactionBySenderAndNonce",
                                                 "ots_hasCode",
                                                 "ots_getBlockTransactions",
                                                 "ots_getBlockDetails",
                                                 "ots_getBlockDetailsByHash",
                                                 "eth_getTransactionReceipt",
                                                 "eth_getBlockReceipts",
                                                 "eth_getUncleCountByBlockHash",
                                                 "eth_getUncleCountByBlockNumber",
                                                 "eth_getUncleByBlockHashAndIndex",
                                                 "eth_getUncleByBlockNumberAndIndex",
                                                 "eth_getLogs",
                                                 "erigon_getLogs",
                                                 "erigon_getLatestLogs",
                                                 "erigon_getLogsByHash",
                                                 "erigon_getBlockReceiptsByBlockHash",
                                                 "debug_getRawHeader",
                                                 "debug_getAccessibleState",
                                                 "debug_getRawBlock",
                                                 "debug_getRawReceipts",
                                                 "debug_getRawTransaction",
                                                 "debug_getRawTransactions",
                                                 "debug_getRawBlockAccessList"};
    return std::find(std::begin(reads), std::end(reads), method) != std::end(reads);
}
bool rpc_envelope(const Json &req) {
    const auto version = req.find("jsonrpc");
    const auto method = req.find("method");
    const auto params = req.find("params");
    return version != req.end() && *version == "2.0" && method != req.end() &&
           method->is_string() && !str(*method).empty() &&
           (params == req.end() || params->is_structured());
}
Json dispatch(Node &node, const Json &req, RpcInput::Duplicate repeated = RpcInput::Duplicate::None,
              bool authenticated_api = true, const ReceiptWait *wait = nullptr,
              FilterSet *subscriptions = nullptr, bool loopback_admin = false,
              const Wallet *wallet = nullptr, bool rpc_trace = false, bool archive = false,
              Node::SingleReply *reply = nullptr) {
    Json response = {{"jsonrpc", "2.0"}, {"id", nullptr}};
    auto error = [&](int code, const char *msg) {
        response["error"] = {{"code", code}, {"message", msg}};
    };
    try {
        if (auto id = req.find("id"); id != req.end()) {
            if (!id->is_string() && !id->is_number() && !id->is_null())
                throw RpcError(-32600, "Invalid request");
            response["id"] = *id;
        }
        if (!rpc_envelope(req))
            throw RpcError(-32600, "Invalid request");
        auto &method = str(req.at("method"));
        const bool debug_subscription = method == "debug_subscribe" || method == "debug_unsubscribe";
        if (archive && !archive_method(method))
            throw RpcError(-32601, "Method not found");
        if (!authenticated_api &&
            !(rpc_trace &&
              (debug_subscription || parity_method(method) || method == "ots_getTransactionError" ||
               method == "ots_traceTransaction" || method == "ots_getInternalOperations" ||
               method == "ots_getContractCreator" ||
               method == "debug_traceCall" || method == "debug_storageRangeAt" ||
               method == "debug_accountAt" || method == "debug_accountInfoAt" ||
               method == "debug_intermediateRoots" || method == "reth_getBalanceChangesInBlock" ||
               method == "debug_traceTransaction" || method == "debug_traceBlockByHash" ||
               method == "debug_traceBlockByNumber" || method == "debug_traceBlock" ||
               method == "debug_traceBadBlock")) &&
            !(loopback_admin && (method == "admin_addPeer" || method == "admin_peers")) &&
            method != "admin_nodeInfo" && method != "debug_getRawHeader" &&
            method != "debug_getRawBlock" && method != "debug_getRawReceipts" &&
            method != "debug_getRawTransaction" && method != "debug_getRawTransactions" &&
            method != "debug_getRawBlockAccessList" && method != "debug_getRawExecutionRequests" &&
            method != "debug_getBadBlocks" && method != "debug_getAccessibleState" &&
            method != "debug_executionWitness" && method != "debug_executionWitnessByBlockHash" &&
            !method.starts_with("eth_") && !method.starts_with("net_") &&
            !method.starts_with("web3_") && !method.starts_with("txpool_") &&
            method != "ots_hasCode" && method != "ots_getTransactionBySenderAndNonce" &&
            method != "ots_getBlockTransactions" &&
            method != "ots_getBlockDetails" && method != "ots_getBlockDetailsByHash" &&
            method != "erigon_blockNumber" && method != "erigon_forks" &&
            method != "erigon_getLogs" && method != "erigon_getLatestLogs" &&
            method != "erigon_getBlockByTimestamp" && method != "erigon_getHeaderByHash" &&
            method != "erigon_getHeaderByNumber" && method != "ots_getHeaderByNumber" &&
            method != "erigon_getBlockReceiptsByBlockHash" &&
            method != "erigon_getLogsByHash" && method != "testing_buildBlockV1" &&
            method != "testing_commitBlockV1")
            throw RpcError(-32601, "Method not found");
        if (repeated != RpcInput::Duplicate::None && method.starts_with("engine_")) {
            if (method.starts_with("engine_newPayload") ||
                method.starts_with("engine_executeStatelessPayload"))
                throw RpcError(-32602, "Duplicate payload member");
            if (method == "engine_exchangeTransitionConfigurationV1")
                throw RpcError(-32602, "Duplicate transition configuration member");
            if (method == "engine_getClientVersionV1")
                throw RpcError(-32602, "Duplicate client identity member");
            // Reject ambiguous reads before getPayload can freeze a build.
            // Only forkchoice defers errors in its second argument.
            if (!method.starts_with("engine_forkchoiceUpdated"))
                throw RpcError(-32602, "Duplicate Engine request member");
            if (repeated == RpcInput::Duplicate::Request)
                throw RpcError(-32602, "Duplicate forkchoice member");
        }
        static const Json empty = Json::array();
        auto args = req.find("params");
        const auto &params = args == req.end() ? empty : *args;
        if (authenticated_api && wallet && Wallet::handles(method))
            response["result"] = wallet->request(node, method, params);
        else if (debug_subscription && !subscriptions)
            throw RpcError(-32601, "notifications not supported");
        else if (subscriptions &&
                 (debug_subscription || method == "eth_subscribe" || method == "eth_unsubscribe"))
            response["result"] = node.filter_request(method, params, subscriptions);
        else if (wait && method == "eth_sendRawTransactionSync")
            response["result"] = wait->submit(node, req.at("params"));
        else
            response["result"] =
                node.request(method, params, repeated == RpcInput::Duplicate::SecondArgument, reply);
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
void read_local_bump(std::string_view value, std::optional<unsigned> &bump) {
    require(!bump, "duplicate --txpool-local-price-bump");
    const auto end = value.data() + value.size();
    const auto [next, err] = std::from_chars(value.data(), end, bump.emplace());
    require(err == std::errc{} && next == end && *bump <= 100,
            "--txpool-local-price-bump requires a decimal percentage from 0 to 100");
}
void read_builder_limit(std::string_view value, uint64_t &limit) {
    require(!limit, "duplicate --builder-gas-limit");
    const auto end = value.data() + value.size();
    const auto [next, err] = std::from_chars(value.data(), end, limit);
    require(err == std::errc{} && next == end && limit >= 5000 && limit <= INT64_MAX,
            "--builder-gas-limit requires a decimal integer from 5000 to 9223372036854775807");
}
void read_sync_timeout(std::string_view value, uint32_t &ms) {
    require(!ms, "duplicate transaction sync timeout option");
    const auto end = value.data() + value.size();
    const auto [next, err] = std::from_chars(value.data(), end, ms);
    require(err == std::errc{} && next == end && ms > 0,
            "transaction sync timeout must be 1..4294967295 milliseconds");
}
} // namespace
Json fixture_rpc(Node &node, const Json &request) {
    return dispatch(node, request);
}
// Isolated conformance input. The fixture supplies the historical PoW chain
// and merge boundary. Execute every transition and check every commitment.
// Keep the fixture chain in memory, including for isolated Hive tests.
Node::Node(const Json &spec, View chain_rlp, unsigned workers)
    : db(":memory:"), jobs(workers), fixture_mode(true) {
    auto parent = db.start(spec, false, true);
    uint256 total = uint64_t(parent.difficulty);
    fixture_difficulties.emplace(parent.hash, total);
    const auto &config = spec.at("config");
    const auto threshold = config.contains("terminalTotalDifficulty")
                               ? std::optional{quantity(config.at("terminalTotalDifficulty"))}
                               : std::nullopt;
    while (!chain_rlp.empty()) {
        try {
            // Historical chains can activate Paris by total difficulty alone.
            // Record the activation before choosing the next header layout.
            if (parent.rev < Revision::PARIS && threshold && total >= *threshold &&
                !config.contains("mergeNetsplitBlock") && !db.chain.schedule.empty() &&
                db.chain.schedule.back().second < Revision::PARIS) {
                const auto height = uint64_t(parent.number) + 1;
                require(db.chain.schedule.back().first <= height, "fork after terminal difficulty");
                db.chain.schedule.emplace_back(height, Revision::PARIS);
            }
            auto b = Block::decode(take(chain_rlp).raw, db.chain);
            if (parent.number == 0 && b.h.number == 0) {
                require(b.h.hash == parent.hash && b.txs.empty() && b.uncles.empty(),
                        "genesis does not match test chain");
                continue;
            }
            require(b.h.parent_hash == parent.hash, "disconnected test chain");
            if (parent.rev < Revision::PARIS && threshold)
                require((total >= *threshold) == (b.h.rev >= Revision::PARIS), "merge threshold");
            import_peer_block(b);
            total += uint64_t(b.h.difficulty);
            fixture_difficulties.emplace(b.h.hash, total);
            parent = b.h;
        } catch (const std::exception &e) {
            throw Invalid("fixture block " + std::to_string(parent.number + 1) + ": " + e.what());
        }
    }
    db.choose(parent, {}, {});
    std::cerr << "fixture head " << parent.number << " " << hex_data(parent.hash) << "\n";
}
int rpc_fixtures(int argc, char **argv) {
    constexpr auto usage = "usage: eth-cpp rpc-fixtures GENESIS CHAIN.rlp [RLPX] [--builder] "
                           "[--builder-gas-limit N] [--graphql-legacy] [--txpool-local-price-bump N]";
    require(argc >= 4, usage);
    std::string transport;
    bool refresh_proposals = false, graph_legacy = false;
    std::optional<unsigned> local_bump;
    uint64_t builder_limit = 0;
    for (int i = 4; i < argc; ++i) {
        const auto arg = std::string_view{argv[i]};
        if (arg == "--builder" && !refresh_proposals)
            refresh_proposals = true;
        else if (arg == "--graphql-legacy" && !graph_legacy)
            graph_legacy = true;
        else if (arg == "--txpool-local-price-bump" && i + 1 < argc)
            read_local_bump(argv[++i], local_bump);
        else if (arg == "--builder-gas-limit" && i + 1 < argc)
            read_builder_limit(argv[++i], builder_limit);
        else if (i == 4 && !arg.starts_with("--"))
            transport = arg;
        else
            throw Invalid(usage);
    }
    auto raw = read_file(argv[3]);
    Node node(Json::parse(read_file(argv[2])), {reinterpret_cast<const uint8_t *>(raw.data()), raw.size()},
              2);
    node.set_builder_gas_limit(builder_limit);
    if (local_bump)
        node.set_local_price_bump(*local_bump);
    std::mutex lock;
    auto inbound = transport.empty() ? nullptr : node.listen_peers(transport, 0, 1, lock);
    // Timed Engine sequences may add transactions after forkchoiceUpdated.
    // Leave ordinary deterministic fixture replay independent of wall time.
    std::jthread builder;
    if (refresh_proposals)
        builder = std::jthread([&](std::stop_token stop) { node.run_builder(lock, stop); });
    std::string line;
    while (std::getline(std::cin, line)) {
        std::lock_guard guard(lock);
        RpcInput input(line, true);
        auto &request = input.request;
        if (request.contains("query") && !request.contains("jsonrpc")) {
            auto result = graphql(node, request, graph_legacy);
            std::cout << Json{{"status", result.status}, {"body", result.body}}.dump() << std::endl;
        } else
            std::cout << dispatch(node, request, input.repeated[0]).dump() << std::endl;
    }
    return 0;
}
int serve(int argc, char **argv) {
    std::string data, genesis, secret, transport, peers, host_names, prefix = "eth_cpp_";
    std::string_view devnet;
    bool gossip = false, legacy_engine = false, testing = false;
    bool loopback_admin = false, graph = false, graph_legacy = false, rpc_trace = false;
    std::string_view wal_sync;
    std::optional<unsigned> local_bump;
    bool local_discovery = false, hive_discovery = false, archive = false;
    std::optional<Hash> checkpoint;
    std::string source_dir;
    std::string advertise, wallet_file, fixture;
    std::vector<std::string> seeds, trees;
    unsigned jobs = 1, connections = 3;
    uint32_t sync_default_ms = 0, sync_max_ms = 0;
    int port = 8551, public_port = -1, peer_port = -1;
    bool snap = false, explicit_sync = false;
    unsigned snap_version = 0;
    uint64_t history = UINT64_MAX, retain = 0, prune_interval = 0, builder_limit = 0;
    for (int i = 2; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--mainnet-archive") {
            archive = true;
            continue;
        }
        if (arg == "--rpc-trace") {
            rpc_trace = true;
            continue;
        }
        if (arg == "--graphql-legacy") {
            require(!graph_legacy, "duplicate --graphql-legacy");
            graph_legacy = true;
            continue;
        }
        if (arg == "--graphql") {
            graph = true;
            continue;
        }
        if (arg == "--hive-discovery") {
            hive_discovery = true;
            continue;
        }
        if (arg == "--local-discovery") {
            local_discovery = true;
            continue;
        }
        if (arg == "--allow-loopback-admin") {
            loopback_admin = true;
            continue;
        }
        if (arg == "--legacy-engine") {
            legacy_engine = true;
            continue;
        }
        if (arg == "--testing") {
            testing = true;
            continue;
        }
        if (arg == "--gossip") {
            gossip = true;
            continue;
        }
        if (arg == "--orbit" || arg == "--devnet") {
            require(devnet.empty(), "choose only one --devnet or --orbit");
            if (arg == "--orbit")
                devnet = "orb-devnet-1";
            else {
                require(i + 1 < argc && *argv[i + 1], "missing --devnet name");
                devnet = argv[++i];
            }
            continue;
        }
        require(i + 1 < argc, "missing option value");
        auto value = argv[++i];
        if (arg == "--data")
            data = value;
        else if (arg == "--genesis")
            genesis = value;
        else if (arg == "--wal-sync") {
            require(wal_sync.empty(), "duplicate --wal-sync");
            wal_sync = value;
            require(wal_sync == "full" || wal_sync == "normal", "expected --wal-sync full or normal");
        } else if (arg == "--checkpoint-id") {
            require(!checkpoint, "duplicate --checkpoint-id");
            checkpoint = parse_checkpoint_id(value);
        } else if (arg == "--state-source") {
            require(source_dir.empty() && *value, "expected one --state-source directory");
            source_dir = value;
        } else if (arg == "--txpool-local-price-bump")
            read_local_bump(value, local_bump);
        else if (arg == "--builder-gas-limit")
            read_builder_limit(value, builder_limit);
        else if (arg == "--fixture-chain")
            fixture = value;
        else if (arg == "--peers")
            peers = value;
        else if (arg == "--discovery-tree")
            trees.emplace_back(value);
        else if (arg == "--local-seed")
            seeds.emplace_back(value);
        else if (arg == "--advertise")
            advertise = value;
        else if (arg == "--sync") {
            require(std::string_view(value) == "snap" || std::string_view(value) == "full",
                    "sync must be full or snap");
            explicit_sync = true;
            snap = std::string_view(value) == "snap";
        } else if (arg == "--snap-version") {
            auto text = std::string_view(value);
            require(!snap_version && (text == "1" || text == "2"),
                    "expected a single --snap-version 1 or 2");
            snap_version = text == "1" ? 1 : 2;
        } else if (arg == "--wallet-key") {
            require(wallet_file.empty() && *value, "expected one wallet key file");
            wallet_file = value;
        } else if (arg == "--prune-interval") {
            auto text = std::string_view(value);
            require(prune_interval == 0 && !text.empty() &&
                        text.find_first_not_of("0123456789") == text.npos,
                    "expected one positive pruning interval");
            prune_interval = std::stoull(value);
            require(prune_interval > 0, "expected positive pruning interval");
        } else if (arg == "--retain-states") {
            size_t end = 0;
            retain = std::stoull(value, &end);
            require(end == std::string_view(value).size() && value[0] != '-' && retain > 0,
                    "expected positive state retention");
        } else if (arg == "--history") {
            size_t end = 0;
            history = std::stoull(value, &end);
            require(end == std::string_view(value).size() && value[0] != '-' && history >= 256,
                    "snapshot history must retain at least 256 blocks");
        } else if (arg == "--transport")
            transport = value;
        else if (arg == "--jwt")
            secret = value;
        else if (arg == "--hosts")
            host_names = value;
        else if (arg == "--metrics-prefix") {
            prefix = value;
            require(!prefix.empty() && prefix.size() <= 64 && !std::isdigit(uint8_t(prefix[0])) &&
                        prefix.find_first_not_of(
                            "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_") ==
                            std::string::npos,
                    "invalid metric prefix");
        } else if (arg == "--p2p-port") {
            peer_port = std::stoi(value);
            require(peer_port >= 0 && peer_port <= 65535, "invalid P2P port");
        } else if (arg == "--rpc-port") {
            if (std::string_view(value) == "auto")
                public_port = 0;
            else {
                public_port = std::stoi(value);
                require(public_port > 0 && public_port <= 65535, "invalid loopback RPC port");
            }
        } else if (arg == "--rpc-txsync-default-ms")
            read_sync_timeout(value, sync_default_ms);
        else if (arg == "--rpc-txsync-max-ms")
            read_sync_timeout(value, sync_max_ms);
        else if (arg == "--port")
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
            "usage: eth-cpp serve --data DIR --genesis FILE [--devnet NAME | --orbit] "
            "[--port PORT] [--jwt FILE] [--jobs N] [--wal-sync full|normal]");
    require(wal_sync.empty() || (!archive && fixture.empty()),
            "--wal-sync requires a writable on-disk node");
    if (!devnet.empty()) {
        require(!archive && fixture.empty(),
                "public devnet conflicts with --mainnet-archive or --fixture-chain");
#ifndef ETHCPP_BOGOTA
        const auto native = std::getenv("ETHCPP_NATIVE_BOGOTA");
        if (!native || std::string_view{native} != "1")
            throw Missing(
                "devnet server requires -DBOGOTA=ON or experimental ETHCPP_NATIVE_BOGOTA=1");
#endif
    }
    if (!sync_default_ms)
        sync_default_ms = 2000;
    if (!sync_max_ms)
        sync_max_ms = 10000;
    require(sync_default_ms <= sync_max_ms, "default transaction sync timeout exceeds maximum");
    auto spec = Json::parse(read_file(genesis));
    require(!hive_discovery || (testing && !fixture.empty() && !local_discovery && peers.empty() &&
                                 peer_port == 30304 && !archive && trees.empty()),
            "--hive-discovery requires an isolated Hive fixture source");
    require(local_discovery ? peer_port >= 0 && peers.empty() && seeds.size() <= 8
                            : seeds.empty() && advertise.empty(),
            "local discovery requires --p2p-port, --transport and up to 8 --local-seed entries");
    require(trees.empty() || (trees.size() <= 4 && peer_port < 0 && peers.empty() && !local_discovery &&
                              !transport.empty() && std::filesystem::is_regular_file(transport)),
            "use up to four --discovery-tree entries with --transport and no local or static peers");
    require(!rpc_trace || public_port != -1, "--rpc-trace requires --rpc-port");
    require(!graph_legacy || graph, "--graphql-legacy requires --graphql");
    require(!graph || public_port != -1, "--graphql requires --rpc-port");
    require(!prune_interval || retain, "--prune-interval requires --retain-states");
    require(!snap_version || snap, "--snap-version requires --sync snap");
    require(!checkpoint || archive, "--checkpoint-id requires --mainnet-archive");
    require(source_dir.empty() || checkpoint, "--state-source requires --checkpoint-id");
    if (archive) {
        require(public_port > 0 && !testing && !snap && !graph && !rpc_trace &&
                    !loopback_admin && !legacy_engine && !retain && secret.empty() &&
                    wallet_file.empty() && fixture.empty() && transport.empty() && peer_port < 0 &&
                    peers.empty() && trees.empty() && !local_discovery && !gossip && !builder_limit &&
                    !local_bump,
                "--mainnet-archive requires --rpc-port and read-only operation");
    } else {
        std::filesystem::create_directories(data);
    }
    require(!trees.empty() || (peer_port >= 0 && !transport.empty() && peers.empty() && !gossip) ||
                (peer_port < 0 && !gossip && peers.empty() && transport.empty()) ||
                ((!devnet.empty() || gossip || explicit_sync) && !peers.empty() && !transport.empty()),
            "peer mode requires --sync, --devnet, --orbit or --gossip with --peers FILE and "
            "--transport PATH");
    ServeSignals signals;
    std::unique_ptr<Node> instance;
    if (archive) {
        instance = std::make_unique<Node>(spec, data + "/chain.sqlite", jobs, checkpoint, source_dir);
    } else if (!fixture.empty()) {
        require(testing && (peers.empty() || gossip) && trees.empty() && !local_discovery &&
                    !snap && !retain && wallet_file.empty(),
                "--fixture-chain requires --testing and isolated in-memory execution");
        auto raw = read_file(fixture);
        auto blocks = View{reinterpret_cast<const uint8_t *>(raw.data()), raw.size()};
        instance = std::make_unique<Node>(spec, blocks, jobs);
    } else {
        instance = std::make_unique<Node>(data + "/chain.sqlite", spec, jobs, devnet);
        if (wal_sync == "normal") {
            instance->enable_periodic_wal();
            std::cerr << "warning: --wal-sync normal can lose recent blocks, fork choice and pending "
                         "transactions after a system crash or power loss\n";
        }
    }
    auto &node = *instance;
    node.set_builder_gas_limit(builder_limit);
    if (local_bump)
        node.set_local_price_bump(*local_bump);
    require(snap || history == UINT64_MAX, "--history requires --sync snap");
    if (snap)
        node.enable_snap(history, snap_version ? snap_version : 2);
    if (retain)
        node.enable_pruning(retain, prune_interval);
    if (fixture.empty() && !snap && (!peers.empty() || !trees.empty()))
        node.recover_snapshot_prefix(data + "/blocks");
    if (legacy_engine)
        node.allow_legacy_engine();
    if (testing)
        node.enable_testing();
    auto key =
        archive ? bytes{} : secret_file(secret.empty() ? data + "/jwt.hex" : secret, secret.empty());
    std::unique_ptr<Wallet> wallet;
    if (!wallet_file.empty())
        wallet = std::make_unique<Wallet>(wallet_file);
    // cpp-httplib defaults to SO_REUSEPORT on supported systems. Sharing an
    // address would distribute requests across unrelated RPC listeners.
    auto listener_options = [](socket_t socket) {
        httplib::set_socket_opt(socket, SOL_SOCKET, SO_REUSEADDR, 1);
    };
    httplib::Server server;
    server.set_socket_options(listener_options);
    // A response can span multiple writes. Send the tail immediately
    // even when the peer has a delayed ACK pending on the first part.
    server.set_tcp_nodelay(true);
    // Keep-alive connections occupy a worker while idle. Allow concurrent
    // consensus clients to fetch bodies without waiting for the socket timeout.
    server.new_task_queue = [] { return new RpcQueue(8); };
    server.set_keep_alive_timeout(1);
    server.set_payload_max_length(32 * 1024 * 1024);
    server.set_read_timeout(10, 0);
    server.set_write_timeout(10, 0);
    std::mutex lock;
    std::condition_variable_any ready;
    auto inbound = peer_port < 0 ? nullptr
                                 : node.listen_peers(transport, peer_port, connections, lock,
                                                     secret_file(data + "/nodekey.hex", true));
    std::jthread discovery, sync, sessions;
    if (!trees.empty()) {
        std::signal(SIGPIPE, SIG_IGN);
        discovery = node.dns_discovery(transport, trees, connections, lock);
    }
    if (hive_discovery)
        node.start_hive_discovery(transport, lock);
    if (local_discovery)
        discovery = node.local_discovery(transport, data, advertise, seeds, lock);
    if (!peers.empty()) {
        require(std::filesystem::is_regular_file(peers) && std::filesystem::is_regular_file(transport),
                "missing peer list or transport");
        std::signal(SIGPIPE, SIG_IGN);
        if (gossip)
            sessions = std::jthread([&, urls = wire::peer_list(peers)](std::stop_token stop) {
                // Bootstrap owns the initial Snap session. Keep an ordinary
                // ETH connection available in both directions afterwards.
                if (snap) {
                    std::unique_lock guard(lock);
                    if (!ready.wait(guard, stop, [&] { return node.initialized(); }))
                        return;
                }
                node.run_peers(transport, urls, connections, lock, stop);
            });
    }
    if (!peers.empty() || inbound || !trees.empty()) {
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
                ready.notify_all();
                if (retry)
                    ready.wait_for(guard, stop, std::chrono::seconds(5), [] { return false; });
                if (stop.stop_requested())
                    break;
            }
        });
    }
    std::mutex engine_waiter, public_waiter;
    auto respond = [&](const std::string &body, bool engine, FilterSet *subscriptions = nullptr) {
        RpcInput input(body, engine);
        auto &request = input.request;
        Json out;
        Node::SingleReply reply;
        if (request.is_discarded())
            out = {{"jsonrpc", "2.0"},
                   {"id", nullptr},
                   {"error", {{"code", -32700}, {"message", "Parse error"}}}};
        else {
            std::unique_lock guard(lock);
            ReceiptWait wait{guard, ready, engine ? engine_waiter : public_waiter, sync_default_ms,
                             sync_max_ms};
            auto handle = [&](const Json &item, size_t i) {
                auto result = dispatch(node, item, input.repeated[i], engine, &wait, subscriptions,
                                       loopback_admin, engine ? wallet.get() : nullptr, rpc_trace,
                                       archive, request.is_array() ? nullptr : &reply);
                // Execute notifications normally, including permission checks and side effects.
                // Invalid envelopes still get an error and an explicit null ID gets a reply.
                if (!item.contains("id") && rpc_envelope(item))
                    return Json();
                return result;
            };
            if (request.is_array() && !request.empty() && request.size() <= RpcInput::batch_limit) {
                out = Json::array();
                for (size_t i = 0; i < request.size(); ++i) {
                    auto result = handle(request[i], i);
                    if (!result.is_null())
                        out.push_back(std::move(result));
                }
            } else
                out = handle(request, 0);
        }
        ready.notify_all();
        if (out.is_null() || (out.is_array() && out.empty()))
            return std::string{};
        if (reply.payload && !out.contains("error")) {
            std::ostringstream stream;
            stream << "{\"id\":" << out.at("id") << ",\"jsonrpc\":\"2.0\",\"result\":" << *reply.payload
                   << '}';
            return std::move(stream).str();
        }
        const auto &encoded = reply.encoded;
        if (!encoded.empty() && !out.contains("error"))
            return "{\"id\":" + out.at("id").dump() + ",\"jsonrpc\":\"2.0\",\"result\":" + encoded + "}";
        return out.dump();
    };
    server.Post("/", [&](const httplib::Request &req, httplib::Response &res) {
        if (!authenticated(key, req.get_header_value("Authorization"))) {
            res.status = 401;
            return;
        }
        res.set_content(respond(req.body, true), "application/json");
    });
    std::set<std::string> allowed{"127.0.0.1", "localhost"};
    auto lower = [](std::string name) {
        for (auto &c : name)
            c = char(std::tolower(uint8_t(c)));
        return name;
    };
    std::istringstream names(host_names);
    for (std::string name; std::getline(names, name, ',');) {
        name.erase(0, name.find_first_not_of(" \t"));
        name.erase(name.find_last_not_of(" \t") + 1);
        if (!name.empty())
            allowed.insert(lower(name));
    }
    auto valid_host = [&](const httplib::Request &req) {
        if (req.get_header_value_count("Host") != 1)
            return false;
        auto host = lower(req.get_header_value("Host"));
        if (auto end = host.find(':'); end != std::string::npos) {
            auto suffix = host.substr(end + 1);
            if (suffix.empty() || suffix.size() > 5 ||
                suffix.find_first_not_of("0123456789") != std::string::npos ||
                std::stoul(suffix) > 65535)
                return false;
            host.resize(end);
        }
        return allowed.contains(host);
    };
    server.Get("/metrics", [](const httplib::Request &, httplib::Response &res) { res.status = 401; });
    constexpr unsigned max_sockets = 4;
    std::atomic_uint sockets = 0;
    httplib::Server rpc;
    rpc.set_socket_options(listener_options);
    rpc.set_tcp_nodelay(true);
    int assigned_rpc = 0;
    if (public_port != -1) {
        // Reserve two workers for ordinary HTTP calls even when every
        // permitted WebSocket is open. Engine has a separate listener.
        rpc.new_task_queue = [] { return new RpcQueue(max_sockets + 2); };
        rpc.set_payload_max_length(8 * 1024 * 1024);
        rpc.set_keep_alive_timeout(1);
        rpc.set_read_timeout(10, 0);
        rpc.set_write_timeout(10, 0);
        // Validate the Host and Origin before any HTTP 101 upgrade.
        rpc.set_pre_routing_handler([&](const httplib::Request &req, httplib::Response &res) {
            if (req.has_header("Origin") || !valid_host(req)) {
                res.status = 403;
                return httplib::Server::HandlerResponse::Handled;
            }
            if (req.has_header("Upgrade") && sockets >= max_sockets) {
                res.status = 503;
                return httplib::Server::HandlerResponse::Handled;
            }
            return httplib::Server::HandlerResponse::Unhandled;
        });
        if (graph) {
            rpc.Post("/graphql", [&](const httplib::Request &req, httplib::Response &res) {
                if (!req.get_header_value("Content-Type").starts_with("application/json")) {
                    res.status = 415;
                    return;
                }
                if (req.body.size() > 512 * 1024) {
                    res.status = 413;
                    return;
                }
                auto input = Json::parse(req.body, nullptr, false);
                if (!input.is_object()) {
                    res.status = 400;
                    res.set_content(R"({"errors":[{"message":"expected JSON object"}]})",
                                    "application/json");
                    return;
                }
                std::lock_guard guard(lock);
                auto result = graphql(node, input, graph_legacy);
                res.status = result.status;
                res.set_content(result.body.dump(), "application/json");
            });
        }
        rpc.Get("/metrics", [&](const httplib::Request &, httplib::Response &res) {
            std::lock_guard guard(lock);
            res.set_content(node.metrics(prefix), "text/plain; version=0.0.4; charset=utf-8");
        });
        rpc.Post("/", [&](const httplib::Request &req, httplib::Response &res) {
            if (!req.get_header_value("Content-Type").starts_with("application/json")) {
                res.status = 403;
                return;
            }
            res.set_content(respond(req.body, false), "application/json");
        });
        if (archive) {
            if (!rpc.bind_to_port("127.0.0.1", public_port))
                throw Missing("RPC port unavailable");
            return listen_http(rpc, nullptr, ready, std::cerr, public_port);
        }
        rpc.set_websocket_max_message_length(8 * 1024 * 1024);
        rpc.set_websocket_max_missed_pongs(2);
        rpc.WebSocket("/", [&](const httplib::Request &, httplib::ws::WebSocket &ws) {
            struct Reservation {
                std::atomic_uint &count;
                ~Reservation() { --count; }
            } reservation{sockets};
            if (++sockets > max_sockets)
                return;
            FilterSet subscriptions;
            try {
                while (ws.is_open()) {
                    // httplib interrupts idle reads on stop. Also close between
                    // messages if buffered frames keep arriving without a wait.
                    if (stopping.test()) {
                        ws.close(httplib::ws::CloseStatus::GoingAway, "server stopping");
                        break;
                    }
                    // Poll for cancellation between trace blocks without the
                    // full event-journal idle delay. Zero waits indefinitely.
                    ws.set_read_timeout(0, subscriptions.traces.empty() ? 50000 : 1000);
                    std::string body;
                    auto frame = ws.read(body);
                    if (frame == httplib::ws::Fail)
                        break;
                    if (frame == httplib::ws::Binary) {
                        ws.close(httplib::ws::CloseStatus::UnsupportedData);
                        break;
                    }
                    if (frame == httplib::ws::Text) {
                        auto response = respond(body, false, &subscriptions);
                        if (!response.empty() && !ws.send(response))
                            break;
                    }
                    if (subscriptions.filters.empty() && subscriptions.traces.empty())
                        continue;
                    std::vector<std::string> news;
                    {
                        std::lock_guard guard(lock);
                        news = node.notifications(subscriptions);
                    }
                    // Socket writes can block. Never hold the node lock here.
                    for (auto &message : news)
                        if (!ws.send(message))
                            return;
                }
            } catch (const RpcError &e) {
                // A failed stream has no JSON-RPC request ID to reply to.
                // RFC 6455 permits at most 123 bytes after the status code.
                std::string reason = e.what();
                ws.close(httplib::ws::CloseStatus::InternalError,
                         reason.size() <= 123 ? reason : "subscription failed");
            } catch (const std::exception &e) {
                std::cerr << "WebSocket closed: " << e.what() << '\n';
                if (!subscriptions.traces.empty())
                    ws.close(httplib::ws::CloseStatus::InternalError, "traceChain replay failed");
            }
        });
        if (public_port == 0) {
            assigned_rpc = rpc.bind_to_any_port("127.0.0.1");
            if (assigned_rpc <= 0)
                throw Missing("RPC port unavailable");
        } else if (!rpc.bind_to_port("127.0.0.1", public_port))
            throw Missing("RPC port unavailable");
    }
    // Reserve a fixed public port before assigning an ephemeral Engine port.
    // Start the HTTP workers only after both binds have succeeded.
    if (!archive) {
        if (port == 0)
            port = server.bind_to_any_port("127.0.0.1");
        else if (!server.bind_to_port("127.0.0.1", port))
            throw Missing("port unavailable");
        if (port <= 0)
            throw Missing("cannot bind");
    }
    std::jthread pruner, builder;
    if (!archive)
        builder = std::jthread([&](std::stop_token stop) { node.run_builder(lock, stop); });
    if (prune_interval)
        pruner = std::jthread([&](std::stop_token stop) { node.run_pruner(lock, ready, stop); });
    return listen_http(server, public_port != -1 ? &rpc : nullptr, ready, std::cout, port, assigned_rpc);
}
} // namespace eth
