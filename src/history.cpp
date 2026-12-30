#include "history.hpp"
#include "import_cache.hpp"
#include "node.hpp"
#include "pow.hpp"
#include <charconv>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>

namespace eth {
namespace {
constexpr auto genesis_hash =
    0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3_bytes32;
constexpr int64_t paris = 15'537'394;
const auto terminal = intx::from_string<uint256>("58750000000000000000000");

// Historical consensus comes from the network, not switches in the archive.
void validate_config(const Json &cfg) {
    for (auto [name, height] :
         std::initializer_list<std::pair<const char *, uint64_t>>{{"chainId", 1},
                                                                  {"homesteadBlock", 1150000},
                                                                  {"daoForkBlock", 1920000},
                                                                  {"eip150Block", 2463000},
                                                                  {"eip155Block", 2675000},
                                                                  {"eip158Block", 2675000},
                                                                  {"byzantiumBlock", 4370000},
                                                                  {"constantinopleBlock", 7280000},
                                                                  {"petersburgBlock", 7280000},
                                                                  {"istanbulBlock", 9069000},
                                                                  {"muirGlacierBlock", 9200000},
                                                                  {"berlinBlock", 12244000},
                                                                  {"londonBlock", 12965000},
                                                                  {"arrowGlacierBlock", 13773000},
                                                                  {"grayGlacierBlock", 15050000},
                                                                  {"shanghaiTime", 1681338455},
                                                                  {"cancunTime", 1710338135},
                                                                  {"pragueTime", 1746612311},
                                                                  {"osakaTime", 1764798551},
                                                                  {"bpo1Time", 1765290071},
                                                                  {"bpo2Time", 1767747671}}) {
        if (!cfg.contains(name) || u64(cfg.at(name)) != height)
            throw Invalid(std::string("wrong mainnet fork parameter ") + name);
    }
    require(cfg.value("daoForkSupport", false) &&
                quantity(cfg.at("terminalTotalDifficulty")) == terminal &&
                !cfg.contains("mergeNetsplitBlock") && !cfg.contains("bogotaTime") &&
                !cfg.contains("testPreSlotHeaders"),
            "invalid mainnet history schedule");
    // Check all effective blob parameters with the live rules too.
    auto live = cfg;
    live.erase("terminalTotalDifficulty");
    live.erase("londonBlock");
    auto rules = Chain::from_config(live);
    require(rules.contracts == RequestContracts{}, "wrong mainnet request contracts");
    require(rules.amsterdam == Chain::network("mainnet").amsterdam, "wrong Amsterdam time");
}

Header open_history(Database &db, const Json &spec) {
    db.start(spec, false, true, Hash{genesis_hash});
    db.chain.schedule.emplace_back(paris, Revision::PARIS);
    auto head = db.header(db.tag("latest"));
    require(db.canonical(head.number) == head.hash, "noncanonical history head");
    return head;
}

// Read one canonical RLP list with bounded lookahead and memory.
bool read_block(std::istream &in, bytes &raw) {
    int prefix = in.get();
    if (prefix == EOF && in.eof() && !in.bad())
        return false;
    require(prefix >= 0xf8 && prefix <= 0xfb, "expected block RLP list");
    raw.assign(1, uint8_t(prefix));
    size_t length = 0;
    for (int i = 0; i < prefix - 0xf7; ++i) {
        int b = in.get();
        require(b != EOF && (i || b), "invalid block length");
        raw.push_back(uint8_t(b));
        length = (length << 8) | size_t(b);
    }
    require(length >= 56 && length <= 32 * 1024 * 1024, "invalid block size");
    const size_t start = raw.size();
    raw.resize(start + length);
    require(bool(in.read(reinterpret_cast<char *>(raw.data() + start), length)), "truncated block");
    return true;
}

void validate_uncles(Database &db, const Block &b) {
    for (const auto &u : b.uncles) {
        require(u.number > 0, "genesis ommer");
        auto cursor = b.h.parent_hash;
        for (auto n = b.h.number - 1; n >= u.number; --n) {
            require(cursor != u.hash, "ancestor as ommer");
            const auto h = db.header(cursor);
            if (h.ommers_hash != EmptyListHash)
                for (auto &seen : db.block(cursor).uncles)
                    require(seen.hash != u.hash, "already included ommer");
            cursor = h.parent_hash;
        }
        require(cursor == u.parent_hash, "invalid ommer ancestry");
        validate_header(u, db.header(cursor), db.chain);
    }
}
} // namespace

uint256 Database::historical_difficulty(const Header &h) {
    if (!h.number)
        return uint64_t(h.difficulty);
    auto raw = get("td" + hex_data(h.hash));
    if (!raw || raw->size() != 32)
        throw Missing("missing historical difficulty");
    return intx::be::unsafe::load<uint256>(raw->data());
}
void Database::record_difficulty(const Header &h, uint256 total) {
    uint8_t raw[32];
    intx::be::unsafe::store(raw, total);
    put("td" + hex_data(h.hash), View{raw, 32});
}

namespace {
Header checked_archive(Database &db, const Json &spec) {
    require(db.tag("config") != Hash{}, "uninitialized mainnet archive");
    const auto head = open_history(db, spec);
    require(!db.state_floor && !db.block_floor && !db.receipt_floor,
            "mainnet archive requires unpruned history");
    const auto total = db.historical_difficulty(head);
    require((total >= terminal) == (head.number >= paris - 1), "invalid archive total difficulty");
    if (head.number) {
        const auto parent = db.header(head.parent_hash);
        require(parent.number == head.number - 1 && db.canonical(parent.number) == parent.hash &&
                    total >= uint64_t(head.difficulty) &&
                    total - uint64_t(head.difficulty) == db.historical_difficulty(parent),
                "disconnected archive head");
    }
    auto state = db.state();
    state.get(db.header(Hash{genesis_hash}).state_root);
    state.get(head.state_root);
    return head;
}
} // namespace

Node::Node(const Json &spec, const std::string &archive_db, unsigned workers)
    : db(archive_db, true), jobs(workers) {
    validate_config(spec.at("config"));
    checked_archive(db, spec);
    db.historical_archive = true;
}

Header open_mainnet_sync(Database &db, const Json &spec) {
    validate_config(spec.at("config"));
    // A damaged archive missing its configuration must never be reinitialized.
    if (db.tag("latest") != Hash{} || db.tag("config") != Hash{})
        return checked_archive(db, spec);
    return open_history(db, spec);
}

int import_history(int argc, char **argv) {
    std::string genesis, dir, path;
    unsigned jobs = 1;
    std::optional<unsigned> commit_interval;
    bool status = false;
    for (int i = 2; i < argc; ++i) {
        std::string_view opt = argv[i];
        if (opt == "--status") {
            require(!status, "duplicate --status");
            status = true;
            continue;
        }
        require(++i < argc, "missing history option value");
        if (opt == "--genesis")
            genesis = argv[i];
        else if (opt == "--data")
            dir = argv[i];
        else if (opt == "--chain")
            path = argv[i];
        else if (opt == "--jobs" || opt == "--commit-interval") {
            std::string_view v = argv[i];
            const auto end = v.data() + v.size();
            unsigned n{};
            auto [ptr, ec] = std::from_chars(v.data(), end, n);
            const bool valid = ec == std::errc{} && ptr == end && n > 0;
            if (opt == "--jobs") {
                require(valid && n <= 64, "invalid jobs");
                jobs = n;
            } else {
                require(!commit_interval, "duplicate --commit-interval");
                require(valid && n <= 512, "commit interval must be 1..512");
                commit_interval = n;
            }
        } else
            throw Invalid("unknown history option");
    }
    require(!status || !commit_interval, "--commit-interval requires --chain");
    require(!genesis.empty() && !dir.empty() && (status == path.empty()),
            "usage: eth-cpp history --genesis FILE --data DIR "
            "(--status | --chain FILE [--jobs N] [--commit-interval N])");
    auto spec = Json::parse(read_file(genesis));
    validate_config(spec.at("config"));
    if (status) {
        Database db(dir + "/chain.sqlite", true);
        const auto head = checked_archive(db, spec);
        std::cout << Json{{"number", head.number},
                          {"hash", hex_data(head.hash)},
                          {"stateRoot", hex_data(head.state_root)},
                          {"totalDifficulty", qty(db.historical_difficulty(head))}}
                         .dump()
                  << '\n';
        return 0;
    }
    std::ifstream in(path, std::ios::binary);
    require(in.good(), "cannot open history file");
    std::filesystem::create_directories(dir);
    Database db(dir + "/chain.sqlite", false, Database::Layout::History);
    auto head = open_history(db, spec);
    const bool overlap = jobs > 1 && std::filesystem::is_regular_file(path);
    return import_mainnet_blocks(
        db, head, [&](bytes &raw) { return read_block(in, raw); }, jobs, commit_interval.value_or(128),
        overlap);
}

int import_mainnet_blocks(Database &db, Header head, const std::function<bool(bytes &)> &read_next,
                          unsigned jobs, size_t group_limit, bool overlap) {
    db.historical_archive = true;
    auto total = db.historical_difficulty(head);
    size_t imported = 0, existing = 0, uncles = 0, txs = 0;
    bytes raw;
    std::optional<Hash> previous;
    bool done = false;
    // The first read alone can consult the stored prefix. Subsequent reads
    // only consume the stream, using the preceding group's final header.
    const auto &chain = db.chain;
    auto read_group = [&](Header parent, bool prefix, unsigned seal_jobs) {
        std::vector<Block> group;
        group.reserve(group_limit);
        const auto boundary = parent.number;
        size_t batch_size = 0;
        while (group.size() < group_limit && batch_size < 32 * 1024 * 1024) {
            if (!read_next(raw)) {
                done = true;
                break;
            }
            auto block = Block::decode(raw, chain);
            const auto &h = block.h;
            require(!previous || *previous == h.parent_hash, "noncontiguous archive");
            previous = h.hash;
            if (h.number <= boundary) {
                require(prefix && group.empty(), "archive moved behind the import cursor");
                require(db.canonical(h.number) == h.hash && db.block(h.hash).encode() == raw,
                        "archive disagrees with stored chain");
                ++existing;
                continue;
            }
            validate_header(h, parent, chain);
            require((total >= terminal) == (h.rev >= Revision::PARIS), "mainnet merge threshold");
            total += uint64_t(h.difficulty);
            require((total >= terminal) == (h.number >= paris - 1), "wrong terminal block");
            parent = h;
            batch_size += raw.size();
            group.push_back(std::move(block));
        }
        parallel_for(group.size(), seal_jobs, [&](size_t i) {
            const auto &b = group[i];
            if (b.h.rev < Revision::PARIS)
                validate_pow_seals(b);
        });
        return group;
    };
    auto group = read_group(head, true, jobs);
    while (!group.empty()) {
        // Overlap at most one batch of PoW checks with the current batch's
        // execution and durable write. Only the caller accesses SQLite. The
        // reader owns read_next/raw/previous/total/done until get() joins it.
        std::future<std::vector<Block>> next;
        auto exec_jobs = jobs;
        if (overlap && !done && group.back().h.rev < Revision::PARIS) {
            auto seal_jobs = jobs / 2;
            exec_jobs -= seal_jobs;
            next = std::async(std::launch::async, read_group, group.back().h, false, seal_jobs);
        }
        db.import_group([&] {
            ImportCache verified;
            auto running = db.historical_difficulty(head);
            for (auto &b : group) {
                try {
                    validate_uncles(db, b);
                    auto history = db.history(head);
                    auto state = db.state();
                    verified.attach(state);
                    auto result = execute(state, history, head, b, chain, exec_jobs);
                    db.save(b, result, state);
                    if (&b != &group.back())
                        verified.remember(state);
                    running += uint64_t(b.h.difficulty);
                    db.record_difficulty(b.h, running);
                    ++imported;
                    uncles += b.uncles.size();
                    txs += b.txs.size();
                    head = b.h;
                } catch (const Invalid &e) {
                    throw Invalid("block " + std::to_string(b.h.number) + ": " + e.what());
                }
            }
            db.choose(head, {}, {});
        });
        if (next.valid())
            group = next.get();
        else if (!done)
            group = read_group(head, false, jobs);
        else
            break;
    }
    require(imported || existing, "empty history");
    std::cout << Json{{"number", head.number},
                      {"hash", hex_data(head.hash)},
                      {"stateRoot", hex_data(head.state_root)},
                      {"totalDifficulty", qty(total)},
                      {"imported", imported},
                      {"alreadyPresent", existing},
                      {"ommers", uncles},
                      {"transactions", txs}}
                     .dump()
              << '\n';
    return 0;
}
} // namespace eth
