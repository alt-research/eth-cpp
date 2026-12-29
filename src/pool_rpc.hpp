#pragma once
#include "block.hpp"

namespace eth {
struct PoolTx;
Json besu_pending_transactions(const std::deque<PoolTx> &pool, const Json &params);
bytes pending_public_key(const Transaction &tx, View raw);
} // namespace eth
