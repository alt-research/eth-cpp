#include "node.hpp"
#include <charconv>
#include <chrono>
#include <iostream>
#include <string_view>
using namespace eth;
using Clock = std::chrono::steady_clock;

// Previous ETH response path. Encode the full block, remove its header and wrap the rest.
static bytes prior(const Block &block) {
    auto raw = block.encode();
    auto body = single_list(raw);
    take(body);
    return list(bytes{body});
}

int main(int argc, char **argv) try {
    require(argc == 4, "usage peer-bodies-bench GENESIS_JSON CHAIN_RLP PAIRS");
    const auto spec = Json::parse(read_file(argv[1]));
    auto fixture = read_file(argv[2]);
    View src{reinterpret_cast<const uint8_t *>(fixture.data()), fixture.size()};
    int pairs = 0;
    std::string_view arg = argv[3];
    const auto end = arg.data() + arg.size();
    const auto [p, ec] = std::from_chars(arg.data(), end, pairs);
    require(ec == std::errc{} && p == end && pairs >= 2 && pairs <= 100 && pairs % 2 == 0,
            "expected an even number of pairs from 2 to 100");
    Database db(":memory:");
    auto last = db.start(spec, false, true);
    std::vector<Block> blocks;
    std::vector<bytes> reference;
    // Only body and header lookups are measured. These rows are never used for execution.
    db.import_group([&] {
        while (!src.empty()) {
            auto packet = take(src);
            auto &block = blocks.emplace_back(Block::decode(packet.raw, db.chain));
            require(block.h.parent_hash == last.hash && block.h.number == last.number + 1,
                    "chain mismatch");
            require(block.encode() == packet.raw, "block RLP mismatch");
            auto body = packet.payload;
            take(body);
            reference.emplace_back(list(bytes{body}));
            db.save(block, {}, {});
            last = block.h;
        }
    });
    require(blocks.size() == 600, "wrong block count");
    std::vector<bytes> answers(blocks.size());
    auto measure = [&](bool after, bool with_db, int passes) {
        int64_t elapsed = 0;
        for (int i = 0; i < passes; ++i) {
            auto then = Clock::now();
            for (size_t j = 0; j < blocks.size(); ++j) {
                const auto &block = blocks[j];
                auto encode = [&](const Block &b) { return after ? b.encode_body() : prior(b); };
                if (with_db) {
                    require(db.body_available(block.h.hash), "missing body");
                    answers[j] = encode(db.block(block.h.hash));
                } else {
                    answers[j] = encode(block);
                }
            }
            elapsed +=
                std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - then).count();
            // Compare each result with the original fixture RLP outside the timer.
            require(answers == reference, "body RLP mismatch");
        }
        return elapsed;
    };
    Json result{{"blocks", blocks.size()}, {"head", hex_data(last.hash)}};
    for (bool db_reads : {false, true}) {
        const auto name = db_reads ? "with_read" : "encode_only";
        const auto passes = db_reads ? 20 : 80;
        measure(false, db_reads, 2);
        measure(true, db_reads, 2);
        result[name]["passes"] = passes;
        for (int i = 0; i < pairs; ++i) {
            Json row{{"first", i % 2 ? "after" : "before"}};
            for (bool later : {false, true}) {
                bool after = bool(i % 2) != later;
                row[after ? "after" : "before"] = measure(after, db_reads, passes);
            }
            result[name]["pairs"].push_back(row);
        }
    }
    std::cout << result.dump(2) << "\n";
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << "\n";
    return 1;
}
