// Synthetic stored-branch reattachment, no EVM execution or payload validation.
#include "node.hpp"
#include <algorithm>
#include <chrono>
#include <ctime>
#include <filesystem>
#include <iostream>
#include <string>
#include <sys/resource.h>

namespace {
using namespace eth;
constexpr size_t count = 128;
constexpr int rounds = 128;
sqlite3 *handle;

Block sibling(Hash parent, uint64_t side, size_t shared) {
    Block b{};
    b.h.number = 1;
    b.h.timestamp = 12;
    b.h.parent_hash = parent;
    b.h.extra_data = {uint8_t(side)};
    b.h.gas_limit = 30000000;
    for (size_t i = 0; i < count; ++i) {
        const uint64_t key = i + (i < shared ? 0 : side * count);
        b.txs.push_back(rlp::encode_tuple(key, bytes(96, 0x42)));
    }
    if (side)
        std::reverse(b.txs.begin(), b.txs.end());
    b.h.tx_root = ordered_root(b.txs);
    b.h.hash = digest(b.h.encode());
    return b;
}

void verify(Database &db, const Block &chosen, const Block &other) {
    require(db.tag("latest") == chosen.h.hash && db.canonical(1) == chosen.h.hash,
            "wrong canonical head");
    for (size_t i = 0; i < count; ++i) {
        std::optional<size_t> index;
        const auto id = transaction_id(chosen.txs[i]);
        require(db.transaction_block(id, &index) == chosen.h.hash && index == i,
                "wrong transaction owner or position");
        if (std::find(chosen.txs.begin(), chosen.txs.end(), other.txs[i]) == chosen.txs.end())
            require(db.transaction_block(transaction_id(other.txs[i])) == Hash{},
                    "detached transaction remained canonical");
    }
}

int counter(int op) {
    int value, high;
    require(sqlite3_db_status(handle, op, &value, &high, 1) == SQLITE_OK, "SQLite counters");
    return value;
}

long output() {
    rusage r{};
    require(getrusage(RUSAGE_SELF, &r) == 0, "getrusage");
    return r.ru_oublock * 512;
}
} // namespace

int main(int argc, char **argv) try {
    using namespace eth;
    require(argc == 3, "usage: probe NEW_DIRECTORY SHARED_COUNT");
    const auto shared = std::stoul(argv[2]);
    require(shared <= count && std::filesystem::create_directory(argv[1]), "invalid setup");
    const auto path = (std::filesystem::path(argv[1]) / "chain.sqlite").string();
    auto spec = Json::parse(R"({"config":{"chainId":31337,"londonBlock":0,"terminalTotalDifficulty":0},"nonce":"0x0","timestamp":"0x0","gasLimit":"0x1c9c380","baseFeePerGas":"0x3b9aca00","alloc":{}})");
    Block a, b;
    Json result;
    {
        auto capture = +[](sqlite3 *conn, char **, const sqlite3_api_routines *) {
            handle = conn;
            return SQLITE_OK;
        };
        const auto hook = reinterpret_cast<void (*)()>(capture);
        require(sqlite3_auto_extension(hook) == SQLITE_OK, "open hook");
        Database db(path, false, Database::Layout::Live);
        sqlite3_cancel_auto_extension(hook);
        require(handle != nullptr, "no SQLite handle");
        const auto genesis = db.start(spec);
        a = sibling(genesis.hash, 0, shared);
        b = sibling(genesis.hash, 1, shared);
        db.save(a, {}, {});
        db.save(b, {}, {});
        db.choose(a.h, {}, {});
        verify(db, a, b);
        db.choose(b.h, {}, {});
        verify(db, b, a);
        db.choose(a.h, {}, {});
        verify(db, a, b);
        counter(SQLITE_DBSTATUS_CACHE_WRITE);
        const auto changes = sqlite3_total_changes64(handle);
        const auto out = output();
        const auto cpu = std::clock();
        const auto start = std::chrono::steady_clock::now();
        for (int i = 0; i < rounds; ++i) {
            const auto &next = i % 2 ? a : b;
            const auto &prior = i % 2 ? b : a;
            auto rewind = db.choose(genesis, {}, {});
            require(rewind.previous == prior.h.hash && rewind.detached == prior.txs, "rewind");
            auto choice = db.choose(next.h, {}, {});
            require(choice.previous == genesis.hash && choice.detached.empty(), "reattach");
        }
        const auto elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now()-start);
        result = {{"wall", elapsed.count()}, {"cpu", double(std::clock() - cpu) / CLOCKS_PER_SEC},
                  {"pagesWritten", counter(SQLITE_DBSTATUS_CACHE_WRITE)}, {"outputBytes", output() - out},
                  {"logicalChanges", sqlite3_total_changes64(handle) - changes},
                  {"shared", shared}, {"transactions", count}, {"switches", rounds},
                  {"head", hex_data(a.h.hash)}};
        verify(db, a, b);
    }
    Database reopened(path, false, Database::Layout::Live);
    reopened.start(spec);
    verify(reopened, a, b);
    std::cout << result.dump() << '\n';
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
