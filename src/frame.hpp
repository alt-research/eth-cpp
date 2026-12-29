#pragma once
#include "block.hpp"

#ifndef ETHCPP_BOGOTA
namespace eth {
struct OrbitHashes;
bool frame_sphincs(View key, View message, View signature);
struct FrameTransition {
    TransactionReceipt receipt;
    bytes encoded;
    uint256 tip;
};
FrameTransition execute_frame(const StateView &, const BlockInfo &, const OrbitHashes &, View,
                              int64_t regular, int64_t state_left, int64_t blobs, int64_t cumulative);
} // namespace eth
#endif
