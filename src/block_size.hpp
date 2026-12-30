#pragma once
#include "block.hpp"

namespace eth {
// EIP-7934. Reserve the gasUsed width before execution. All other header
// fields have fixed encoded widths or are known, except blobGasUsed.
class ProposalSize {
    size_t fixed, transactions = 0;
    uint64_t blob_gas = 0;

  public:
    explicit ProposalSize(const Header &);
    bool append(View raw, size_t blobs);
};

// Keep at most one additional payload of signed envelopes. A background
// build cannot retain pointers into the unlocked pool or copy blob sidecars.
struct ProposalReserve {
    struct Entry {
        size_t before;
        bytes raw;
    };
    std::vector<Entry> entries;
    size_t remaining = 8u << 20;
};

// Only a pool proposal can skip a transaction to meet the block size limit.
// Explicit transaction lists and imported blocks retain their hard check.
Result execute_pool(Store &, History &, const Header &, Block &, const Chain &, unsigned jobs);
} // namespace eth
