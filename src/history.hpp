#pragma once
#include "block.hpp"
#include <memory>

namespace eth {
class Database;
int import_history(int argc, char **argv);
std::unique_ptr<Database> open_history_source(const std::string &source_dir,
                                              const std::string &destination, const Json &spec,
                                              const std::optional<Hash> &base);
Header open_mainnet_sync(Database &db, const Json &spec, const std::optional<Hash> &base,
                         Database *source);
Hash parse_checkpoint_id(std::string_view value);
unsigned parse_history_cache_mib(std::string_view value);
void verify_stored_roots(const Block &block, View encoded_receipts);
// Only for a single, fully executed historical block before its durable write.
void retain_block_state(Store &state, const Hash &root);
// Prepared only from fully recovered transactions. No caller can supply
// addresses, and a different fork, position or envelope requires recovery.
class HistorySenders final {
    struct Entry {
        bytes envelope;
        Address sender;
    };
    Revision revision;
    std::vector<Entry> entries;

  public:
    explicit HistorySenders(const Block &);
    Address recover(size_t index, View raw, Revision rev) const;
    Result execute(Store &, History &, const Header &parent, Block &, const Chain &, unsigned jobs) const;
};
struct HistorySpace {
    std::string database;
    uint64_t min_free_gib = 0;
    void check() const;
};
// Both file and peer imports use the same canonical, seal-checked state transition.
// A commit observer runs after publication, possibly alongside the next read.
// It cannot roll back a committed group.
Json import_mainnet_blocks(Database &db, Header head, const std::function<bool(bytes &)> &read_next,
                          unsigned jobs, size_t group_limit, bool overlap, bool progress,
                          const HistorySpace &space,
                          const std::function<void(const std::vector<Block> &)> &committed = {});
} // namespace eth
