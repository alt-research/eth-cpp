#pragma once
#include "block.hpp"
namespace eth {
struct AccessRecorder;
Json access_bogota(Store &, History &, const Header &, const BlobParams &, const Json &,
                   AccessRecorder &);
std::optional<bytes> simulate_bogota(Store &, History &, const Header &, const BlobParams &,
                                     const Json &, uint64_t *estimate_gas, bool mandatory);
std::pair<bytes, Json> simulate_bogota_block(Store &, History &, const Hash &, Block &,
                                             const BlobParams &, Json, bool, uint64_t &,
                                             AccessRecorder *);
void replay_bogota_prefix(Store &, const Hash &, World &, History &, Block &, size_t,
                          const BlobParams &);
Json trace_bogota(Store &, History &, const Hash &, const Block &, const BlobParams &, const Json &,
                  const Json *, std::optional<size_t> index = {}, bool opcode_gas = false);
void validate_frame(Store &, History &, const Header &, const BlobParams &, const bytes &);
struct ProposalReserve;
bool reselect_bogota_pool(Store &, History &, const Hash &, Block &, const BlobParams &,
                          ProposalReserve &);
struct StatelessRoots;
Result execute_bogota(Store &, History &, const Header &, Block &, const Chain &, unsigned, bool,
                      StatelessRoots *, const EnginePayload *, std::unordered_set<Address> *);
void bogota_state_case(Store &, BlockHashes &, const Hash &, Block &, const BlobParams &, const Json &);
} // namespace eth
