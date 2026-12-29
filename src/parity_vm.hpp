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
        int pushes = 0;
        size_t offset = 0, length = 0;
    };
    std::vector<Frame> frames;
    size_t remaining = TraceBudget::response_limit();
    size_t steps = 0;
    Json root = {{"code", "0x"}, {"ops", Json::array()}};

    void charge(size_t bytes) {
        if (bytes > remaining)
            throw RpcError(-32000, "trace exceeds response budget");
        remaining -= bytes;
    }

    void complete(Frame &frame, int64_t gas, const uint256 *stack = nullptr, int height = 0,
                  View memory = {}) {
        if (frame.pending.is_null())
            return;
        auto &op = frame.pending;
        op["cost"] = frame.gas - gas + frame.returned;
        auto &ex = op.at("ex");
        ex["used"] = gas;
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
        frame.length = 0;
    }

  public:
    void begin(View code) {
        if (frames.size() >= 128)
            throw RpcError(-32000, "vmTrace exceeds depth budget");
        charge(32 + 2 * code.size());
        frames.emplace_back().tree = {{"code", hex_data(code)}, {"ops", Json::array()}};
    }
    void returned(int64_t gas) { frames.back().returned = gas; }
    void end(int64_t gas) {
        auto &frame = frames.back();
        complete(frame, gas);
        auto result = std::move(frame.tree);
        frames.pop_back();
        if (frames.empty())
            root = std::move(result);
        else
            frames.back().pending["sub"] = std::move(result);
    }
    Json take() { return std::move(root); }

    void instruction(uint32_t pc, const uint256 *stack, int height, int64_t gas,
                     const ExecutionState &st) {
        auto &frame = frames.back();
        auto size = size_t(st.memory.size());
        complete(frame, gas, stack, height, {st.memory.end() - size, size});
        if (pc >= st.code.size()) // suppress the implicit STOP
            return;
        if (++steps > 100000)
            throw RpcError(-32000, "vmTrace exceeds step budget");
        const auto opcode = st.code[pc];
        const auto &traits = instr::traits[opcode];
        auto name = traits.name ? traits.name : "INVALID";
        if (opcode == OP_PREVRANDAO && st.rev < Revision::PARIS)
            name = "DIFFICULTY";
        frame.gas = gas;
        // The consumed and produced stack window includes the entire segment
        // affected by a DUP or SWAP, in bottom-to-top order.
        frame.pushes = traits.stack_height_required + traits.stack_height_change;
        charge(128 + frame.pushes * 72);
        frame.pending = {{"pc", pc},
                         {"op", name},
                         {"sub", nullptr},
                         {"ex", {{"push", Json::array()}, {"mem", nullptr}, {"store", nullptr}}}};
        if (height < traits.stack_height_required ||
            instr::gas_costs[st.rev][opcode] == instr::undefined)
            return;
        auto window = [&](uint256 offset, uint256 length) {
            if (offset <= UINT32_MAX && length <= UINT32_MAX) {
                frame.offset = size_t(offset);
                frame.length = size_t(length);
            }
        };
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
            frame.pending["sub"] = {{"code", "0x"}, {"ops", Json::array()}};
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
