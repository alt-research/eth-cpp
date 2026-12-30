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
struct HistorySpace {
    std::string database;
    uint64_t min_free_gib = 0;
    void check() const;
};
// Both file and peer imports use the same canonical, seal-checked state transition.
// A commit observer runs after publication, possibly alongside the next read.
// It cannot roll back a committed group.
int import_mainnet_blocks(Database &db, Header head, const std::function<bool(bytes &)> &read_next,
                          unsigned jobs, size_t group_limit, bool overlap, bool progress,
                          const HistorySpace &space,
                          const std::function<void(const std::vector<Block> &)> &committed = {});
} // namespace eth
