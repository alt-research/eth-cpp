#include "block.hpp"
#include <atomic>
#include <filesystem>
#include <iostream>
#include <mutex>
namespace eth {
namespace {
void check_case(const Json &test, const Chain &c, bool engine) {
    Store db;
    auto genesis = Header::from_json(test.at("genesisBlockHeader"), c);
    require(genesis.state_root == allocate(db, test.at("pre")), "genesis state root");
    if (test.contains("genesisRLP")) {
        auto buf = data_of(test.at("genesisRLP"));
        auto body = single_list(buf);
        require(take(body).raw == genesis.encode(), "genesis RLP");
    }
    auto last = genesis.hash;
    std::unordered_map<Hash, Header> heads{{last, genesis}};
    for (auto &entry : test.at(engine ? "engineNewPayloads" : "blocks")) {
        bool reject = entry.contains("expectException") || entry.contains("validationError") ||
                      entry.contains("errorCode");
        Block b;
        try {
            if (engine)
                b = Block::payload(entry.at("params"), c, unsigned(u64(entry.at("newPayloadVersion"))));
            else
                b = Block::decode(data_of(entry.at("rlp")), c);
            auto it = heads.find(b.h.parent_hash);
            require(it != heads.end(), "unknown parent");
            History history;
            for (auto ancestor = it; ancestor != heads.end() && history.hashes.size() < 256;) {
                history.hashes.emplace(ancestor->second.number, ancestor->first);
                ancestor = heads.find(ancestor->second.parent_hash);
            }
            execute(db, history, it->second, b, c, 1);
        } catch (const Invalid &) {
            if (reject)
                continue;
            throw;
        } catch (const Json::exception &) {
            if (engine && reject && entry.contains("errorCode"))
                continue;
            throw;
        }
        require(!reject, "accepted a block expected to fail");
        last = b.h.hash;
        heads.emplace(last, std::move(b.h));
    }
    require(last == field<Hash>(test.at("lastblockhash")), "last block hash mismatch");
}
} // namespace
int fixtures(const std::string &dir, unsigned jobs) {
    namespace fs = std::filesystem;
    std::vector<fs::path> paths;
    if (fs::is_regular_file(dir))
        paths.emplace_back(dir);
    else
        for (auto &entry : fs::recursive_directory_iterator(dir))
            if (entry.is_regular_file() && entry.path().extension() == ".json")
                paths.push_back(entry.path());
    std::sort(paths.begin(), paths.end());
    std::atomic<size_t> passed = 0, failed = 0, skipped = 0;
    std::mutex log;
    auto fail = [&](const std::string &name, const std::exception &e) {
        auto n = ++failed;
        if (n <= 30) {
            std::lock_guard lock(log);
            std::cerr << name << " " << e.what() << '\n';
        }
    };
    parallel_for(paths.size(), jobs, [&](size_t i) {
        try {
            auto file = Json::parse(read_file(paths[i].string()));
            for (auto &[name, test] : file.items()) {
                bool engine = test.contains("engineNewPayloads");
                if (!engine && !test.contains("blocks")) {
                    ++skipped;
                    continue;
                }
                try {
                    Chain c;
                    try {
                        c = Chain::fixture(test);
                    } catch (const Missing &) {
                        ++skipped;
                        continue;
                    }
                    check_case(test, c, engine);
                    ++passed;
                } catch (const std::exception &e) {
                    fail(name, e);
                }
            }
        } catch (const std::exception &e) {
            fail(paths[i].string(), e);
        }
    });
    std::cout << passed << " passed, " << failed << " failed, " << skipped << " skipped in "
              << paths.size() << " files\n";
    return failed || !passed;
}
} // namespace eth
