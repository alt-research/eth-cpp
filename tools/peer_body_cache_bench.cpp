#include "node.hpp"
#include <algorithm>
#include <chrono>
#include <iostream>
using namespace eth;
using Clock = std::chrono::steady_clock;
namespace eth {
extern int cache_mode;
}
int main(int argc, char **argv) try {
    require(argc == 4, "usage genesis.json chain.rlp trials");
    const int trials = std::stoi(argv[3]);
    require(trials >= 6 && trials <= 600 && trials % 6 == 0, "use a multiple of six trials");
    auto spec = Json::parse(read_file(argv[1]));
    auto raw = read_file(argv[2]);
    View src{reinterpret_cast<const uint8_t *>(raw.data()), raw.size()};
    Database db(":memory:");
    auto prev = db.start(spec, false, true);
    std::vector<bytes> reference;
    std::vector<Hash> hashes;
    std::vector<size_t> all;
    std::array<std::vector<size_t>, 128> buckets;
    db.import_group([&] {
        while (!src.empty()) {
            auto packet = take(src);
            auto block = Block::decode(packet.raw, db.chain);
            require(block.h.parent_hash == prev.hash && block.h.number == prev.number + 1 &&
                        block.encode() == packet.raw,
                    "bad canonical block");
            auto body = packet.payload;
            take(body);
            reference.emplace_back(list(bytes{body}));
            const auto n = hashes.size();
            hashes.push_back(block.h.hash);
            all.push_back(n);
            if (packet.raw.size() + reference.back().size() <= 8192)
                buckets[std::hash<Hash>{}(block.h.hash) % 128].push_back(n);
            db.save(block, {}, {});
            prev = block.h;
        }
    });
    require(all.size() == 600, "bad fixture");
    auto worst = *std::max_element(buckets.begin(), buckets.end(),
                                   [](const auto &a, const auto &b) { return a.size() < b.size(); });
    require(worst.size() > 8, "no overfull bucket");
    // Make nine distinct fixture-derived keys with the same home slot.
    // The first block is small enough for the normal cache admission rule.
    std::array<std::vector<uint64_t>, 1024> homes;
    std::vector<size_t> collision;
    View saved{reinterpret_cast<const uint8_t *>(raw.data()), raw.size()};
    auto synthetic = Block::decode(take(saved).raw, db.chain);
    auto populate = [&](uint64_t n) {
        synthetic.h.extra_data = rlp::encode(n);
        synthetic.h.hash = digest(synthetic.h.encode());
    };
    for (uint64_t i = 1; i <= 8 * homes.size() + 1; ++i) {
        populate(i);
        auto &bucket = homes[std::hash<Hash>{}(synthetic.h.hash) % homes.size()];
        bucket.push_back(i);
        if (bucket.size() == 9) {
            for (auto n : bucket) {
                populate(n);
                auto response = synthetic.encode_body();
                require(synthetic.encode().size() + response.size() <= 8192, "bad stress choice");
                collision.push_back(hashes.size());
                hashes.push_back(synthetic.h.hash);
                reference.push_back(response);
                db.save(synthetic, {}, {});
            }
            break;
        }
    }
    require(collision.size() == 9, "missing home stress");
    std::vector<bytes> responses(hashes.size());
    Json result{{"head", hex_data(prev.hash)}, {"worst", worst}};
    // The scratch database.cpp implements all three policies and this
    // reset hook. The production database never sees the mode selector.
    auto clear = [&] {
        cache_mode = -1;
        db.peer_body({});
    };
    for (const std::string name : {"warm", "cold", "overfull", "same_home"}) {
        const bool cold = name == "cold";
        const auto &seq = name == "overfull" ? worst : (name == "same_home" ? collision : all);
        auto passes = seq.size() < 20 ? 600 : 10;
        auto measure = [&](int mode) {
            long long ns = 0;
            clear();
            for (int i = -1; i < passes; i++) {
                if (cold)
                    clear();
                cache_mode = mode;
                auto t = Clock::now();
                for (auto n : seq) {
                    require(db.body_available(hashes[n]), "unavailable");
                    responses[n] = db.peer_body(hashes[n]);
                }
                auto end = Clock::now();
                if (i >= 0)
                    ns += std::chrono::duration_cast<std::chrono::nanoseconds>(end - t).count();
                for (auto n : seq)
                    require(responses[n] == reference[n], "bad body");
            }
            return ns;
        };
        auto &rows = result[name];
        rows["passes"] = passes;
        rows["n"] = seq.size();
        for (int i = 0; i < trials; i++) {
            int64_t elapsed[3];
            // Each variant takes each position twice every six trials.
            constexpr int order[6][3] = {{0, 1, 2}, {2, 1, 0}, {1, 2, 0},
                                         {0, 2, 1}, {2, 0, 1}, {1, 0, 2}};
            for (auto mode : order[i % 6])
                elapsed[mode] = measure(mode);
            rows["times"].push_back({elapsed[0], elapsed[1], elapsed[2]});
        }
    }
    std::cout << result.dump() << "\n";
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << "\n";
    return 1;
}
