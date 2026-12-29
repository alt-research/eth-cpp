#pragma once
#include <cstddef>

namespace eth {
// Use the same wire budget on admission and journal recovery. Fifty Cancun
// transactions with six sidecars each require just over 39 MB.
inline constexpr std::size_t max_pool_bytes = 48 * 1024 * 1024;
inline constexpr std::size_t max_pool_entries = 4096;
} // namespace eth
