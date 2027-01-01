// Compare post-transaction account extraction strategies on the same in-memory parent.
#include "world.hpp"
#include <chrono>
#include <ctime>
#include <iostream>
#include <sys/resource.h>

namespace {
using namespace eth;
Address address(size_t i) {
    Address a{};
    a.bytes[18] = uint8_t(i >> 8);
    a.bytes[19] = uint8_t(i);
    return a;
}
StateDiff changes(size_t width, bool seed) {
    StateDiff diff;
    for (size_t i = 0; i < width; ++i) {
        const auto a = address(i);
        diff.modified_accounts.push_back({a, seed ? 0u : 1u, 7, {}, {}});
        Bytes32 key{}, value{};
        value.bytes[29] = seed ? 1 : 2;
        value.bytes[30] = a.bytes[18];
        value.bytes[31] = a.bytes[19];
        diff.modified_accounts.back().modified_storage.emplace_back(key, value);
    }
    return diff;
}
} // namespace
int main() {
    using namespace eth;
    using Clock = std::chrono::steady_clock;
    Store base;
    World initial(base, EMPTY_MPT_HASH);
    initial.apply(changes(512, true));
    const auto root = initial.commit();
    for (const size_t width : {1, 16, 128}) {
        const auto edits = changes(width, false);
        const size_t rounds = width == 1 ? 2048 : width == 16 ? 512 : 128;
        std::vector<Record> expected;
        {
            Store full;
            full.base = &base;
            World after(full, root);
            after.apply(edits);
            auto final = after.commit();
            for (size_t i = 0; i < width; ++i)
                expected.push_back(read_account(full, final, address(i)).value());
        }
        for (int trial = -1; trial < 12; ++trial) {
            Json row = {{"dirtyAccounts", width}, {"rounds", rounds}, {"pair", trial}};
            for (int order = 0; order < 2; ++order) {
                const bool single = (trial % 2 != 0) != bool(order);
                const auto start = Clock::now();
                const auto cpu = std::clock();
                for (size_t i = 0; i < rounds; ++i) {
                    const size_t index = i % width;
                    const auto addr = address(index);
                    Store work;
                    work.base = &base;
                    World state(work, root);
                    state.apply(edits);
                    auto actual = single ? state.account_record(addr) :
                                           read_account(work, state.commit(), addr);
                    const auto &v = expected[index];
                    require(actual && actual->info.balance == v.info.balance &&
                                actual->info.nonce == v.info.nonce &&
                                actual->info.code_hash == v.info.code_hash && actual->storage == v.storage,
                            "different record");
                    if (single)
                        require(work.writes.empty(), "published candidate objects");
                }
                const auto elapsed = std::chrono::duration<double>(Clock::now() - start).count();
                const double used = double(std::clock() - cpu) / CLOCKS_PER_SEC;
                row[single ? "selected" : "full"] = {{"elapsed", elapsed}, {"cpu", used}};
            }
            rusage usage{};
            require(getrusage(RUSAGE_SELF, &usage) == 0, "getrusage failed");
            row["peakKiB"] = usage.ru_maxrss;
            std::cout << row.dump() << std::endl;
        }
    }
}
