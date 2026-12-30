#pragma once
#include "block.hpp"
#include <test/state/errors.hpp>
namespace eth {
struct OrbitHashes;
StateDiff bogota_system(World &, const Header &, const OrbitHashes &, Address, View,
                        std::vector<Requests> *);
std::array<Address, 6> bogota_requests(const Chain &);

bytes frame_envelope(const Json &, Header &, World &, bool strict, int invalid = -32000);
// Keep normal block and call rejections intact. The simulator also reports
// the validation category, just as it does for ordinary transactions.
struct FrameValidationError : Invalid {
    std::error_code reason;
    FrameValidationError(ErrorCode code, const char *message)
        : Invalid(message), reason(make_error_code(code)) {}
};
// EIP-8141 payment approval checks the sender at execution time.
evmc_status_code charge_frame_sender(uint64_t nonce, bool empty, int64_t &state_gas) noexcept;
struct Interpreter;
inline constexpr auto frame_entry_point = 0xaa_address;
// Trace only this transaction using the request's private interpreter.
// The log journal is checkpointed at the start of each atomic batch.
struct FrameTrace {
    Interpreter &engine;
    std::function<void(bool rollback)> logs;
    std::function<void(size_t index, bool precompile)> enter;
    // Inputs are resolved by the transaction decoder. These views are valid
    // only during the callback. Final charges include rollback and refills.
    struct Receipt {
        const Address &from, &to;
        bool is_static;
        View input;
        const uint256 &value;
        uint64_t gas, state_gas;
        int64_t gas_used, state_used;
        uint64_t status;
    };
    std::function<void(size_t index, const Receipt &)> settle;
    // A pre-execution rejection has no EVM output, even if it reverts.
    std::function<void(size_t index, evmc_status_code, std::optional<View>)> returned{};
    void result(size_t index, const evmc::Result &r) const {
        if (returned)
            returned(index, r.status_code, View{r.output_data, r.output_size});
    }
    void revert(size_t index) const {
        if (returned)
            returned(index, EVMC_REVERT, std::nullopt);
    }
};
TransactionReceipt bogota_transition(const StateView &, const Header &, History &, const Transaction &,
                                     Interpreter &, TransactionProperties, bool lift_cap = false);
bool frame_sphincs(View key, View message, View signature);
// The historical devnet 0 claim and proof layouts are distinct from devnet 1.
bool frame_sphincs_devnet0(View key_hash, View message, View proof);
// Bind the sidecar commitments to the hashes in the authenticated payload.
std::vector<Hash> check_frame_peer_payload(View raw, uint64_t chain);
// FrameInfo reports only the sum of both reservations. Check the two
// dimensions separately when that sum exceeds the block gas limit.
bool frame_fits_pool_gas(View raw, uint64_t limit);
void validate_native_prefix(Store &, History &, const Header &, View raw, bool deploy_only);
struct FrameTransition {
    TransactionReceipt receipt;
    bytes encoded;
    uint256 tip;
};
FrameTransition execute_frame(const StateView &, const BlockInfo &, const OrbitHashes &, View,
                              int64_t regular, int64_t state_left, int64_t blobs, int64_t cumulative,
                              FrameTrace *trace = nullptr);
} // namespace eth
