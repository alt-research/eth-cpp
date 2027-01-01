#include "trie_node.hpp"
#include <chrono>
#include <ctime>
#include <iostream>

namespace {
using namespace eth;

void differential() {
    Store seed;
    std::vector<Edit> leaves;
    for (unsigned i = 0; i < 256; ++i)
        leaves.push_back({nibbles(bytes{uint8_t(i)}), bytes(64, uint8_t(i))});
    const auto parent = update(seed, EMPTY_MPT_HASH, leaves);
    require(mpt::full_branch(seed.get(parent)), "seed branch");
    auto compare = [&](std::vector<Edit> edits) {
        Store actual, control;
        actual.base = control.base = &seed;
        const auto expected = update_raw(control, parent, edits);
        require(update(actual, parent, edits) == expected && actual.writes == control.writes,
                "strict/raw generated objects or root mismatch");
    };
    for (unsigned i = 0; i < 256; ++i) {
        for (unsigned count : {0, 1, 25, 27, 28, 29, 30, 31, 32, 97})
            compare({{leaves[i].path, bytes(count, uint8_t(i ^ 42))}});
        if (i % 16 == 0) {
            std::vector<Edit> deletes;
            for (unsigned k = i; k < i + 16; ++k) {
                deletes.push_back({leaves[k].path, {}});
                compare(deletes);
            }
            for (size_t k = 0; k < 14; ++k)
                deletes[k].value = bytes(k % 3 ? 3 : 80, 0x84);
            deletes.resize(14);
            compare(deletes);
        }
    }
    Store sparse;
    sparse.known.emplace(parent, seed.get(parent));
    std::vector<Edit> edits{leaves[0]};
    try {
        update(sparse, parent, edits);
        throw Invalid("missing subtree accepted");
    } catch (const Missing &) {
        require(sparse.writes.empty(), "missing subtree published");
    }
}

Json measure(unsigned width, unsigned rounds) {
    std::vector<Edit> accounts;
    for (size_t i = 0; i < 4096; ++i) {
        bytes value(96, 0x42);
        value[0] = uint8_t(i >> 8);
        value[1] = uint8_t(i);
        auto path = path_of(digest(value));
        accounts.push_back({std::move(path), std::move(value)});
    }
    Store seed;
    auto root = update(seed, EMPTY_MPT_HASH, accounts);
    require(mpt::full_branch(seed.get(root)), "expected full accounts trie");
    std::vector<std::vector<Edit>> batches(256);
    for (unsigned r = 0; r < batches.size(); ++r)
        for (unsigned i = 0; i < width; ++i) {
            auto edit = accounts[(r * 97 + i * 353) % accounts.size()];
            edit.value[4] = uint8_t(r);
            edit.value[5] = 0xab;
            batches[r].emplace_back(std::move(edit));
        }
    for (auto &batch : batches) {
        Store s;
        s.base = &seed;
        update(s, root, batch);
    }
    bytes roots;
    size_t writes = 0;
    roots.reserve(rounds * 32);
    const auto before = std::chrono::steady_clock::now();
    const auto start = std::clock();
    for (unsigned r = 0; r < rounds; ++r) {
        Store s;
        s.base = &seed;
        const auto hash = update(s, root, batches[r % batches.size()]);
        roots.append(hash.bytes, 32);
        writes += s.writes.size();
    }
    const auto cpu = double(std::clock() - start) / CLOCKS_PER_SEC;
    const auto wall = std::chrono::duration<double>(std::chrono::steady_clock::now() - before).count();
    return {{"width",width},{"rounds",rounds},{"writes",writes},
            {"digest",hex_data(digest(roots))},{"cpu",cpu},{"wall",wall}};
}
}

int main() try {
    differential();
    auto rows = eth::Json::array();
    rows.push_back(measure(1, 16000));
    rows.push_back(measure(8, 2400));
    rows.push_back(measure(64, 320));
    std::cout << rows.dump() << '\n';
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
