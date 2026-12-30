#pragma once

#include "orbit_vouch.hpp"
#include <evmone/vm.hpp>
#include <test/state/precompiles.hpp>
#include <test/state/state.hpp>

namespace eth {
// The private tracing VM owns this counter for exactly one transition.
// Access-list observers and the shared interpreter do not participate.
struct RefundTracer : evmone::Tracer {
    int64_t authorization_refund = 0;
};

struct SimulationHashes;
inline thread_local const SimulationHashes *simulation_map = nullptr;
// Bound to one simulated block or direct call. Block simulation and ordinary
// gas estimates pass this wrapper to the host to capture peak consumption.
struct SimulationHashes final : evmone::state::BlockHashes {
    const BlockHashes &source;
    const SimulationHashes *previous;
    uint64_t base_fee = 0;
    mutable int64_t peak = 0;
    std::map<evmone::Address, evmone::Address> overrides;
    // Only entries in the current simulated transaction can supply a sender
    // in place of a signature. Never infer it from the serialized tuple.
    std::map<const evmone::state::Authorization *, evmone::Address> authorities;
    // A Bogota transaction passes its fork marker to the EVM host.
    // Only ordinary eth_simulateV1 calls substitute that context here.
    const BlockHashes *fee_context = this;
    explicit SimulationHashes(const BlockHashes &history) : source(history), previous(simulation_map) {
        simulation_map = this;
    }
    SimulationHashes(const SimulationHashes &) = delete;
    SimulationHashes &operator=(const SimulationHashes &) = delete;
    ~SimulationHashes() override { simulation_map = previous; }
    evmone::Hash get_block_hash(int64_t n) const noexcept override { return source.get_block_hash(n); }
};
inline std::optional<evmone::Address>
simulation_authority(const evmone::state::Authorization &auth) noexcept {
    if (simulation_map) {
        auto it = simulation_map->authorities.find(&auth);
        if (it != simulation_map->authorities.end())
            return it->second;
    }
    return evmone::state::recover_authority(auth);
}
/// Explicit opt-in carried through nested EVM calls, independent of the chain ID.
struct OrbitHashes final : evmone::state::BlockHashes {
    const BlockHashes &source;
    explicit OrbitHashes(const BlockHashes &history) : source(history) {}
    evmone::Hash get_block_hash(int64_t n) const noexcept override { return source.get_block_hash(n); }
};
inline evmone::Address precompile_target(const evmone::state::BlockHashes &hashes,
                                         const evmone::Address &addr) noexcept {
    if (simulation_map) {
        // A Bogota simulation wraps the same request-local mapping in the
        // fork marker. Ordinary block execution never consults the mapping.
        auto orbit = dynamic_cast<const OrbitHashes *>(&hashes);
        auto source = orbit ? &orbit->source : &hashes;
        if (source == simulation_map || source == &simulation_map->source) {
            if (auto it = simulation_map->overrides.find(addr); it != simulation_map->overrides.end())
                return it->second;
        }
    }
    return addr;
}

inline evmc::Result orbit_recover(evmone::state::State &state, evmone::Revision rev,
                                  const evmc_message &msg, evmc::bytes &output) noexcept {
    using namespace evmone;
    using namespace evmone::state;
    // EIP-8151 changes the cost and adds a raw code check. Keep the exact
    // ordinary ecrecover semantics, including padding and invalid signatures.
    constexpr int64_t base = 2800;
    auto out_of_gas = [&] { return evmc::Result{EVMC_OUT_OF_GAS, {.left = msg.state_gas}}; };
    if (msg.gas < base)
        return out_of_gas();
    auto recovery = msg;
    recovery.gas = 3000; // The fixed price in the pinned Amsterdam precompile.
    auto res = call_precompile(rev, recovery, output);
    if (res.status_code != EVMC_SUCCESS)
        return res;
    res.gas_left = msg.gas - base;
    if (!res.output_size)
        return res;

    Address address{};
    std::copy_n(res.output_data + 12, 20, address.bytes);
    auto &account = state.access(address); // Does not load or record a BAL read.
    const bool warm = account.access_status == EVMC_ACCESS_WARM || is_precompile(rev, address);
    const auto charge = (warm ? 100 : 3000) + 100;
    if (res.gas_left < charge)
        return out_of_gas();
    res.gas_left -= charge;
    if (!warm) {
        state.journal_account_flags(account);
        account.access_status = EVMC_ACCESS_WARM;
    }
    const auto code = state.get_code(address);
    const bool delegation = code.size() == 23 && code[0] == 0xef && code[1] == 1 && code[2] == 0;
    if (!code.empty() && !delegation) {
        uint8_t signature[128]{};
        std::copy_n(msg.input_data, std::min<size_t>(msg.input_size, sizeof(signature)), signature);
        auto hash = keccak256(signature);
        evmc::address owner;
        evmc::bytes32 key;
        std::copy_n(address.bytes, 20, owner.bytes);
        std::copy_n(hash.bytes, 32, key.bytes);
        if (!Vouches::active || !Vouches::active->has(owner, key))
            res.output_size = 0;
    }
    return res;
}
} // namespace eth
