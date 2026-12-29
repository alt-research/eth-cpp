#pragma once
#include <cstdint>
#include <span>

// Keep the upstream Ethash C declarations separate from evmone's bundled
// Keccak headers. Both define the same ethash_hash256 union.
namespace eth::detail {
enum class Seal { valid, invalid, unavailable };
Seal verify_ethash(int64_t number, uint64_t difficulty, std::span<const uint8_t, 32> header_hash,
                   std::span<const uint8_t, 32> mix_hash, uint64_t nonce);
} // namespace eth::detail
