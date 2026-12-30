#pragma once
#include "core.hpp"
#include <optional>
#include <unordered_set>
namespace eth {
// Only content-addressed bytes enter the store. A new block owns its writes until validated.
struct Store {
    const Store *base = nullptr;
    bool witness_only = false;
    std::unordered_set<Hash> *code_reads = nullptr;
    Data known;
    Data writes;
    std::function<bytes(const Hash &)> load;
    const bytes &get(const Hash &key);
    Hash save(bytes value);
    // State nodes and bytecode share the content-addressed store. Only code
    // that can also be an RLP list needs a marker for SNAP GetByteCodes.
    std::unordered_set<Hash> code_writes;
    // Capacity added to known by verified database loads in this Store.
    // Witness entries and inherited reads are accounted for separately.
    size_t loaded_capacity = 0;
    Hash save_code(bytes code) {
        bool ambiguous = !code.empty() && code.front() >= 0xc0;
        auto hash = save(std::move(code));
        if (ambiguous)
            code_writes.insert(hash);
        return hash;
    }
};
struct Edit {
    bytes path;  // unpacked nibbles
    bytes value; // empty means erase
};
bytes nibbles(View k);
inline bytes path_of(const Hash &h) {
    return nibbles({h.bytes, 32});
}
inline bytes path_of(const Address &a) {
    return path_of(keccak256(a.bytes));
}
inline bytes slot_path(const Bytes32 &k) {
    return path_of(keccak256(k.bytes));
}
bytes lookup(Store &store, const Hash &root, View path, std::vector<bytes> *proof = nullptr);
Hash update(Store &store, const Hash &root, std::vector<Edit> &entries, unsigned jobs = 1);
// Raw-key tries may contain both a key and a longer key starting with it.
// Paths use up to 64 unpacked nibbles. State and storage use the strict API above.
bytes lookup_raw(Store &store, const Hash &root, View path, std::vector<bytes> *proof = nullptr);
Hash update_raw(Store &store, const Hash &root, std::vector<Edit> &entries);
// Strict lexicographic neighbors, also as unpacked nibbles. An empty key is
// distinct from std::nullopt, which denotes the end of the trie.
std::optional<bytes> previous_raw(Store &store, const Hash &root, View path);
std::optional<bytes> next_raw(Store &store, const Hash &root, View path);
Hash ordered_root(const std::vector<bytes> &values);
} // namespace eth
