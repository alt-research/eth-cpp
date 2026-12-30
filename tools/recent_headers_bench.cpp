// Timed reads from a synthetic chain. No transaction execution or RPC transport.
#include "node.hpp"
#include <iostream>
using namespace eth;
int main() try {
    Database db(":memory:");
    std::vector<Hash> ids;
    db.import_group([&] {
        Block b{};
        b.h.gas_limit = 30'000'000;
        b.h.tx_root = b.h.receipt_root = b.h.state_root = EMPTY_MPT_HASH;
        for (int64_t i = 0; i <= 2048; ++i) {
            b.h.number = i;
            b.h.timestamp = 12 * i;
            b.h.parent_hash = i ? ids.back() : Hash{};
            b.h.hash = digest(b.h.encode());
            ids.push_back(b.h.hash);
            db.save(b, {}, {});
        }
    });
    Json out;
    auto measure = [&](const char *name, auto run) {
        run();
        const auto begin = std::chrono::steady_clock::now();
        run();
        out[name] = std::chrono::duration<double>(std::chrono::steady_clock::now() - begin).count();
    };
    for (int depth : {7, 63, 255}) {
        measure(("lookback" + std::to_string(depth)).c_str(), [&] {
            for (size_t i = 512; i < ids.size(); ++i) {
                auto h = db.header(ids[i]);
                auto path = db.history(h);
                require(path.get_block_hash(i - depth) == ids[i - depth], "ancestor mismatch");
                path.check();
            }
        });
    }
    measure("sequential", [&] {
        for (int i = 0; i < 8; ++i)
            for (auto &hash : ids)
                require(db.header(hash).hash == hash, "header mismatch");
    });
    measure("recent", [&] {
        for (int i = 0; i < 256; ++i)
            for (size_t n = 1793; n <= 2048; ++n)
                require(db.header(ids[n]).number == int64_t(n), "height mismatch");
    });
    out["head"] = hex_data(ids.back());
    std::cout << out.dump() << '\n';
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
