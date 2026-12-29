#pragma once
#include <string_view>

namespace eth {
inline bool opcode_gas_method(std::string_view name) {
    return name == "trace_blockOpcodeGas" || name == "trace_transactionOpcodeGas";
}
inline bool parity_method(std::string_view name) {
    return name == "trace_block" || name == "trace_filter" || name == "trace_get" ||
           name == "trace_transaction" || name == "trace_replayTransaction" ||
           name == "trace_replayBlockTransactions" || name == "trace_call" ||
           name == "trace_callMany" || name == "trace_rawTransaction" || opcode_gas_method(name);
}
} // namespace eth
