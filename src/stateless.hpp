#pragma once
#include "block.hpp"

namespace eth {
// Only the stateless Engine extension computes these two commitments for
// its caller. Ordinary imports always check them against the supplied header.
struct StatelessRoots {
    Hash state, receipts;
};
Block stateless_payload(const Json &params, const Chain &, unsigned version);
StatelessRoots execute_stateless(Block &, View witness, const Chain &, unsigned jobs);
} // namespace eth
