#include "node.hpp"

namespace eth {
namespace {
std::string key(char kind, const Hash &hash) {
    return std::string(1, kind) + std::string(reinterpret_cast<const char *>(hash.bytes), 32);
}
std::string height(int64_t n) {
    return "n" + std::to_string(n);
}
uint64_t number(const Json &j, const char *k, uint64_t fallback = 0) {
    return j.contains(k) ? u64(j.at(k)) : fallback;
}
} // namespace
Chain Chain::from_config(const Json &cfg, bool orbit_test) {
    Chain c;
    c.id = u64(cfg.at("chainId"));
    require(number(cfg, "terminalTotalDifficulty") == 0 && number(cfg, "londonBlock") == 0,
            "need post-Merge genesis");
    if (orbit_test) {
        require(c.id == 708091751 && u64(cfg.at("bogotaTime")) == 0 &&
                    u64(cfg.at("amsterdamTime")) == 0 && u64(cfg.at("bpo2Time")) == 0 &&
                    field<Address>(cfg.at("depositContractAddress")) == DEPOSIT_CONTRACT_ADDRESS,
                "expected orb-devnet-1 configuration");
        c.orbit_devnet_1 = true;
    } else
        require(!cfg.contains("bogotaTime"), "Bogota not supported");
    c.shanghai = number(cfg, "shanghaiTime", UINT64_MAX);
    c.cancun = number(cfg, "cancunTime", UINT64_MAX);
    c.prague = number(cfg, "pragueTime", UINT64_MAX);
    c.osaka = number(cfg, "osakaTime", UINT64_MAX);
    c.bpo1 = number(cfg, "bpo1Time", UINT64_MAX);
    c.bpo2 = number(cfg, "bpo2Time", UINT64_MAX);
    c.amsterdam = number(cfg, "amsterdamTime", UINT64_MAX);
    require(c.shanghai <= c.cancun && c.cancun <= c.prague && c.prague <= c.osaka &&
                c.osaka <= c.amsterdam && c.osaka <= c.bpo1 && c.bpo1 <= c.bpo2,
            "bad fork order");
    if (cfg.contains("blobSchedule")) {
        for (auto &[name, b] : cfg.at("blobSchedule").items()) {
            auto t = number(cfg, (name + "Time").c_str(), UINT64_MAX);
            if (t == UINT64_MAX)
                continue;
            auto p = c.at(t).blob;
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
    h.rev = c.at(h.timestamp).rev;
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
    h.base_fee = number(j, "baseFeePerGas", 1000000000);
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
Database::Database(const std::string &path, bool read_only) {
    try {
        int flags = read_only ? SQLITE_OPEN_READONLY : SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE;
        check(sqlite3_open_v2(path.c_str(), &db, flags, nullptr));
        if (read_only)
            sql("BEGIN");
        else
            sql("PRAGMA locking_mode=EXCLUSIVE; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;"
                "CREATE TABLE IF NOT EXISTS kv(k BLOB PRIMARY KEY, v BLOB NOT NULL) WITHOUT ROWID;");
        check(sqlite3_prepare_v2(db, "SELECT v FROM kv WHERE k=?", -1, &query, nullptr));
        if (!read_only)
            check(sqlite3_prepare_v2(db, "INSERT OR REPLACE INTO kv VALUES(?,?)", -1, &write, nullptr));
    } catch (...) {
        sqlite3_finalize(query);
        sqlite3_finalize(write);
        sqlite3_close(db);
        throw;
    }
}
Database::~Database() {
    sqlite3_finalize(query);
    sqlite3_finalize(write);
    sqlite3_close(db);
}
std::optional<bytes> Database::get(const std::string &k) {
    sqlite3_reset(query);
    check(sqlite3_bind_blob(query, 1, k.data(), int(k.size()), SQLITE_TRANSIENT));
    int rc = sqlite3_step(query);
    if (rc == SQLITE_DONE)
        return {};
    if (rc != SQLITE_ROW)
        check(rc);
    auto n = sqlite3_column_bytes(query, 0);
    auto p = static_cast<const uint8_t *>(sqlite3_column_blob(query, 0));
    bytes value;
    if (n)
        value.assign(p, n);
    sqlite3_reset(query);
    return value;
}
bytes Database::object(const std::string &k) {
    auto v = get(k);
    if (!v)
        throw Missing("object unavailable in database");
    return std::move(*v);
}
void Database::put(const std::string &k, View v) {
    if (!write)
        throw Missing("read-only database");
    sqlite3_reset(write);
    check(sqlite3_bind_blob(write, 1, k.data(), int(k.size()), SQLITE_TRANSIENT));
    check(sqlite3_bind_blob(write, 2, v.data(), int(v.size()), SQLITE_TRANSIENT));
    int rc = sqlite3_step(write);
    sqlite3_reset(write);
    if (rc != SQLITE_DONE)
        check(rc);
}
void Database::mark(const std::string &k, const Hash &h) {
    put(k, {h.bytes, 32});
}
Hash Database::tag(const std::string &name) {
    auto v = get(name);
    return v ? fixed<Hash>(*v) : Hash{};
}
Header Database::start(const Json &spec, bool orbit_test) {
    chain = Chain::from_config(spec.at("config"), orbit_test);
    if (orbit_test)
        sql("PRAGMA cache_size=-262144; PRAGMA mmap_size=536870912;");
    auto text = spec.dump();
    auto fingerprint = keccak256({reinterpret_cast<const uint8_t *>(text.data()), text.size()});
    if (auto old = get("config")) {
        require(fixed<Hash>(*old) == fingerprint, "genesis or configuration mismatch");
        return header(canonical(0));
    }
    Store s;
    Block b;
    b.h = genesis(spec, s, chain);
    save(b, {}, s, fingerprint);
    return b.h;
}
Store Database::state() {
    Store s;
    s.load = [this](const Hash &h) { return object(key('s', h)); };
    return s;
}
std::unique_ptr<Header> &Database::header_slot(const Hash &id) {
    return headers[std::hash<Hash>{}(id) % headers.size()];
}
bool Database::has(const Hash &id) {
    auto &slot = header_slot(id);
    return (slot && slot->hash == id) || get(key('h', id)).has_value();
}
Header Database::header(const Hash &id) {
    auto &slot = header_slot(id);
    if (slot && slot->hash == id)
        return *slot;
    auto h = Header::decode(object(key('h', id)), chain);
    if (h.hash != id)
        throw Missing("damaged header");
    slot = std::make_unique<Header>(h);
    return h;
}
Block Database::block(const Hash &id) {
    auto b = Block::decode(object(key('b', id)), chain);
    if (b.h.excess_blob_gas)
        b.h.blob_base_fee = compute_blob_gas_price(chain.at(b.h.timestamp).blob, *b.h.excess_blob_gas);
    return b;
}
std::optional<bytes> Database::access_list(const Hash &id) {
    return get(key('a', id));
}
bytes Database::senders(const Block &b) {
    if (b.txs.empty())
        return {};
    auto data = get(key('f', b.h.hash));
    if (!data)
        return {}; // Existing databases recover the sender on demand.
    if (data->size() != 20 * b.txs.size())
        throw Missing("damaged sender index");
    return std::move(*data);
}
bytes Database::receipts(const Hash &id) {
    return object(key('r', id));
}
History Database::history(const Header &parent) {
    History path;
    path.hashes.emplace(parent.number, parent.hash);
    path.oldest = parent.number;
    path.parent_of = [this](const Hash &hash, int64_t number) {
        auto child = header(hash);
        if (child.number != number)
            throw Missing("disconnected stored ancestor");
        return child.parent_hash;
    };
    return path;
}
Hash Database::canonical(int64_t n) {
    auto tip = header(tag("latest"));
    return n < 0 || n > tip.number ? Hash{} : tag(height(n));
}
void Database::save(const Block &b, const Result &result, const Store &s, Hash config) {
    const auto &h = b.h;
    if (!write)
        throw Missing("read-only database");
    sql("BEGIN IMMEDIATE");
    try {
        for (auto &[hash, value] : s.writes)
            put(key('s', hash), value);
        put(key('h', h.hash), h.encode());
        put(key('b', h.hash), b.encode());
        bytes data;
        for (auto &r : result.receipts) {
            if (r.front() < 0x80)
                data += rlp::encode(r);
            else
                data += r;
        }
        put(key('r', h.hash), list(data));
        if (!result.senders.empty())
            put(key('f', h.hash), result.senders);
        if (!result.bal.empty())
            put(key('a', h.hash), result.bal);
        if (h.number == 0) {
            mark("config", config);
            mark(height(0), h.hash);
            for (auto k : {"latest", "safe", "finalized"})
                mark(k, h.hash);
        }
        sql("COMMIT");
    } catch (...) {
        sql("ROLLBACK");
        throw;
    }
}
Hash Database::transaction_block(const Hash &id) {
    auto hash = tag(key('t', id));
    if (hash == Hash{} || canonical(header(hash).number) != hash)
        return {};
    return hash;
}
std::vector<bytes> Database::choose(const Header &head, const Hash &safe, const Hash &finalized) {
    // Walk the candidate branch only as far as the common canonical ancestor.
    const auto previous = header(tag("latest"));
    const auto old_final = header(tag("finalized"));
    std::vector<Header> path;
    auto common = head;
    while (common.number > previous.number || tag(height(common.number)) != common.hash) {
        require(common.number > 0, "fork has no common genesis");
        path.push_back(common);
        common = header(common.parent_hash);
    }
    auto ancestor = [&](const Hash &id) {
        require(has(id), "unknown forkchoice checkpoint");
        auto h = header(id);
        require(h.number <= head.number, "checkpoint ahead of head");
        auto candidate =
            h.number <= common.number ? tag(height(h.number)) : path.at(head.number - h.number).hash;
        require(id == candidate, "checkpoint off branch");
        return h;
    };
    auto f = finalized == Hash{} ? old_final : ancestor(finalized);
    auto a = safe == Hash{} ? f : ancestor(safe);
    // Inconsistent supplied checkpoints are invalid even on a deep fork.
    if (common.number < old_final.number)
        throw RpcError(-38006, "Reorg crosses finalized checkpoint");
    // The CL may revise its labels on the same branch. Do not rewrite finalized history.
    require(a.number >= f.number, "inconsistent finality");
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
    sql("BEGIN IMMEDIATE");
    try {
        for (auto &h : path) {
            mark(height(h.number), h.hash);
            auto attached = block(h.hash);
            for (auto &tx : attached.txs)
                mark(key('t', transaction_id(tx)), h.hash);
        }
        mark("latest", head.hash);
        mark("safe", a.hash);
        mark("finalized", f.hash);
        sql("COMMIT");
    } catch (...) {
        sql("ROLLBACK");
        throw;
    }
    return detached;
}
} // namespace eth
