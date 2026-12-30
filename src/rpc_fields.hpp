#pragma once
#include "core.hpp"

namespace eth {
// Validate RPC fields before passing them to the more permissive
// decoders shared with genesis and execution fixtures.
inline bytes rpc_data(const Json &value) {
    require(value.is_string() && str(value).starts_with("0x"), "expected 0x-prefixed data");
    return data_of(value);
}
inline const std::string &rpc_hex(const Json &value) {
    require(value.is_string(), "expected hex string");
    const auto &hex = str(value);
    require(hex.starts_with("0x") && hex.size() > 2 &&
                hex.find_first_not_of("0123456789abcdef", 2) == std::string::npos,
            "expected lowercase hex string");
    return hex;
}
inline Hash rpc_hash(const Json &value) {
    require(rpc_hex(value).size() == 66, "expected 32-byte hash");
    return field<Hash>(value);
}
inline const std::string &rpc_quantity(const Json &value) {
    const auto &hex = rpc_hex(value);
    require(hex.size() == 3 || hex[2] != '0', "leading zero in quantity");
    return hex;
}
inline uint64_t rpc_index(const Json &value) {
    // Like Geth's hexutil.Uint, list indices must fit a machine word.
    require(rpc_quantity(value).size() <= 18, "index exceeds uint64");
    return u64(value);
}
// Check the JSON representation independently of EVM transaction validation.
enum class TransactionSchema { Generic, Simulation };
void validate_transaction_fields(const Json &, TransactionSchema = TransactionSchema::Generic);
} // namespace eth
