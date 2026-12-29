#pragma once
#include "block.hpp"

namespace eth {
std::vector<bytes> read_inclusions(const Json &, bool legacy, bytes *encoded = nullptr);
// Return candidates in sender and nonce order. With proposal=false, stop
// as soon as one omitted transaction fits independently.
std::vector<bytes> appendable(Store &, const Header &, const Block &, const Result &,
                              const std::vector<bytes> &, bool proposal);
} // namespace eth
