#pragma once
#include <test/state/system_contracts.hpp>

// These overloads are generated alongside the pinned evmone state adapters.
// The addresses are per chain, including when two clients share a process.
namespace evmone::state {
struct RequestContracts {
    Address deposit = DEPOSIT_CONTRACT_ADDRESS;
    Address withdrawal = WITHDRAWAL_REQUEST_ADDRESS;
    Address consolidation = CONSOLIDATION_REQUEST_ADDRESS;

    explicit RequestContracts(uint64_t chain_id = 1) {
        if (chain_id == 11155111)
            deposit = 0x7f02c3e3c98b133055b8b348b2ac625669ed295d_address;
    }
    bool operator==(const RequestContracts &) const = default;
};
[[nodiscard]] std::optional<Requests> collect_deposit_requests(const RequestContracts &,
                                                               std::span<const TransactionReceipt>);
[[nodiscard]] std::variant<RequestsResult, std::error_code>
system_call_block_end(const RequestContracts &, const StateView &, const BlockInfo &,
                      const BlockHashes &, Revision, VM &, VMContext &);
} // namespace evmone::state
