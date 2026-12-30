#pragma once
#include <evmc/evmc.hpp>
#include <intx/intx.hpp>
#include <algorithm>
#include <stdexcept>
#include <map>
#include <vector>
namespace evmone {
class ExecutionState;
}
namespace eth {
// Scoped to a type-6 execution. The baseline interpreter enters this path
// only for frame opcodes, proof-mode verification and pool admission.
struct FrameContext {
    bool pure = false;
    bool validating = false;
    bool deploying = false;
    // State keeps stable slot nodes for its journal entries, so zeroing a
    // transient value between frames preserves the ability to roll back a batch.
    std::vector<uint8_t *> transient;
    virtual bool storage(const evmc::address &, const evmc::bytes32 &, bool, int64_t &) noexcept = 0;
    virtual size_t checkpoint() const noexcept = 0;
    virtual void rollback(size_t) noexcept = 0;
    virtual bool step(uint8_t, intx::uint256 *&, int64_t &, evmone::ExecutionState &) noexcept = 0;
    virtual bool pure_call(const intx::uint256 &) const noexcept = 0;
    bool admitted(const uint8_t *pc, const intx::uint256 *end,
                  const intx::uint256 *base) const noexcept {
        const auto op = *pc;
        // State-writing instructions are rejected in static mode as well.
        if (op == 0xfa)
            return end - base >= 6 && pure_call(end[-2]);
        if (validating) {
            // Pool policy follows Ethrex's validation observer. No call can
            // enter another account's bytecode, so SLOAD remains sender-only
            // even for a sender whose code is delegated.
            if (op == 0x5a)           // GAS can only supply the next STATICCALL.
                return pc[1] == 0xfa; // evmone pads code with STOP.
            if (op == 0xb3)           // FRAMEPARAM cannot expose execution gas used.
                return end - base >= 2 && end[-2] != 10;
            return op != 0x31 && (op < 0x3a || op > 0x3c) && (op < 0x3f || op > 0x45) && op != 0x47 &&
                   op != 0x48 && op != 0x4a && op != 0x4b && op != 0xf0 && op != 0xf1 &&
                   op != 0xf2 && op != 0xf4 && op != 0xf5 && op != 0xff;
        }
        return op <= 0x0b || (op >= 0x10 && op <= 0x1e) || op == 0x20 || (op >= 0x34 && op <= 0x39) ||
               op == 0x3d || op == 0x3e || (op >= 0x50 && op <= 0x53) || (op >= 0x56 && op <= 0x5b) ||
               (op >= 0x5e && op <= 0x9f) || (op >= 0xe6 && op <= 0xe8) || op == 0xf3 || op == 0xfd;
    }
};
// EIP-8565 has its own transaction-wide journal, independent of TSTORE.
// Only the zero/non-zero predicate is observable through ECRECOVER.
class Vouches {
    using Key = std::pair<evmc::address, evmc::bytes32>;
    std::map<Key, bool> enabled;
    std::vector<std::pair<Key, bool>> undo;
    std::map<evmc::address, evmc::address> pending;
    std::vector<std::pair<evmc::address, evmc::address>> changes;
    Vouches *previous;
    static void write_indicator(evmc::bytes &result, const evmc::address &target) {
        result.resize(3 + sizeof(target.bytes));
        result[0] = 0xef;
        result[1] = 0x01;
        result[2] = 0x01;
        std::copy_n(target.bytes, sizeof(target.bytes), result.begin() + 3);
    }
    static evmc::bytes indicator(const evmc::address &target) {
        evmc::bytes result;
        write_indicator(result, target);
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
    FrameContext *frames = nullptr;
    static FrameContext *context() noexcept { return active ? active->frames : nullptr; }
    Vouches() : previous(active) { active = this; }
    ~Vouches() { active = previous; }
    Vouches(const Vouches &) = delete;
    bool has(const evmc::address &owner, const evmc::bytes32 &digest) const {
        auto it = enabled.find({owner, digest});
        return it != enabled.end() && it->second;
    }
    void put(const evmc::address &owner, const evmc::bytes32 &key, bool value) {
        Key k{owner, key};
        auto &previous = enabled[k];
        undo.emplace_back(k, previous);
        previous = value;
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
    // EIP-7851 makes a successful frame's delegations observable to later
    // frames. Keep the pending map journaled for an enclosing atomic batch.
    template <class Writer> void commit_frame(Writer write) {
        for (auto &[owner, target] : pending) {
            if (target != evmc::address{}) {
                write(owner, indicator(target));
                changes.emplace_back(owner, target);
                target = {};
            }
        }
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
            write_indicator(it->code.emplace(), target);
        }
    }
    struct Checkpoint {
        size_t n, m, frame;
    };
    static Checkpoint checkpoint() noexcept {
        return active ? Checkpoint{active->undo.size(), active->changes.size(),
                                   active->frames ? active->frames->checkpoint() : 0}
                      : Checkpoint{};
    }
    static void rollback(Checkpoint check) noexcept {
        if (!active)
            return;
        auto [n, m, frame] = check;
        if (active->frames)
            active->frames->rollback(frame);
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
        const auto op = *pos.code_it;
        if ((op == 0xaa || (op >= 0xb0 && op <= 0xb4)) && context()) {
            if (!context()->step(op, pos.stack_end, gas, state))
                return false;
            ++pos.code_it;
            return true;
        }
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
            active->put(state.msg->recipient, intx::be::store<evmc::bytes32>(pos.stack_end[-1]),
                        bool(pos.stack_end[-2]));
            pos.stack_end -= 2;
            ++pos.code_it;
            return true;
        }
        return false;
    }
};
} // namespace eth
