#pragma once

#include <test/state/precompiles.hpp>
#include <test/state/state.hpp>

namespace eth {
/// Explicit opt-in carried through nested EVM calls, independent of the chain ID.
struct OrbitHashes final : evmone::state::BlockHashes {
    const BlockHashes &source;
    explicit OrbitHashes(const BlockHashes &history) : source(history) {}
    evmone::Hash get_block_hash(int64_t n) const noexcept override { return source.get_block_hash(n); }
};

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
    if (!code.empty() && !delegation)
        res.output_size = 0; // This runner has no VOUCH opcode or vouch storage.
    return res;
}
} // namespace eth
