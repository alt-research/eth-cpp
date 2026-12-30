#pragma once
#include "trie.hpp"

namespace eth {
// One instance lives inside each import_group callback, including on rollback.
// Only immutable, hash-verified nodes and bytecode may cross block boundaries.
// Access tracking stays local. Archive imports may defer validated writes
// and their code markers until a later save in the same transaction.
class ImportCache {
    Store verified;
    size_t remaining = 16 << 20;
    size_t staged = 0;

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

    // Only the archive writer calls this, inside a single import_group.
    // Stage large state changes until the next large batch or the final
    // block. Subsequent execution reads these objects through Store::base.
    void stage_history(Store &state, bool last) {
        constexpr size_t budget = 128u << 20;
        if (verified.writes.empty() && (last || state.writes.size() < 1024))
            return;
        bool flush = last;
        if (!flush) {
            for (const auto &[_, value] : state.writes) {
                // Charge for the map node, key, bucket and sorting index.
                if (value.capacity() > budget - staged || budget - staged - value.capacity() < 128) {
                    flush = true;
                    break;
                }
                staged += value.capacity() + 128;
            }
        }
        if (flush) {
            // The current block already owns its writes. Transfer the older
            // nodes into the same save, dropping duplicate content hashes.
            state.writes.merge(verified.writes);
            state.code_writes.merge(verified.code_writes);
            verified.writes.clear();
            verified.code_writes.clear();
            staged = 0;
            return;
        }
        verified.writes.merge(state.writes);
        verified.code_writes.merge(state.code_writes);
        state.writes.clear();
        state.code_writes.clear();
    }

    // Consume buffers only after execution checks and the database write.
    void remember(Store &state) {
        retain(state.writes);
        retain(state.known);
    }
};
} // namespace eth
