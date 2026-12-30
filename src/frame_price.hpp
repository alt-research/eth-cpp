#pragma once
#include "block.hpp"

namespace eth {
// EIP-8141 settles the tip against actual gas used. GASPRICE instead
// assumes the entire reservation is spent. Blob gas uses a separate price.
inline uint256 settled_frame_price(const Header &h, uint256 max_fee, uint256 priority, size_t blobs,
                                   uint64_t used) {
    const auto blob_cost = h.blob_base_fee.value_or(0) * (blobs * GAS_PER_BLOB);
    require(used && max_fee >= blob_cost && max_fee - blob_cost >= uint256{h.base_fee} * used,
            "invalid frame fee settlement");
    return std::min(uint256{h.base_fee} + priority, (max_fee - blob_cost) / used);
}
} // namespace eth
