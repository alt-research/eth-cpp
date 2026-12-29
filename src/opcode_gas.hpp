#pragma once
#include "trace.hpp"
#include <evmone/instructions_traits.hpp>

namespace eth {
// Reth's evm2-inspectors uses one revision-independent opcode table.
// The pin calls 0x44 DIFFICULTY even after Paris. Undefined bytes do not
// contribute to either total, while 0xfe is a known INVALID instruction.
class OpcodeGas {
    struct Usage {
        uint64_t count = 0, gas = 0;
    };
    std::array<Usage, 256> totals{};

  public:
    // evm2 debits this before the handler checks its operands. Its
    // CREATE access and LOG topic charges are dynamic, unlike evmone's.
    static uint16_t precharge(Revision rev, uint8_t opcode) {
        if (opcode == OP_CREATE || opcode == OP_CREATE2)
            return 0;
        if (opcode >= OP_LOG1 && opcode <= OP_LOG4)
            opcode = OP_LOG0;
        return uint16_t(std::max<int>(0, instr::gas_costs[rev][opcode]));
    }
    void add(uint8_t opcode, uint64_t gas, uint64_t count = 1) {
        auto &item = totals[opcode];
        if (gas > UINT64_MAX - item.gas || count > UINT64_MAX - item.count)
            throw RpcError(-32000, "opcode gas overflow");
        item.gas += gas;
        item.count += count;
    }
    Json rows() const {
        auto out = Json::array();
        for (size_t byte = 0; byte < totals.size(); ++byte) {
            const auto &item = totals[byte];
            const auto name = byte == 0x44 ? "DIFFICULTY" : instr::traits[byte].name;
            if (item.count && name)
                out.push_back({{"opcode", name}, {"count", item.count}, {"gasUsed", item.gas}});
        }
        return out;
    }
    static Json transaction(const Hash &id, Json rows) {
        return Json{{"transactionHash", hex_data(id)}, {"opcodeGas", std::move(rows)}};
    }
};
} // namespace eth
