// Standalone driver for the generated translation unit in peer_rows_bench.py.
// The mode and reset hook never enter an ordinary client binary.
#include "node.hpp"
#include <array>
#include <chrono>
#include <iostream>
#include <algorithm>
namespace eth {
extern int bench_mode;
}
using namespace eth;
using Clock = std::chrono::steady_clock;
constexpr size_t soft_limit = 2 << 20;
int main(int argc, char **argv) try {
    require(argc == 5, "usage genesis.json chain.rlp pairs passes");
    int pairs = std::stoi(argv[3]), passes = std::stoi(argv[4]);
    require(pairs > 0 && pairs % 6 == 0 && passes > 0, "use positive pairs multiple of 6 and passes");
    auto genesis = Json::parse(read_file(argv[1]));
    auto input = read_file(argv[2]);
    View source{reinterpret_cast<const uint8_t *>(input.data()), input.size()};
    Database db(":memory:");
    auto prev = db.start(genesis, false, true);
    std::vector<Hash> hashes;
    std::vector<bytes> headers, bodies;
    db.import_group([&] {
        while (!source.empty()) {
            auto pkt = take(source);
            auto fields = pkt.payload;
            headers.emplace_back(take(fields).raw);
            bodies.emplace_back(list(bytes{fields}));
            auto b = Block::decode(pkt.raw, db.chain);
            require(b.h.encode() == headers.back() && b.encode_body() == bodies.back() &&
                        b.encode() == pkt.raw && b.h.parent_hash == prev.hash &&
                        b.h.number == prev.number + 1,
                    "wrong chain RLP");
            db.save(b, {}, {});
            prev = b.h;
            hashes.push_back(prev.hash);
        }
    });
    require(hashes.size() == 600, "fixture length");
    db.choose(prev, {}, {});
    for (int n = 0; n < 600; ++n)
        require(db.canonical(n + 1) == hashes[n], "wrong canonical index");
    Json result{{"head", hex_data(prev.hash)}, {"pairs", pairs}, {"passes", passes}};
    // Clear decoded headers, hash hints and encoded bodies outside the timer.
    // SQLite remains warm even in the empty application cache cases.
    auto clear = [&] {
        bench_mode = -1;
        db.peer_headers({}, 0, 0, false, 0);
    };
    for (auto kind : {"headers", "reverse", "sparse", "tiny_headers", "bodies", "bodies_with_headers",
                      "floor_bodies"}) {
        std::string name(kind);
        bool body = name.find("bodies") != std::string::npos;
        bool reverse = name == "reverse", sparse = name == "sparse";
        bool preheat = name == "bodies_with_headers";
        int width = name == "tiny_headers" ? 1 : 5;
        db.block_floor = name == "floor_bodies" ? 1 : 0;
        std::array<bytes, 5> expected, actual;
        std::array<Hash, 5> starts;
        std::array<std::array<Hash, 120>, 5> ids;
        for (int i = 0; i < width; ++i)
            for (int j = 0; j < 120; ++j) {
                int k = sparse ? j * 5 + i : i * 120 + j;
                int at = reverse ? 599 - k : k;
                if (j == 0)
                    starts[i] = hashes[at];
                ids[i][j] = hashes[at];
                expected[i] += body ? bodies[at] : headers[at];
            }
        for (bool cold : {false, true}) {
            auto &report = result["results"][name + (cold ? "_cold" : "_warm")];
            report["n"] = 120 * width;
            auto measure = [&](int mode) {
                int64_t elapsed = 0;
                clear();
                for (int pass = -1; pass < passes; ++pass) {
                    if (cold)
                        clear();
                    if (preheat && (cold || pass == -1))
                        for (int i = 0; i < width; ++i)
                            for (auto &id : ids[i])
                                (void)db.header(id);
                    bench_mode = mode;
                    auto t = Clock::now();
                    for (int i = 0; i < width; ++i) {
                        if (body) {
                            bytes out;
                            for (auto &id : ids[i]) {
                                auto item = db.peer_body(id, true);
                                if (item.empty())
                                    break;
                                out += item;
                            }
                            actual[i] = std::move(out);
                        } else
                            actual[i] =
                                db.peer_headers(starts[i], 120, sparse ? 4 : 0, reverse, soft_limit);
                    }
                    auto end = Clock::now();
                    if (pass >= 0)
                        elapsed +=
                            std::chrono::duration_cast<std::chrono::nanoseconds>(end - t).count();
                    for (int i = 0; i < width; ++i)
                        require(actual[i] == expected[i], "wrong RLP reply");
                }
                return elapsed;
            };
            // Run every permutation of the three modes. Header requests
            // skip the body-only intermediate variant.
            constexpr int order[6][3] = {{0, 1, 2}, {2, 1, 0}, {1, 2, 0},
                                         {0, 2, 1}, {1, 0, 2}, {2, 0, 1}};
            for (int pair = 0; pair < pairs; ++pair) {
                std::array<int64_t, 3> ns{};
                for (int mode : order[pair % 6]) {
                    if (mode == 1 && !body)
                        continue;
                    ns[mode] = measure(mode);
                }
                report["times"].push_back(ns);
            }
        }
    }
    std::cout << result.dump() << "\n";
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << "\n";
    return 1;
}
