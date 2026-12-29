#pragma once
#include "trie.hpp"

namespace eth {
// One instance lives inside each import_group callback, including on rollback.
// Only immutable, hash-verified nodes and bytecode may cross block boundaries.
// Mutable writes, code markers and access tracking stay local to each block.
class ImportCache {
    Store verified;
    size_t remaining = 16 << 20;

    void retain(Data &objects) {
        for (auto &[hash, raw] : objects) {
            if (verified.known.size() >= 32768)
                break;
            const auto bytes = raw.capacity();
            if (bytes <= remaining && verified.known.try_emplace(hash, std::move(raw)).second)
                remaining -= bytes;
        }
    }

  public:
    void attach(Store &state) const { state.base = &verified; }

    // Consume buffers only after execution checks and the database write.
    void remember(Store &state) {
        retain(state.writes);
        retain(state.known);
    }
};
} // namespace eth
