#pragma once
#include "trie.hpp"
#include <array>
#include <type_traits>

namespace eth::mpt {
// A parsed view borrows either a verified store object or its embedded parent.
inline const bytes nil{0x80};
inline bool full_branch(View raw) {
    // The 529-byte payload of a full branch contains 16 hash references
    // plus an empty terminal value. Check every tag before indexing.
    if (raw.size() != 532 || raw[0] != 0xf9 || raw[1] != 2 || raw[2] != 17 || raw.back() != 0x80)
        return false;
    bool full = true;
    for (unsigned i = 0; i < 16; ++i)
        full &= raw[3 + i * 33] == 0xa0;
    return full;
}
template <bool RawKeys, bool ExpandPath = true> struct ParsedNode {
    bool branch = false, leaf = false;
    std::conditional_t<ExpandPath, bytes, size_t> path{};
    View tail;
    std::array<View, 16> children{};
    explicit ParsedNode(View raw) {
        if (full_branch(raw)) {
            branch = true;
            if constexpr (RawKeys)
                tail = nil;
            for (size_t i = 0; i != 16; ++i)
                children[i] = raw.substr(3 + i * 33, 33);
            return;
        }
        auto body = single_list(raw);
        auto first = take(body), second = take(body);
        if (body.empty()) {
            require(!first.is_list && !first.payload.empty() && first.payload.size() <= 33,
                    "bad trie path");
            auto flags = first.payload.front() >> 4;
            require(flags <= 3 && ((flags & 1) || !(first.payload.front() & 15)), "bad compact prefix");
            leaf = (flags & 2) != 0;
            const auto length = 2 * (first.payload.size() - 1) + (flags & 1);
            require(leaf ? !second.is_list : length != 0, "bad short node");
            if constexpr (ExpandPath) {
                path = nibbles(first.payload);
                path.erase(0, 2 - (flags & 1));
            } else
                path = length;
            tail = second.raw;
        } else {
            branch = true;
            children[0] = first.raw;
            children[1] = second.raw;
            for (size_t i = 2; i < 16; ++i)
                children[i] = take(body).raw;
            if constexpr (RawKeys) {
                auto value = take(body);
                require(!value.is_list && body.empty(), "bad branch value");
                tail = value.raw;
            } else {
                // Account, storage and RLP-index keys are prefix-free.
                require(body == nil, "bad branch");
            }
        }
    }
};
using TrieNode = ParsedNode<false>;
inline View resolve(Store &s, View ref) {
    if (ref.size() == 33 && ref[0] == 0xa0)
        return s.get(fixed<Hash>(ref.substr(1)));
    require(!ref.empty() && ref.front() >= 0xc0 && ref.size() < 32, "bad node reference");
    return ref;
}
} // namespace eth::mpt
