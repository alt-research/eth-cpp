#pragma once
#include "block.hpp"
#include <sqlite3.h>
#include <condition_variable>
#include <chrono>
#include <deque>
#include <mutex>
#include <set>
#include <span>
#include <stop_token>
#include <thread>
#include <memory>

namespace eth {
struct PeerForks {
    // Before Osaka blob transactions require the complete ETH/71 wrapper.
    static constexpr unsigned server_version(Revision rev) { return rev < Revision::OSAKA ? 71 : 72; }
    bytes current;
    unsigned max_eth = 72;
    void configure(const Hash &genesis, const Header &head, const std::set<uint64_t> &blocks,
                   const std::set<uint64_t> &times);
    bool accepts(View encoded) const;

  private:
    struct Fork {
        bytes checksum;
        uint64_t next;
    };
    std::vector<Fork> schedule;
    size_t active = 0;
    uint64_t position = 0, timestamp = 0;
};
struct EventLog;
struct RpcFilter;
struct FilterSet;
// A speculative child belongs to one read request. Its post-state and
// receipts never enter canonical storage or the Engine proposal table.
struct PendingBlock {
    Block block;
    Result result;
    Store store;
};
enum class PoolOrigin : uint8_t { Local, Remote };
struct JournalTx {
    Hash id;
    bytes wire;
    PoolOrigin origin;
};
struct OtterscanPage {
    size_t begin, end;
};
class Database {
    // Cache only decoded, hash-verified headers. Read forkchoice labels
    // from the current transaction. Peer queries can reuse height mappings
    // only at the same exclusive writer revision.
    // Keep adjacent heights in separate slots. A colliding hash hint or a
    // competing header at the same height can only turn a hit into a miss.
    static constexpr size_t header_slots = 1024;
    // Keep at most 1 MiB of wire bytes for peer queries and fork choice.
    static constexpr size_t header_wire_limit = 1024;
    struct HeaderEntry {
        Header decoded;
        bytes wire;
        bool authenticated_wire = false;
        // Last exclusive autocommit revision that mapped this height to
        // this exact header. Replacement of the slot clears the proof.
        sqlite3_int64 canonical_at = -1;
    };
    std::array<std::unique_ptr<HeaderEntry>, header_slots> headers{};
    std::array<uint16_t, 4 * header_slots> header_hints{};
    // Borrowed until another header lookup or rollback on this connection.
    const Header *cached_header(const Hash &id) const;
    const Header *lookup_header(const Hash &id, bool retain_wire = false);
    const Header &require_header(const Hash &id, bool peer = false);
    Block load_block(const Hash &id, const HeaderEntry *hint);
    struct PeerBody {
        Hash id;
        bytes block, response;
        // Set only after checking availability and the complete stored
        // row on this exclusive autocommit connection.
        sqlite3_int64 checked_at = -1;
    };
    using PeerBodies = std::array<std::unique_ptr<PeerBody>, 1024>;
    std::unique_ptr<PeerBodies> peer_bodies;
    struct PeerAccessList {
        Hash id;
        bytes encoded;
        sqlite3_int64 checked_at = -1;
    };
    using PeerAccessLists = std::array<PeerAccessList, 1024>;
    std::unique_ptr<PeerAccessLists> peer_access_lists;
    struct BlockReply {
        Hash id;
        bytes block;
        std::optional<bytes> senders;
        bytes receipts;
        std::string json;
    };
    using BlockReplies = std::array<std::unique_ptr<BlockReply>, 512>;
    std::unique_ptr<BlockReplies> block_replies;
    // Verified state nodes for read-only RPC requests on this connection.
    Data rpc_nodes;
    size_t rpc_capacity = 0;
    sqlite3_int64 rpc_changes = -1;
    // Only positive, marker-checked local code reads may enter this cache.
    // The shared trie cache can also contain objects from a history overlay.
    struct SnapCode {
        Hash id;
        size_t raw = 0;
        bytes encoded;
    };
    static constexpr size_t snap_code_slots = 64;
    std::unique_ptr<std::array<SnapCode, snap_code_slots>> snap_codes;
    sqlite3_int64 snap_changes = -1;
    Json config;
    sqlite3 *db = nullptr;
    const Store *fixture_base = nullptr;
    // Only explicitly pinned history overlays can consult read-only
    // snapshots. The opener owns at most two, oldest destroyed last.
    Database *history_source = nullptr;
    std::vector<Hash> *prune_arrivals = nullptr;
    sqlite3_stmt *query = nullptr, *write = nullptr, *upsert = nullptr;
    sqlite3_stmt *parent_range = nullptr, *peer_rows = nullptr;
    sqlite3_stmt *begin_write = nullptr, *commit_write = nullptr, *head_labels = nullptr;
    bool batch_wal = false;
    // Read snapshots on other connections can outlive our local change
    // counter. Only the exclusive writer sees every change to its DB.
    sqlite3_int64 peer_revision() const {
        return write && !fixture_base && !history_source && sqlite3_get_autocommit(db)
                   ? sqlite3_total_changes64(db)
                   : -1;
    }
    void transact(sqlite3_stmt *);
    void mark_heads(const Hash &latest, const Hash &safe, const Hash &finalized);
    void sql(const char *);
    void check(int code);
    bytes object(std::string_view k);
    template <class F> bool read_value(std::string_view k, F consume);
    std::optional<bytes> get(std::string_view k);
    void put(std::string_view k, View data, sqlite3_stmt *statement = nullptr);
    void mark(const std::string &k, const Hash &h);
    void clear_snapshot_replay();

  public:
    enum class Layout { Default, History, Live };
    explicit Database(const std::string &path, bool read_only = false, Layout layout = Layout::Default);
    // The immutable, root-checked allocation must outlive this in-memory graph.
    explicit Database(const Store &fixture);
    Database(Store &&) = delete;
    ~Database();
    Database(const Database &) = delete;
    Database &operator=(const Database &) = delete;
    void enable_periodic_wal();
    Chain chain;
    bool historical_archive = false;
    std::weak_ptr<EventLog> events;
    Json configuration(PeerForks *forks = nullptr, std::optional<uint64_t> timestamp = {});
    Json erigon_forks();
    const Json &chain_config() const { return config; }
    std::optional<uint256> terminal_total_difficulty() const {
        if (auto it = config.find("terminalTotalDifficulty"); it != config.end())
            return quantity(*it);
        return std::nullopt;
    }
    Header start(const Json &spec, bool orbit_test = false, bool historical = false,
                 Hash expected_genesis = {});
    uint256 historical_difficulty(const Header &h);
    void record_difficulty(const Header &h, uint256 total);
    void install_history_base(Database &source, const Header &head, const Hash &checkpoint,
                              bool overlay, const Hash &parent_id = {});
    void use_history_source(Database &source, const Header &anchor, const Hash &parent_id = {});
    void set_history_cache(unsigned mib);
    Store state();
    bool has_state_root(const Hash &root);
    class RpcReads {
        Database *owner = nullptr;
        Store &store;

      public:
        RpcReads(Database &, Store &, bool pending);
        RpcReads(const RpcReads &) = delete;
        ~RpcReads();
    };
    void prefetch_parent(Store &, const Hash &, size_t);
    int64_t state_floor = 0, block_floor = 0, receipt_floor = 0;
    uint64_t prune_target(uint64_t retain);
    Json prune(uint64_t retain, const std::function<void()> &yield = {});
    bool body_available(const Hash &id);
    bool receipts_available(const Hash &id);
    void save_snapshot_objects(std::span<const Data::value_type *const> rows,
                               const std::unordered_set<Hash> &code_writes);
    void stage_snapshot(const std::vector<Header> &);
    std::optional<bytes> staged_snapshot() { return get("snap-path"); }
    void install_snapshot(const std::vector<Header> &, size_t count, int64_t oldest,
                          const std::function<bytes(const Hash &)> &read,
                          std::span<const bytes> access_lists = {});
    static constexpr size_t snapshot_window = 256;
    // The current floor if no earlier verified state can be recovered.
    int64_t snapshot_replay_floor();
    int64_t replay_snapshot_batch(unsigned jobs, std::stop_token);
    std::optional<bytes> bytecode(const Hash &);
    // GetByteCodes list payload, without its request ID or list wrapper.
    bytes snap_bytecodes(View hashes, uint64_t budget);
    bool has(const Hash &id);
    std::optional<Header> find_header(const Hash &id);
    Header header(const Hash &id);
    Block block(const Hash &id);
    bytes peer_headers(const Hash &start, uint64_t limit, uint64_t skip, bool reverse,
                       size_t soft_limit);
    // With availability checks an unknown or pruned hash ends the peer
    // response. A missing body for an available block remains an error.
    bytes peer_body(const Hash &id, bool check_available = false);
    // Append one complete body within the remaining packet budget. A gap
    // or a body too large to fit leaves the preceding response unchanged.
    bool append_peer_body(const Hash &id, bytes &out, size_t room, bool check_available = true);
    bytes receipts(const Hash &id);
    // A rewrapped suffix for large split responses, or nullopt to use the row visitor.
    std::optional<bytes> receipt_suffix(const Hash &id, uint64_t first);
    // The view is valid only during consume. Do not re-enter this database from it.
    bool visit_receipts(const Hash &id, const std::function<bool(View)> &consume);
    bytes senders(const Block &b);
    std::optional<bytes> access_list(const Hash &id);
    std::optional<bytes> peer_access_list(const Hash &id);
    void record_bad(const Block &, const char *reason) noexcept;
    Json bad_blocks();
    std::optional<Block> bad_block(const Hash &);
    Json block_json(const Block &, size_t encoded_size, bool full, const bytes *from = nullptr,
                    const OtterscanPage *ots = nullptr);
    Json block_reply(const Hash &, bool receipt_list, std::string &encoded);
    History history(const Header &parent);
    // One durable boundary per verified group during bulk sync.
    void import_group(const std::function<void()> &);
    void save(const Block &b, const Result &result, const Store &s, Hash config = {},
              std::optional<bool> inclusion = {});
    bool inclusion_satisfied(const Hash &id);
    void save_pending(const Hash &, View, PoolOrigin = PoolOrigin::Local);
    std::vector<JournalTx> pending_txs();
    Hash tag(const std::string &name);
    Hash canonical(int64_t n);
    Hash transaction_block(const Hash &tx, std::optional<size_t> *index = nullptr);
    struct Choice {
        Hash previous;
        std::vector<bytes> detached;
        bool stale = false;
    };
    Choice choose(const Header &head, const Hash &safe, const Hash &finalized,
                  bool ignore_finalized_ancestor = false);
    // Compare the persisted bodies with this transaction's executed blocks.
    void publish_history(std::span<const Block> imported);

  private:
    Choice apply_choice(const Header &head, const Hash &safe, const Hash &finalized,
                        bool ignore_finalized_ancestor, std::span<const Block> imported);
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
// The signed or unsigned transaction contains only versioned hashes.
// Attach optional EIP-4844 or EIP-7594 data after hashing and signing.
struct TransactionSidecar {
    std::vector<BlobData> blobs;
    Json prepare(const Json &input, Revision rev);
    Json result(View raw, const Transaction &tx) const;
};
struct PoolTx {
    Hash id;
    bytes raw, wrapper;
    std::optional<Address> sender;
    uint64_t nonce = 0;
    int64_t gas_limit = 0; // Ordinary envelopes. Frames reserve gas per dimension.
    uint256 fee_cap{}, tip_cap{}, blob_fee_cap{};
    struct FrameTerms {
        uint256 max_fee;
        uint64_t deadline;
        Hash payload_hash;
    };
    std::unique_ptr<const FrameTerms> frame;
    std::vector<BlobData> blobs;
    PoolOrigin origin = PoolOrigin::Local;
    std::chrono::system_clock::time_point admitted{};
    // EIP-8141 identifies the exact proof bytes on the network. RPC and
    // the pending journal keep the proof-elided transaction ID.
    const Hash &network_id() const { return frame ? frame->payload_hash : id; }
    View network() const { return wrapper.empty() ? View(raw) : View(wrapper); }
};
namespace wire {
struct Queries;
class CellCache;
using Sessions = std::unordered_map<std::string, std::weak_ptr<Queries>>;
} // namespace wire
struct PeerListener;
struct ProposalReserve;
class Node {
    Node(const Chain &rules, const Header &genesis, const Store &pre);
    // A read-only history overlay borrows this state snapshot for the
    // lifetime of db. Destroy the overlay first.
    std::unique_ptr<Database> archive_source;
    Database db;
    std::unordered_map<Hash, uint256> fixture_difficulties;
    unsigned jobs;
    bool fixture_mode = false, legacy_engine = false;
    uint64_t builder_gas_limit = 0;
    bool use_snap = false;
    unsigned snap_version = 2;
    uint64_t snap_history = UINT64_MAX, retain_states = 0;
    uint64_t prune_interval = 0, prune_runs = 0, prune_failures = 0, prune_removed = 0;
    bool pruning = false;
    std::string prune_error;
    Json prune_status();
    Json inclusion_list();
    // A missing head comes only from a consensus forkchoice request.
    Json wanted;
    unsigned wanted_version = 0;
    uint64_t valid_blocks = 0, reorgs = 0;
    double block_seconds = 0;
    static constexpr std::array<double, 11> buckets{0.005, 0.010, 0.025, 0.050, 0.100, 0.250,
                                                    0.500, 1.000, 2.000, 4.000, 8.000};
    std::array<uint64_t, buckets.size()> bucket_count{};
    int64_t sync_start = 0, sync_current = 0;
    std::optional<int64_t> sync_height;
    void import_peer_block(Block &);
    struct SyncAnchor {
        Hash hash;
        std::vector<Hash> queued; // Head first, excluding the peer anchor.
    };
    SyncAnchor sync_anchor(const Hash &);
    void reject_branch(std::span<const Header>);
    void finish_sync(const Hash &);
    struct RefusedChoice {
        Hash head, safe, finalized, previous;
        int code;
    };
    std::optional<RefusedChoice> refused_choice;
    bool restore_snapshot(const Hash &, const SyncAnchor &, std::span<const Header>, std::mutex &,
                          std::stop_token);
    struct Waiting {
        std::unique_ptr<EnginePayload> payload;
        std::optional<std::vector<bytes>> listed;
        size_t size;
        const Header &header() const { return payload->block().h; }
    };
    // Only fully executed, durably saved Engine submissions enter this table.
    // A different block at the same height simply replaces the older entry.
    struct ValidatedPayload {
        Hash hash;
        std::optional<Hash> list;
        std::optional<bool> satisfied;
    };
    std::array<std::optional<ValidatedPayload>, 64> validated_payloads;
    // Only verified database reads follow a parent to its direct child.
    // A witness must always collect its own exact set of reads.
    struct ParentReads {
        Hash block;
        Data objects;
        size_t rows;
        size_t capacity = 0;
    };
    std::optional<ParentReads> parent_reads;
    std::deque<Waiting> waiting;
    size_t waiting_bytes = 0;
    std::deque<std::pair<Hash, Hash>> rejected;
    std::optional<Hash> invalid_ancestor(const Hash &) const;
    Json process_payload(EnginePayload &, const std::optional<std::vector<bytes>> &,
                         std::string *raw_witness = nullptr, const Json *access_list = nullptr);
    void resume_payloads();
    struct Proposal {
        Hash key;
        std::string id;
        unsigned version;
        Json envelope;
        bool with_witness;
        Header parent, initial;
        std::vector<bytes> listed;
        uint64_t generation;
        std::chrono::steady_clock::time_point expires;
    };
    uint64_t proposal_serial = 0;
    std::deque<std::shared_ptr<Proposal>> pending;
    std::condition_variable_any proposal_ready;
    static constexpr unsigned default_price_bump = 10;
    unsigned local_price_bump = default_price_bump;
    std::deque<PoolTx> pool, recent_blobs;
    std::deque<Hash> mined_local;
    struct DisplacedTx {
        Address sender;
        uint64_t nonce;
        int64_t height;
        bytes wire;
        PoolOrigin origin;
    };
    std::deque<DisplacedTx> displaced;
    size_t displaced_bytes = 0;
    uint64_t pool_generation = 0;
    Hash pool_head{};
    size_t pool_bytes = 0, recent_count = 0;
    enum class Admission { Normal, Immediate, Restore, Reorg };
    Hash admit(bytes, Admission = Admission::Normal, PoolOrigin = PoolOrigin::Local,
               const Hash *expected = nullptr);
    void recover_pool();
    unsigned connected = 0, inbound_count = 0;
    std::vector<std::string> dns_bootstrap;
    struct NamedPeer {
        std::string url;
        std::optional<uint64_t> sequence;
        bool persistent;
    };
    std::unordered_map<Hash, NamedPeer> named_peers;
    std::weak_ptr<PeerListener> listener;
    bool add_peer(const std::string &url, std::optional<uint64_t> discovered = {});
    Json peer_info() const;
    wire::Sessions active_sessions;
    std::shared_ptr<wire::CellCache> cell_cache;
    std::unordered_set<Hash> tx_fetching, tx_invalid;
    std::string enode, enr;
    bytes serve_query(uint8_t code, View args, unsigned version, bytes &prefix);
    bytes serve_snap(uint8_t code, View args, unsigned version);
    bytes serve_access_lists(View hashes, uint64_t limit);
    void peer_session(const std::string &binary, const std::string &url, std::mutex &, std::stop_token,
                      int accepted = -1, View key = {});
    Json has_blobs(const Json &) const;
    Json fetch_blobs(const Json &, unsigned);
    Json blob_bundle(const Block &) const;
    enum class Lookup { Transaction, Receipt, Raw };
    Json transaction(const Hash &, Lookup, std::string *encoded = nullptr);
    enum class SenderLookup { Transaction, MinedHash };
    Json sender_transaction(const Address &, uint64_t nonce, SenderLookup);
    Json fees(const std::string &, const Json &);
    Json proof(const Json &, bool multi);
    Json witness(const Hash &, bool wire_headers, size_t count = 1);
    std::string encode_witness(const Store &, const History &, const std::unordered_set<Hash> &);
    Json block_access_list(const Json &, bool raw);
    Json fill_transaction(const Json &);
    std::shared_ptr<FilterSet> polling;
    std::shared_ptr<struct TransactionWindow> transaction_window;
    std::shared_ptr<struct TransactionReplies> transaction_replies;
    std::shared_ptr<struct LogWindow> log_window;
    std::shared_ptr<struct FeeWindow> fee_window;
    Json changes(RpcFilter &, const EventLog &);
    Json simulate(const Json &, bool, bool access_list = false, const Json *trace = nullptr,
                  const PendingBlock *candidate = nullptr);
    Json simulate_blocks(const Json &);
    Json call_bundle(const Json &);
    Json trace_past(std::string_view, const Json &);
    Json parity_trace(std::string_view, const Json &);
    Json bodies(const Json &, bool, unsigned);
    Json logs(const Json &);
    Json erigon_logs(const Json &, const Json *options = nullptr);
    Json logs_by_hash(const Hash &);
    Json submit(const Json &, unsigned, std::string *raw_witness = nullptr);
    Json choose(const Json &, unsigned, bool with_witness = false, bool duplicate_attributes = false);
    Json build(const Header &, const Json &, unsigned, bool with_witness,
               const Json *transactions = nullptr, bytes extra = {}, bool commit = false,
               PendingBlock *candidate = nullptr);
    ProposalReserve select_transactions(const Header &, Block &, const Rules &, bool preview = false);
    void pool_remove(std::vector<bytes> detached = {});
    std::vector<const PoolTx *> executable(const Header &);
    Json pool_info(const std::string &, const Json &);
    Hash resolve_tag(const Json &);
    enum class PrunedState { Legacy, HistoryUnavailable };
    void require_retained_state(const Header &, PrunedState = PrunedState::Legacy) const;
    std::pair<Header, Store> state_at(const Json &, PrunedState = PrunedState::Legacy);

  public:
    void enable_periodic_wal() { db.enable_periodic_wal(); }
    void enable_pruning(uint64_t retain, uint64_t interval = 0) {
        retain_states = retain;
        prune_interval = interval;
    }
    void run_pruner(std::mutex &, std::condition_variable_any &, std::stop_token);
    void run_builder(std::mutex &, std::stop_token);
    void recover_snapshot_prefix(const std::string &cache);
    void enable_snap(uint64_t history, unsigned version) {
        use_snap = true;
        snap_version = version;
        snap_history = history;
    }
    void allow_legacy_engine() { legacy_engine = true; }
    void set_builder_gas_limit(uint64_t limit) { builder_gas_limit = limit; }
    void set_local_price_bump(unsigned percent) {
        require(percent <= 100, "invalid local price bump");
        local_price_bump = percent;
    }
    void enable_testing() { fixture_mode = true; }
    explicit Node(const Json &fixture);
    static void check_engine_fixture(const Chain &, const Header &, const Store &, const Json &);
    struct SyncReport {
        size_t valid = 0, invalid = 0, unavailable = 0;
    };
    static SyncReport check_sync_targets(const Chain &, const Header &, const Store &, const Json &);
    Node(const Json &spec, View chain_rlp, unsigned jobs);
    Node(const Json &spec, const std::string &archive_db, unsigned workers,
         const std::optional<Hash> &base = {}, const std::string &source_dir = {});
    Node(const std::string &path, const Json &genesis, unsigned workers, std::string_view devnet = {});
    Hash submit_immediate(bytes wire) { return admit(std::move(wire), Admission::Immediate); }
    Json receipt(const Hash &hash) { return transaction(hash, Lookup::Receipt); }
    Hash sync_target() const;
    bool initialized() { return db.header(db.tag("latest")).number > 0; }
    std::string metrics(const std::string &prefix);
    std::shared_ptr<PeerListener> listen_peers(const std::string &, int, unsigned, std::mutex &,
                                               View identity = {});
    void start_hive_discovery(const std::string &binary, std::mutex &lock);
    void run_peers(const std::string &binary, const std::vector<std::string> &, unsigned, std::mutex &,
                   std::stop_token, View key = {});
    std::jthread dns_discovery(const std::string &, const std::vector<std::string> &, unsigned,
                               std::mutex &);
    std::jthread local_discovery(const std::string &binary, const std::string &data,
                                 const std::string &advertise, const std::vector<std::string> &seeds,
                                 std::mutex &lock);
    void sync_from(const std::function<Block(const Hash &, const Chain &)> &);
    void sync_network(const std::string &cache, const std::string &peers, const std::string &transport,
                      std::mutex &, std::stop_token, unsigned connections);
    uint256 graph_difficulty(const Hash &hash) const {
        auto pos = fixture_difficulties.find(hash);
        return pos == fixture_difficulties.end() ? uint256{} : pos->second;
    }
    PendingBlock pending_block();
    Json graph_call(const PendingBlock &, const Json &data, const Json &trace);
    Json graph_next_fee(const Json &block) const;
    Json graph_ommers(const Hash &parent);
    std::optional<uint256> graph_historical_price();
    size_t graph_pool_size() const { return pool.size(); }
    Json graph_pool_tx(size_t index) const;
    Transaction prepare_transaction(const Json &params, TransactionSidecar &);
    // A single RPC can return encoded bytes or retain a frozen proposal for
    // serialization after releasing the node lock. Batches use owned JSON.
    struct SingleReply {
        std::string encoded;
        std::shared_ptr<const Json> payload;
    };
    Json request(const std::string &method, const Json &params, bool duplicate_attributes = false,
                 SingleReply *reply = nullptr);
    Json filter_request(const std::string &, const Json &, FilterSet *connection = nullptr);
    std::vector<std::string> notifications(FilterSet &connection);
};
Json tx_json(View raw, const Header *header = nullptr, size_t index = 0, View senders = {},
             bool relaxed_frames = false);
Json transaction_json(View raw, const Transaction &, const Header *header = nullptr, size_t index = 0);
std::string inspect_transaction(const Json &tx);
Json receipt_list(const Block &b, View raw, View senders, std::optional<size_t> index = {},
                  bool relaxed_frames = false, const OtterscanPage *ots = nullptr);
void reorg_case(const Json &test);
Json fixture_rpc(Node &, const Json &request);
inline constexpr auto orbit_genesis =
    0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6_bytes32;
Header start_public_devnet(Database &db, const Json &spec, std::string_view network);
int sync_chain(int argc, char **argv);
int audit_orbit(int argc, char **argv);
int serve(int argc, char **argv);
int rpc_fixtures(int argc, char **argv);
} // namespace eth
