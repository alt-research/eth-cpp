#pragma once
#include "node.hpp"
#include <array>

namespace eth::wire {
// EIP-8070 indexes the same column in every blob of a transaction. Bit
// i%8 of byte i/8 indicates column i (Geth's types.CustodyBitmap).
struct Custody {
    std::array<uint8_t, 16> bits{};
    bool has(size_t i) const { return bits[i / 8] & (1 << (i % 8)); }
    size_t count() const;
    bytes encode() const;
    static Custody read(View &fields, bool allow_nil = false);
    static Custody from_json(const Json &value);
};
using Columns = std::array<bytes, 128>;
bytes recover_blob(const Columns &);
void prepare_cell_verifier();
void verify_columns(View envelope, const Custody &mask, const std::vector<Columns> &);

// Only authenticated batches enter the shared cache. The Node's transaction
// claim serializes writers for one hash. Other peers can supply a different
// transaction concurrently, so hold this mutex only during the bounded merge.
class CellCache {
    using Clock = std::chrono::steady_clock;
    struct Entry {
        Custody mask;
        std::vector<Columns> columns;
        Clock::time_point expires;
    };
    std::mutex mutex;
    std::unordered_map<Hash, Entry> pending;
    size_t blobs = 0;
    void expire();

  public:
    Custody missing(const Hash &, Custody);
    bool merge(const Hash &, const Custody &, std::vector<Columns> &);
    void erase(const Hash &);
};

// Only ETH/72 type-3 envelopes require a new encoding. Return an empty
// view for old blob-proof wrappers that lack Osaka cell proofs.
View pooled_envelope(const PoolTx &, unsigned version, bytes &scratch);
bytes answer_cells(uint64_t request, View fields, const std::deque<PoolTx> &, size_t budget);

// A session fetches one elided envelope at a time. No cells enter the pool
// until the original full wrapper passes the usual transaction/KZG checks.
class CellDownload {
    Custody remaining;
    size_t blob_count = 0;
    bytes envelope;
    uint64_t request = 0;
    unsigned rounds = 0;

  public:
    Hash id;
    CellDownload(Hash, View, Custody, const Header &, const Chain &);
    bytes query(uint64_t request_id);
    // Empty result with more=true asks for missing columns. With more=false
    // the peer omitted the transaction or exhausted the bounded retries.
    std::optional<bytes> accept(View fields, CellCache &, bool &more);
};
} // namespace eth::wire
