// Measure attachment of an already stored branch. This does no EVM execution.
#include "node.hpp"
#include "../src/filters.hpp"
#include <charconv>
#include <filesystem>
#include <iostream>
#include <sys/resource.h>

namespace {
using namespace eth;

uint64_t peak_bytes() {
    rusage use{};
    require(getrusage(RUSAGE_SELF, &use) == 0, "getrusage failed");
#ifdef __APPLE__
    return use.ru_maxrss;
#else
    return uint64_t(use.ru_maxrss) * 1024;
#endif
}

// Set up empty synthetic Paris blocks in one write group. Only genesis is
// canonical. Closing the database discards the setup connection's caches.
std::vector<Hash> seed(const std::string &path, int64_t count) {
    Database db(path);
    std::vector<Hash> ids;
    ids.reserve(count + 1);
    db.import_group([&] {
        Block b{};
        b.h.gas_limit = 30'000'000;
        b.h.tx_root = b.h.receipt_root = b.h.state_root = EMPTY_MPT_HASH;
        for (int64_t i = 0; i <= count; ++i) {
            b.h.number = i;
            b.h.timestamp = 12 * i;
            b.h.parent_hash = i ? ids.back() : Hash{};
            b.h.hash = digest(b.h.encode());
            ids.push_back(b.h.hash);
            db.save(b, {}, {});
        }
    });
    return ids;
}
} // namespace

int main(int argc, char **argv) try {
    using namespace eth;
    require(argc == 3, "usage: forkchoice-bench NEW_DIRECTORY BLOCKS");
    int64_t n = 0;
    std::string_view arg = argv[2];
    const auto end = arg.data() + arg.size();
    auto parsed = std::from_chars(arg.data(), end, n);
    require(parsed.ptr == end && parsed.ec == std::errc{} && n >= 2 && n <= 1'000'000,
            "expected 2 to 1000000 blocks");
    std::filesystem::path directory = argv[1];
    require(std::filesystem::create_directory(directory), "expected a new directory");
    const auto path = (directory / "chain.sqlite").string();
    auto ids = seed(path, n);
    Database db(path);
    auto journal = std::make_shared<EventLog>();
    db.events = journal;
    const auto head = db.header(ids.back());
    auto before = peak_bytes();
    const auto start = std::chrono::steady_clock::now();
    db.choose(head, ids[n - 1], ids[n / 2]);
    auto elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
    auto after = peak_bytes();

    for (int64_t i = 0; i <= n; ++i)
        require(db.canonical(i) == ids[i], "incorrect canonical index");
    require(db.tag("latest") == ids.back() && db.tag("finalized") == ids[n / 2] &&
                db.tag("safe") == ids[n - 1],
            "incorrect forkchoice labels");
    require(journal->next == size_t(n) &&
                journal->rows.size() == std::min(size_t(n), EventLog::capacity),
            "incorrect event count");
    size_t pos = ids.size() - journal->rows.size();
    for (const auto &item : journal->rows)
        require(item.hash == ids[pos++] && item.kind == ChainEvent::Added, "incorrect event order");
    Json report = {{"peakBefore", before},
                   {"peakAfter", after},
                   {"seconds", elapsed},
                   {"hash", hex_data(ids.back())},
                   {"blocks", n},
                   {"headerSize", sizeof(Header)},
                   {"hashSize", sizeof(Hash)},
                   {"events", journal->rows.size()}};
    std::cout << report.dump() << '\n';
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
