#include "history.hpp"
#include "import_cache.hpp"
#include "node.hpp"
#include "pow.hpp"
#include "state_walk.hpp"
#include <charconv>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <openssl/evp.h>

namespace eth {
namespace {
constexpr auto genesis_hash =
    0xd4e56740f876aef8c010b86a40d5f56745a118d0906a34e69aec8c0db1cb8fa3_bytes32;
constexpr int64_t paris = 15'537'394;
const auto terminal = intx::from_string<uint256>("58750000000000000000000");

// Historical consensus comes from the network, not switches in the archive.
void validate_config(Json cfg) {
    Chain::normalize_bogota_time(cfg);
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
    // A partial fixture schedule would carry the previous fork's parameters
    // forward. Require every mainnet change before checking its values.
    require(cfg.contains("blobSchedule") && cfg.at("blobSchedule").is_object(),
            "missing mainnet blob schedule");
    const auto &blobs = cfg.at("blobSchedule");
    for (auto fork : {"cancun", "prague", "bpo1", "bpo2"})
        if (!blobs.contains(fork) || !blobs.at(fork).is_object())
            throw Invalid(std::string("missing mainnet blob schedule for ") + fork);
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

Hash parse_checkpoint_id(std::string_view value) {
    require(value.size() == 66 && value.starts_with("0x"), "invalid checkpoint id");
    const auto id = fixed<Hash>(unhex(value));
    require(id != Hash{} && hex_data(id) == value, "invalid checkpoint id");
    return id;
}

namespace {
Hash checkpoint_id(Database &db, const Header &head) {
    // The block hash commits to the state and ancestry, but not cumulative difficulty.
    return digest(rlp::encode_tuple(uint64_t(head.number), head.hash, db.historical_difficulty(head)));
}

Header checked_archive(Database &db, const Json &spec, const std::optional<Hash> &base = {},
                       Database *source = nullptr) {
    require(db.tag("config") != Hash{}, "uninitialized mainnet archive");
    const auto head = open_history(db, spec);
    auto marker = db.tag("history-base");
    const auto overlay = db.tag("history-overlay");
    const auto pair = db.tag("history-pair");
    const auto parent_id = db.tag("history-parent");
    require((pair == Hash{}) == (parent_id == Hash{}), "incomplete paired history overlay");
    if (overlay != Hash{} || pair != Hash{}) {
        require(marker == Hash{} && (overlay == Hash{} || pair == Hash{}),
                "conflicting history bases");
        require(source, "history overlay requires --state-source");
        marker = pair != Hash{} ? pair : overlay;
    } else
        require(!source, "--state-source requires a history overlay");
    if (base) {
        require(marker == *base && db.state_floor > 0 && db.state_floor <= head.number &&
                    db.receipt_floor == db.state_floor + 1 &&
                    db.block_floor == std::max<int64_t>(1, db.state_floor - 6),
                "wrong mainnet checkpoint");
        auto anchor = db.header(db.canonical(db.state_floor));
        require(anchor.number == db.state_floor && checkpoint_id(db, anchor) == *base,
                "damaged mainnet checkpoint");
        if (source)
            db.use_history_source(*source, anchor, parent_id);
        db.state().get(anchor.state_root);
    } else {
        require(marker == Hash{}, "partial mainnet history requires --checkpoint-id");
        require(!db.state_floor && !db.block_floor && !db.receipt_floor,
                "mainnet archive requires unpruned history");
    }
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

void Database::use_history_source(Database &source, const Header &anchor, const Hash &parent_id) {
    // Every archive has passed its own genesis and anchor checks. Only
    // the explicitly paired format may attach a previously checked overlay.
    require(this != &source && !history_source && !source.write && !sqlite3_get_autocommit(source.db),
            "wrong history overlay source");
    if (parent_id != Hash{}) {
        require(source.history_source, "paired history overlay requires --state-parent");
        require(source.history_source != this && !source.history_source->history_source &&
                    source.tag("history-overlay") == parent_id && source.state_floor > 0 &&
                    source.state_floor < anchor.number,
                "wrong history overlay parent");
    } else {
        require(!source.history_source, "unexpected history overlay parent");
        require(!source.state_floor || source.state_floor == anchor.number,
                "wrong history overlay source");
    }
    require(source.tag("latest") == anchor.hash && source.canonical(anchor.number) == anchor.hash &&
                source.historical_difficulty(anchor) == historical_difficulty(anchor),
            "wrong history overlay source");
    history_source = &source;
}

Node::Node(const Json &spec, const std::string &archive_db, unsigned workers,
           const std::optional<Hash> &base, const std::string &source_dir)
    : archive_source(open_history_source(source_dir, archive_db, spec, base)), db(archive_db, true),
      jobs(workers) {
    validate_config(spec.at("config"));
    checked_archive(db, spec, base, archive_source.get());
    db.historical_archive = true;
}

std::unique_ptr<Database> open_history_source(const std::string &source_dir,
                                              const std::string &destination, const Json &spec,
                                              const std::optional<Hash> &base) {
    if (source_dir.empty())
        return {};
    const auto file = source_dir + "/chain.sqlite";
    require(std::filesystem::is_regular_file(file), "history overlay source missing");
    require(std::filesystem::is_regular_file(destination), "mainnet checkpoint database missing");
    require(!std::filesystem::equivalent(file, destination), "overlay cannot be its own source");
    validate_config(spec.at("config"));
    auto source = std::make_unique<Database>(file, true);
    // A standalone export at its original tip shares the overlay's pin.
    // Never derive a trusted ID from disk or follow another overlay.
    if (source->tag("history-base") != Hash{}) {
        require(base.has_value(), "history overlay requires --checkpoint-id");
        const auto tip = checked_archive(*source, spec, base);
        require(tip.number == source->state_floor, "wrong history overlay source");
    } else
        checked_archive(*source, spec);
    return source;
}

Header open_mainnet_sync(Database &db, const Json &spec, const std::optional<Hash> &base,
                         Database *source) {
    validate_config(spec.at("config"));
    // A damaged archive missing its configuration must never be reinitialized.
    if (base || source || db.tag("latest") != Hash{} || db.tag("config") != Hash{} ||
        db.tag("history-base") != Hash{} || db.tag("history-overlay") != Hash{} ||
        db.tag("history-pair") != Hash{} || db.tag("history-parent") != Hash{})
        return checked_archive(db, spec, base, source);
    return open_history(db, spec);
}

void verify_stored_roots(const Block &b, View encoded_receipts) {
    require(
        ordered_root(b.txs) == b.h.tx_root &&
            (b.h.rev < Revision::SHANGHAI || withdrawal_root(b.h.withdrawals) == b.h.withdrawal_root),
        "body root");
    auto items = single_list(encoded_receipts);
    std::vector<bytes> receipts;
    receipts.reserve(b.txs.size());
    while (!items.empty()) {
        auto r = take(items);
        // Removing an extra string wrapper around a legacy list would
        // reproduce its trie root while leaving an unusable archive row.
        require(receipts.size() < b.txs.size(), "stored receipts");
        const auto &tx = b.txs[receipts.size()];
        require(!tx.empty() &&
                    (r.is_list ? tx.front() >= 0xc0
                               : tx.front() < 0x80 && r.payload.size() > 1 &&
                                     r.payload.front() == tx.front()),
                "stored receipts");
        receipts.emplace_back(r.is_list ? r.raw : r.payload);
    }
    require(receipts.size() == b.txs.size() && ordered_root(receipts) == b.h.receipt_root,
            "stored receipts");
}

namespace {
// Commit a bounded batch at a time into a private, unpublished database.
// Repeated references share a single state row. A code marker can occur
// after a row has already appeared in its trie role.
struct CheckpointWriter {
    Database &db;
    const HistorySpace &space;
    Store pending;
    size_t buffered = 0;
    const bool pipeline;
    std::future<void> writing;

    CheckpointWriter(Database &out, const HistorySpace &guard, unsigned jobs)
        : db(out), space(guard), pipeline(jobs > 1 && sqlite3_threadsafe()) {}

    void flush() {
        if (pending.writes.empty())
            return;
        // One private writer owns the destination connection until get().
        // Always wait before checking space for the next durable transaction.
        if (writing.valid())
            writing.get();
        space.check();
        auto save = [out = &db](const auto &values, const auto &markers) {
            std::vector<const Data::value_type *> rows;
            rows.reserve(values.size());
            for (const auto &row : values)
                rows.push_back(&row);
            out->save_snapshot_objects(rows, markers);
        };
        if (pipeline) {
            // Keep the original iteration order and reuse the original map's
            // buckets for the following batch. Moving the map itself can change
            // row order and therefore the byte digest of the portable database.
            std::vector<Data::value_type> values;
            values.reserve(pending.writes.size());
            for (auto &[id, value] : pending.writes)
                values.emplace_back(id, std::move(value));
            writing = std::async(std::launch::async, save, std::move(values),
                                 std::move(pending.code_writes));
        } else {
            save(pending.writes, pending.code_writes);
        }
        pending.writes.clear();
        pending.code_writes.clear();
        buffered = 0;
    }

    void finish() {
        flush();
        // The final flush can be empty when the last object filled a batch.
        if (writing.valid())
            writing.get();
    }

    void add(const Hash &id, mpt::Role role, const bytes &raw) {
        if (pending.writes.try_emplace(id, raw).second)
            buffered += raw.size();
        if (role == mpt::Role::Code && !raw.empty() && raw.front() >= 0xc0)
            pending.code_writes.insert(id);
        if (buffered >= (4u << 20) || pending.writes.size() >= 16384)
            flush();
    }
};

struct StateCounts {
    uint64_t accounts = 0, slots = 0, account_nodes = 0, storage_nodes = 0, codes = 0, bytes_read = 0;

    void add(const StateCounts &other) {
        accounts += other.accounts;
        slots += other.slots;
        account_nodes += other.account_nodes;
        storage_nodes += other.storage_nodes;
        codes += other.codes;
        bytes_read += other.bytes_read;
    }
};

// Keep only the current traversal path alive. Store::get normally retains
// every verified object, which is too costly for a full mainnet state walk.
struct StateAudit : StateCounts {
    Store state;
    CheckpointWriter *writer;

    explicit StateAudit(Database &db, CheckpointWriter *out = nullptr)
        : state(db.state()), writer(out) {}

    void leaf(mpt::Role role) { ++(role == mpt::Role::State ? accounts : slots); }

    std::optional<View> operator()(const Hash &id, mpt::Role role, bytes &owned) {
        try {
            owned = state.load(id);
        } catch (const Missing &e) {
            throw Missing("cannot read state object " + hex_data(id) + ": " + e.what());
        }
        if (digest(owned) != id)
            throw Missing("corrupt state object " + hex_data(id));
        if (writer)
            writer->add(id, role, owned);
        bytes_read += owned.size();
        if (role == mpt::Role::Code)
            ++codes;
        else
            ++(role == mpt::Role::State ? account_nodes : storage_nodes);
        return View{owned};
    }
};

// Only the history CLI accepts two pinned sources. Keep each connection
// open in its own read transaction until its consumer has closed.
struct HistoryInputs {
    std::string source_dir, parent_dir;
    std::optional<Hash> parent_id;

    struct Readers {
        std::unique_ptr<Database> parent, source;
    };

    Readers open(const std::string &destination, const Json &spec,
                 const std::optional<Hash> &base) const {
        if (!parent_id)
            return {nullptr, open_history_source(source_dir, destination, spec, base)};
        namespace fs = std::filesystem;
        const auto file = source_dir + "/chain.sqlite";
        const auto parent_file = parent_dir + "/chain.sqlite";
        require(fs::is_regular_file(destination), "mainnet checkpoint database missing");
        require(fs::is_regular_file(file) && fs::is_regular_file(parent_file),
                "history overlay source missing");
        require(!fs::equivalent(file, destination) && !fs::equivalent(parent_file, destination),
                "overlay cannot be its own source");
        // The ordinary source opener also rejects aliases between the two
        // inputs and requires a standalone archive or a portable checkpoint.
        auto parent = open_history_source(parent_dir, file, spec, parent_id);
        auto source = std::make_unique<Database>(file, true);
        const auto tip = checked_archive(*source, spec, parent_id, parent.get());
        require(base && source->tag("history-overlay") == *parent_id &&
                    tip.number > source->state_floor && checkpoint_id(*source, tip) == *base,
                "wrong history overlay source");
        return {std::move(parent), std::move(source)};
    }
};

struct AuditReaders {
    unsigned jobs;
    std::string path;
    HistoryInputs inputs;
    const Json &spec;
    std::optional<Hash> base;

    void walk(StateAudit &visit, const Header &tip, const Header &h) const {
        // Authenticate the root once. Keep its bytes alive until all of the
        // borrowed child references have been consumed and the workers joined.
        bytes root;
        visit(h.state_root, mpt::Role::State, root);
        const mpt::TrieNode node(root);
        if (!node.branch)
            return mpt::walk_node(root, mpt::Role::State, 0, visit);

        const auto count = std::min(jobs, 16u);
        std::vector<StateCounts> totals(count);
        parallel_for(count, count, [&](size_t i) {
            auto children = [&](StateAudit &reader) {
                for (size_t n = i; n < node.children.size(); n += count)
                    mpt::walk_child(node.children[n], mpt::Role::State, 1, reader);
            };
            if (i == 0)
                return children(visit);
            // Pin and authenticate every layer independently on each thread.
            auto readers = inputs.open(path, spec, base);
            Database db(path, true);
            const auto head = checked_archive(db, spec, base, readers.source.get());
            require(head.hash == tip.hash && h.number >= db.state_floor &&
                        db.canonical(h.number) == h.hash,
                    "state audit archive changed");
            StateAudit reader(db);
            children(reader);
            totals[i] = reader;
        });
        for (const auto &part : totals)
            visit.add(part);
    }
};

Json audit_state(Database &db, const Header &tip, int64_t number, CheckpointWriter *writer = nullptr,
                 const AuditReaders *readers = nullptr) {
    require(number >= db.state_floor, "state predates mainnet checkpoint");
    require(number >= 0 && number <= tip.number, "state audit height beyond archive");
    const auto h = db.header(db.canonical(number));
    require(h.number == number &&
                (!number ? h.hash == genesis_hash : h.parent_hash == db.canonical(number - 1)),
            "inconsistent state audit block");
    if (number < tip.number) {
        const auto next = db.header(db.canonical(number + 1));
        require(next.number == number + 1 && next.parent_hash == h.hash, "wrong state audit successor");
    }
    StateAudit visit(db, writer);
    if (readers && readers->jobs > 1 && !writer && h.state_root != EMPTY_MPT_HASH &&
        sqlite3_threadsafe())
        readers->walk(visit, tip, h);
    else
        mpt::walk_state(h.state_root, visit);
    return Json{{"number", number},
                {"hash", hex_data(h.hash)},
                {"stateRoot", hex_data(h.state_root)},
                {"accounts", visit.accounts},
                {"storageSlots", visit.slots},
                {"accountNodes", visit.account_nodes},
                {"storageNodes", visit.storage_nodes},
                {"codeReferences", visit.codes},
                {"objectBytes", visit.bytes_read}};
}

Json export_checkpoint(Database &source, const Header &head, const Json &spec,
                       const std::string &target, uint64_t minimum, bool overlay, unsigned jobs,
                       const std::optional<Hash> &parent_id) {
    namespace fs = std::filesystem;
    require(head.number > 0, "checkpoint requires a mainnet descendant");
    if (parent_id)
        require(overlay && source.tag("history-overlay") == *parent_id &&
                    head.number > source.state_floor,
                "--extend-overlay requires an extended history overlay");
    else
        require(!overlay || !source.state_floor ||
                    (head.number == source.state_floor && source.tag("history-base") != Hash{}),
                "overlay requires a full mainnet archive or an unextended portable checkpoint");
    const auto id = checkpoint_id(source, head);
    const auto stage = fs::path(target) / "building.sqlite";
    const HistorySpace space{stage.string(), minimum};
    space.check();
    require(fs::create_directory(target), "checkpoint destination already exists");
    // Only remove our private stage. Atomic, no-replace publication comes
    // after closing and independently reopening the staged database.
    struct Cleanup {
        fs::path stage;
        ~Cleanup() {
            std::error_code error;
            for (const auto suffix : {"-shm", "-wal", "-journal", ""})
                fs::remove(stage.string() + suffix, error);
            fs::remove(stage.parent_path(), error); // Only succeeds if still empty.
        }
    } cleanup{stage};
    Json result;
    {
        Database out(stage.string(), false, Database::Layout::History);
        open_history(out, spec);
        if (overlay) {
            result = {{"number", head.number},
                      {"hash", hex_data(head.hash)},
                      {"stateRoot", hex_data(head.state_root)},
                      {"requiresStateSource", true}};
        } else {
            CheckpointWriter writer{out, space, jobs};
            result = audit_state(source, head, head.number, &writer);
            writer.finish();
        }
        space.check();
        out.install_history_base(source, head, id, overlay, parent_id.value_or(Hash{}));
    }
    const auto wal = fs::path(stage.string() + "-wal");
    require(!fs::exists(wal) || fs::file_size(wal) == 0, "checkpoint WAL still active");
    {
        Database saved(stage.string(), true);
        const auto tip = checked_archive(saved, spec, id, overlay ? &source : nullptr);
        // Verify the closed portable file independently of any source overlay.
        // All reader connections must close before publication.
        const AuditReaders readers{jobs, stage.string(), {}, spec, id};
        require(tip.hash == head.hash &&
                    (overlay || audit_state(saved, tip, tip.number, nullptr, &readers) == result),
                "checkpoint state differs after reopening");
    }
    result["checkpointId"] = hex_data(id);
    if (parent_id) {
        result["requiresStateParent"] = true;
        result["stateParentId"] = hex_data(*parent_id);
    }
    result["totalDifficulty"] = qty(source.historical_difficulty(head));
    result["databaseBytes"] = fs::file_size(stage);
    fs::create_hard_link(stage, fs::path(target) / "chain.sqlite");
    return result;
}

// One SQLite reader, with parallel seal and commitment checks on owned blocks.
// The endpoints bind a requested subrange to the preceding and following headers.
Json audit_history(Database &db, const Header &tip, int64_t first, int64_t last, unsigned jobs) {
    require(first > db.state_floor, "range predates retained mainnet execution");
    require(first >= 1 && first <= last && last <= tip.number, "invalid history audit range");
    auto parent = db.header(db.canonical(first - 1));
    require(parent.number == first - 1, "wrong audit parent");
    auto total = db.historical_difficulty(parent);
    // A common offset in the parent and range totals preserves every
    // internal delta. Check the links on both sides of the range too.
    // Even a portable checkpoint retains the parent of its pinned head.
    if (parent.number) {
        const auto before = db.header(db.canonical(parent.number - 1));
        require(before.number == parent.number - 1 && before.hash == parent.parent_hash,
                "wrong audit predecessor");
        require(total >= uint64_t(parent.difficulty) &&
                    total - uint64_t(parent.difficulty) == db.historical_difficulty(before),
                "inconsistent audit parent difficulty");
    }
    const auto anchor = parent.hash;
    uint64_t transactions = 0, ommers = 0, seals = 0;
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> sha{EVP_MD_CTX_new(), EVP_MD_CTX_free};
    if (!sha || !EVP_DigestInit_ex(sha.get(), EVP_sha256(), nullptr))
        throw Missing("audit SHA-256 unavailable");
    struct Record {
        Block block;
        bytes receipts;
    };
    std::vector<Record> batch;
    // Amortize thread startup on small blocks. Large batches still flush at 16 MiB.
    const auto limit = jobs == 1 ? 4u : std::min(16u * jobs, 128u);
    batch.reserve(limit);
    size_t buffered = 0;
    for (auto n = first;; ++n) {
        const auto id = db.canonical(n);
        auto &row = batch.emplace_back(Record{db.block(id), db.receipts(id)});
        const auto &block = row.block;
        const auto &h = block.h;
        require(h.number == n && h.hash == id && db.header(id).hash == id,
                "inconsistent canonical block");
        validate_header(h, parent, db.chain);
        validate_uncles(db, block);
        require((total >= terminal) == (h.rev >= Revision::PARIS), "mainnet merge threshold");
        total += uint64_t(h.difficulty);
        require(total == db.historical_difficulty(h) && (total >= terminal) == (n >= paris - 1),
                "inconsistent historical difficulty");
        if (h.state_root != EMPTY_MPT_HASH)
            db.state().get(h.state_root);
        if (h.rev >= Revision::AMSTERDAM) {
            auto bal = db.access_list(id);
            require(bal && digest(*bal) == h.bal, "stored block access list");
        }
        for (size_t i = 0; i < block.txs.size(); ++i) {
            std::optional<size_t> index;
            require(db.transaction_block(transaction_id(block.txs[i]), &index) == id &&
                        (!index || *index == i),
                    "wrong transaction index");
        }
        auto encoded = block.encode();
        if (!EVP_DigestUpdate(sha.get(), encoded.data(), encoded.size()))
            throw Missing("cannot hash audit block");
        transactions += block.txs.size();
        ommers += block.uncles.size();
        if (h.rev < Revision::PARIS)
            seals += 1 + block.uncles.size();
        buffered += encoded.size() + row.receipts.size();
        parent = h;
        if (n != last && batch.size() < limit && buffered < (16u << 20))
            continue;
        parallel_for(batch.size(), jobs, [&](size_t i) {
            const auto &r = batch[i];
            verify_stored_roots(r.block, r.receipts);
            if (r.block.h.rev < Revision::PARIS)
                validate_pow_seals(r.block);
        });
        batch.clear();
        buffered = 0;
        if (n == last)
            break;
    }
    if (last < tip.number) {
        const auto next = db.header(db.canonical(last + 1));
        require(next.number == last + 1 && next.parent_hash == parent.hash, "wrong audit successor");
        const auto after = db.historical_difficulty(next);
        require(after >= uint64_t(next.difficulty) && after - uint64_t(next.difficulty) == total,
                "inconsistent audit successor difficulty");
    }
    Hash fingerprint;
    if (!EVP_DigestFinal_ex(sha.get(), fingerprint.bytes, nullptr))
        throw Missing("cannot finalize audit block digest");
    return Json{{"first", first},
                {"parentHash", hex_data(anchor)},
                {"number", last},
                {"hash", hex_data(parent.hash)},
                {"stateRoot", hex_data(parent.state_root)},
                {"totalDifficulty", qty(total)},
                {"blocks", last - first + 1},
                {"transactions", transactions},
                {"ommers", ommers},
                {"seals", seals},
                {"sha256OfBlocks", hex_data(fingerprint)}};
}
} // namespace

void HistorySpace::check() const {
    if (!min_free_gib)
        return;
    // Before SQLite creates the file, check its containing volume. Once
    // open, follow the file itself, including an archive on another mount.
    auto path = std::filesystem::absolute(database);
    while (path.has_relative_path() && !std::filesystem::exists(path))
        path = path.parent_path();
    const auto available = std::filesystem::space(path).available;
    if (available == uintmax_t(-1))
        throw Missing("history volume free space unavailable");
    if ((available >> 30) < min_free_gib)
        throw Missing("less than " + std::to_string(min_free_gib) + " GiB free on history volume");
}

unsigned parse_history_cache_mib(std::string_view value) {
    unsigned n{};
    const auto end = value.data() + value.size();
    auto [ptr, ec] = std::from_chars(value.data(), end, n);
    require(ec == std::errc{} && ptr == end && n >= 1 && n <= 16384,
            "--cache-mib must be 1..16384");
    return n;
}

void Database::set_history_cache(unsigned mib) {
    // SQLite interprets negative cache sizes as KiB. Only the writer's
    // connection is affected. Keep WAL commits, spills and sync policy intact.
    require(write && mib >= 1 && mib <= 16384, "invalid history cache size");
    sql(("PRAGMA main.cache_size=-" + std::to_string(mib * 1024)).c_str());
}

int import_history(int argc, char **argv) {
    std::string genesis, dir, path;
    HistoryInputs inputs;
    std::optional<std::string> checkpoint;
    std::optional<Hash> base;
    unsigned jobs = 1;
    std::optional<unsigned> commit_interval, cache_mib;
    std::optional<uint64_t> min_free_gib;
    bool audit_import = false, extend_overlay = false;
    bool status = false, audit = false, progress = false, state_audit = false, overlay = false;
    std::optional<int64_t> first, last, state_height;
    for (int i = 2; i < argc; ++i) {
        std::string_view opt = argv[i];
        if (opt == "--progress") {
            require(!progress, "duplicate --progress");
            progress = true;
            continue;
        }
        if (opt == "--audit-import") {
            require(!audit_import, "duplicate --audit-import");
            audit_import = true;
            continue;
        }
        if (opt == "--extend-overlay") {
            require(!extend_overlay, "duplicate --extend-overlay");
            extend_overlay = true;
            continue;
        }
        if (opt == "--audit") {
            require(!audit, "duplicate --audit");
            audit = true;
            continue;
        }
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
        else if (opt == "--state-source") {
            require(inputs.source_dir.empty() && *argv[i], "expected one --state-source directory");
            inputs.source_dir = argv[i];
        } else if (opt == "--state-parent") {
            require(inputs.parent_dir.empty() && *argv[i], "expected one --state-parent directory");
            inputs.parent_dir = argv[i];
        } else if (opt == "--state-parent-id") {
            require(!inputs.parent_id, "duplicate --state-parent-id");
            inputs.parent_id = parse_checkpoint_id(argv[i]);
        } else if (opt == "--export-checkpoint" || opt == "--export-overlay") {
            require(!checkpoint && *argv[i], "expected one checkpoint destination");
            checkpoint = argv[i];
            overlay = opt == "--export-overlay";
        } else if (opt == "--checkpoint-id") {
            require(!base, "duplicate --checkpoint-id");
            base = parse_checkpoint_id(argv[i]);
        } else if (opt == "--min-free-gib") {
            require(!min_free_gib, "duplicate --min-free-gib");
            std::string_view v = argv[i];
            const auto end = v.data() + v.size();
            uint64_t n{};
            auto [ptr, ec] = std::from_chars(v.data(), end, n);
            require(ec == std::errc{} && ptr == end, "invalid --min-free-gib");
            min_free_gib = n;
        } else if (opt == "--audit-state") {
            require(!state_audit, "duplicate --audit-state");
            state_audit = true;
            std::string_view v = argv[i];
            if (v == "latest")
                continue;
            const auto end = v.data() + v.size();
            int64_t n{};
            auto [ptr, ec] = std::from_chars(v.data(), end, n);
            require(ec == std::errc{} && ptr == end && n >= 0 && v.front() != '-',
                    "invalid state audit height");
            state_height = n;
        } else if (opt == "--from" || opt == "--through") {
            auto &bound = opt == "--from" ? first : last;
            std::string_view v = argv[i];
            const auto end = v.data() + v.size();
            int64_t n{};
            auto [ptr, ec] = std::from_chars(v.data(), end, n);
            require(!bound && ec == std::errc{} && ptr == end && n > 0, "invalid history audit bound");
            bound = n;
        } else if (opt == "--cache-mib") {
            require(!cache_mib, "duplicate --cache-mib");
            cache_mib = parse_history_cache_mib(argv[i]);
        } else if (opt == "--jobs" || opt == "--commit-interval") {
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
    require(!path.empty() || !commit_interval, "--commit-interval requires --chain");
    require(!path.empty() || !cache_mib, "--cache-mib requires --chain");
    require(!path.empty() || checkpoint || !min_free_gib,
            "--min-free-gib requires --chain, --export-checkpoint or --export-overlay");
    require(!path.empty() || !audit_import, "--audit-import requires --chain");
    require(!path.empty() || !progress, "--progress requires --chain");
    require(audit || (!first && !last), "audit bounds require --audit");
    require(inputs.source_dir.empty() || base, "--state-source requires --checkpoint-id");
    require(inputs.parent_dir.empty() || inputs.parent_id,
            "--state-parent requires --state-parent-id");
    require(!inputs.parent_id || !inputs.parent_dir.empty(),
            "--state-parent-id requires --state-parent");
    require(!inputs.parent_id || !inputs.source_dir.empty(),
            "--state-parent requires --state-source");
    // The intermediate overlay must have advanced past its original anchor.
    require(!inputs.parent_id || inputs.parent_id != base, "wrong mainnet checkpoint");
    require(!extend_overlay || (overlay && !inputs.source_dir.empty()),
            "--extend-overlay requires --export-overlay and --state-source");
    require(!overlay || !inputs.parent_id, "cannot extend a paired history overlay");
    require(
        !genesis.empty() && !dir.empty() &&
            int(status) + int(audit) + int(state_audit) + int(!path.empty()) + int(bool(checkpoint)) ==
                1,
        "usage: eth-cpp history --genesis FILE --data DIR [--checkpoint-id HASH [--state-source DIR "
        "[--state-parent DIR --state-parent-id HASH]]] "
        "(--status | --audit-state N|latest [--jobs N] | "
        "--audit [--from N] [--through N] [--jobs N] | "
        "--export-checkpoint DIR [--jobs N] [--min-free-gib N] | "
        "--export-overlay DIR [--extend-overlay] [--min-free-gib N] | "
        "--chain FILE [--jobs N] [--commit-interval N] [--cache-mib N] [--min-free-gib N] "
        "[--progress] [--audit-import])");
    auto spec = Json::parse(read_file(genesis));
    validate_config(spec.at("config"));
    auto sources = inputs.open(dir + "/chain.sqlite", spec, base);
    if (status || audit || state_audit || checkpoint) {
        Database db(dir + "/chain.sqlite", true);
        const auto head = checked_archive(db, spec, base, sources.source.get());
        if (checkpoint) {
            const auto result =
                export_checkpoint(db, head, spec, *checkpoint, min_free_gib.value_or(0), overlay,
                                  jobs, extend_overlay ? base : std::nullopt);
            std::cout << result.dump() << '\n';
            return 0;
        }
        if (state_audit) {
            const AuditReaders readers{jobs, dir + "/chain.sqlite", inputs, spec, base};
            const auto result =
                audit_state(db, head, state_height.value_or(head.number), nullptr, &readers);
            std::cout << result.dump() << '\n';
            return 0;
        }
        if (audit) {
            const auto result = audit_history(db, head, first.value_or(db.state_floor + 1),
                                              last.value_or(head.number), jobs);
            std::cout << result.dump() << '\n';
            return 0;
        }
        Json result{{"number", head.number},
                    {"hash", hex_data(head.hash)},
                    {"stateRoot", hex_data(head.state_root)},
                    {"totalDifficulty", qty(db.historical_difficulty(head))}};
        if (base) {
            result["checkpointId"] = hex_data(*base);
            result["checkpointNumber"] = db.state_floor;
        }
        if (sources.source)
            result["requiresStateSource"] = true;
        if (inputs.parent_id) {
            result["requiresStateParent"] = true;
            result["stateParentId"] = hex_data(*inputs.parent_id);
        }
        std::cout << result.dump() << '\n';
        return 0;
    }
    std::ifstream in(path, std::ios::binary);
    require(in.good(), "cannot open history file");
    require(!base || std::filesystem::is_regular_file(dir + "/chain.sqlite"),
            "mainnet checkpoint database missing");
    std::filesystem::create_directories(dir);
    const HistorySpace space{dir + "/chain.sqlite", min_free_gib.value_or(0)};
    space.check();
    Json result;
    int64_t previous;
    {
        Database db(space.database, false, Database::Layout::History);
        auto head = open_mainnet_sync(db, spec, base, sources.source.get());
        previous = head.number;
        if (cache_mib)
            db.set_history_cache(*cache_mib);
        const bool overlap = jobs > 1 && std::filesystem::is_regular_file(path);
        result = import_mainnet_blocks(
            db, head, [&](bytes &raw) { return read_block(in, raw); }, jobs,
            commit_interval.value_or(128), overlap, progress, space);
    }
    if (audit_import) {
        // Reopen all stores without the writer's caches. Only the immutable
        // Ethash contexts survive for the independent seal checks.
        require(result.at("imported") != 0, "no new blocks to audit");
        sources.source.reset();
        sources.parent.reset();
        sources = inputs.open(space.database, spec, base);
        Database reader(space.database, true);
        const auto tip = checked_archive(reader, spec, base, sources.source.get());
        require(tip.number == result.at("number") && hex_data(tip.hash) == str(result.at("hash")),
                "reopened history tip changed");
        auto checked = audit_history(reader, tip, previous + 1, tip.number, jobs);
        for (auto key : {"hash", "stateRoot", "totalDifficulty", "transactions", "ommers"})
            require(checked.at(key) == result.at(key), "reopened history audit mismatch");
        result["audit"] = std::move(checked);
    }
    std::cout << result.dump() << '\n';
    return 0;
}

void retain_block_state(Store &state, const Hash &root) {
    // Before Byzantium every transaction commits a receipt root. All of
    // those hashes remain in the receipts. Only the final state is needed
    // by block queries and the next transition. Unchanged subtrees are
    // already durable, so this walk never fetches inherited objects.
    std::unordered_map<Hash, unsigned> live;
    live.reserve(state.writes.size());
    auto visit = [&](const Hash &id, mpt::Role role, bytes &) -> std::optional<View> {
        auto it = state.writes.find(id);
        if (it == state.writes.end())
            return std::nullopt;
        const auto bit = 1u << unsigned(role);
        auto &roles = live[id];
        if (roles & bit)
            return std::nullopt;
        roles |= bit;
        return View{it->second};
    };
    mpt::walk_state(root, visit);
    std::erase_if(state.writes, [&](const auto &entry) { return !live.contains(entry.first); });
    std::erase_if(state.code_writes, [&](const Hash &id) {
        auto it = live.find(id);
        return it == live.end() || !(it->second & (1u << unsigned(mpt::Role::Code)));
    });
}

Json import_mainnet_blocks(Database &db, Header head, const std::function<bool(bytes &)> &read_next,
                          unsigned jobs, size_t group_limit, bool overlap, bool progress,
                          const HistorySpace &space,
                          const std::function<void(const std::vector<Block> &)> &committed) {
    db.historical_archive = true;
    auto total = db.historical_difficulty(head);
    size_t imported = 0, existing = 0, uncles = 0, txs = 0;
    auto report = [&](const uint256 &difficulty) {
        return Json{{"number", head.number},
                    {"hash", hex_data(head.hash)},
                    {"stateRoot", hex_data(head.state_root)},
                    {"totalDifficulty", qty(difficulty)},
                    {"imported", imported},
                    {"alreadyPresent", existing},
                    {"ommers", uncles},
                    {"transactions", txs}};
    };
    bytes raw;
    std::optional<Hash> previous;
    bool done = false;
    // The first read alone can consult the stored prefix. Subsequent reads
    // only consume the stream, using the preceding group's final header.
    const auto &chain = db.chain;
    struct Batch {
        std::vector<Block> blocks;
        std::vector<std::optional<HistorySenders>> senders;
    };
    auto read_group = [&](Header parent, bool prefix, unsigned seal_jobs) {
        Batch batch;
        auto &group = batch.blocks;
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
            // Bound each group's retained envelopes to 4 MiB and at most
            // 128 * 47 senders, independent of the requested commit interval.
            if (overlap && group.back().h.rev < Revision::PARIS && group.size() <= 128 &&
                batch_size <= (4u << 20))
                batch.senders.emplace_back();
        }
        parallel_for(group.size(), seal_jobs, [&](size_t i) {
            const auto &b = group[i];
            if (b.h.rev < Revision::PARIS)
                validate_pow_seals(b);
            // Larger blocks already pipeline recovery with EVM execution.
            if (i < batch.senders.size() && !b.txs.empty() && b.txs.size() < 48) {
                try {
                    batch.senders[i].emplace(b);
                } catch (const Invalid &) {
                    // Leave the slot empty. Normal execution rechecks this
                    // block in order, including any earlier validation error.
                }
            }
        });
        return batch;
    };
    auto batch = read_group(head, true, jobs);
    while (!batch.blocks.empty()) {
        auto &group = batch.blocks;
        // Stop between durable groups, before starting more asynchronous
        // work or opening a new write transaction. Earlier commits survive.
        space.check();
        // Overlap at most one batch of PoW checks with the current batch's
        // execution and durable write. Only the caller accesses SQLite. The
        // reader owns read_next/raw/previous/total/done until get() joins it.
        std::future<Batch> next;
        auto exec_jobs = jobs;
        if (overlap && !done && group.back().h.rev < Revision::PARIS) {
            auto seal_jobs = jobs / 2;
            exec_jobs -= seal_jobs;
            next = std::async(std::launch::async, read_group, group.back().h, false, seal_jobs);
        }
        db.import_group([&] {
            ImportCache verified;
            auto running = db.historical_difficulty(head);
            for (size_t i = 0; i < group.size(); ++i) {
                auto &b = group[i];
                try {
                    validate_uncles(db, b);
                    auto history = db.history(head);
                    auto state = db.state();
                    verified.attach(state);
                    auto result = i < batch.senders.size() && batch.senders[i]
                                      ? batch.senders[i]->execute(state, history, head, b, chain,
                                                                  exec_jobs)
                                      : execute(state, history, head, b, chain, exec_jobs);
                    if (b.h.rev < Revision::BYZANTIUM && !b.txs.empty())
                        retain_block_state(state, b.h.state_root);
                    verified.stage_history(state, &b == &group.back());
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
            db.publish_history(group);
        });
        if (progress) {
            // The lookahead thread can already be accumulating difficulty
            // for the next group. Report only the committed database head.
            auto row = report(db.historical_difficulty(head));
            row["committed"] = true;
            // One locked write per line, including the newline. A peer
            // download on the lookahead thread can log to the same stream.
            const auto line = row.dump() + '\n';
            require(std::fwrite(line.data(), 1, line.size(), stderr) == line.size() &&
                        std::fflush(stderr) == 0,
                    "cannot write committed history progress");
        }
        if (committed)
            committed(group);
        if (next.valid())
            batch = next.get();
        else if (!done)
            batch = read_group(head, false, jobs);
        else
            break;
    }
    require(imported || existing, "empty history");
    return report(total);
}
} // namespace eth
