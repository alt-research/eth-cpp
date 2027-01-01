#include "world.hpp"

namespace eth {
namespace {
bytes encode_record(const Record &rec) {
    return rlp::encode_tuple(rec.info.nonce, rec.info.balance, rec.storage, rec.info.code_hash);
}
bytes slot_value(const Bytes32 &value) {
    if (value == Bytes32{})
        return {};
    return rlp::encode(rlp::trim(value.bytes));
}
Hash storage_root(Store &store, const Hash &root,
                  const std::unordered_map<Bytes32, Bytes32> &dirty) {
    std::vector<Edit> slots;
    slots.reserve(dirty.size());
    for (auto &[k, v] : dirty)
        slots.push_back({slot_path(k), slot_value(v)});
    return update(store, root, slots);
}
} // namespace
std::optional<Record> read_account(Store &s, const Hash &root, const Address &address,
                                   std::vector<bytes> *proof) {
    auto raw = lookup(s, root, path_of(address), proof);
    if (raw.empty())
        return {};
    Record r;
    auto body = single_list(raw);
    require(rlp::decode_multi(body, r.info.nonce, r.info.balance, r.storage, r.info.code_hash) &&
                body.empty(),
            "bad account");
    r.info.has_storage = r.storage != EMPTY_MPT_HASH;
    return r;
}
Bytes32 read_slot(Store &s, const Hash &root, const Bytes32 &k, std::vector<bytes> *proof) {
    if (root == EMPTY_MPT_HASH)
        return {};
    auto raw = lookup(s, root, slot_path(k), proof);
    if (raw.empty())
        return {};
    View v = raw;
    uint256 n;
    require(rlp::decode(v, n) && v.empty() && n != 0, "bad storage");
    return intx::be::store<Bytes32>(n);
}
Hash allocate(Store &s, const Json &alloc) {
    require(alloc.is_object(), "expected allocation");
    std::vector<Edit> rows;
    rows.reserve(alloc.size());
    for (auto &[address, a] : alloc.items()) {
        Record rec;
        if (a.contains("balance"))
            rec.info.balance = quantity(a.at("balance"));
        if (a.contains("nonce"))
            rec.info.nonce = u64(a.at("nonce"));
        if (a.contains("code"))
            rec.info.code_hash = s.save_code(data_of(a.at("code")));
        if (a.contains("storage")) {
            std::vector<Edit> slots;
            for (auto &[slot, val] : a.at("storage").items()) {
                auto n = quantity(val);
                if (n != 0)
                    slots.push_back(
                        {slot_path(intx::be::store<Bytes32>(quantity(slot))), rlp::encode(n)});
            }
            rec.storage = update(s, EMPTY_MPT_HASH, slots);
        }
        rows.push_back({path_of(fixed<Address>(unhex(address))), encode_record(rec)});
    }
    return update(s, EMPTY_MPT_HASH, rows);
}
World::Cached &World::access(const Address &a) const {
    auto [it, added] = accounts.try_emplace(a);
    if (added)
        it->second.record = read_account(store, root, a);
    return it->second;
}
std::optional<StateView::Account> World::get_account(const Address &a) const noexcept {
    return checked([&]() -> std::optional<Account> {
        auto &r = access(a).record;
        if (!r)
            return {};
        return r->info;
    });
}
bytes World::get_account_code(const Address &a) const noexcept {
    return checked([&]() -> bytes {
        auto &r = access(a).record;
        if (!r || r->info.code_hash == evmone::state::Account::EMPTY_CODE_HASH)
            return {};
        if (store.code_reads)
            store.code_reads->insert(r->info.code_hash);
        return store.get(r->info.code_hash);
    });
}
void World::remember_code(const Hash &hash, View code) const noexcept {
    if (!store.witness_only || failure)
        return;
    // The EVM just computed this hash. The bytes stay valid evidence even
    // if an enclosing call reverts. Account changes still follow the journal.
    try {
        if (!store.writes.contains(hash))
            store.known.try_emplace(hash, code);
    } catch (...) {
        failure = std::current_exception();
    }
}
Bytes32 World::get_storage(const Address &a, const Bytes32 &k) const noexcept {
    return checked([&]() -> Bytes32 {
        auto &c = access(a);
        if (!c.record)
            return {};
        if (auto it = c.dirty.find(k); it != c.dirty.end())
            return it->second;
        auto [it, added] = c.slots.try_emplace(k);
        if (added)
            it->second = read_slot(store, c.record->storage, k);
        return it->second;
    });
}
// Confined to the scratch World and Store of a simulation.
void World::overrides(const Json &items) {
    require(items.is_object(), "expected account overrides");
    for (auto &[address, options] : items.items()) {
        require(options.is_object() && !(options.contains("state") && options.contains("stateDiff")),
                "incompatible state overrides");
        auto &c = access(fixed<Address>(unhex(address)));
        if (!c.record)
            c.record.emplace();
        auto &r = *c.record;
        for (auto &[key, value] : options.items()) {
            if (key == "balance")
                r.info.balance = quantity(value);
            else if (key == "nonce")
                r.info.nonce = u64(value);
            else if (key == "code")
                r.info.code_hash = store.save_code(data_of(value));
            else if (key == "state" || key == "stateDiff") {
                require(value.is_object(), "invalid storage override");
                if (key == "state") {
                    c.slots.clear();
                    c.dirty.clear();
                    r.storage = EMPTY_MPT_HASH;
                    r.info.has_storage = false;
                }
                for (auto &[slot, v] : value.items()) {
                    auto word = field<Bytes32>(v);
                    c.dirty[fixed<Bytes32>(unhex(slot))] = word;
                    if (word != Bytes32{})
                        r.info.has_storage = true;
                }
            } else
                throw Invalid("unknown state override");
        }
        c.changed = true;
    }
}
void World::apply(const StateDiff &d) {
    check();
    for (auto &a : d.deleted_accounts) {
        auto &c = accounts[a];
        c = {};
        c.changed = true;
    }
    for (auto &m : d.modified_accounts) {
        auto &c = access(m.addr);
        // Deployment replaces the entire storage trie, including unread slots
        // and writes from earlier transactions. The diff carries the balance.
        if (m.reset_storage)
            c = {};
        // evmone reports balances and nonces for loaded accounts even when
        // unchanged. An absent account being created must still enter the trie.
        if (c.record && !m.code && m.modified_storage.empty() && c.record->info.nonce == m.nonce &&
            c.record->info.balance == m.balance)
            continue;
        if (!c.record)
            c.record.emplace();
        auto &info = c.record->info;
        info.nonce = m.nonce;
        info.balance = m.balance;
        // Clearing code still changes the account. Empty bytecode has a
        // well-known hash and is never fetched from the object store.
        if (m.code)
            info.code_hash =
                m.code->empty() ? evmone::state::Account::EMPTY_CODE_HASH : store.save_code(*m.code);
        for (auto &[k, v] : m.modified_storage) {
            c.dirty[k] = v;
            if (v != Bytes32{})
                info.has_storage = true;
        }
        c.changed = true;
    }
}
std::optional<Record> World::account_record(const Address &address) const {
    check();
    const auto &c = access(address);
    auto record = c.record;
    if (record && !c.dirty.empty()) {
        Store scratch;
        scratch.base = &store;
        // A write may need trie nodes the replay has not read yet.
        scratch.load = [this](const Hash &key) { return store.get(key); };
        record->storage = storage_root(scratch, record->storage, c.dirty);
        record->info.has_storage = record->storage != EMPTY_MPT_HASH;
    }
    return record;
}
Hash World::checkpoint() {
    // Later transactions need the generated storage nodes even in witness
    // mode. The serial commit keeps them in the block's shared Store.
    root = commit(1);
    // Adjacent transactions often share the beneficiary, sender or contract.
    // Bound the next commit's scan even for blocks with many distinct accounts.
    if (accounts.size() > 16) {
        accounts.clear();
    } else {
        for (auto &[_, c] : accounts) {
            // Use only committed account data. A cached slot can predate a
            // write, and deleting the last slot changes storage presence.
            if (c.changed && c.record)
                c.record->info.has_storage = c.record->storage != EMPTY_MPT_HASH;
            if (!c.slots.empty() || !c.dirty.empty())
                c = Cached{.record = c.record};
            c.changed = false;
        }
    }
    return root;
}
Hash World::commit(unsigned jobs) {
    check();
    std::vector<Edit> edits;
    std::vector<Cached *> changes;
    for (auto &[addr, c] : accounts) {
        if (!c.changed)
            continue;
        edits.push_back({path_of(addr), {}});
        changes.push_back(&c);
    }
    // Storage tries are disjoint. During witness replay workers read one immutable
    // store and produce independent roots. Only block import needs to retain nodes.
    const bool split = jobs > 1 && store.witness_only && changes.size() >= 32;
    parallel_for(changes.size(), split ? jobs : 1, [&](size_t i) {
        auto &c = *changes[i];
        if (!c.record)
            return;
        auto &r = *c.record;
        if (!c.dirty.empty()) {
            Store local;
            local.base = &store;
            r.storage = storage_root(split ? local : store, r.storage, c.dirty);
        }
        edits[i].value = encode_record(r);
    });
    return update(store, root, edits, jobs);
}
} // namespace eth
