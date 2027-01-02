#pragma once
#include "world.hpp"
#include "request_contracts.hpp"
#include <optional>
namespace eth {
struct Rules {
    Revision rev;
    BlobParams blob;
    bool bogota = false;
};
struct Chain {
    uint64_t id = 1;
    // Engine timestamps cover all 64 bits. An absent fork must stay
    // distinct from one explicitly scheduled at UINT64_MAX.
    std::optional<uint64_t> shanghai = 1681338455, cancun = 1710338135, prague = 1746612311,
                            osaka = 1764798551, bpo1 = 1765290071, bpo2 = 1767747671,
                            amsterdam = 1800974423;
    std::optional<Rules> fixed_rules;
    std::optional<Rules> later_rules;
    bool orbit_devnet_1 = false;
    // Opt-in historical fixture schedules only. A live post-Merge chain
    // cannot silently enable PoW imports.
    std::vector<std::pair<uint64_t, Revision>> schedule{};
    uint64_t muir = UINT64_MAX, arrow = UINT64_MAX, gray = UINT64_MAX;
    std::optional<uint64_t> dao_block{};
    std::optional<uint64_t> bogota{};
    bool legacy_queues = false;
    bool test_pre_slot_headers = false;
    std::map<uint64_t, BlobParams> test_blob_schedule{};
    RequestContracts contracts{id};
    void test_schedule(const Json &config);
    Revision revision(uint64_t time, uint64_t number) const;
    Rules at(uint64_t time) const;
    static Chain network(std::string_view name);
    static bool normalize_bogota_time(Json &config);
    static Chain from_config(Json, bool orbit_test = false, uint64_t genesis_difficulty = 0);
    static Chain fixture(const Json &test);
};
struct Header : BlockInfo {
    Hash state_root{}, tx_root{}, receipt_root{}, withdrawal_root{}, requests{}, bal{};
    Hash ommers_hash = EmptyListHash;
    BloomFilter bloom{};
    bytes nonce = bytes(8, 0);
    Revision rev = Revision::PARIS;
    bool pre_slot_header = false;
    bytes encode() const;
    static Header decode(View, const Chain &);
    static Header from_json(const Json &, const Chain &);
    Json json() const;
};
// A malformed JSON-RPC argument has no payload status. A decoded but
// inconsistent block is reported separately through the normal Invalid path.
struct PayloadFormatError : Invalid {
    using Invalid::Invalid;
};
// A peer cannot reconstruct these payloads as fetchable RLP blocks.
struct PayloadHashMismatch : Invalid {
    PayloadHashMismatch() : Invalid("payload hash mismatch") {}
};
struct PayloadTooLarge : Invalid {
    PayloadTooLarge() : Invalid("block too large") {}
};
uint64_t payload_quantity(const Json &, bool fee = false);
struct Block {
    Header h;
    std::vector<bytes> txs;
    std::vector<Header> uncles;
    std::optional<std::vector<Hash>> expected_blobs;
    static Block decode(View, const Chain &);
    // Borrow the nested ETH body lists from a stored block until raw expires.
    static View checked_body_fields(View raw, const Chain &, const Hash &id);
    static Block payload(const Json &params, const Chain &, unsigned version, bool rpc = false);
    bytes encode() const;
    // ETH BlockBodies excludes the header but keeps the nested lists.
    bytes encode_body() const;
    size_t encoded_size() const;

  private:
    friend class Database;
    // Only Database can pair a decoded header with its authenticated wire bytes.
    static Block decode_attachment(View raw, const Chain &, const Header &, View wire);
};
struct History : BlockHashes {
    mutable std::unordered_map<int64_t, Hash> hashes;
    // Stateless input supplies a closed set of headers. Persistent execution
    // can walk backward lazily from the parent by its immutable block hash.
    std::function<Hash(const Hash &, int64_t)> parent_of;
    mutable int64_t oldest = 0;
    mutable std::exception_ptr failure;
    mutable std::optional<int64_t> missing;
    Hash get_block_hash(int64_t n) const noexcept override;
    void check() const;
};
Hash transaction_id(View raw);
struct FrameInfo {
    Hash hash;
    Address sender;
    uint8_t price[32];
    uint64_t chain, nonce, gas, intrinsic;
    uint64_t deadline = UINT64_MAX; // Absent expiry accepts every timestamp.
};
FrameInfo frame_info(View, const Header * = nullptr, bool admission = false);
Transaction signed_transaction(View raw, Revision rev = Revision::PARIS);
// Checks the wire format and intrinsic cost, without a block gas budget.
int64_t inspect_envelope(View raw, Revision rev, const BlobParams &, Address &sender);
struct Result {
    uint256 value{};
    std::vector<bytes> receipts;
    bytes encoded_receipts() const;
    bytes senders; // Packed 20-byte addresses for the optional historical RPC index.
    std::vector<Requests> requests;
    bytes bal;
    uint64_t regular_gas_used = 0, state_gas_used = 0;
};
Hash withdrawal_root(const std::vector<Withdrawal> &rows);
void validate_header(const Header &, const Header &, const Chain &);
Result execute(Store &, History &, const Header &parent, Block &, const Chain &, unsigned jobs,
               bool build = false);
Json replay_balance_changes(Store &, History &, const Header &parent, Block &, const Chain &,
                            unsigned jobs);
// The Engine decoder derives both body roots and verifies the resulting
// header hash. Keep sole ownership across deferred execution. In particular,
// moving out the block would leave a reusable header with an empty body.
class EnginePayload final {
    Block input;

  public:
    EnginePayload(const Json &params, const Chain &chain, unsigned version)
        : input(Block::payload(params, chain, version, true)) {}
    EnginePayload(const EnginePayload &) = delete;
    EnginePayload &operator=(const EnginePayload &) = delete;
    const Block &block() const { return input; }
    static bool owns(const EnginePayload *payload, const Block &b) {
        return payload && &payload->input == &b;
    }
    Result execute(Store &, History &, const Header &parent, const Chain &, unsigned jobs);
};
struct Report {
    int64_t number;
    Hash hash;
    int64_t gas;
    size_t txs;
};
struct ReplayInput {
    Block block;
    Header parent;
    History history;
    Store store;
    Report run(const Chain &, unsigned jobs);
};
ReplayInput read_witness(const std::string &, const Chain &, unsigned jobs);
int orbit_replay(const std::string &genesis, const std::vector<std::string> &blocks, unsigned jobs,
                 std::string_view network = "orb-devnet-1",
                 const std::vector<std::string> &samples = {}, bool tip_receipts = false,
                 bool in_memory = false);
enum class FixtureMode { Direct, EngineRpc, EngineSync };
int fixtures(const std::string &, unsigned jobs, FixtureMode);
} // namespace eth
