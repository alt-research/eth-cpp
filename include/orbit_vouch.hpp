#pragma once
#include <evmc/evmc.hpp>
#include <intx/intx.hpp>
#include <algorithm>
#include <stdexcept>
#include <map>
#include <vector>
namespace eth {
// EIP-8565 has its own transaction-wide journal, independent of TSTORE.
// Only the zero/non-zero predicate is observable through ECRECOVER.
class Vouches {
    using Key = std::pair<evmc::address, evmc::bytes32>;
    std::map<Key, bool> enabled;
    std::vector<std::pair<Key, bool>> undo;
    std::map<evmc::address, evmc::address> pending;
    std::vector<std::pair<evmc::address, evmc::address>> changes;
    Vouches *previous;
    static evmc::bytes indicator(const evmc::address &target) {
        evmc::bytes result{0xef, 0x01, 0x01};
        result.append(target.bytes, 20);
        return result;
    }
    template <class Pos, class State>
    static void set_delegate(Pos &pos, const intx::uint256 *base, int64_t &gas, State &state) noexcept {
        if (pos.stack_end == base) {
            state.status = EVMC_STACK_UNDERFLOW;
            return;
        }
        if (state.in_static_mode()) {
            state.status = EVMC_STATIC_MODE_VIOLATION;
            return;
        }
        auto target = intx::be::trunc<evmc::address>(pos.stack_end[-1]);
        evmc::address self{state.msg->recipient};
        uint8_t code[24]{};
        auto size = state.host.copy_code(self, 0, code, sizeof(code));
        if (target == evmc::address{} ||
            (size != 0 && !(size == 23 && code[0] == 0xef && code[1] == 1 && code[2] <= 1))) {
            state.status = EVMC_FAILURE;
            return;
        }
        auto &next = active->pending[self];
        bool same = next == evmc::address{} ? evmc::bytes_view(code, size) == indicator(target)
                                            : next == target;
        auto cost = 100 + ((!size || same) ? 0 : 9000);
        if (gas < cost) {
            state.status = EVMC_OUT_OF_GAS;
            return;
        }
        gas -= cost;
        active->changes.emplace_back(self, next);
        next = target;
        state.status = EVMC_SUCCESS;
    }

  public:
    static inline thread_local Vouches *active = nullptr;
    Vouches() : previous(active) { active = this; }
    ~Vouches() { active = previous; }
    Vouches(const Vouches &) = delete;
    bool has(const evmc::address &owner, const evmc::bytes32 &digest) const {
        auto it = enabled.find({owner, digest});
        return it != enabled.end() && it->second;
    }
    static evmc::bytes deposit(const evmc::address &owner) {
        if (!active)
            return {};
        auto it = active->pending.find(owner);
        if (it == active->pending.end() || it->second == evmc::address{})
            return {};
        auto result = indicator(it->second);
        active->changes.emplace_back(owner, it->second);
        it->second = {};
        return result;
    }
    template <class Diff> void apply(Diff &diff) const {
        for (auto &[address, target] : pending) {
            if (target == evmc::address{})
                continue;
            auto it = std::find_if(
                diff.modified_accounts.begin(), diff.modified_accounts.end(), [&](const auto &entry) {
                    return std::equal(address.bytes, address.bytes + 20, entry.addr.bytes);
                });
            if (it == diff.modified_accounts.end())
                throw std::runtime_error("missing delegation account");
            it->code = indicator(target);
        }
    }
    struct Checkpoint {
        size_t n, m;
    };
    static Checkpoint checkpoint() noexcept {
        return active ? Checkpoint{active->undo.size(), active->changes.size()} : Checkpoint{};
    }
    static void rollback(Checkpoint check) noexcept {
        if (!active)
            return;
        auto [n, m] = check;
        while (active->changes.size() > m) {
            auto &[owner, target] = active->changes.back();
            active->pending[owner] = target;
            active->changes.pop_back();
        }
        while (active->undo.size() > n) {
            auto &[key, value] = active->undo.back();
            active->enabled[key] = value;
            active->undo.pop_back();
        }
    }
    template <class Pos, class State>
    static bool step(Pos &pos, const intx::uint256 *base, int64_t &gas, State &state) noexcept {
        if (active && *pos.code_it == 0xa7) {
            set_delegate(pos, base, gas, state);
            return false;
        }
        if (!active || *pos.code_it != 0xa5)
            state.status = EVMC_UNDEFINED_INSTRUCTION;
        else if (pos.stack_end - base < 2)
            state.status = EVMC_STACK_UNDERFLOW;
        else if (gas < 100)
            state.status = EVMC_OUT_OF_GAS;
        else if (state.in_static_mode())
            state.status = EVMC_STATIC_MODE_VIOLATION;
        else {
            gas -= 100;
            Key key{state.msg->recipient, intx::be::store<evmc::bytes32>(pos.stack_end[-1])};
            bool &value = active->enabled[key];
            active->undo.emplace_back(key, value);
            value = bool(pos.stack_end[-2]);
            pos.stack_end -= 2;
            ++pos.code_it;
            return true;
        }
        return false;
    }
};
} // namespace eth
