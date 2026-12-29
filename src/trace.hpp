#pragma once
#include "node.hpp"
#include <set>
#include <span>
namespace eth {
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
    std::optional<Account> get_account(const Address &a) const noexcept override {
        note(a);
        return base.get_account(a);
    }
    bytes get_account_code(const Address &a) const noexcept override {
        note(a);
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
void filter_mux_calls(Json &, Revision, const Json &);
uint64_t rpc_gas_budget();
Transaction parse_call(const Json &, Header &, World &, bool,
                       std::map<size_t, Address> *simulated_authorities = nullptr);
void override_block(Header &, const Json &);
std::string revert_reason(View);
size_t replay_prefix(World &, const Header &, History &, const BlobParams &, std::span<const bytes>);
const char *bogota_opcode(uint8_t);
struct TraceExecution {
    bool bogota = false;
    View frame{};
    const StateView *call_validation = nullptr;
};
#ifndef ETHCPP_BOGOTA
size_t replay_native_bogota(World &, const Header &, History &, const BlobParams &,
                            std::span<const bytes>);
#endif
Json trace_tx(World &, const Header &, History &, const Transaction &, const BlobParams &, const Json &,
              bool, size_t *base = nullptr, const Hash &id = {}, size_t index = 0,
              TraceExecution execution = {});
} // namespace eth
