#include "block.hpp"
#include <iostream>
#include <map>
#include <random>
namespace eth {
void trie_tests() {
    require(ordered_root({}) == EMPTY_MPT_HASH, "empty trie");
    // ethereum/tests TrieTests/trietest_secureTrie.json, emptyValues.
    Store s;
    Hash h = EMPTY_MPT_HASH;
    for (auto [key, value] :
         std::initializer_list<std::pair<std::string, std::string>>{{"do", "verb"},
                                                                    {"ether", "wookiedoo"},
                                                                    {"horse", "stallion"},
                                                                    {"shaman", "horse"},
                                                                    {"doge", "coin"},
                                                                    {"ether", ""},
                                                                    {"dog", "puppy"},
                                                                    {"shaman", ""}}) {
        std::vector<Edit> edits{
            {path_of(digest(bytes(key.begin(), key.end()))), bytes(value.begin(), value.end())}};
        h = update(s, h, edits);
    }
    require(h == 0x29b235a58c3c25ab83010c327d5932bcf05324b7d6b1185e650798034783ca9d_hash,
            "secure trie root");

    // An extension proves non-membership without exposing the branch it points to.
    std::vector<Edit> leaves{{{9, 3}, bytes(45, 1)}, {{9, 4}, bytes(44, 2)}};
    auto full = update(s, EMPTY_MPT_HASH, leaves);
    Store sparse;
    sparse.known.emplace(full, s.get(full));
    std::vector<Edit> erase{{{2, 3}, {}}};
    require(update(sparse, full, erase) == full, "deletion outside extension changed root");
    try {
        lookup(sparse, full, leaves[0].path);
        throw Invalid("missing proof accepted");
    } catch (const Missing &) {
    }
    // Many edits in one branch, then delete down to a single leaf. Check old roots as well.
    std::mt19937 rng(571);
    std::map<bytes, bytes> model;
    h = EMPTY_MPT_HASH;
    for (unsigned round = 0; round < 90; ++round) {
        std::map<bytes, bytes> batch;
        for (unsigned i = 0; i < 32; ++i) {
            auto k = nibbles(bytes{0, uint8_t(rng() % 4), uint8_t(rng() % 32)});
            batch[k] = bytes(rng() % 3 ? 1 + rng() % 65 : 0, uint8_t(rng()));
        }
        std::vector<Edit> edits, all;
        auto previous = h;
        for (auto &[k, v] : batch)
            edits.push_back({k, v});
        h = update(s, previous, edits);
        for (auto &[k, v] : batch) {
            require(lookup(s, previous, k) == model[k], "old root mutated");
            require(lookup(s, h, k) == v, "value mismatch");
            model[k] = v;
        }
        for (auto &[k, v] : model)
            if (!v.empty())
                all.push_back({k, v});
        Store rebuilt;
        require(h == update(rebuilt, EMPTY_MPT_HASH, all), "batch root");
    }
}
void invalid_encodings() {
    for (auto input : {"0x8101", "0xb800", "0xf80180", "0x8301", "0xff0000000000000000"}) {
        auto raw = unhex(input);
        View v = raw;
        try {
            take(v);
        } catch (const Invalid &) {
            continue;
        }
        throw Invalid("accepted malformed RLP");
    }
}
} // namespace eth
int main() try {
    eth::trie_tests();
    eth::invalid_encodings();
    std::cout << "ok\n";
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
