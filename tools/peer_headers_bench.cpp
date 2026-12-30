#include "node.hpp"
#include <array>
#include <chrono>
#include <iostream>

namespace {
using namespace eth;
using Clock = std::chrono::steady_clock;
constexpr size_t soft_limit = 2 << 20;

// Verbatim from src/peers.cpp at dc2ac00c148de1120b3f950881db06d97eb03255.
bytes header_segment(Database &db, const Hash &start, uint64_t limit, uint64_t skip, bool reverse) {
    if (!limit || !db.has(start))
        return {};
    auto header = db.header(start);
    bool canonical = db.canonical(header.number) == start;
    // Geth requests 512 contiguous headers for the sync skeleton. For sparse
    // queries, cap the total side-branch parent lookups as in GetAncestor.
    unsigned side_budget = 100;
    bytes out;
    for (auto left = std::min<uint64_t>(limit, 1024); left; --left) {
        out += header.encode();
        auto n = header.number;
        if (left == 1 || out.size() >= soft_limit || skip >= uint64_t(reverse ? n : INT64_MAX - n))
            break;
        auto target = n + (reverse ? -int64_t(skip + 1) : int64_t(skip + 1));

        // A peer may ask for a retained fork by hash. There is no unique
        // forward child. In reverse, prove each link back to the common
        // ancestor before using the canonical height index for a jump.
        if (!canonical) {
            if (!reverse)
                break;
            do {
                if ((skip && !side_budget) || !db.has(header.parent_hash))
                    return out;
                auto parent = db.header(header.parent_hash);
                if (parent.number != header.number - 1)
                    return out;
                header = std::move(parent);
                if (skip) {
                    --side_budget;
                    canonical = db.canonical(header.number) == header.hash;
                }
            } while (!canonical && header.number > target);
            if (header.number == target)
                continue;
        }
        auto hash = db.canonical(target);
        if (hash == Hash{})
            break;
        header = db.header(hash);
    }
    return out;
}

struct Query {
    Hash start;
    uint64_t skip;
    bool reverse;
    bytes expected;
};

bytes run(Database &db, const Query &q, bool after, uint64_t count = 120) {
    if (after)
        return db.peer_headers(q.start, count, q.skip, q.reverse, soft_limit);
    return header_segment(db, q.start, count, q.skip, q.reverse);
}

void populate(Database &db, const Json &genesis, const std::vector<Block> &blocks) {
    auto prev = db.start(genesis, false, true);
    db.import_group([&] {
        for (const auto &block : blocks) {
            require(block.h.parent_hash == prev.hash && block.h.number == prev.number + 1,
                    "broken fixture ancestry");
            db.save(block, {}, {});
            prev = block.h;
        }
    });
    db.choose(prev, {}, {});
    require(db.tag("latest") == prev.hash, "wrong fixture tip");
    for (const auto &b : blocks)
        require(db.canonical(b.h.number) == b.h.hash, "wrong canonical index");
}

void boundaries(Database &before, Database &after, const std::vector<Block> &blocks,
                const std::vector<bytes> &raw) {
    auto verify = [&](const Query &q, uint64_t limit) {
        require(run(before, q, false, limit) == q.expected && run(after, q, true, limit) == q.expected,
                "header boundary mismatch");
    };
    verify({blocks[0].h.hash, 0, false, {}}, 0);
    verify({{}, 0, true, {}}, 120);
    verify({blocks[599].h.hash, 0, false, raw[599]}, 512);
    verify({blocks[599].h.hash, UINT64_MAX, true, raw[599]}, 512);
    const auto genesis = before.canonical(0);
    verify({blocks[0].h.hash, 0, true, raw[0] + before.header(genesis).encode()}, 512);
    bytes skeleton;
    for (int i = 599; i >= 88; --i)
        skeleton += raw[i];
    verify({blocks.back().h.hash, 0, true, skeleton}, 512);

    // A retained fork shares a height with the canonical head. A reverse
    // jump must traverse the side branch before using the canonical index.
    auto side = blocks.back();
    side.h.extra_data = bytes{1, 2, 3, 4};
    side.h.hash = digest(side.h.encode());
    require(side.h.hash != blocks.back().h.hash, "side header did not change");
    for (auto *db : {&before, &after})
        db->save(side, {}, {});
    verify({side.h.hash, 0, false, side.h.encode()}, 120);
    verify({side.h.hash, 1, true, side.h.encode() + raw[597] + raw[595]}, 3);
    for (auto *db : {&before, &after})
        db->choose(blocks[598].h, {}, {});
    verify({blocks[598].h.hash, 0, false, raw[598]}, 2);
    for (auto *db : {&before, &after})
        db->choose(blocks.back().h, {}, {});
    verify({blocks[598].h.hash, 0, false, raw[598] + raw[599]}, 2);
}
} // namespace

int main(int argc, char **argv) try {
    require(argc == 5, "usage genesis.json chain.rlp pairs passes");
    const int pairs = std::stoi(argv[3]);
    const int passes = std::stoi(argv[4]);
    require(pairs >= 0 && pairs <= 200 && pairs % 2 == 0 && passes > 0 && passes <= 100,
            "expected an even pair count and positive pass count");
    auto genesis = Json::parse(read_file(argv[1]));
    auto input = read_file(argv[2]);
    View source{reinterpret_cast<const uint8_t *>(input.data()), input.size()};
    std::vector<Block> blocks;
    std::vector<bytes> raw;
    {
        Database parser(":memory:");
        parser.start(genesis, false, true);
        while (!source.empty()) {
            auto packet = take(source);
            auto fields = packet.payload;
            raw.emplace_back(take(fields).raw);
            auto &b = blocks.emplace_back(Block::decode(packet.raw, parser.chain));
            require(b.h.encode() == raw.back() && b.encode() == packet.raw, "unexpected fixture RLP");
        }
    }
    require(blocks.size() == 600, "wrong block count");
    Database before(":memory:"), after(":memory:");
    for (auto *db : {&before, &after})
        populate(*db, genesis, blocks);
    boundaries(before, after, blocks, raw);
    Json result{{"head", hex_data(blocks.back().h.hash)}, {"pairs", pairs}, {"passes", passes}};
    for (bool sparse : {false, true}) {
        for (bool reverse : {false, true}) {
            const auto name = std::string(sparse ? "sparse_" : "") + (reverse ? "reverse" : "forward");
            std::array<Query, 5> queries;
            std::array<bytes, 5> actual;
            auto &report = result["workloads"][name];
            for (size_t i = 0; i < queries.size(); ++i) {
                auto &q = queries[i];
                q.skip = sparse ? 4 : 0;
                q.reverse = reverse;
                for (size_t k = 0; k < 120; ++k) {
                    const auto pos = sparse ? 5 * k + i : 120 * i + k;
                    const auto index = reverse ? 599 - pos : pos;
                    if (!k)
                        q.start = blocks[index].h.hash;
                    q.expected += raw[index];
                }
                report["batch_bytes"].push_back(q.expected.size());
            }
            auto pass = [&](bool updated) {
                auto &db = updated ? after : before;
                const auto t = Clock::now();
                for (size_t i = 0; i < queries.size(); ++i)
                    actual[i] = run(db, queries[i], updated);
                auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - t);
                for (size_t i = 0; i < queries.size(); ++i)
                    require(actual[i] == queries[i].expected, "header bytes differ from fixture");
                return elapsed.count();
            };
            pass(false);
            pass(true);
            for (int pair = 0; pair < pairs; ++pair) {
                std::array<int64_t, 2> ns{};
                for (int j = 0; j < 2; ++j) {
                    int mode = (pair + j) % 2;
                    for (int p = 0; p < passes; ++p)
                        ns[mode] += pass(mode != 0);
                }
                report["times_ns"].push_back(ns);
            }
        }
    }
    std::cout << result.dump() << "\n";
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << "\n";
    return 1;
}
