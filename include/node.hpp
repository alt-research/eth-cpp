#pragma once
#include "block.hpp"
#include <sqlite3.h>
#include <deque>
#include <mutex>
#include <stop_token>
#include <memory>

namespace eth {
class Database {
    // Cache only decoded, hash-verified objects. Canonical mappings and
    // forkchoice labels must always be read from the current DB transaction.
    std::array<std::unique_ptr<Header>, 512> headers{};
    std::unique_ptr<Header> &header_slot(const Hash &id);
    sqlite3 *db = nullptr;
    sqlite3_stmt *query = nullptr, *write = nullptr;
    void sql(const char *);
    void check(int code);
    bytes object(const std::string &k);
    std::optional<bytes> get(const std::string &k);
    void put(const std::string &k, View data);
    void mark(const std::string &k, const Hash &h);

  public:
    explicit Database(const std::string &path, bool read_only = false);
    ~Database();
    Database(const Database &) = delete;
    Database &operator=(const Database &) = delete;
    Chain chain;
    Header start(const Json &spec, bool orbit_test = false);
    Store state();
    bool has(const Hash &id);
    Header header(const Hash &id);
    Block block(const Hash &id);
    bytes receipts(const Hash &id);
    bytes senders(const Block &b);
    std::optional<bytes> access_list(const Hash &id);
    History history(const Header &parent);
    void save(const Block &b, const Result &result, const Store &s, Hash config = {});
    Hash tag(const std::string &name);
    Hash canonical(int64_t n);
    Hash transaction_block(const Hash &tx);
    std::vector<bytes> choose(const Header &head, const Hash &safe, const Hash &finalized);
};
struct RpcError : std::runtime_error {
    int code;
    Json data;
    RpcError(int c, const std::string &text, Json value = nullptr)
        : std::runtime_error(text), code(c), data(std::move(value)) {}
};
class Node {
    Database db;
    unsigned jobs;
    // A missing head comes only from a consensus forkchoice request.
    Json wanted;
    unsigned wanted_version = 0;
    int64_t sync_start = 0, sync_current = 0;
    std::optional<int64_t> sync_height;
    void import_peer_block(Block &);
    void finish_sync(const Hash &);
    std::deque<std::pair<std::string, Json>> pending;
    std::deque<bytes> pool;
    size_t pool_bytes = 0;
    Json transaction(const Hash &, bool);
    Json proof(const Json &);
    Json witness(const Hash &);
    Json simulate(const Json &, bool);
    Json bodies(const Json &, bool, unsigned);
    Json logs(const Json &);
    Json submit(const Json &, unsigned);
    Json choose(const Json &, unsigned);
    Json build(const Header &, const Json &, unsigned);
    void pool_remove(const Block &);
    Hash resolve_tag(const Json &);

  public:
    explicit Node(const Json &fixture);
    Node(const std::string &path, const Json &genesis, unsigned workers, bool orbit = false);
    Hash sync_target() const;
    void sync_from(const std::function<Block(const Hash &, const Chain &)> &);
    void sync_network(const std::string &cache, const std::string &peers, const std::string &transport,
                      std::mutex &, std::stop_token);
    Json request(const std::string &method, const Json &params);
};
Json tx_json(View raw, const Header *header = nullptr, size_t index = 0, View senders = {});
Json receipt_list(const Block &b, View raw, View senders, std::optional<size_t> index = {});
void reorg_case(const Json &test);
inline constexpr auto orbit_genesis =
    0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6_bytes32;
int sync_chain(int argc, char **argv);
int audit_orbit(const std::string &path, const std::string &genesis);
int serve(int argc, char **argv);
} // namespace eth
