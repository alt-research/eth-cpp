#include "ethash_verify.hpp"
#include <ethash/ethash.h>
#include <cstring>
#include <memory>
#include <mutex>

namespace eth::detail {
namespace {
using Context = std::shared_ptr<const ethash_epoch_context>;

// Ommers can cross an epoch boundary. Keep the two most recently used light
// caches and share them across all verifier threads. No full DAG is needed.
Context epoch_context(int epoch) {
    static std::mutex mutex;
    static Context current, previous;
    std::lock_guard lock{mutex};
    if (current && current->epoch_number == epoch)
        return current;
    if (previous && previous->epoch_number == epoch) {
        std::swap(current, previous);
        return current;
    }
    previous.reset();
    auto *raw = ethash_create_epoch_context(epoch);
    if (!raw)
        return {};
    Context next{raw, ethash_destroy_epoch_context};
    previous = std::move(current);
    current = std::move(next);
    return current;
}
} // namespace

Seal verify_ethash(int64_t number, uint64_t difficulty, std::span<const uint8_t, 32> header_hash,
                   std::span<const uint8_t, 32> mix_hash, uint64_t nonce) {
    const auto epoch = number / ETHASH_EPOCH_LENGTH;
    if (number <= 0 || difficulty == 0 || epoch > ETHASH_MAX_EPOCH_NUMBER)
        return Seal::invalid;
    ethash_hash256 header{}, mix{}, diff{};
    std::memcpy(header.bytes, header_hash.data(), header_hash.size());
    std::memcpy(mix.bytes, mix_hash.data(), mix_hash.size());
    for (size_t i = 0; i < sizeof(difficulty); ++i)
        diff.bytes[31 - i] = uint8_t(difficulty >> (8 * i));

    // Reject a bad final hash before allocating an epoch cache. Passing
    // this filter still requires a complete Ethash mix verification.
    if (ethash_verify_final_hash_against_difficulty(&header, &mix, nonce, &diff) != ETHASH_SUCCESS)
        return Seal::invalid;
    auto ctx = epoch_context(static_cast<int>(epoch));
    if (!ctx)
        return Seal::unavailable;
    return ethash_verify_against_difficulty(ctx.get(), &header, &mix, nonce, &diff) == ETHASH_SUCCESS
               ? Seal::valid
               : Seal::invalid;
}
} // namespace eth::detail
