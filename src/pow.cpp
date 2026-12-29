#include "pow.hpp"
#include "block.hpp"
#include "ethash_verify.hpp"

namespace eth {
namespace {
// The seal commits to the 13 fields preceding mixHash and nonce. London
// appends baseFeePerGas to this preimage even though it follows the seal.
Hash seal_hash(const Header &h) {
    bytes fields;
    fields.reserve(512);
    auto append = [&](const auto &...xs) { ((fields += rlp::encode(xs)), ...); };
    append(h.parent_hash, h.ommers_hash, h.coinbase, h.state_root, h.tx_root, h.receipt_root,
           View(h.bloom), h.difficulty, h.number, h.gas_limit, h.gas_used, h.timestamp, h.extra_data);
    if (h.rev >= Revision::LONDON)
        append(h.base_fee);
    return digest(list(fields));
}
} // namespace

void validate_pow_seal(const Header &h) {
    require(h.number > 0 && h.rev < Revision::PARIS && h.difficulty > 0 && h.nonce.size() == 8,
            "invalid PoW seal fields");
    const auto nonce = intx::be::unsafe::load<uint64_t>(h.nonce.data());
    const auto hash = seal_hash(h);
    const auto status =
        detail::verify_ethash(h.number, h.difficulty, hash.bytes, h.prev_randao.bytes, nonce);
    if (status == detail::Seal::unavailable)
        throw Missing("cannot allocate Ethash light cache");
    require(status == detail::Seal::valid, "invalid Ethash seal");
}

void validate_pow_seals(const Block &block) {
    validate_pow_seal(block.h);
    for (const auto &ommer : block.uncles)
        validate_pow_seal(ommer);
}
} // namespace eth
