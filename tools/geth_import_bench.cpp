// Standalone helper for geth_import_bench.py. No listeners or peers.
#include "node.hpp"
#include <chrono>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iostream>

namespace {
using namespace eth;
using Clock = std::chrono::steady_clock;

struct Timer {
    double wall = 0, cpu = 0;
    template <class F> void run(F operation) {
        const auto begin = Clock::now();
        const auto start = std::clock();
        operation();
        cpu += double(std::clock() - start) / CLOCKS_PER_SEC;
        wall += std::chrono::duration<double>(Clock::now() - begin).count();
    }
    Json result() const { return {{"wall", wall}, {"cpu", cpu}}; }
};
} // namespace

int main(int argc, char **argv) try {
    using namespace eth;
    require(argc == 5 || argc == 6, "expected genesis, payloads, fresh directory, workers and optional page size");
    const auto spec = Json::parse(std::ifstream(argv[1]));
    const auto messages = Json::parse(std::ifstream(argv[2]));
    require(messages.is_array() && messages.size() > 1, "missing payloads");
    const auto workers = std::stoul(argv[4]);
    const std::filesystem::path dir(argv[3]);
    require(workers > 0 && workers <= 64 && std::filesystem::create_directory(dir),
            "expected 1..64 workers and a new database directory");
    const auto file = (dir / "chain.sqlite").string();
    if (argc == 6) {
        // Materialize the empty database before the node switches to WAL.
        const std::string page(argv[5]);
        require(page == "1024" || page == "2048" || page == "4096" || page == "8192",
                "invalid SQLite page size");
        sqlite3 *raw = nullptr;
        auto rc = sqlite3_open(file.c_str(), &raw);
        std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db(raw, sqlite3_close);
        require(rc == SQLITE_OK, "cannot initialize benchmark database");
        auto sql = "PRAGMA page_size=" + page + "; VACUUM;";
        require(sqlite3_exec(db.get(), sql.c_str(), nullptr, nullptr, nullptr) == SQLITE_OK,
                "cannot set benchmark page size");
    }
    auto open = [&] { return std::make_unique<Node>(file, spec, workers); };
    auto node = open();
    Timer submit, choose, close, total;
    total.run([&] {
        // Entry zero describes the genesis already installed by Node.
        for (size_t i = 1; i < messages.size(); ++i) {
            const auto &msg = messages.at(i);
            const auto method = str(msg.at("method"));
            require(!method.empty(), "missing Engine method");
            const auto &params = msg.at("params");
            const auto &hash = params.at(0).at("blockHash");
            submit.run([&] {
                auto result = node->request(method, params);
                require(result.at("status") == "VALID" && result.at("latestValidHash") == hash,
                        "newPayload failed");
            });
            auto version = method.back() - '0';
            auto fcu =
                "engine_forkchoiceUpdatedV" + std::to_string(version >= 4 ? version - 1 : version);
            auto state =
                Json{{"headBlockHash", hash}, {"safeBlockHash", hash}, {"finalizedBlockHash", hash}};
            choose.run([&] {
                auto result = node->request(fcu, Json::array({state, nullptr})).at("payloadStatus");
                require(result.at("status") == "VALID" && result.at("latestValidHash") == hash,
                        "forkchoice failed");
            });
        }
        close.run([&] { node.reset(); });
    });

    node = open();
    auto tip = node->request("eth_getBlockByNumber", Json::array({"latest", false})).at("hash");
    size_t txs = 0;
    for (size_t i = 1; i < messages.size(); ++i) {
        const auto &expected = messages.at(i).at("params").at(0);
        const auto height = qty(i);
        auto block = node->request("eth_getBlockByNumber", Json::array({height, false}));
        auto receipts = node->request("eth_getBlockReceipts", Json::array({height}));
        require(block.at("hash") == expected.at("blockHash") &&
                    block.at("stateRoot") == expected.at("stateRoot") &&
                    block.at("receiptsRoot") == expected.at("receiptsRoot") && receipts.is_array() &&
                    receipts.size() == expected.at("transactions").size(),
                "stored block or receipts mismatch");
        require(node->request("eth_getBalance", Json::array({hex_data(Address{}), height})).is_string(),
                "historical state unavailable");
        txs += receipts.size();
    }
    Json report = {
        {"blocks", messages.size() - 1}, {"transactions", txs},       {"head", tip},
        {"submit", submit.result()},     {"choose", choose.result()}, {"close", close.result()},
        {"total", total.result()}};
    std::cout << report.dump() << '\n';
} catch (const std::exception &error) {
    std::cerr << error.what() << '\n';
    return 1;
}
