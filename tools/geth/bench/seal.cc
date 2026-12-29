#include "ethash_verify.hpp"

// Reuse the client's light verifier, including the final hash precheck. The
// Go caller supplies Geth's independent seal preimage hash for this header.
extern "C" int verify_seal(int64_t number, uint64_t difficulty, const uint8_t *header,
                           const uint8_t *mix, uint64_t nonce) noexcept {
    using namespace eth::detail;
    try {
        const auto status = verify_ethash(number, difficulty, std::span<const uint8_t, 32>{header, 32},
                                          std::span<const uint8_t, 32>{mix, 32}, nonce);
        return status == Seal::valid ? 1 : status == Seal::invalid ? 0 : -1;
    } catch (...) {
        return -1;
    }
}
