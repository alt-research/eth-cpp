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
        for (auto it = objects.begin(); it != objects.end();) {
            // Many trie leaves are small. Use spare buffer space for their
            // index entries after the first 32K, charging for the key, map
            // node and bucket growth even for an empty value.
            const size_t overhead = verified.known.size() < 32768 ? 0 : 128;
            if (remaining < overhead)
                break;
            // Reuse the map node once the block has been saved.
            auto current = it++;
            const auto bytes = current->second.capacity();
            if (bytes <= remaining - overhead &&
                verified.known.insert(objects.extract(current)).inserted)
                remaining -= bytes + overhead;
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
