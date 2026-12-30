#pragma once
#include "block.hpp"

namespace eth {
class Database;
int import_history(int argc, char **argv);
Header open_mainnet_sync(Database &db, const Json &spec);
void verify_stored_roots(const Block &block, View encoded_receipts);
// Both file and peer imports use the same canonical, seal-checked state transition.
int import_mainnet_blocks(Database &db, Header head, const std::function<bool(bytes &)> &read_next,
                          unsigned jobs, size_t group_limit, bool overlap);
} // namespace eth
