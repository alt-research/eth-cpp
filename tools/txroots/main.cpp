// Compute fresh transaction list roots over pre-encoded EIP-2718 envelopes.
#include "block.hpp"
#include <chrono>
#include <iostream>

using namespace eth;
struct Input {
    Hash expected;
    std::vector<bytes> txs;
};

// Preparation follows tests/vectors.cpp. Decode outside every timed process.
void extract(const std::string &network) {
    Chain chain;
    if (network == "mainnet")
        chain = Chain::network(network);
    else {
        const auto spec = Json::parse(read_file(network));
        chain = Chain::from_config(spec.at("config"), false, u64(spec.at("difficulty")));
    }
    const std::string raw(std::istreambuf_iterator<char>{std::cin}, {});
    View data{reinterpret_cast<const uint8_t *>(raw.data()), raw.size()};
    while (!data.empty()) {
        auto row = take(data);
        auto block = Block::decode(row.raw, chain);
        require(block.encode() == row.raw, "RLP round trip");
        auto txs = Json::array();
        for (const auto &tx : block.txs)
            txs.push_back(hex_data(tx));
        std::cout << Json{{"number", block.h.number},
                          {"hash", hex_data(block.h.hash)},
                          {"parent", hex_data(block.h.parent_hash)},
                          {"root", hex_data(block.h.tx_root)},
                          {"txs", std::move(txs)}}
                         .dump()
                  << '\n';
    }
}

int main(int argc, char **argv) try {
    require(argc == 3, "expected warmup and timed pass counts");
    if (std::string_view(argv[1]) == "--extract") {
        extract(argv[2]);
        return 0;
    }
    const auto warmup = std::stoul(argv[1]);
    const auto passes = std::stoul(argv[2]);
    require(warmup && passes, "expected positive pass counts");
    std::vector<Input> blocks;
    const auto input = Json::parse(std::cin);
    for (const auto &row : input) {
        auto &block = blocks.emplace_back();
        block.expected = field<Hash>(row.at("root"));
        for (const auto &tx : row.at("txs")) {
            block.txs.push_back(data_of(tx));
            require(!block.txs.back().empty(), "empty transaction");
        }
    }
    require(!blocks.empty(), "empty corpus");
    auto run = [&](size_t count) {
        while (count--)
            for (const auto &b : blocks)
                require(ordered_root(b.txs) == b.expected, "transaction root mismatch");
    };
    run(warmup);
    const auto start = std::chrono::steady_clock::now();
    run(passes);
    const auto elapsed = std::chrono::steady_clock::now() - start;
    std::cout << std::chrono::duration_cast<std::chrono::nanoseconds>(elapsed).count() << '\n';
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
