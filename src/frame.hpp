#pragma once
#include "block.hpp"
namespace eth {
struct OrbitHashes;
StateDiff bogota_system(World &, const Header &, const OrbitHashes &, Address, View,
                        std::vector<Requests> *);
std::array<Address, 6> bogota_requests(const Chain &);

bytes frame_envelope(const Json &, Header &, World &, bool strict);
#ifndef ETHCPP_BOGOTA
struct Interpreter;
// Trace only this transaction using the request's private interpreter.
// The log journal is checkpointed at the start of each atomic batch.
struct FrameTrace {
    Interpreter &engine;
    std::function<void(bool rollback)> logs;
    std::function<void(size_t index, bool precompile)> enter;
    std::function<void(size_t index, int64_t grant, int64_t used)> settle;
};
TransactionReceipt bogota_transition(const StateView &, const Header &, History &, const Transaction &,
                                     Interpreter &, TransactionProperties, bool lift_cap = false);
bool frame_sphincs(View key, View message, View signature);
struct FrameTransition {
    TransactionReceipt receipt;
    bytes encoded;
    uint256 tip;
};
FrameTransition execute_frame(const StateView &, const BlockInfo &, const OrbitHashes &, View,
                              int64_t regular, int64_t state_left, int64_t blobs, int64_t cumulative,
                              FrameTrace *trace = nullptr);
#endif
} // namespace eth
