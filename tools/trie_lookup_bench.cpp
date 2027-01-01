#include "trie.hpp"
#include <chrono>
#include <ctime>
#include <iostream>

namespace {
using namespace eth;

Hash differential() {
    bytes proof_bytes;
    auto observe = [&](Store &s, const Hash &root, View key, const bytes &expected) {
        std::vector<bytes> proof;
        require(lookup_raw(s, root, key, &proof) == expected && !proof.empty(), "raw lookup");
        for (const auto &node : proof)
            proof_bytes.append(digest(node).bytes, 32);
    };
    for (size_t length = 0; length <= 64; ++length) {
        bytes path(length, 0);
        for (size_t i = 0; i < length; ++i)
            path[i] = uint8_t((i + length) % 16);
        for (size_t size : {1, 28, 32, 96}) {
            Store s;
            bytes value(size, 0x83);
            std::vector<Edit> rows{{path, value}};
            auto root = update_raw(s, EMPTY_MPT_HASH, rows);
            observe(s,root,path,value);
            require(lookup(s, root, path) == value, "strict leaf");
            if (length) {
                auto other = path;
                other.back() ^= 1;
                observe(s,root,other,{});
                observe(s,root,View{path}.substr(1),{});
                std::vector<Edit> add{{other, bytes{0x40}}};
                root = update_raw(s,root,add);
                observe(s,root,path,value);
                observe(s,root,other,bytes{0x40});
                if (length > 1) {
                    other.front() ^= 2;
                    observe(s,root,other,{});
                }
            }
        }
    }
    return digest(proof_bytes);
}

Json run(unsigned count, unsigned reads) {
    Store s;
    std::vector<Edit> rows;
    for (unsigned i=0; i<count; ++i) {
        bytes value(96, 0x65);
        value[0] = uint8_t(i);
        value[1] = uint8_t(i>>8);
        rows.push_back({path_of(digest(value)),value});
    }
    const auto root = update(s,EMPTY_MPT_HASH,rows);
    for (const auto &row : rows)
        require(lookup(s,root,row.path)==row.value,"account mismatch");
    size_t sum = 0;
    const auto start = std::chrono::steady_clock::now();
    const auto cpu = std::clock();
    for (unsigned i=0; i<reads; ++i) {
        const auto &r = rows[i * 353u % count];
        const auto v = lookup(s,root,r.path);
        require(v==r.value,"account lookup");
        sum += v[0] + 256u*v[1];
    }
    const auto elapsed = double(std::clock()-cpu) / CLOCKS_PER_SEC;
    const auto wall = std::chrono::duration<double>(std::chrono::steady_clock::now()-start).count();
    return {{"count",count},{"reads",reads},{"sum",sum},{"root",hex_data(root)},
            {"wall",wall},{"cpu",elapsed}};
}
}
int main() try {
    eth::Json result;
    result["proof"] = eth::hex_data(differential());
    result["1"] = run(1,300000);
    result["64"] = run(64,150000);
    result["4096"] = run(4096,75000);
    std::cout << result.dump() << '\n';
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
