#pragma once
#include "block.hpp"

namespace eth {
// Fixture values can exceed the live mainnet header's signed 64-bit range.
uint256 pow_difficulty(const Chain &chain, Revision rev, uint64_t height, uint64_t elapsed,
                       uint256 parent_difficulty, bool parent_has_ommers);
} // namespace eth
