#pragma once
#include "trace.hpp"
#include <evmone/execution_state.hpp>
#include <evmone/instructions_traits.hpp>
#include <memory>

namespace eth {
// evmone reports the state *before* each instruction. Finish the previous
// operation from the next callback in the same frame. Never retain a VM
// pointer across callbacks and never expand guest memory to satisfy a trace.
class ParityVM {
    // Keep the charged instructions compact until execution succeeds. A
    // rejected trace never needs a JSON object graph for its entire prefix.
    struct Tree;
    struct Operation {
        size_t pc = 0;
        const char *name = nullptr; // Static opcode name, absent for frame siblings.
        std::optional<int64_t> cost;
        int64_t used = 0, state_cost = 0, state_used = 0;
        size_t first_push = 0, pushes = 0;
        Json mem, store;
        std::unique_ptr<Tree> sub;
        bool failed = false;
    };
    struct Tree {
        std::string code = "0x";
        std::vector<Operation> ops;
    };
    struct Frame {
        Tree tree;
        std::optional<Operation> pending;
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
    size_t &remaining;
    size_t steps = 0;
    std::optional<size_t> tx_frame;
    size_t next_sibling = 0;
    Tree root;
    // Own the words, including DUP/SWAP windows, across VM callbacks.
    std::vector<uint256> pushed;

    void charge(size_t bytes) {
        if (bytes > remaining)
            throw RpcError(-32000, "trace exceeds response budget");
        remaining -= bytes;
    }

    Json render(Tree &tree) {
        TraceBudget::check();
        auto rows = Json::array();
        auto &ops = rows.get_ref<Json::array_t &>();
        ops.reserve(tree.ops.size());
        for (auto &op : tree.ops) {
            if ((ops.size() & 255) == 255)
                TraceBudget::check();
            auto &row = ops.emplace_back(Json::object());
            row.emplace("pc", op.pc);
            if (op.name)
                row.emplace("op", op.name);
            if (op.cost)
                row.emplace("cost", *op.cost);
            if (op.state_cost)
                row.emplace("stateGasCost", op.state_cost);
            row.emplace("sub", op.sub ? render(*op.sub) : Json(nullptr));
            auto &ex = row["ex"];
            if (op.failed)
                continue;
            if (op.cost)
                ex.emplace("used", op.used);
            if (op.state_used)
                ex.emplace("stateUsed", op.state_used);
            ex.emplace("mem", std::move(op.mem));
            ex.emplace("store", std::move(op.store));
            auto values = Json::array();
            for (size_t i = 0; i < op.pushes; ++i)
                values.push_back(qty(pushed[op.first_push + i]));
            ex.emplace("push", std::move(values));
        }
        Json result = Json::object();
        result.emplace("code", std::move(tree.code));
        result.emplace("ops", std::move(rows));
        return result;
    }

    void sibling(Tree sub) {
        charge(192);
        auto &op = root.ops.emplace_back();
        op.pc = *tx_frame;
        op.sub = std::make_unique<Tree>(std::move(sub));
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
        auto &op = *frame.pending;
        op.failed = true;
        op.sub.reset();
        op.cost = std::max<int64_t>(0, frame.fixed_cost);
        // The allocation can fail after set_storage and before the debit.
        if (frame.added)
            op.state_cost = STORAGE_SET_STATE_GAS;
        frame.tree.ops.push_back(std::move(op));
    }

    void complete(Frame &frame, int64_t gas, evmc_state_gas state, const uint256 *stack = nullptr,
                  int height = 0, View memory = {}) {
        if (!frame.pending)
            return;
        auto &op = *frame.pending;
        op.used = gas;
        auto cost = frame.gas - gas + frame.returned;
        if (bogota) {
            // EIP-8037 charges the reservoir first, then execution gas.
            // Spills (and repayments) belong only in the state dimension.
            const auto spill = state.spilled - frame.state.spilled;
            cost -= spill;
            auto state_cost = frame.state.left - state.left + spill - frame.child_state;
            if (state_cost)
                op.state_cost = state_cost;
            op.state_used = state.left;
        }
        op.cost = cost;
        if (frame.pushes > 0 && height >= frame.pushes) {
            op.first_push = pushed.size();
            op.pushes = size_t(frame.pushes);
            for (int i = frame.pushes; i > 0; --i)
                pushed.push_back(stack[1 - i]);
        }
        if (frame.length && frame.offset < memory.size() &&
            frame.length <= memory.size() - frame.offset) {
            charge(2 * frame.length);
            op.mem = {{"off", frame.offset},
                      {"data", hex_data(memory.substr(frame.offset, frame.length))}};
        }
        frame.tree.ops.push_back(std::move(op));
        frame.pending.reset();
        frame.returned = 0;
        frame.child_state = 0;
        frame.added = false;
        frame.length = 0;
    }

  public:
    ParityVM(bool bogota, size_t &budget) : bogota(bogota), remaining(budget) {}
    // Erigon groups executed EIP-8141 frames under a synthetic code-less
    // root. Precompiles have a subtrace but no interpreter callbacks.
    void enter_frame(size_t index, bool precompile) {
        tx_frame = index;
        if (precompile)
            sibling({});
    }
    void settle_frame(size_t index, int64_t grant, int64_t used) {
        // Only final receipts include cross-frame refills and atomic rollback.
        if (next_sibling < root.ops.size() && root.ops[next_sibling].pc == index) {
            auto &op = root.ops[next_sibling++];
            op.cost = grant;
            op.used = grant - used;
        }
    }
    void begin(View code) {
        if (frames.size() >= 128)
            throw RpcError(-32000, "vmTrace exceeds depth budget");
        charge(32 + 2 * code.size());
        frames.emplace_back().tree.code = hex_data(code);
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
            frame.pending.value().state_cost = -int64_t(STORAGE_SET_STATE_GAS);
        frame.added = status == EVMC_STORAGE_ADDED;
        if (frame.added || status == EVMC_STORAGE_MODIFIED || status == EVMC_STORAGE_DELETED)
            frame.fixed_cost += instr::STORAGE_WRITE;
    }
    void returned(const evmc_message &msg, const evmc_result &result) {
        auto &frame = frames.back();
        const bool create = msg.kind == EVMC_CREATE || msg.kind == EVMC_CREATE2;
        // Only an actual host call gets a subtrace. Empty code, a precompile
        // or a creation collision can return without an interpreter callback.
        auto &sub = frame.pending.value().sub;
        if (!sub) {
            charge(32 + (create ? 2 * msg.input_size : 0));
            sub = std::make_unique<Tree>();
            if (create)
                sub->code = hex_data({msg.input_data, msg.input_size});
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
                   frame.pending) {
            fault(frame, r.status_code);
        } else
            complete(frame, r.gas_left, r.state_gas);
        auto result = std::move(frame.tree);
        frames.pop_back();
        if (!frames.empty())
            frames.back().pending.value().sub = std::make_unique<Tree>(std::move(result));
        else if (!tx_frame)
            root = std::move(result);
        else if (result.code != "0x")
            sibling(std::move(result));
    }
    Json take() { return render(root); }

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
        auto &op = frame.pending.emplace();
        op.pc = pc;
        op.name = name;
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
            op.store = {{"key", qty(stack[0])}, {"val", qty(stack[-1])}};
            break;
        }
    }
};
} // namespace eth
