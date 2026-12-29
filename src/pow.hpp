#pragma once
namespace eth {
struct Header;
struct Block;

// Live PoW history only. Call after checking ancestry, fork and difficulty.
// A genesis header has no seal. The fixture runner uses simulated PoW.
void validate_pow_seal(const Header &header);
void validate_pow_seals(const Block &block);
} // namespace eth
