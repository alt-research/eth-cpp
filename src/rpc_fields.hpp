#pragma once
#include "core.hpp"
#include <array>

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
    require(value.is_string(), "expected hex string");
    const auto &hex = str(value);
    if (hex.size() != 66) {
        // Preserve the character error before the width error.
        (void)rpc_hex(value);
        throw Invalid("expected 32-byte hash");
    }
    require(hex.starts_with("0x"), "expected lowercase hex string");
    // The general byte decoder accepts uppercase. Decode the stricter RPC
    // form directly into the hash, including for long topic lists.
    static constexpr auto digits = [] {
        std::array<uint8_t, 256> table{};
        table.fill(255);
        for (unsigned i = 0; i < 16; ++i)
            table[static_cast<unsigned char>("0123456789abcdef"[i])] = static_cast<uint8_t>(i);
        return table;
    }();
    Hash out{};
    unsigned seen = 0;
    for (size_t i = 0; i < sizeof(out.bytes); ++i) {
        auto hi = digits[static_cast<unsigned char>(hex[2 + 2 * i])];
        auto lo = digits[static_cast<unsigned char>(hex[3 + 2 * i])];
        seen |= hi | lo;
        out.bytes[i] = static_cast<uint8_t>((hi << 4) | lo);
    }
    require(seen <= 15, "expected lowercase hex string");
    return out;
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
