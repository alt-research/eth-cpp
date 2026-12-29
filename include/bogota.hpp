#pragma once
#include "block.hpp"
namespace eth {
std::optional<bytes> simulate_bogota(Store &, History &, const Header &, const BlobParams &,
                                     const Json &, bool estimate, bool mandatory);
void validate_frame(Store &, History &, const Header &, const BlobParams &, const bytes &);
Result execute_bogota(Store &, History &, const Header &, Block &, const Chain &, unsigned, bool);
void bogota_state_case(Store &, BlockHashes &, const Hash &, Block &, const BlobParams &, const Json &);
} // namespace eth
