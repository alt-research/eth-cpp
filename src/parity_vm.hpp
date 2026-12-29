#pragma once
#include "trace.hpp"
#include <evmone/execution_state.hpp>
#include <evmone/instructions_traits.hpp>

namespace eth {
// evmone reports the state *before* each instruction. Finish the previous
// operation from the next callback in the same frame. Never retain a VM
// pointer across callbacks and never expand guest memory to satisfy a trace.
class ParityVM {
    struct Frame {
        Json tree, pending;
        int64_t gas = 0, returned = 0;
        evmc_state_gas state{};
        int64_t child_state = 0;
        int64_t fixed_cost = 0;
        uint8_t opcode = 0;
        bool added = false;
        int pushes = 0;
        size_t offset = 0, length = 0;
    };
    const bool bogota;
    std::vector<Frame> frames;
    size_t remaining = TraceBudget::response_limit();
    size_t steps = 0;
    std::optional<size_t> tx_frame;
    size_t next_sibling = 0;
    Json root = {{"code", "0x"}, {"ops", Json::array()}};

    void charge(size_t bytes) {
        if (bytes > remaining)
            throw RpcError(-32000, "trace exceeds response budget");
        remaining -= bytes;
    }

    void sibling(Json sub) {
        charge(192);
        root.at("ops").push_back(
            {{"pc", *tx_frame},
             {"sub", std::move(sub)},
             {"ex", {{"push", Json::array()}, {"mem", nullptr}, {"store", nullptr}}}});
    }

    static void fault(Frame &frame, evmc_status_code status) {
        // Match the Parity distinction between rejection before execution
        // and an instruction that ran and halted. The three immediate stack
        // operations validate their operands inside the instruction.
        const bool immediate =
            frame.fixed_cost != instr::undefined &&
            (frame.opcode == OP_DUPN || frame.opcode == OP_SWAPN || frame.opcode == OP_EXCHANGE);
        if (!immediate && (status == EVMC_UNDEFINED_INSTRUCTION || status == EVMC_INVALID_INSTRUCTION ||
                           status == EVMC_STACK_UNDERFLOW || status == EVMC_STACK_OVERFLOW))
            return;
        auto &op = frame.pending;
        op["ex"] = nullptr;
        op["sub"] = nullptr;
        op["cost"] = std::max<int64_t>(0, frame.fixed_cost);
        // The allocation can fail after set_storage and before the debit.
        if (frame.added)
            op["stateGasCost"] = STORAGE_SET_STATE_GAS;
        frame.tree.at("ops").push_back(std::move(op));
    }

    void complete(Frame &frame, int64_t gas, evmc_state_gas state, const uint256 *stack = nullptr,
                  int height = 0, View memory = {}) {
        if (frame.pending.is_null())
            return;
        auto &op = frame.pending;
        auto &ex = op.at("ex");
        ex["used"] = gas;
        auto cost = frame.gas - gas + frame.returned;
        if (bogota) {
            // EIP-8037 charges the reservoir first, then execution gas.
            // Spills (and repayments) belong only in the state dimension.
            const auto spill = state.spilled - frame.state.spilled;
            cost -= spill;
            auto state_cost = frame.state.left - state.left + spill - frame.child_state;
            if (state_cost)
                op["stateGasCost"] = state_cost;
            if (state.left)
                ex["stateUsed"] = state.left;
        }
        op["cost"] = cost;
        if (height >= frame.pushes)
            for (int i = frame.pushes; i > 0; --i)
                ex.at("push").push_back(qty(stack[1 - i]));
        if (frame.length && frame.offset < memory.size() &&
            frame.length <= memory.size() - frame.offset) {
            charge(2 * frame.length);
            ex["mem"] = {{"off", frame.offset},
                         {"data", hex_data(memory.substr(frame.offset, frame.length))}};
        }
        frame.tree.at("ops").push_back(std::move(op));
        frame.returned = 0;
        frame.child_state = 0;
        frame.added = false;
        frame.length = 0;
    }

  public:
    explicit ParityVM(bool bogota) : bogota(bogota) {}
    // Erigon groups executed EIP-8141 frames under a synthetic code-less
    // root. Precompiles have a subtrace but no interpreter callbacks.
    void enter_frame(size_t index, bool precompile) {
        tx_frame = index;
        if (precompile)
            sibling({{"code", "0x"}, {"ops", Json::array()}});
    }
    void settle_frame(size_t index, int64_t grant, int64_t used) {
        // Only final receipts include cross-frame refills and atomic rollback.
        auto &ops = root.at("ops");
        if (next_sibling < ops.size() && ops.at(next_sibling).at("pc") == index) {
            auto &op = ops.at(next_sibling++);
            op["cost"] = grant;
            op.at("ex")["used"] = grant - used;
        }
    }
    void begin(View code) {
        if (frames.size() >= 128)
            throw RpcError(-32000, "vmTrace exceeds depth budget");
        charge(32 + 2 * code.size());
        frames.emplace_back().tree = {{"code", hex_data(code)}, {"ops", Json::array()}};
    }
    void storage_access(evmc_access_status status) {
        frames.back().fixed_cost =
            status == EVMC_ACCESS_COLD ? instr::COLD_STORAGE_ACCESS : instr::WARM_ACCESS;
    }
    void storage_write(evmc_storage_status status) {
        auto &frame = frames.back();
        // Clearing a slot created by an earlier EIP-8141 frame credits the
        // owner. This opcode still has a negative cost, but the current
        // frame's reservoir does not reflect it.
        if (tx_frame && status == EVMC_STORAGE_ADDED_DELETED)
            frame.pending["stateGasCost"] = -int64_t(STORAGE_SET_STATE_GAS);
        frame.added = status == EVMC_STORAGE_ADDED;
        if (frame.added || status == EVMC_STORAGE_MODIFIED || status == EVMC_STORAGE_DELETED)
            frame.fixed_cost += instr::STORAGE_WRITE;
    }
    void returned(const evmc_message &msg, const evmc_result &result) {
        auto &frame = frames.back();
        const bool create = msg.kind == EVMC_CREATE || msg.kind == EVMC_CREATE2;
        // Only an actual host call gets a subtrace. Empty code, a precompile
        // or a creation collision can return without an interpreter callback.
        if (frame.pending.at("sub").is_null()) {
            charge(32 + (create ? 2 * msg.input_size : 0));
            frame.pending["sub"] = {
                {"code", create ? hex_data({msg.input_data, msg.input_size}) : "0x"},
                {"ops", Json::array()}};
        }
        frame.returned = result.gas_left - (create ? msg.gas : 0);
        if (bogota) {
            // Parent counters absorb the child's state cost and spill.
            // Attribute both to the subtrace exactly once.
            frame.returned += result.state_gas.spilled;
            frame.child_state = msg.state_gas - result.state_gas.left + result.state_gas.spilled;
        }
    }
    void end(const evmc_result &r) {
        auto &frame = frames.back();
        if (bogota && r.status_code == EVMC_REVERT) {
            // evmone has already rolled back this frame's state charges.
            // The rollback is not a negative charge on the REVERT opcode.
            complete(frame, r.gas_left - frame.state.spilled, frame.state);
        } else if (r.status_code != EVMC_SUCCESS && r.status_code != EVMC_REVERT &&
                   !frame.pending.is_null()) {
            fault(frame, r.status_code);
        } else
            complete(frame, r.gas_left, r.state_gas);
        auto result = std::move(frame.tree);
        frames.pop_back();
        if (!frames.empty())
            frames.back().pending["sub"] = std::move(result);
        else if (!tx_frame)
            root = std::move(result);
        else if (result.at("code") != "0x")
            sibling(std::move(result));
    }
    Json take() { return std::move(root); }

    void instruction(uint32_t pc, const uint256 *stack, int height, int64_t gas,
                     const ExecutionState &st) {
        auto &frame = frames.back();
        auto size = size_t(st.memory.size());
        complete(frame, gas, st.state_gas, stack, height, {st.memory.end() - size, size});
        if (pc >= st.code.size()) // suppress the implicit STOP
            return;
        if (++steps > 100000)
            throw RpcError(-32000, "vmTrace exceeds step budget");
        const auto opcode = st.code[pc];
        const auto &traits = instr::traits[opcode];
        auto name = traits.name ? traits.name : "INVALID";
        if (opcode == OP_PREVRANDAO && st.rev < Revision::PARIS)
            name = "DIFFICULTY";
        if (bogota) {
            if (auto fork_name = bogota_opcode(opcode))
                name = fork_name;
            frame.state = st.state_gas;
        }
        frame.opcode = opcode;
        frame.fixed_cost = instr::gas_costs[st.rev][opcode];
        frame.gas = gas;
        // The consumed and produced stack window includes the entire segment
        // affected by a DUP or SWAP, in bottom-to-top order.
        frame.pushes = traits.stack_height_required + traits.stack_height_change;
        // EIP-8141 instructions use a host extension outside evmone's tables.
        if (tx_frame && opcode >= 0xb0 && opcode <= 0xb4) {
            frame.fixed_cost = opcode == 0xb0 || opcode == 0xb3 ? 2 : 3;
            frame.pushes = opcode == 0xb2 ? 0 : 1;
        }
        charge((bogota ? 176 : 128) + frame.pushes * 72);
        frame.pending = {{"pc", pc},
                         {"op", name},
                         {"sub", nullptr},
                         {"ex", {{"push", Json::array()}, {"mem", nullptr}, {"store", nullptr}}}};
        auto window = [&](uint256 offset, uint256 length) {
            if (offset <= UINT32_MAX && length <= UINT32_MAX) {
                frame.offset = size_t(offset);
                frame.length = size_t(length);
            }
        };
        if (tx_frame && opcode == 0xb2 && height >= 4)
            window(stack[0], stack[-2]); // FRAMEDATACOPY
        if (height < traits.stack_height_required ||
            instr::gas_costs[st.rev][opcode] == instr::undefined)
            return;
        switch (opcode) {
        case OP_MLOAD:
        case OP_MSTORE:
            window(stack[0], 32);
            break;
        case OP_MSTORE8:
            window(stack[0], 1);
            break;
        case OP_CALLDATACOPY:
        case OP_CODECOPY:
        case OP_RETURNDATACOPY:
        case OP_MCOPY:
            window(stack[0], stack[-2]);
            break;
        case OP_EXTCODECOPY:
            window(stack[-1], stack[-3]);
            break;
        case OP_CALL:
        case OP_CALLCODE:
        case OP_DELEGATECALL:
        case OP_STATICCALL: {
            const int i = opcode == OP_CALL || opcode == OP_CALLCODE ? -5 : -4;
            window(stack[i], stack[i - 1]);
            break;
        }
        case OP_SSTORE:
            charge(160);
            frame.pending.at("ex")["store"] = {{"key", qty(stack[0])}, {"val", qty(stack[-1])}};
            break;
        }
    }
};
} // namespace eth
