#pragma once
#include "node.hpp"
#include <chrono>
#include <set>
#include <span>

namespace evmone::state {
// Generated alongside the pinned validator in cmake/Dependencies.cmake.
decltype(validate_transaction) validate_relaxed_call;
} // namespace evmone::state

namespace eth {
// One monotonic deadline for prefix replay, every mux child and response
// construction. The synchronous VM callbacks see only this request's budget.
class TraceBudget {
    using Clock = std::chrono::steady_clock;
    static thread_local Clock::time_point deadline;
    Clock::time_point previous, started;

  public:
    explicit TraceBudget(const Json &);
    ~TraceBudget() { deadline = previous; }
    TraceBudget(const TraceBudget &) = delete;
    TraceBudget &operator=(const TraceBudget &) = delete;
    void raw_block() { deadline = std::min(deadline, started + std::chrono::seconds(30)); }
    void bogota() { deadline = std::min(deadline, started + std::chrono::seconds(60)); }
    static uint64_t remaining_ns();
    static void check() { (void)remaining_ns(); }
    static size_t response_limit();
    static void charge(size_t &, const Json &);
    static Json finish(Json);
};

// Record reads at the state boundary, including reads from reverted frames.
// All callbacks crossing EVMC remain noexcept.
struct AccessRecorder final : StateView {
    World &base;
    mutable std::map<Address, std::set<Bytes32>> touched;
    std::set<Address> destructed;
    mutable std::exception_ptr failure;
    explicit AccessRecorder(World &state) : base(state) {}
    void note(const Address &a, const Bytes32 *slot = nullptr) const noexcept {
        try {
            auto &keys = touched[a];
            if (slot)
                keys.insert(*slot);
        } catch (...) {
            failure = std::current_exception();
        }
    }
    // Fee settlement and authorization processing can read accounts
    // even without an EVM access. Explicit operands, supplied entries
    // and storage keys bypass this filter.
    std::optional<Address> fee_recipient;
    std::set<Address> authorities;
    void account_read(const Address &a) const noexcept {
        if (fee_recipient != a && !authorities.contains(a))
            note(a);
    }
    std::optional<Account> get_account(const Address &a) const noexcept override {
        account_read(a);
        return base.get_account(a);
    }
    bytes get_account_code(const Address &a) const noexcept override {
        account_read(a);
        return base.get_account_code(a);
    }
    Bytes32 get_storage(const Address &a, const Bytes32 &k) const noexcept override {
        note(a, &k);
        return base.get_storage(a, k);
    }
};

Json trace_state(AccessRecorder &, const StateDiff &, const Json &, bool);
Json flat_trace(const Header &, const Hash &, size_t, const Json &, const Json &);
Json mux_options(const Json &);
Json opcode_options(const Json &);
void filter_mux_calls(Json &, Revision, const Json &);
uint64_t rpc_gas_budget();
Transaction parse_call(const Json &, Header &, World &, bool,
                       std::map<size_t, Address> *simulated_authorities = nullptr);
#ifdef ETHCPP_BOGOTA
Json bogota_authorizations(Json &, bool simulation);
#endif
struct SimulationHashes;
void normalize_account_overrides(Json &);
void override_accounts(World &, Revision, Json, SimulationHashes &, Json *dispatch);
void override_block(Header &, const Json &);
enum class CallOverride { Direct, Debug };
Json call_block_fields(const Json &, bool simulation = false);
[[nodiscard]] Rules override_call_block(Database &, Header &, History &, const Rules &, const Json &,
                                        bool pending, CallOverride);
inline constexpr size_t max_revert_message = 4096;
std::optional<std::string> unpack_revert(View);
std::string revert_reason(View);
size_t replay_prefix(World &, const Header &, History &, const BlobParams &, std::span<const bytes>);
const char *bogota_opcode(uint8_t);
// eth_call and eth_estimateGas allow a simulated origin that is a contract.
// Only admission sees the account without code. During execution EXTCODE*
// and calls back to the sender must still see the original code and storage.
struct CallValidation final : StateView {
    const StateView &state;
    Address origin;
    CallValidation(const StateView &state, Address sender) : state(state), origin(sender) {}
    std::optional<Account> get_account(const Address &addr) const noexcept override {
        auto result = state.get_account(addr);
        if (result && addr == origin)
            result->code_hash = evmone::state::Account::EMPTY_CODE_HASH;
        return result;
    }
    bytes get_account_code(const Address &addr) const noexcept override {
        return state.get_account_code(addr);
    }
    Bytes32 get_storage(const Address &addr, const Bytes32 &slot) const noexcept override {
        return state.get_storage(addr, slot);
    }
};

struct ParityOptions {
    size_t &vm_budget;
    bool trace = false, state_diff = false, located = false, vm_trace = false;
    uint64_t *remaining_gas = nullptr;
    bool include_precompiles = false;
};
Json parity_result(World &, const Header &, const Hash &, size_t, const ParityOptions &,
                   const StateDiff &, uint64_t, Json);
struct TraceFrameUsage {
    uint64_t status, gas, state;
    bool operator==(const TraceFrameUsage &) const = default;
};
#ifdef ETHCPP_BOGOTA
std::pair<Json, StateDiff> trace_bogota_item(Store &, History &, const Hash &, const Header &,
                                             const BlobParams &, View, Json, const Json *environment,
                                             std::vector<TraceFrameUsage> *checks = nullptr);
#endif
struct TraceExecution {
    bool bogota = false;
    bool relaxed_call = false;
    View frame{};
    const StateView *call_validation = nullptr;
    const ParityOptions *parity = nullptr;
    bool opcode_gas = false;
    const Json *reference = nullptr;
    std::span<const TraceFrameUsage> frame_usage{};
};
#ifndef ETHCPP_BOGOTA
size_t replay_native_bogota(World &, const Header &, History &, const BlobParams &,
                            std::span<const bytes>);
#endif
Json trace_tx(World &, const Header &, History &, const Transaction &, const BlobParams &, const Json &,
              bool, size_t *base = nullptr, const Hash &id = {}, size_t index = 0,
              TraceExecution execution = {});
} // namespace eth
