#include "node.hpp"
#include "filters.hpp"
#include "receipt_range.hpp"
#include "history.hpp"
#include "pool_limits.hpp"
#ifdef ETHCPP_WAL_BATCH
#include "wal_vfs.hpp"
#endif
#include <algorithm>
#include <cstring>
#include <exception>

namespace eth {
namespace {
#ifdef ETHCPP_HEADER_REUSE
constexpr bool reuse_choice_headers = true;
#else
constexpr bool reuse_choice_headers = false;
#endif

// A static binding borrows its input for this call only. Release it
// before the caller can destroy a temporary key or encoded value.
struct ResetBindings {
    sqlite3_stmt *statement;
    ~ResetBindings() {
        sqlite3_reset(statement);
        sqlite3_clear_bindings(statement);
    }
};
// Execution and state walks probe millions of binary keys. Keep the bytes
// in the caller until ResetBindings releases SQLite's borrowed input.
struct ExecutionKey {
    char raw[34];
    ExecutionKey(char kind, const Hash &hash) noexcept {
        raw[0] = 'X';
        raw[1] = kind;
        std::memcpy(raw + 2, hash.bytes, 32);
    }
    std::string_view row() const noexcept { return {raw + 1, 33}; }
    std::string_view staged() const noexcept { return {raw, 34}; }
};
std::string key(char kind, const Hash &hash) {
    return std::string{ExecutionKey(kind, hash).row()};
}
std::string height(int64_t n) {
    return "n" + std::to_string(n);
}
uint64_t number(const Json &j, const char *k, uint64_t fallback = 0) {
    return j.contains(k) ? u64(j.at(k)) : fallback;
}
// Canonical imports and private prefix replay use the same encodings.
template <class Write>
void execution_rows(const Block &b, const Result &result, const Store &s, Write write,
                    bool archive = false) {
    if (archive && s.writes.size() >= 4096) {
        // Keep nearby index keys together when the working set exceeds
        // SQLite's page cache. Values remain in the ordinary archive table.
        std::vector<const Data::value_type *> rows;
        rows.reserve(s.writes.size());
        for (const auto &row : s.writes)
            rows.push_back(&row);
        std::sort(rows.begin(), rows.end(), [](const auto *a, const auto *b) {
            return std::memcmp(a->first.bytes, b->first.bytes, 32) < 0;
        });
        for (const auto *row : rows)
            write(ExecutionKey('s', row->first), row->second);
    } else {
        for (auto &[hash, value] : s.writes)
            write(ExecutionKey('s', hash), value);
    }
    for (auto &hash : s.code_writes)
        write(ExecutionKey('c', hash), bytes{1});
    write(ExecutionKey('r', b.h.hash), result.encoded_receipts());
    if (!result.senders.empty())
        write(ExecutionKey('f', b.h.hash), result.senders);
    if (!result.bal.empty())
        write(ExecutionKey('a', b.h.hash), result.bal);
}
} // namespace
bool Chain::normalize_bogota_time(Json &cfg) {
    // Ethrex ChainConfig accepts all five names for one activation. Reject
    // duplicate fields even when their values agree, as serde does.
    bool renamed = false;
    for (auto key : {"hegotaTime", "hezeTime", "heze_time", "bogota_time"}) {
        if (!cfg.contains(key))
            continue;
        require(!cfg.contains("bogotaTime"), "multiple Bogota activation fields");
        cfg["bogotaTime"] = cfg.at(key);
        cfg.erase(key);
        renamed = true;
    }
    return renamed;
}
Chain Chain::from_config(Json cfg, bool orbit_test, uint64_t genesis_difficulty) {
    normalize_bogota_time(cfg);
    Chain c;
    c.id = u64(cfg.at("chainId"));
    c.contracts = RequestContracts{c.id};
    auto address = [&](const char *key, Address &dest) {
        if (cfg.contains(key))
            dest = field<Address>(cfg.at(key));
    };
    address("depositContractAddress", c.contracts.deposit);
    address("withdrawalRequestContractAddress", c.contracts.withdrawal);
    address("consolidationRequestContractAddress", c.contracts.consolidation);
    // Orbit and the LEVM Bogota backend use the canonical queue deployments.
    if (orbit_test || cfg.contains("bogotaTime"))
        require(c.contracts == RequestContracts{}, "unsupported Bogota request contracts");
    // A genesis that already reaches TTD is the terminal PoW block. Its
    // actual difficulty is part of the header hash. All descendants use PoS.
    const auto terminal = cfg.contains("terminalTotalDifficulty")
                              ? quantity(cfg.at("terminalTotalDifficulty"))
                              : uint256{};
    require(terminal <= genesis_difficulty && (!orbit_test || terminal == 0) &&
                number(cfg, "londonBlock") == 0,
            "genesis must reach terminal total difficulty with London active");
    if (orbit_test) {
        require(c.id == 708091751 && u64(cfg.at("bogotaTime")) == 0 &&
                    u64(cfg.at("amsterdamTime")) == 0 && u64(cfg.at("bpo2Time")) == 0 &&
                    field<Address>(cfg.at("depositContractAddress")) == DEPOSIT_CONTRACT_ADDRESS,
                "expected orb-devnet-1 configuration");
        c.orbit_devnet_1 = true;
    } else if (cfg.contains("bogotaTime")) {
        require(c.id != 708091751, "use --orbit to verify the Orbit allocation");
#ifndef ETHCPP_BOGOTA
        const auto native = std::getenv("ETHCPP_NATIVE_BOGOTA");
        if (!native || std::string_view{native} != "1")
            throw Missing("Bogota requires -DBOGOTA=ON or experimental ETHCPP_NATIVE_BOGOTA=1");
#endif
        c.bogota = u64(cfg.at("bogotaTime"));
    }
    auto activation = [&](const char *key) -> std::optional<uint64_t> {
        if (!cfg.contains(key))
            return {};
        return u64(cfg.at(key));
    };
    c.shanghai = activation("shanghaiTime");
    c.cancun = activation("cancunTime");
    c.prague = activation("pragueTime");
    c.osaka = activation("osakaTime");
    c.bpo1 = activation("bpo1Time");
    c.bpo2 = activation("bpo2Time");
    c.amsterdam = activation("amsterdamTime");
    auto ordered = [](const auto &a, const auto &b) { return !b || (a && *a <= *b); };
    require(ordered(c.shanghai, c.cancun) && ordered(c.cancun, c.prague) &&
                ordered(c.prague, c.osaka) && ordered(c.osaka, c.amsterdam) &&
                ordered(c.osaka, c.bpo1) && ordered(c.bpo1, c.bpo2),
            "bad fork order");
    if (c.bogota)
        require(ordered(c.amsterdam, c.bogota) && ordered(c.bpo2, c.bogota), "bad Bogota fork order");
    if (cfg.contains("blobSchedule")) {
        for (auto &[name, b] : cfg.at("blobSchedule").items()) {
            auto t = activation((name + "Time").c_str());
            if (!t)
                continue;
            auto p = c.at(*t).blob;
            // Several forks may activate at genesis. Only the last schedule applies.
            if ((name == "cancun" && t == c.prague) || (name == "prague" && t == c.bpo1) ||
                (name == "bpo1" && t == c.bpo2))
                continue;
            require(p.target == u64(b.at("target")) && p.max == u64(b.at("max")) &&
                        p.base_fee_update_fraction == u64(b.at("baseFeeUpdateFraction")),
                    "unsupported blob schedule");
        }
    }
    return c;
}
namespace {
Header genesis(const Json &j, Store &s, const Chain &c) {
    Header h;
    h.chain_id = c.id;
    h.timestamp = std::bit_cast<int64_t>(number(j, "timestamp"));
    h.rev = c.revision(h.timestamp, 0);
    h.state_root = allocate(s, j.at("alloc"));
    h.tx_root = h.receipt_root = h.withdrawal_root = EMPTY_MPT_HASH;
    if (j.contains("coinbase"))
        h.coinbase = field<Address>(j.at("coinbase"));
    if (j.contains("parentHash"))
        h.parent_hash = field<Hash>(j.at("parentHash"));
    if (j.contains("extraData"))
        h.extra_data = data_of(j.at("extraData"));
    for (auto name : {"mixHash", "mixhash"})
        if (j.contains(name))
            h.prev_randao = field<Bytes32>(j.at(name));
    require(number(j, "number") == 0, "genesis number");
    h.gas_limit = number(j, "gasLimit");
    h.gas_used = number(j, "gasUsed");
    h.difficulty = number(j, "difficulty");
    require(h.gas_limit >= 5000 && h.gas_used >= 0 && h.gas_used <= h.gas_limit && h.difficulty >= 0,
            "genesis fields");
    h.base_fee = h.rev < Revision::LONDON ? 0 : number(j, "baseFeePerGas", 1000000000);
    auto nonce = number(j, "nonce");
    intx::be::unsafe::store(h.nonce.data(), nonce);
    if (h.rev >= Revision::CANCUN) {
        h.blob_gas_used = number(j, "blobGasUsed");
        h.excess_blob_gas = number(j, "excessBlobGas");
        if (j.contains("parentBeaconBlockRoot"))
            h.parent_beacon_block_root = field<Hash>(j.at("parentBeaconBlockRoot"));
    }
    if (h.rev >= Revision::PRAGUE)
        h.requests = calculate_requests_hash({});
    if (h.rev >= Revision::AMSTERDAM) {
        h.bal = EmptyListHash;
        h.slot_number = number(j, "slotNumber");
    }
    h.hash = digest(h.encode());
    return h;
}
} // namespace
void Database::check(int code) {
    if (code != SQLITE_OK)
        throw Missing(sqlite3_errmsg(db));
}
void Database::sql(const char *q) {
    check(sqlite3_exec(db, q, nullptr, nullptr, nullptr));
}
void Database::enable_periodic_wal() {
    // Connection-local and opt-in. Genesis and startup recovery run with FULL.
    require(db && write && !historical_archive && sqlite3_get_autocommit(db),
            "periodic synchronization requires a live writer");
    auto setting = [&](const char *pragma) {
        sqlite3_stmt *raw = nullptr;
        check(sqlite3_prepare_v2(db, pragma, -1, &raw, nullptr));
        std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> statement(raw, sqlite3_finalize);
        if (sqlite3_step(raw) != SQLITE_ROW || !sqlite3_column_text(raw, 0))
            throw Missing("cannot read SQLite WAL settings");
        return std::string(reinterpret_cast<const char *>(sqlite3_column_text(raw, 0)));
    };
    require(setting("PRAGMA main.journal_mode") == "wal", "periodic synchronization requires WAL");
    batch_wal = false;
    sql("PRAGMA main.synchronous=NORMAL");
    require(setting("PRAGMA main.synchronous") == "1", "cannot enable periodic synchronization");
}
Database::Database(const std::string &path, bool read_only, Layout layout) {
    try {
        int flags = read_only ? SQLITE_OPEN_READONLY : SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE;
        const bool live_file =
            !read_only && layout == Layout::Live && !path.empty() && path != ":memory:";
        const char *vfs = nullptr;
#ifdef ETHCPP_WAL_BATCH
        if (live_file)
            vfs = live_wal_vfs();
        batch_wal = vfs != nullptr;
#endif
        check(sqlite3_open_v2(path.c_str(), &db, flags, vfs));
        if (read_only)
            sql("BEGIN");
        else {
            if (live_file) {
                // Smaller pages reduce WAL traffic from scattered trie writes.
                // Select the size before enabling WAL, only on an empty file.
                sqlite3_stmt *raw = nullptr;
                check(sqlite3_prepare_v2(db, "PRAGMA page_count", -1, &raw, nullptr));
                std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> statement(raw, sqlite3_finalize);
                if (sqlite3_step(raw) != SQLITE_ROW)
                    throw Missing("database page count unavailable");
                const bool empty = sqlite3_column_int64(raw, 0) == 0;
                statement.reset();
                if (empty)
                    sql("PRAGMA page_size=2048");
            }
            sql("PRAGMA locking_mode=EXCLUSIVE; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;");
            // State nodes and blocks have effectively random keys. Append values
            // in rowid order and scatter only the compact primary-key index.
            // IF NOT EXISTS keeps legacy WITHOUT ROWID databases in place.
            sql("CREATE TABLE IF NOT EXISTS kv(k BLOB PRIMARY KEY NOT NULL, v BLOB NOT NULL);");
            sql("CREATE TABLE IF NOT EXISTS pending_tx(seq INTEGER PRIMARY KEY,id BLOB UNIQUE NOT "
                "NULL,raw BLOB NOT NULL);");
            // Keep the existing journal format. Mark only peer admissions, and
            // remove the marker atomically before a sequence number can be reused.
            // Offline history archives never admit pool entries and retain
            // their original schema for the verified archive repacker.
            if (layout != Layout::History)
                sql("CREATE TABLE IF NOT EXISTS pending_remote(seq INTEGER PRIMARY KEY);"
                    "CREATE TRIGGER IF NOT EXISTS clear_pending_remote AFTER DELETE ON pending_tx "
                    "BEGIN DELETE FROM pending_remote WHERE seq=OLD.seq; END;");
        }
        check(sqlite3_prepare_v2(db, "SELECT v FROM kv WHERE k=?", -1, &query, nullptr));
        if (!read_only) {
            check(sqlite3_prepare_v2(db, "INSERT OR REPLACE INTO kv VALUES(?,?)", -1, &write, nullptr));
            check(sqlite3_prepare_v2(db, "BEGIN IMMEDIATE", -1, &begin_write, nullptr));
            check(sqlite3_prepare_v2(db, "COMMIT", -1, &commit_write, nullptr));
            // In-place updates keep frequently changed labels on the same
            // pages. Older SQLite builds retain the replacement statement.
            if (sqlite3_libversion_number() >= 3024000 && !sqlite3_compileoption_used("OMIT_UPSERT")) {
                check(sqlite3_prepare_v2(db,
                                         "INSERT INTO kv VALUES(?,?) ON CONFLICT(k) DO UPDATE "
                                         "SET v=excluded.v WHERE v IS NOT excluded.v",
                                         -1, &upsert, nullptr));
                check(sqlite3_prepare_v2(
                    db,
                    "INSERT INTO kv VALUES(?,?),(?,?),(?,?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v WHERE v IS NOT excluded.v",
                    -1, &head_labels, nullptr));
            }
        }
    } catch (...) {
        const bool busy = db && sqlite3_errcode(db) == SQLITE_BUSY;
        for (auto *stmt : {query, upsert, write, begin_write, commit_write, head_labels})
            sqlite3_finalize(stmt);
        sqlite3_close(db);
        if (busy)
            throw InUse("another client uses this folder");
        throw;
    }
}
Database::~Database() {
    for (auto *stmt :
         {peer_rows, parent_range, query, upsert, write, begin_write, commit_write, head_labels})
        sqlite3_finalize(stmt);
    sqlite3_close(db);
}
// Keep both the static key binding and the SQLite row alive through consume.
// Reset the statement even when the consumer rejects a malformed object.
template <class F> bool Database::read_value(std::string_view k, F consume) {
    ResetBindings reset{query};
    check(sqlite3_bind_blob(query, 1, k.data(), int(k.size()), SQLITE_STATIC));
    int rc = sqlite3_step(query);
    if (rc == SQLITE_DONE)
        return false;
    if (rc != SQLITE_ROW)
        check(rc);
    auto n = sqlite3_column_bytes(query, 0);
    auto p = static_cast<const uint8_t *>(sqlite3_column_blob(query, 0));
    consume(n ? View{p, size_t(n)} : View{});
    return true;
}
std::optional<bytes> Database::get(std::string_view k) {
    std::optional<bytes> value;
    read_value(k, [&](View row) { value.emplace(row); });
    return value;
}
bytes Database::object(std::string_view k) {
    auto v = get(k);
    if (!v)
        throw Missing("object unavailable in database");
    return std::move(*v);
}
void Database::put(std::string_view k, View v, sqlite3_stmt *statement) {
    if (!statement)
        statement = write;
    if (!statement)
        throw Missing("read-only database");
    ResetBindings reset{statement};
    check(sqlite3_bind_blob(statement, 1, k.data(), int(k.size()), SQLITE_STATIC));
    check(sqlite3_bind_blob(statement, 2, v.data(), int(v.size()), SQLITE_STATIC));
    const auto rc = sqlite3_step(statement);
    if (rc != SQLITE_DONE)
        check(rc);
}
void Database::save_pending(const Hash &id, View raw, PoolOrigin origin) {
    sqlite3_stmt *stmt = nullptr;
    const char *q = raw.empty() ? "DELETE FROM pending_tx WHERE id=?"
                                : "INSERT OR REPLACE INTO pending_tx(id,raw) VALUES(?,?)";
    check(sqlite3_prepare_v2(db, q, -1, &stmt, nullptr));
    std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> owner(stmt, sqlite3_finalize);
    check(sqlite3_bind_blob(stmt, 1, id.bytes, 32, SQLITE_STATIC));
    if (!raw.empty())
        check(sqlite3_bind_blob(stmt, 2, raw.data(), int(raw.size()), SQLITE_STATIC));
    const bool remote = !raw.empty() && origin == PoolOrigin::Remote;
    auto persist = [&] {
        if (sqlite3_step(stmt) != SQLITE_DONE)
            throw Missing(sqlite3_errmsg(db));
        if (remote)
            sql("INSERT INTO pending_remote VALUES(last_insert_rowid())");
    };
    // A replacement already has an outer transaction for both journal changes.
    if (remote && sqlite3_get_autocommit(db))
        import_group(persist);
    else
        persist();
}
std::vector<JournalTx> Database::pending_txs() {
    sqlite3_stmt *stmt = nullptr;
    const char *q = "SELECT t.id,t.raw,r.seq IS NOT NULL FROM pending_tx t "
                    "LEFT JOIN pending_remote r ON r.seq=t.seq ORDER BY t.seq";
    check(sqlite3_prepare_v2(db, q, -1, &stmt, nullptr));
    std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> owner(stmt, sqlite3_finalize);
    std::vector<JournalTx> entries;
    size_t total = 0;
    for (;;) {
        int rc = sqlite3_step(stmt);
        if (rc == SQLITE_DONE)
            break;
        if (rc != SQLITE_ROW)
            throw Missing(sqlite3_errmsg(db));
        auto length = size_t(sqlite3_column_bytes(stmt, 1));
        total += length;
        if (sqlite3_column_bytes(stmt, 0) != 32 || !length || total > max_pool_bytes ||
            entries.size() >= max_pool_entries)
            throw Missing("invalid pool journal");
        entries.push_back(
            {fixed<Hash>({static_cast<const uint8_t *>(sqlite3_column_blob(stmt, 0)), 32}),
             bytes{static_cast<const uint8_t *>(sqlite3_column_blob(stmt, 1)), length},
             sqlite3_column_int(stmt, 2) ? PoolOrigin::Remote : PoolOrigin::Local});
    }
    return entries;
}
void Database::mark(const std::string &k, const Hash &h) {
    put(k, {h.bytes, 32}, upsert);
}
void Database::transact(sqlite3_stmt *command) {
    if (!command)
        throw Missing("read-only database");
    ResetBindings reset{command};
#ifdef ETHCPP_WAL_BATCH
    const auto rc = batch_wal && command == commit_write ? live_wal_commit(db, command)
                                                         : sqlite3_step(command);
#else
    const auto rc = sqlite3_step(command);
#endif
    if (rc != SQLITE_DONE)
        check(rc);
}
void Database::mark_heads(const Hash &latest, const Hash &safe, const Hash &finalized) {
    if (!head_labels) {
        mark("latest", latest);
        mark("safe", safe);
        mark("finalized", finalized);
        return;
    }
    ResetBindings reset{head_labels};
    // Keep the keys as raw bytes even on a database using UTF-16 for text.
    auto bind = [&](int i, std::string_view key, const Hash &value) {
        check(sqlite3_bind_blob(head_labels, i, key.data(), int(key.size()), SQLITE_STATIC));
        check(sqlite3_bind_blob(head_labels, i + 1, value.bytes, 32, SQLITE_STATIC));
    };
    bind(1, "latest", latest);
    bind(3, "safe", safe);
    bind(5, "finalized", finalized);
    const auto rc = sqlite3_step(head_labels);
    if (rc != SQLITE_DONE)
        check(rc);
}
Hash Database::tag(const std::string &name) {
    Hash result{};
    read_value(name, [&](View row) { result = fixed<Hash>(row); });
    return result;
}
Header Database::start(const Json &spec, bool orbit_test, bool historical, Hash expected_genesis) {
    peer_bodies.reset();
    peer_access_lists.reset();
    config = spec.at("config");
    const bool renamed = Chain::normalize_bogota_time(config);
    if (historical) {
        auto cfg = config;
        cfg.erase("terminalTotalDifficulty");
        cfg.erase("londonBlock");
        cfg.erase("blobSchedule");
        chain = Chain::from_config(cfg);
        chain.test_schedule(config);
    } else
        chain = Chain::from_config(config, orbit_test, number(spec, "difficulty"));
    if (orbit_test)
        sql("PRAGMA cache_size=-262144; PRAGMA mmap_size=536870912; PRAGMA wal_autocheckpoint=8192;");
    else if (historical && !write)
        // State walks follow hash keys across the index and rowid pages.
        // Share mapped pages between audit readers. SQLite caps the request
        // at its build limit. Keep the existing page cache for WAL pages,
        // the unmapped tail and builds without mapping.
        sql(sizeof(void *) >= 8 ? "PRAGMA cache_size=-65536; PRAGMA mmap_size=8589934592;"
                                : "PRAGMA cache_size=-65536; PRAGMA mmap_size=536870912;");
    else if (historical)
        // A history batch dirties many unrelated trie pages. Coalesce their
        // updates across batches before checkpointing (512 MiB at 4 KiB per
        // page). Each batch still commits to the WAL with synchronous=FULL.
        sql("PRAGMA cache_size=-65536; PRAGMA wal_autocheckpoint=131072;");
    else if (write) {
        // Coalesce writes to the same index pages across durable commits.
        // Trigger by 4,096 pages or 16 MiB of page data on larger layouts.
        // WAL headers and the commit crossing the threshold add to its size.
        sqlite3_stmt *raw = nullptr;
        check(sqlite3_prepare_v2(db, "PRAGMA page_size", -1, &raw, nullptr));
        std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> statement(raw, sqlite3_finalize);
        if (sqlite3_step(raw) != SQLITE_ROW)
            throw Missing("database page size unavailable");
        const int page = sqlite3_column_int(raw, 0);
        if (page < 512 || page > 65536)
            throw Missing("invalid database page size");
        check(sqlite3_wal_autocheckpoint(db, std::min(4096, (16 << 20) / page)));
    }
    if (chain.bogota && !orbit_test) {
        // Older Hegota testnets used a different pair of registration
        // contracts. An explicit schedule overrides genesis detection.
        const auto &cfg = config;
        if (cfg.contains("hegotaDevnet")) {
            auto version = u64(cfg.at("hegotaDevnet"));
            require(version <= 1, "unknown Hegota devnet");
            chain.legacy_queues = version == 0;
        } else {
            bool old = false, current = false;
            for (auto &[key, alloc] : spec.at("alloc").items()) {
                if (!alloc.contains("code") || alloc.at("code") == "0x")
                    continue;
                auto a = field<Address>(key);
                old |= a == 0x0000a087e18201adfab5f03b33cb571f7e158344_address ||
                       a == 0x00001d225e8c1148b8f9c412a514727f9808ee20_address;
                current |= a == 0x8874c93c00294137fc7f76089058d1cdf40a8483_address ||
                           a == 0xb02e5e352e1abbd14ebb6968110cac90270b8483_address;
            }
            chain.legacy_queues = old && !current;
        }
    }
    // Keep existing canonical fingerprints byte-for-byte. A DB that once
    // ignored an alias must not silently reopen under a different fork.
    auto text = [&] {
        if (!renamed)
            return spec.dump();
        auto canonical_spec = spec;
        canonical_spec["config"] = config;
        return canonical_spec.dump();
    }();
    auto fingerprint = keccak256({reinterpret_cast<const uint8_t *>(text.data()), text.size()});
    if (auto old = get("config")) {
        require(fixed<Hash>(*old) == fingerprint, "genesis or configuration mismatch");
        require(historical || (!get("history-overlay") && !get("history-pair") &&
                               !get("history-parent")),
                "history overlay requires --state-source");
        if (auto meta = get("snapshot")) {
            auto fields = single_list(*meta);
            uint64_t pivot, oldest;
            require(rlp::decode_multi(fields, pivot, oldest) && fields.empty() && pivot < INT64_MAX &&
                        oldest <= pivot,
                    "damaged snapshot metadata");
            state_floor = int64_t(pivot);
            block_floor = int64_t(oldest);
            receipt_floor = state_floor + 1;
        }
        if (auto meta = get("pruned")) {
            uint64_t oldest;
            View bytes{*meta};
            require(rlp::decode(bytes, oldest) && bytes.empty() && oldest < INT64_MAX &&
                        oldest >= uint64_t(state_floor),
                    "bad state retention boundary");
            state_floor = int64_t(oldest);
        }
        // Historical startup installs the Merge boundary after loading genesis.
        // Avoid decoding the current tip through canonical() before then.
        auto saved = header(historical ? tag(height(0)) : canonical(0));
        require(expected_genesis == Hash{} || saved.hash == expected_genesis, "wrong genesis");
        return saved;
    }
    Store s;
    Block b;
    b.h = genesis(spec, s, chain);
    require(expected_genesis == Hash{} || b.h.hash == expected_genesis, "wrong genesis");
    save(b, {}, s, fingerprint);
    return b.h;
}
bool Database::body_available(const Hash &id) {
    if (!has(id))
        return false;
    if (!block_floor)
        return true;
    auto n = header(id).number;
    return !n || n >= block_floor;
}
bool Database::receipts_available(const Hash &id) {
    return has(id) && (!receipt_floor || header(id).number >= receipt_floor);
}
void Database::stage_snapshot(const std::vector<Header> &path) {
    // A full-sync restart can execute the contiguous prefix already on
    // disk. Keep the authenticated header order separate from cache files.
    bytes hashes;
    hashes.reserve(path.size() * 32);
    for (auto &h : path)
        hashes.append(h.hash.bytes, 32);
    put("snap-path", hashes);
}
void Database::save_snapshot_objects(std::span<const Data::value_type *const> rows,
                                     const std::unordered_set<Hash> &code_writes) {
    // Replaying cached proofs need not dirty identical objects. Repair
    // differing bytes and keep each code marker in its object's transaction.
    import_group([&] {
        for (auto *row : rows) {
            auto &[hash, value] = *row;
            put(ExecutionKey('s', hash).row(), value, upsert);
            if (code_writes.contains(hash))
                put(ExecutionKey('c', hash).row(), bytes{1}, upsert);
        }
    });
}
void Database::install_history_base(Database &source, const Header &head, const Hash &checkpoint,
                                    bool overlay, const Hash &parent_id) {
    require(head.number > 0 && header(tag("latest")).number == 0, "expected fresh history checkpoint");
    // BLOCKHASH needs the preceding 256 headers. Ommer validation needs
    // recent bodies as well, including an ommer previously seen on this path.
    const auto first = std::max<int64_t>(1, head.number - 255);
    const auto oldest = std::max<int64_t>(1, head.number - 6);
    auto id = head.hash;
    auto total = source.historical_difficulty(head);
    import_group([&] {
        for (auto n = head.number; n >= first; --n) {
            const auto h = source.header(id);
            require(h.number == n && source.canonical(n) == id &&
                        source.historical_difficulty(h) == total && total >= uint64_t(h.difficulty),
                    "disconnected checkpoint history");
            put(key('h', id), h.encode());
            mark(height(n), id);
            record_difficulty(h, total);
            if (n >= oldest) {
                auto block = source.block(id);
                require(block.h.hash == id, "inconsistent checkpoint block");
                auto encoded = source.receipts(id);
                verify_stored_roots(block, encoded);
                put(key('b', id), block.encode());
                put(key('r', id), encoded);
            }
            total -= uint64_t(h.difficulty);
            id = h.parent_hash;
        }
        if (first == 1)
            require(id == canonical(0) && total == historical_difficulty(header(id)),
                    "wrong checkpoint genesis");
        // Older archive readers must also recognize that history is partial.
        put("snapshot", rlp::encode_tuple(uint64_t(head.number), uint64_t(oldest)));
        // A portable base and an overlay are different on-disk formats.
        // Readers unaware of overlays must reject even a matching pin.
        if (parent_id != Hash{}) {
            require(overlay && source.history_source && !source.history_source->history_source &&
                        source.tag("history-overlay") == parent_id && head.number > source.state_floor,
                    "invalid history overlay parent");
            // A reader supporting just one source must reject this format
            // even if offered a portable file at the newer checkpoint.
            mark("history-pair", checkpoint);
            mark("history-parent", parent_id);
        } else
            mark(overlay ? "history-overlay" : "history-base", checkpoint);
        mark("latest", head.hash);
    });
    // Publish a self-contained SQLite file. A read-only WAL connection
    // can require sidecars even when all frames have been checkpointed.
    // The next writer switches back to WAL in the normal constructor.
    sql("PRAGMA journal_mode=DELETE");
}
static constexpr int64_t max_genesis_replay = 8192;
void Database::install_snapshot(const std::vector<Header> &path, size_t count, int64_t oldest,
                                const std::function<bytes(const Hash &)> &read,
                                std::span<const bytes> access_lists) {
    require(access_lists.size() <= std::min(count, snapshot_window),
            "unexpected snapshot access lists");
    const auto first_list = count - access_lists.size();
    auto &pivot = path.at(count - 1);
    require(path.front().number == 1 && !state_floor && header(tag("latest")).number == 0,
            "snapshot is only for initial sync");
    if (pivot.state_root != EMPTY_MPT_HASH)
        state().get(pivot.state_root);
    import_group([&] {
        for (size_t i = 0; i < count; ++i) {
            auto &h = path[i];
            put(key('h', h.hash), h.encode());
            if (i >= first_list) {
                const auto &bal = access_lists[i - first_list];
                require(h.rev >= Revision::AMSTERDAM && digest(bal) == h.bal,
                        "snapshot access list mismatch");
                put(key('a', h.hash), bal);
            }
            if (h.number < oldest)
                continue;
            // Cached bodies can have survived a crash or a previous run.
            auto raw = read(h.hash);
            auto b = Block::decode(raw, chain);
            require(b.h.hash == h.hash && ordered_root(b.txs) == h.tx_root &&
                        (h.rev < Revision::SHANGHAI ||
                         withdrawal_root(b.h.withdrawals) == h.withdrawal_root),
                    "cached snapshot body mismatch");
            put(key('b', h.hash), raw);
        }
        // The downloader persisted the proven range root and every
        // intermediate root. Only a successfully installed, untrimmed BAL
        // suffix can authorize later full execution from its parent.
        if (!oldest && pivot.number > max_genesis_replay && first_list && !access_lists.empty()) {
            const auto &base = path[first_list - 1];
            require(base.number == pivot.number - int64_t(access_lists.size()),
                    "unexpected snapshot recovery height");
            if (base.state_root != EMPTY_MPT_HASH)
                state().get(base.state_root);
            put("snap-base", rlp::encode_tuple(uint64_t(base.number), base.hash, pivot.hash));
        }
        put("snapshot", rlp::encode_tuple(uint64_t(pivot.number), uint64_t(oldest)));
        sql("DELETE FROM kv WHERE k=CAST('snap-path' AS BLOB)");
    });
    state_floor = pivot.number;
    receipt_floor = state_floor + 1;
    block_floor = oldest;
}
int64_t Database::snapshot_replay_floor() {
    if (!state_floor || block_floor || historical_archive || get("pruned") ||
        receipt_floor != state_floor + 1 || !get("snapshot"))
        return state_floor;
    if (state_floor <= max_genesis_replay)
        return 0;
    // Neither a cached trie node nor BAL presence alone authenticates a
    // complete parent state. Require the installation record for this pivot.
    auto record = get("snap-base");
    if (!record)
        return state_floor;
    uint64_t number;
    Hash base, pivot;
    try {
        auto fields = single_list(*record);
        if (!rlp::decode_multi(fields, number, base, pivot) || !fields.empty() ||
            number >= uint64_t(state_floor) || uint64_t(state_floor) - number > snapshot_window)
            return state_floor;
    } catch (const Invalid &) {
        return state_floor;
    }
    if (canonical(state_floor) != pivot || canonical(int64_t(number)) != base)
        return state_floor;
    const auto h = header(base);
    if (h.number != int64_t(number) || header(pivot).number != state_floor)
        return state_floor;
    if (h.state_root != EMPTY_MPT_HASH) {
        auto root = get(key('s', h.state_root));
        if (!root || digest(*root) != h.state_root)
            return state_floor;
    }
    return h.number;
}
void Database::clear_snapshot_replay() {
    sql("DELETE FROM kv WHERE k>=x'58' AND k<x'59' AND length(k)=34;"
        "DELETE FROM kv WHERE k IN (CAST('snap-replay' AS BLOB), CAST('snap-base' AS BLOB))");
}
int64_t Database::replay_snapshot_batch(unsigned jobs, std::stop_token stop) {
    constexpr int64_t batch_size = 8;
    const auto start = snapshot_replay_floor();
    require(start < state_floor && !prune_arrivals, "cannot replay this state boundary");
    auto progress = get("snap-replay");
    auto parent = header(progress ? fixed<Hash>(*progress) : canonical(start));
    require(parent.number >= start && parent.number < state_floor &&
                canonical(parent.number) == parent.hash &&
                (!progress || (parent.number > start && (parent.number - start) % batch_size == 0 &&
                               get(ExecutionKey('r', parent.hash).staged()))),
            "snapshot replay checkpoint left the canonical branch");
    const auto end = parent.number + std::min(batch_size, state_floor - parent.number);
    import_group([&] {
        // A private key prefix keeps intermediate trie objects, receipts and
        // access lists invisible to all readers, even after a crash.
        while (parent.number < end) {
            if (stop.stop_requested())
                throw Missing("snapshot replay stopped");
            const auto id = canonical(parent.number + 1);
            auto b = block(id);
            require(b.h.hash == id && b.h.parent_hash == parent.hash && !b.h.difficulty,
                    "bad retained snapshot block");
            auto ancestors = history(parent);
            Store s;
            s.load = [this](const Hash &id) {
                const ExecutionKey k('s', id);
                if (auto v = get(k.staged()))
                    return std::move(*v);
                return object(k.row());
            };
            auto result = execute(s, ancestors, parent, b, chain, jobs);
            execution_rows(b, result, s, [&](const auto &k, View v) { put(k.staged(), v); });
            parent = b.h;
        }
        if (stop.stop_requested())
            throw Missing("snapshot replay stopped");
        if (end < state_floor) {
            mark("snap-replay", parent.hash);
            return;
        }
        // Publish the verified interval and move its boundary together.
        // Only X-prefixed execution rows (s, c, r, f, a) can be promoted.
        // No head, finality or canonical index changes occur in this step.
        sql("INSERT OR REPLACE INTO kv(k,v) SELECT substr(k,2),v FROM kv "
            "WHERE k>=x'58' AND k<x'59' AND length(k)=34 "
            "AND substr(k,2,1) IN (x'73',x'63',x'72',x'66',x'61');"
            "DELETE FROM kv WHERE k=CAST('snapshot' AS BLOB)");
        if (start)
            put("snapshot", rlp::encode_tuple(uint64_t(start), uint64_t{0}));
        clear_snapshot_replay();
    });
    if (end == state_floor) {
        state_floor = start;
        receipt_floor = start ? start + 1 : 0;
    }
    return end;
}
bool Database::has_state_root(const Hash &root) {
    if (root == EMPTY_MPT_HASH)
        return true;
    if (fixture_base && (fixture_base->known.contains(root) || fixture_base->writes.contains(root))) {
        state().get(root);
        return true;
    }
    const ExecutionKey k('s', root);
    if (read_value(k.row(), [&](View raw) {
            if (digest(raw) != root)
                throw Missing("corrupt state root");
        }))
        return true;
    return history_source && history_source->has_state_root(root);
}
Store Database::state() {
    Store s;
    s.base = fixture_base;
    s.load = [this](const Hash &h) {
        const ExecutionKey k('s', h);
        if (!history_source)
            return object(k.row());
        // Only missing trie and code rows fall through. Local corruption
        // must fail the caller's digest check even if the source is intact.
        if (auto raw = get(k.row()))
            return std::move(*raw);
        auto *source = history_source;
        if (source->history_source) {
            if (auto raw = source->get(k.row()))
                return std::move(*raw);
            source = source->history_source;
        }
        return source->object(k.row());
    };
    return s;
}
Database::RpcReads::RpcReads(Database &database, Store &s, bool pending) : store(s) {
    // Callers resolve the tag and check retention first. Pending execution,
    // fixtures and in-flight writes must retain their own exact read sets.
    if (pending || s.base || s.witness_only || s.code_reads || !s.known.empty() ||
        !s.writes.empty() || (database.write && !sqlite3_get_autocommit(database.db)))
        return;
    // Writers have an exclusive connection and archives pin a read snapshot.
    // Drop old bytes after any local write, including pruning and triggers.
    const auto changes = sqlite3_total_changes64(database.db);
    if (changes != database.rpc_changes) {
        database.rpc_nodes.clear();
        database.rpc_capacity = 0;
        database.rpc_changes = changes;
    }
    owner = &database;
    store.known.swap(database.rpc_nodes);
    store.loaded_capacity = database.rpc_capacity;
}
Database::RpcReads::~RpcReads() {
    // Store::get verifies every miss. Never retain writes, failed reads or
    // oversized sets. Bound both hash-table entries and allocated byte buffers.
    if (!owner)
        return;
    owner->rpc_capacity = 0;
    if (!std::uncaught_exceptions() && store.writes.empty() && store.known.size() <= 4096 &&
        store.loaded_capacity <= (2u << 20)) {
        owner->rpc_nodes.swap(store.known);
        owner->rpc_capacity = store.loaded_capacity;
    }
}
void Database::prefetch_parent(Store &store, const Hash &id, size_t rows) {
    // execution_rows writes state and code markers before the receipt row.
    // On indexed tables new entries cluster near it. Reused rows may be
    // elsewhere. Row order is only a hint, never evidence of validity.
    constexpr size_t budget = 1u << 20;
    if (rows < 8 || rows > 4096 || store.base || store.witness_only || !store.load)
        return;
    if (!parent_range) {
        if (sqlite3_table_column_metadata(db, "main", "kv", "rowid", nullptr, nullptr, nullptr, nullptr,
                                          nullptr) != SQLITE_OK)
            return;
        constexpr auto select = "SELECT s.k,s.v FROM kv r CROSS JOIN kv s WHERE r.k=?1 "
                                "AND s.rowid>=r.rowid-?2 AND s.rowid<r.rowid "
                                "AND length(s.k)=33 AND length(s.v) BETWEEN 1 AND ?3";
        check(sqlite3_prepare_v2(db, select, -1, &parent_range, nullptr));
    }
    auto *raw = parent_range;
    const auto anchor = key('r', id);
    ResetBindings reset{raw};
    check(sqlite3_bind_blob(raw, 1, anchor.data(), int(anchor.size()), SQLITE_STATIC));
    check(sqlite3_bind_int(raw, 2, int(rows)));
    check(sqlite3_bind_int(raw, 3, int(budget)));
    Data batch;
    batch.reserve(rows);
    size_t remaining = budget;
    for (;;) {
        const auto rc = sqlite3_step(raw);
        if (rc == SQLITE_DONE)
            break;
        if (rc != SQLITE_ROW)
            check(rc);
        if (sqlite3_column_bytes(raw, 0) != 33)
            continue;
        const auto *k = static_cast<const uint8_t *>(sqlite3_column_blob(raw, 0));
        if (!k || k[0] != 's')
            continue;
        const auto size = size_t(sqlite3_column_bytes(raw, 1));
        if (size > remaining)
            break;
        const auto *v = static_cast<const uint8_t *>(sqlite3_column_blob(raw, 1));
        if (v && size) {
            batch.emplace(fixed<Hash>({k + 1, 32}), bytes(v, size));
            remaining -= size;
        }
    }
    if (!batch.empty()) {
        // Unverified bytes go through Store::get's ordinary demand-time hash
        // check. A missing key always falls back to the database.
        store.load = [point = std::move(store.load), batch = std::move(batch)](const Hash &h) mutable {
            auto entry = batch.extract(h);
            return entry ? std::move(entry.mapped()) : point(h);
        };
    }
}
std::optional<bytes> Database::bytecode(const Hash &hash) {
    if (hash == evmone::state::Account::EMPTY_CODE_HASH)
        return bytes{};
    auto value = get(key('s', hash));
    if (!value || value->empty() || (value->front() >= 0xc0 && !get(key('c', hash))))
        return {};
    if (digest(*value) != hash)
        throw Missing("damaged code");
    return value;
}
const Header *Database::cached_header(const Hash &id) const {
    auto index = header_hints[std::hash<Hash>{}(id) % header_hints.size()];
    const auto &slot = headers[index];
    return slot && slot->decoded.hash == id ? &slot->decoded : nullptr;
}
bool Database::has(const Hash &id) {
    return cached_header(id) || read_value(key('h', id), [](View) {});
}
const Header *Database::lookup_header(const Hash &id, bool retain_wire) {
    if (auto h = cached_header(id))
        return h;
    const Header *found = nullptr;
    read_value(key('h', id), [&](View encoded) {
        auto h = Header::decode(encoded, chain);
        if (h.hash != id)
            throw Missing("damaged header");
        const auto index = uint16_t(h.number % header_slots);
        auto entry = std::make_unique<HeaderEntry>(std::move(h), bytes{});
        // Header::decode consumed the complete canonical RLP and authenticated
        // these exact bytes. Copy before the SQLite statement is reset.
        if (retain_wire && encoded.size() <= header_wire_limit) {
            entry->wire = encoded;
            entry->authenticated_wire = true;
        }
        headers[index] = std::move(entry);
        header_hints[std::hash<Hash>{}(id) % header_hints.size()] = index;
        found = &headers[index]->decoded;
    });
    return found;
}
const Header &Database::require_header(const Hash &id, bool peer) {
    auto h = lookup_header(id, peer);
    if (!h)
        throw Missing("object unavailable in database");
    return *h;
}
std::optional<Header> Database::find_header(const Hash &id) {
    if (auto h = lookup_header(id, reuse_choice_headers && !historical_archive))
        return *h;
    return {};
}
Header Database::header(const Hash &id) {
    return require_header(id);
}
static void check_stored_block(const Hash &id, Block &b, const Chain &chain) {
    // A full block carries its own header. Match it to the lookup key
    // before using the body, including the prior ommers of a checkpoint.
    if (b.h.hash != id)
        throw Missing("damaged stored block");
    if (b.h.excess_blob_gas)
        b.h.blob_base_fee = compute_blob_gas_price(chain.at(b.h.timestamp).blob, *b.h.excess_blob_gas);
}
Block Database::block(const Hash &id) {
    return load_block(id, nullptr);
}
Block Database::load_block(const Hash &id, const HeaderEntry *hint) {
    Block b;
    if (!read_value(key('b', id), [&](View row) {
            if (reuse_choice_headers && hint && hint->authenticated_wire && hint->decoded.hash == id)
                b = Block::decode_attachment(row, chain, hint->decoded, hint->wire);
            else
                b = Block::decode(row, chain);
            check_stored_block(id, b, chain);
        }))
        throw Missing("object unavailable in database");
    return b;
}
bytes Database::peer_headers(const Hash &start, uint64_t limit, uint64_t skip, bool reverse,
                             size_t soft_limit) {
    if (!limit || !has(start))
        return {};
    // The node lock pins one fork choice for this entire reply. Only an
    // unchanged exclusive writer may reuse a previous height lookup.
    const auto tip = require_header(tag("latest")).number;
    const auto revision = peer_revision();
    auto at = [&](int64_t n) {
        if (n < 0 || n > tip)
            return Hash{};
        const auto &slot = headers[n % header_slots];
        if (revision >= 0 && slot && slot->canonical_at == revision && slot->decoded.number == n)
            return slot->decoded.hash;
        return tag(height(n));
    };
    auto header = &require_header(start, true);
    bool on_chain = at(header->number) == start;
    // Geth requests 512 contiguous headers for the sync skeleton. For sparse
    // queries, cap the total side-branch parent lookups as in GetAncestor.
    unsigned side_budget = 100;
    bytes out;
    for (auto left = std::min<uint64_t>(limit, 1024); left; --left) {
        const auto n = header->number;
        // The borrowed header and its encoding share a slot, so they are
        // replaced together on a competing branch, eviction or rollback.
        auto &entry = *headers[n % header_slots];
        if (on_chain)
            entry.canonical_at = revision;
        auto &wire = entry.wire;
        if (wire.empty()) {
            // A non-peer read can populate the decoded header first.
            auto encoded = header->encode();
            out += encoded;
            if (encoded.size() <= header_wire_limit)
                wire = std::move(encoded);
        } else {
            out += wire;
        }
        if (left == 1 || out.size() >= soft_limit || skip >= uint64_t(reverse ? n : INT64_MAX - n))
            break;
        const auto target = n + (reverse ? -int64_t(skip + 1) : int64_t(skip + 1));

        // A retained fork has no unique forward child. Follow and verify
        // each reverse link until a canonical ancestor permits a sparse jump.
        if (!on_chain) {
            if (!reverse)
                break;
            do {
                if (skip && !side_budget)
                    return out;
                // The next cache lookup can evict the borrowed header.
                const auto number = header->number;
                const auto parent = header->parent_hash;
                header = lookup_header(parent, true);
                if (!header || header->number != number - 1)
                    return out;
                if (skip) {
                    --side_budget;
                    on_chain = at(header->number) == header->hash;
                }
            } while (!on_chain && header->number > target);
            if (header->number == target)
                continue;
        }
        const auto hash = at(target);
        if (hash == Hash{})
            break;
        // The current canonical index authenticates the target hash. The
        // height slot can still match after a hash hint collision.
        const auto &slot = headers[target % header_slots];
        header = slot && slot->decoded.hash == hash ? &slot->decoded : &require_header(hash, true);
        if (header->number != target)
            throw Missing("wrong canonical header height");
    }
    return out;
}
bytes Database::peer_body(const Hash &id, bool check_available) {
    bytes out;
    append_peer_body(id, out, out.max_size(), check_available);
    return out;
}
bool Database::append_peer_body(const Hash &id, bytes &out, size_t room, bool check_available) {
    const auto start = out.size();
    // Only an unchanged exclusive writer can establish that the verified
    // row and its header are still present without reading both again.
    // Always consult the retention floor when it applies.
    const auto revision = check_available && !block_floor ? peer_revision() : -1;
    constexpr auto capacity = std::tuple_size_v<PeerBodies>;
    auto index = std::hash<Hash>{}(id) % capacity;
    PeerBody *hit = nullptr;
    if (peer_bodies) {
        // Entries are only overwritten or cleared together, so the first
        // empty slot ends a bounded search. Evict the home slot on overflow.
        for (size_t offset = 0; offset < 8; ++offset) {
            const auto probe = (index + offset) % capacity;
            auto *row = (*peer_bodies)[probe].get();
            if (row && row->id != id)
                continue;
            index = probe;
            hit = row;
            break;
        }
    }
    if (hit && revision >= 0 && hit->checked_at == revision) {
        if (hit->response.size() > room)
            return false;
        out += hit->response;
        return true;
    }
    auto convert = [&](View raw) {
        // A write, rollback or snapshot change requires an exact row match.
        if (hit && hit->block == raw) {
            hit->checked_at = revision;
            if (hit->response.size() <= room)
                out += hit->response;
            return;
        }
        // Validate the entire stored block before borrowing any fields.
        // The body is its canonical transaction, ommer and withdrawal lists
        // with a new outer length after removing the embedded header.
        const auto body = Block::checked_body_fields(raw, chain, id);
        auto prefix = rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(body.size());
        const auto size = prefix.size() + body.size();
        if (size > room)
            return;
        out += prefix;
        out.append(body);
        // Limit retained payloads to 8 MiB per serving database. Large
        // blocks still use the borrowed SQLite row without an input copy.
        if (raw.size() + size <= 8192) {
            if (!peer_bodies)
                peer_bodies = std::make_unique<PeerBodies>();
            (*peer_bodies)[index] =
                std::make_unique<PeerBody>(id, bytes{raw}, out.substr(start), revision);
        }
    };
    // Keep the binary lookup key on the stack until the statement resets.
    std::array<char, 33> b{'b'};
    std::memcpy(b.data() + 1, id.bytes, 32);
    if (check_available) {
        if (block_floor) {
            const auto *h = lookup_header(id);
            if (!h || (h->number && h->number < block_floor))
                return false;
        }
        // One indexed statement checks header existence without reading its
        // payload. A decoded header may outlive the row. LEFT JOIN distinguishes
        // an unknown hash from a missing block for a known header.
        if (!peer_rows)
            check(sqlite3_prepare_v2(db,
                                     "SELECT b.v FROM kv h LEFT JOIN kv b ON b.k=?2 "
                                     "WHERE h.k=?1",
                                     -1, &peer_rows, nullptr));
        std::array<uint8_t, 33> h{'h'};
        std::copy_n(id.bytes, 32, h.begin() + 1);
        ResetBindings reset{peer_rows};
        check(sqlite3_bind_blob(peer_rows, 1, h.data(), h.size(), SQLITE_STATIC));
        check(sqlite3_bind_blob(peer_rows, 2, b.data(), b.size(), SQLITE_STATIC));
        const auto rc = sqlite3_step(peer_rows);
        if (rc == SQLITE_DONE)
            return false;
        if (rc != SQLITE_ROW)
            check(rc);
        if (sqlite3_column_type(peer_rows, 0) == SQLITE_NULL)
            throw Missing("object unavailable in database");
        const auto n = sqlite3_column_bytes(peer_rows, 0);
        auto data = static_cast<const uint8_t *>(sqlite3_column_blob(peer_rows, 0));
        convert(n ? View{data, size_t(n)} : View{});
    } else {
        if (!read_value({b.data(), b.size()}, convert))
            throw Missing("object unavailable in database");
    }
    return out.size() != start;
}
std::optional<bytes> Database::access_list(const Hash &id) {
    auto encoded = get(key('a', id));
    // An Amsterdam genesis commits to the empty list. Its allocation is
    // installed directly, without an execution result to persist a BAL.
    if (!encoded && id == canonical(0) && header(id).bal == EmptyListHash)
        return bytes{0xc0};
    return encoded;
}
std::optional<bytes> Database::peer_access_list(const Hash &id) {
    // A write can replace or prune the list independently of its header.
    // Explicit transactions may neither reuse nor publish a cached result.
    const auto revision = peer_revision();
    constexpr auto capacity = std::tuple_size_v<PeerAccessLists>;
    auto index = std::hash<Hash>{}(id) % capacity;
    if (revision >= 0 && peer_access_lists) {
        // Each revision starts with a logically empty table. Stop at the
        // first stale slot, or replace the home slot on probe overflow.
        for (size_t offset = 0; offset < 8; ++offset) {
            const auto probe = (index + offset) % capacity;
            const auto &slot = (*peer_access_lists)[probe];
            if (slot.checked_at != revision) {
                index = probe;
                break;
            }
            if (slot.id == id)
                return slot.encoded;
        }
    }
    auto encoded = access_list(id);
    // A zero-length BLOB would omit a position. A stale list could make
    // the remote peer reject the whole reply. Never replay for a peer.
    if (!encoded || encoded->empty())
        return std::nullopt;
    const auto *h = lookup_header(id);
    if (!h || h->rev < Revision::AMSTERDAM || digest(*encoded) != h->bal)
        return std::nullopt;
    // At most 4 MiB of retained BAL payloads. Larger lists still serve in full.
    if (revision >= 0 && encoded->size() <= 4096) {
        if (!peer_access_lists)
            peer_access_lists = std::make_unique<PeerAccessLists>();
        (*peer_access_lists)[index] = {id, *encoded, revision};
    }
    return encoded;
}
static void check_senders(const Block &b, const std::optional<bytes> &data) {
    if (!b.txs.empty() && data && data->size() != 20 * b.txs.size())
        throw Missing("damaged sender index");
}
bytes Database::senders(const Block &b) {
    if (b.txs.empty())
        return {};
    auto data = get(key('f', b.h.hash));
    check_senders(b, data);
    return data ? std::move(*data) : bytes{}; // Recover the sender on older databases.
}
Json Database::block_reply(const Hash &id, bool list, std::string &encoded) {
    // As in Ethrex, key serialized replies by the resolved block hash and
    // response shape. Recheck every backing row before using a cached value.
    constexpr size_t limit = 16384; // Up to 8 MiB of retained bytes.
    const auto slot = 2 * (std::hash<Hash>{}(id) % (std::tuple_size_v<BlockReplies> / 2)) + list;
    const auto *prior = block_replies ? (*block_replies)[slot].get() : nullptr;
    auto saved = get(key('f', id));
    auto rows = list ? receipts(id) : bytes{};
    Block b;
    bytes raw;
    encoded.clear();
    auto read = [&](View row) {
        if (prior && prior->id == id && prior->block == row && prior->senders == saved &&
            prior->receipts == rows) {
            encoded = prior->json;
            return;
        }
        b = Block::decode(row, chain);
        check_stored_block(id, b, chain);
        if (row.size() + rows.size() + (saved ? saved->size() : 0) < limit)
            raw = bytes{row};
    };
    if (!read_value(key('b', id), read))
        throw Missing("object unavailable in database");
    if (!encoded.empty())
        return nullptr;
    check_senders(b, saved);
    const bytes empty;
    const auto &from = !b.txs.empty() && saved ? *saved : empty;
    auto result = list ? receipt_list(b, rows, from) : block_json(b, b.encoded_size(), true, &from);
    if (raw.empty())
        return result;
    encoded = result.dump();
    if (raw.size() + rows.size() + (saved ? saved->size() : 0) + encoded.size() <= limit) {
        if (!block_replies)
            block_replies = std::make_unique<BlockReplies>();
        (*block_replies)[slot] = std::make_unique<BlockReply>(
            id, std::move(raw), std::move(saved), std::move(rows), encoded);
    }
    return nullptr;
}
bytes Database::receipts(const Hash &id) {
    return object(key('r', id));
}
bool Database::visit_receipts(const Hash &id, const std::function<bool(View)> &consume) {
    bool accepted = false;
    if (!read_value(key('r', id), [&](View row) { accepted = consume(row); }))
        throw Missing("object unavailable in database");
    return accepted;
}
// Only ETH/70+ continuations use this probe. On ordinary requests the
// existing row visitor runs without an extra query or storage allocation.
std::optional<bytes> Database::receipt_suffix(const Hash &id, uint64_t first) {
    // Keep the work bounded even for arbitrarily large peer offsets. The
    // normal contiguous reader handles long scans and WITHOUT ROWID stores.
    if (!first || first > 4096 ||
        sqlite3_table_column_metadata(db, "main", "kv", "rowid", nullptr, nullptr, nullptr, nullptr,
                                      nullptr) != SQLITE_OK)
        return {};
    const auto k = key('r', id);
    sqlite3_stmt *raw = nullptr;
    // Selecting v directly would materialize the whole overflow chain.
    check(sqlite3_prepare_v2(db, "SELECT rowid FROM kv WHERE k=?1 AND length(v)>=1048576", -1, &raw,
                             nullptr));
    std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> statement(raw, sqlite3_finalize);
    check(sqlite3_bind_blob(raw, 1, k.data(), int(k.size()), SQLITE_STATIC));
    auto rc = sqlite3_step(raw);
    if (rc == SQLITE_DONE)
        return {};
    if (rc != SQLITE_ROW)
        check(rc);
    // Hold the statement open through all blob reads, so the rowid and
    // content belong to the same read transaction. No view escapes.
    sqlite3_blob *value = nullptr;
    check(sqlite3_blob_open(db, "main", "kv", "v", sqlite3_column_int64(raw, 0), 0, &value));
    std::unique_ptr<sqlite3_blob, decltype(&sqlite3_blob_close)> blob(value, sqlite3_blob_close);
    const int size = sqlite3_blob_bytes(value);
    const int pos = receipt_suffix_start(size, first, [&](uint8_t *dst, int n, int offset) {
        check(sqlite3_blob_read(value, dst, n, offset));
    });
    // A large remaining range is cheaper to serve from the normal visitor.
    const auto remaining = size - pos;
    if (remaining > 1 << 20)
        return {};
    auto result = rlp::internal::encode_length<rlp::SHORT_LIST_BASE>(remaining);
    const auto start = result.size();
    if (remaining) {
        result.resize(start + remaining);
        check(sqlite3_blob_read(value, result.data() + start, remaining, pos));
    }
    return result;
}
History Database::history(const Header &parent) {
    History path;
    path.hashes.emplace(parent.number, parent.hash);
    path.oldest = parent.number;
    path.parent_of = [this](const Hash &hash, int64_t number) {
        const auto &child = require_header(hash);
        if (child.number != number)
            throw Missing("disconnected stored ancestor");
        return child.parent_hash;
    };
    return path;
}
Hash Database::canonical(int64_t n) {
    const auto tip = require_header(tag("latest")).number;
    return n < 0 || n > tip ? Hash{} : tag(height(n));
}
void Database::import_group(const std::function<void()> &write_blocks) {
    if (!write)
        throw Missing("read-only database");
    transact(begin_write);
    try {
        write_blocks();
        transact(commit_write);
    } catch (...) {
        // A historical lookup in this group can have cached a header that
        // will no longer exist after rollback.
        for (auto &h : headers)
            h.reset();
        if (!sqlite3_get_autocommit(db))
            sql("ROLLBACK");
        throw;
    }
}
bool Database::inclusion_satisfied(const Hash &id) {
    auto row = get(key('i', id));
    // A known valid head without an Engine list has no inclusion constraints.
    if (!row)
        return true;
    if (row->size() != 1 || row->front() > 1)
        throw Missing("damaged inclusion result");
    return row->front() != 0;
}
void Database::save(const Block &b, const Result &result, const Store &s, Hash config,
                    std::optional<bool> inclusion) {
    const auto &h = b.h;
    // Automatic pruning yields the node lock while marking. Record even
    // side-branch additions before a write, so the sweep cannot miss a root.
    // An aborted import group leaves no header and is ignored on catch-up.
    if (prune_arrivals)
        prune_arrivals->push_back(h.hash);
    auto persist = [&] {
        // Restart or validation-cache eviction can also cause full execution
        // of a known payload. Leave identical records in place while still
        // inserting missing rows and repairing changed bytes.
        auto *const records = !historical_archive && h.number > 0 ? upsert : nullptr;
        execution_rows(
            b, result, s,
            [&](const auto &k, View v) { put(k.row(), v, k.row().front() == 's' ? upsert : records); },
            historical_archive);
        // The first RLP item is the exact header persisted in the header index.
        const auto raw = b.encode();
        auto fields = single_list(raw);
        put(key('h', h.hash), take(fields).raw, records);
        put(key('b', h.hash), raw, records);
        // Keep the last validated V6 outcome with its block across reorgs.
        // Sync imports without an inclusion list preserve any existing result.
        if (inclusion)
            put(key('i', h.hash), bytes{uint8_t(*inclusion)});
        if (h.number == 0) {
            mark("config", config);
            mark(height(0), h.hash);
            for (auto k : {"latest", "safe", "finalized"})
                mark(k, h.hash);
        }
    };
    if (sqlite3_get_autocommit(db))
        import_group(persist);
    else
        persist();
}
Hash Database::transaction_block(const Hash &id, std::optional<size_t> *index) {
    auto value = get(key('t', id));
    if (!value)
        return {};
    // Older databases stored only the owner block hash. Those rows continue
    // to use the linear search until the block is attached again.
    if (value->size() != 32 && value->size() != 36)
        throw Missing("damaged transaction index");
    if (index) {
        index->reset();
        if (value->size() == 36)
            *index = intx::be::unsafe::load<uint32_t>(value->data() + 32);
    }
    auto hash = fixed<Hash>(View{*value}.substr(0, 32));
    if (hash == Hash{} || canonical(header(hash).number) != hash)
        return {};
    return hash;
}
Database::Choice Database::choose(const Header &head, const Hash &safe, const Hash &finalized,
                                  bool ignore_finalized_ancestor) {
    return apply_choice(head, safe, finalized, ignore_finalized_ancestor, {});
}
void Database::publish_history(std::span<const Block> imported) {
    require(!imported.empty() && historical_archive && write && !sqlite3_get_autocommit(db),
            "expected active history import");
    apply_choice(imported.back().h, {}, {}, false, imported);
}
Database::Choice Database::apply_choice(const Header &head, const Hash &safe, const Hash &finalized,
                                        bool ignore_finalized_ancestor,
                                        std::span<const Block> imported) {
    // Walk the candidate branch only as far as the common canonical ancestor.
    struct Point {
        int64_t number;
        Hash hash;
        explicit Point(const Header &h) : number(h.number), hash(h.hash) {}
    };
    const Point previous{header(tag("latest"))};
    const auto final_id = tag("finalized");
    const auto old_final = final_id == previous.hash ? previous : Point{header(final_id)};
    // Use the same durable labels for the Engine stale-head check, branch
    // validation and the caller's reorg accounting. Never cache them across requests.
    if (ignore_finalized_ancestor && head.number < old_final.number && head.number <= previous.number &&
        tag(height(head.number)) == head.hash)
        return {previous.hash, {}, true};
    // Store only hashes from head down to (but excluding) the common
    // ancestor. Check every height before using its distance from the head.
    std::vector<Hash> path;
    // As in Ethrex fork choice, a direct child needs just one attachment.
    // Check the durable height mapping as well as the tip label. A mismatch
    // takes the normal branch walk, which may have to repair that mapping.
    auto common = previous;
    const bool direct = head.number > 0 && head.number - 1 == previous.number &&
                        head.parent_hash == previous.hash &&
                        tag(height(previous.number)) == previous.hash;
    if (direct) {
        path.push_back(head.hash);
    } else {
        common = Point{head};
        auto parent = head.parent_hash;
        while (common.number > previous.number || tag(height(common.number)) != common.hash) {
            require(common.number > 0, "fork has no common genesis");
            path.push_back(common.hash);
            const auto h = header(parent);
            if (h.number != common.number - 1)
                throw Missing("nonconsecutive forkchoice headers");
            common = Point{h};
            parent = h.parent_hash;
        }
    }
    auto ancestor = [&](const Hash &id) {
        if (direct && id == previous.hash)
            return previous;
        auto h = find_header(id);
        require(h.has_value(), "unknown forkchoice checkpoint");
        require(h->number <= head.number, "checkpoint ahead of head");
        auto candidate =
            h->number <= common.number ? tag(height(h->number)) : path.at(head.number - h->number);
        require(id == candidate, "checkpoint off branch");
        return Point{*h};
    };
    auto f = finalized == Hash{} ? old_final : ancestor(finalized);
    auto a = safe == Hash{} || safe == finalized ? f : ancestor(safe);
    if (state_floor &&
        (head.number < state_floor || (previous.number >= state_floor && common.number < state_floor)))
        throw RpcError(-38006, "forkchoice predates retained state");
    // Inconsistent supplied checkpoints are invalid even on a deep fork.
    if (common.number < old_final.number)
        throw RpcError(-38006, "Reorg crosses finalized checkpoint");
    // The CL may revise its labels on the same branch. Do not rewrite finalized history.
    require(a.number >= f.number, "inconsistent finality");
    const bool safe_genesis = safe != Hash{} && a.number == 0;
    const bool finalized_genesis = finalized != Hash{} && f.number == 0;
    // Repeated Engine updates still validate every checkpoint above. Only
    // skip publication if all requested labels, including explicit genesis
    // markers, are already durable. No canonical path or events can change.
    if (!historical_archive && path.empty() && sqlite3_get_autocommit(db) &&
        previous.hash == head.hash && f.hash == old_final.hash && a.hash == tag("safe") &&
        (!safe_genesis || tag("safe-genesis") == a.hash) &&
        (!finalized_genesis || tag("finalized-genesis") == f.hash))
        return {previous.hash, {}};
    // Save old branch identities before replacing the canonical index.
    // Listeners only see these changes after the forkchoice commit.
    auto journal = events.lock();
    std::vector<Hash> removed;
    if (journal) {
        auto keep = EventLog::capacity - std::min(path.size(), EventLog::capacity);
        auto retained = std::min<int64_t>(previous.number - common.number, int64_t(keep));
        for (auto n = common.number + retained; n > common.number; --n)
            removed.push_back(tag(height(n)));
    }
    std::vector<bytes> detached;
    // Bound the amount reinserted into the local pool after a reorg.
    size_t detached_bytes = 0;
    for (auto n = common.number; n < previous.number && detached_bytes < 7000000; ++n) {
        auto old = block(tag(height(n + 1)));
        for (auto &tx : old.txs) {
            detached_bytes += tx.size();
            if (detached_bytes <= 7000000)
                detached.push_back(std::move(tx));
        }
    }
    // The offline importer publishes a strict extension in the same durable
    // transaction as its blocks. Live fork choice owns a separate commit so
    // event listeners cannot observe an uncommitted change.
    const bool importing = historical_archive && write && !sqlite3_get_autocommit(db);
    if (importing)
        require(!journal && common.hash == previous.hash && safe == Hash{} && finalized == Hash{} &&
                    imported.size() == path.size(),
                "expected historical extension");
    else
        transact(begin_write);
    try {
        // A rewind keeps detached transaction locations on disk. A later
        // extension can reattach them even when this choice removes no
        // blocks. Keep exact locations and repair changed or legacy rows.
        auto *const index_write = historical_archive ? nullptr : upsert;
        auto number = head.number;
        for (const auto &id : path) {
            const auto n = number--;
            mark(height(n), id);
            if (n < block_floor)
                continue;
            // As in Geth's writeHeadBlock, reuse the selected head. Still
            // reread the persisted block and require identical header bytes.
            const auto *hint = reuse_choice_headers && direct && !historical_archive
                                   ? headers[n % header_slots].get()
                                   : nullptr;
            auto attached = load_block(id, hint);
            if (importing) {
                // block() authenticates the header and ommers. Compare the
                // other two lists with the executed block before indexing.
                const auto &expected = imported.back();
                imported = imported.first(imported.size() - 1);
                auto same_withdrawal = [](const Withdrawal &x, const Withdrawal &y) {
                    return x.index == y.index && x.validator_index == y.validator_index &&
                           x.recipient == y.recipient && x.amount_in_gwei == y.amount_in_gwei;
                };
                require(expected.h.number == n && expected.h.hash == id &&
                            attached.txs == expected.txs &&
                            std::ranges::equal(attached.h.withdrawals, expected.h.withdrawals,
                                               same_withdrawal),
                        "changed history block");
            }
            uint8_t location[36];
            std::copy_n(id.bytes, 32, location);
            for (size_t i = 0; i < attached.txs.size(); ++i) {
                intx::be::unsafe::store(location + 32, uint32_t(i));
                put(key('t', transaction_id(attached.txs[i])), {location, sizeof(location)},
                    index_write);
            }
        }
        if (!previous.number && head.number)
            sql("DELETE FROM kv WHERE k=CAST('snap-path' AS BLOB)");
        mark_heads(head.hash, a.hash, f.hash);
        // Distinguish an explicit genesis checkpoint from the startup
        // anchor. Keep the distinction atomic with the fork-choice labels.
        if (safe_genesis)
            mark("safe-genesis", a.hash);
        if (finalized_genesis)
            mark("finalized-genesis", f.hash);
        if (!importing)
            transact(commit_write);
    } catch (...) {
        // A failed commit or trigger may have rolled the transaction back.
        // Preserve the original SQLite error in that case.
        if (!importing && !sqlite3_get_autocommit(db))
            sql("ROLLBACK");
        throw;
    }
    if (journal) {
        // A large initial sync or reorg can exceed the entire journal.
        // Advance dropped cursors too, so observers detect the gap.
        auto added = std::min(path.size(), EventLog::capacity);
        auto dropped =
            uint64_t(previous.number - common.number) - removed.size() + (path.size() - added);
        if (dropped) {
            journal->rows.clear();
            journal->bytes_kept = 0;
            journal->next += dropped;
        }
        for (const auto &id : removed)
            journal->add({ChainEvent::Removed, id, {}});
        while (added)
            journal->add({ChainEvent::Added, path[--added], {}});
    }
    return {previous.hash, std::move(detached)};
}
} // namespace eth
