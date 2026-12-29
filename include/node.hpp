#pragma once
#include "block.hpp"
#include <sqlite3.h>
#include <deque>
#include <mutex>
#include <stop_token>
#include <memory>

namespace eth {
struct PeerForks {
    bytes current;
    std::vector<bytes> compatible;
};
class Database {
    // Cache only decoded, hash-verified objects. Canonical mappings and
    // forkchoice labels must always be read from the current DB transaction.
    std::array<std::unique_ptr<Header>, 512> headers{};
    std::unique_ptr<Header> &header_slot(const Hash &id);
    Json config;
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
    Json configuration(PeerForks *forks = nullptr);
    Header start(const Json &spec, bool orbit_test = false, bool historical = false);
    Store state();
    bool has(const Hash &id);
    Header header(const Hash &id);
    Block block(const Hash &id);
    bytes receipts(const Hash &id);
    bytes senders(const Block &b);
    std::optional<bytes> access_list(const Hash &id);
    History history(const Header &parent);
    // One durable boundary per verified group during bulk sync.
    void import_group(const std::function<void()> &);
    void save(const Block &b, const Result &result, const Store &s, Hash config = {});
    void save_pending(const Hash &, View);
    std::vector<std::pair<Hash, bytes>> pending_txs();
    Hash tag(const std::string &name);
    Hash canonical(int64_t n);
    Hash transaction_block(const Hash &tx, std::optional<size_t> *index = nullptr);
    std::vector<bytes> choose(const Header &head, const Hash &safe, const Hash &finalized);
};
struct RpcError : std::runtime_error {
    int code;
    Json data;
    RpcError(int c, const std::string &text, Json value = nullptr)
        : std::runtime_error(text), code(c), data(std::move(value)) {}
};
struct BlobData {
    Hash hash;
    bytes blob, commitment, proofs, cells;
};
struct PoolTx {
    Hash id;
    bytes raw, wrapper;
    std::optional<Address> sender;
    uint64_t nonce = 0;
    uint256 fee_cap{}, tip_cap{};
    std::vector<BlobData> blobs;
    View network() const { return wrapper.empty() ? View(raw) : View(wrapper); }
};
struct PeerListener;
class Node {
    Database db;
    unsigned jobs;
    bool fixture_mode = false;
    // A missing head comes only from a consensus forkchoice request.
    Json wanted;
    unsigned wanted_version = 0;
    int64_t sync_start = 0, sync_current = 0;
    std::optional<int64_t> sync_height;
    void import_peer_block(Block &);
    void finish_sync(const Hash &);
    struct Waiting {
        Block block;
        size_t size;
    };
    std::deque<Waiting> waiting;
    size_t waiting_bytes = 0;
    std::deque<std::pair<Hash, Hash>> rejected;
    std::optional<Hash> invalid_ancestor(const Hash &) const;
    Json process_payload(Block &);
    void resume_payloads();
    std::deque<std::pair<std::string, Json>> pending;
    std::deque<PoolTx> pool, recent_blobs;
    size_t pool_bytes = 0, recent_count = 0;
    Hash admit(bytes, bool restore = false, const Hash *expected = nullptr, bool immediate = false);
    void recover_pool();
    unsigned connected = 0;
    std::string enode;
    bytes serve_query(uint8_t code, View args);
    void peer_session(const std::string &binary, const std::string &url, std::mutex &, std::stop_token,
                      int accepted = -1, View key = {});
    Json fetch_blobs(const Json &, unsigned);
    Json blob_bundle(const Block &) const;
    enum class Lookup { Transaction, Receipt, Raw };
    Json transaction(const Hash &, Lookup);
    Json fees(const std::string &, const Json &);
    Json proof(const Json &);
    Json witness(const Hash &);
    Json simulate(const Json &, bool, bool access_list = false, const Json *trace = nullptr);
    Json simulate_blocks(const Json &);
    Json trace_past(std::string_view, const Json &);
    Json bodies(const Json &, bool, unsigned);
    Json logs(const Json &);
    Json submit(const Json &, unsigned);
    Json choose(const Json &, unsigned);
    Json build(const Header &, const Json &, unsigned, const Json *transactions = nullptr,
               bytes extra = {}, bool commit = false);
    void pool_remove();
    std::vector<const PoolTx *> executable(const Header &);
    Json pool_info(const std::string &, const Json &);
    Hash resolve_tag(const Json &);

  public:
    explicit Node(const Json &fixture);
    Node(const Json &spec, View chain_rlp, unsigned jobs);
    Node(const std::string &path, const Json &genesis, unsigned workers, bool orbit = false);
    Hash submit_immediate(bytes wire) { return admit(std::move(wire), false, nullptr, true); }
    Json receipt(const Hash &hash) { return transaction(hash, Lookup::Receipt); }
    Hash sync_target() const;
    std::shared_ptr<PeerListener> listen_peers(const std::string &, int, unsigned, std::mutex &);
    void run_peers(const std::string &binary, const std::vector<std::string> &, unsigned, std::mutex &,
                   std::stop_token);
    void sync_from(const std::function<Block(const Hash &, const Chain &)> &);
    void sync_network(const std::string &cache, const std::string &peers, const std::string &transport,
                      std::mutex &, std::stop_token, unsigned connections);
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
int rpc_fixtures(const std::string &spec, const std::string &blocks, const std::string &transport);
} // namespace eth
