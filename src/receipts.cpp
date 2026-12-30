#include "node.hpp"
#include "filters.hpp"
#include "rpc_fields.hpp"
#include <test/state/bloom_filter.hpp>
#include <cstdlib>
#include <cstring>
#include <type_traits>

namespace eth {
namespace {
uint256 effective(const Transaction &t, const Header &h) {
    return h.base_fee + std::min(t.max_priority_gas_price, t.max_gas_price - h.base_fee);
}
Json destination(const Transaction &t) {
    return t.to ? Json(hex_data(*t.to)) : Json(nullptr);
}
Json hashes(const auto &list) {
    Json out = Json::array();
    for (auto &h : list)
        out.push_back(hex_data(h));
    return out;
}
// Addresses and topic alternatives are ORed within a group. Each group
// must match. A bloom hit is only a hint; compare the log's fields as well.
template <class T> struct Group {
    struct Choice {
        T value;
        std::array<unsigned, 3> bits;
    };
    std::vector<Choice> choices;
    void add(const Json &j) {
        T value;
        if constexpr (std::is_same_v<T, Address>) {
            require(j.is_string() && str(j).size() == 42 && str(j).starts_with("0x"),
                    "expected 20-byte address");
            value = field<Address>(j);
        } else {
            value = rpc_hash(j);
        }
        auto hash = digest({value.bytes, sizeof(value.bytes)});
        auto bit = [&](size_t k) { return ((hash.bytes[k] & 7u) << 8) | hash.bytes[k + 1]; };
        choices.push_back({value, {bit(0), bit(2), bit(4)}});
    }
    void parse(const Json &j) {
        if (!j.is_array())
            return add(j);
        // A null topic alternative means wildcard. Still validate the
        // other alternatives so the order cannot hide a malformed topic.
        bool wildcard = false;
        for (const auto &item : j) {
            if (std::is_same_v<T, Bytes32> && item.is_null())
                wildcard = true;
            else
                add(item);
        }
        if (wildcard)
            choices.clear();
    }
    bool possible(const BloomFilter &bloom) const {
        if (choices.empty())
            return true;
        for (auto &c : choices) {
            auto set = [&](unsigned n) { return bloom.bytes[255 - n / 8] & (1u << (n % 8)); };
            if (set(c.bits[0]) && set(c.bits[1]) && set(c.bits[2]))
                return true;
        }
        return false;
    }
    bool matches(const T &v) const {
        return choices.empty() ||
               std::any_of(choices.begin(), choices.end(), [&](auto &c) { return c.value == v; });
    }
};
struct LogFilter {
    Group<Address> addresses;
    std::vector<Group<Bytes32>> topics;
    explicit LogFilter(const Json &j) {
        if (j.contains("address") && !j.at("address").is_null())
            addresses.parse(j.at("address"));
        if (j.contains("topics") && !j.at("topics").is_null()) {
            auto &list = j.at("topics");
            require(list.is_array() && list.size() <= 4, "bad topics");
            for (auto &item : list) {
                auto &group = topics.emplace_back();
                if (!item.is_null())
                    group.parse(item);
            }
        }
    }
    bool possible(const BloomFilter &bloom) const {
        static constexpr BloomFilter empty{};
        if (std::memcmp(bloom.bytes, empty.bytes, sizeof(bloom.bytes)) == 0)
            return false;
        if (!addresses.possible(bloom))
            return false;
        for (auto &t : topics)
            if (!t.possible(bloom))
                return false;
        return true;
    }
    bool matches(const Address &a, const std::vector<Bytes32> &values) const {
        if (!addresses.matches(a) || values.size() < topics.size())
            return false;
        for (size_t i = 0; i < topics.size(); ++i)
            if (!topics[i].matches(values[i]))
                return false;
        return true;
    }
};
Transaction stored_transaction(View raw, size_t index, View senders, Revision rev) {
    if (senders.empty())
        return signed_transaction(raw, rev);
    auto tx = decode_transaction(raw);
    if (!tx || index >= senders.size() / 20)
        throw Missing("inconsistent stored transaction");
    tx->sender = fixed<Address>(senders.substr(index * 20, 20));
    return std::move(*tx);
}
Json frame_json(View raw, const Header *h, size_t index) {
    auto info = frame_info(raw, h);
    auto body = single_list(raw.substr(1));
    take(body); // chain ID
    require(sublist(body).empty(), "nonempty nonce keys");
    take(body); // nonce
    take(body); // sender
    auto frames = sublist(body);
    Json list = Json::array();
    while (!frames.empty()) {
        auto f = sublist(frames);
        uint64_t mode, flags, execution, state;
        uint256 value;
        bytes target, data;
        require(rlp::decode_multi(f, mode, flags, target), "bad frame");
        auto limits = sublist(f);
        require(rlp::decode_multi(limits, execution, state) && limits.empty() &&
                    rlp::decode_multi(f, value, data) && f.empty(),
                "bad frame limits or data");
        Json frame = {{"mode", qty(mode)},      {"flags", qty(flags)}, {"executionGas", qty(execution)},
                      {"stateGas", qty(state)}, {"value", qty(value)}, {"data", hex_data(data)}};
        if (!target.empty())
            frame["target"] = hex_data(fixed<Address>(target));
        list.push_back(std::move(frame));
    }
    auto budget = sublist(body);
    uint256 fee, tip;
    std::vector<Bytes32> blobs;
    require(rlp::decode_multi(budget, fee, tip) && budget.empty() && rlp::decode(body, blobs) &&
                body.empty(),
            "bad frame budget or blobs");
    Json out = {{"type", "0x6"},
                {"hash", hex_data(info.hash)},
                {"from", hex_data(info.sender)},
                {"to", nullptr},
                {"value", "0x0"},
                {"input", "0x"},
                {"chainId", qty(info.chain)},
                {"nonce", qty(info.nonce)},
                {"gas", qty(info.gas)},
                {"frames", std::move(list)},
                {"gasPrice", qty(h ? intx::be::load<uint256>(info.price) : fee / info.gas)},
                {"maxFee", qty(fee)},
                {"maxPriorityFeePerGas", qty(tip)},
                {"blobVersionedHashes", hashes(blobs)},
                {"blockHash", nullptr},
                {"blockNumber", nullptr},
                {"transactionIndex", nullptr}};
    if (h) {
        out["blockHash"] = hex_data(h->hash);
        out["blockNumber"] = qty(h->number);
        out["blockTimestamp"] = qty(uint64_t(h->timestamp));
        out["transactionIndex"] = qty(index);
    }
    return out;
}
} // namespace
Json tx_json(View raw, const Header *header, size_t index, View senders) {
    auto rev = header ? header->rev : Revision::PARIS;
    auto result =
        !raw.empty() && raw.front() == 6
            ? frame_json(raw, header, index)
            : transaction_json(raw, stored_transaction(raw, index, senders, rev), header, index);
    if (!header)
        result["blockTimestamp"] = nullptr;
    return result;
}
Json transaction_json(View raw, const Transaction &tx, const Header *header, size_t index) {
    Json out = {{"hash", hex_data(transaction_id(raw))},
                {"nonce", qty(tx.nonce)},
                {"from", hex_data(tx.sender)},
                {"to", destination(tx)},
                {"gas", qty(tx.gas_limit)},
                {"value", qty(tx.value)},
                {"input", hex_data(tx.data)},
                {"type", qty(unsigned(tx.type))},
                {"v", qty(tx.v)},
                {"r", qty(tx.r)},
                {"s", qty(tx.s)},
                {"gasPrice", qty(header ? effective(tx, *header) : tx.max_gas_price)},
                {"blockNumber", nullptr},
                {"blockHash", nullptr},
                {"transactionIndex", nullptr}};
    if (header) {
        out["blockHash"] = hex_data(header->hash);
        out["blockNumber"] = qty(header->number);
        out["blockTimestamp"] = qty(uint64_t(header->timestamp));
        out["transactionIndex"] = qty(index);
    }
    if (tx.chain_id_protected())
        out["chainId"] = qty(tx.chain_id);
    if (tx.type != Transaction::Type::legacy) {
        out["yParity"] = qty(tx.v);
        auto a = Json::array();
        for (auto &[account, slots] : tx.access_list)
            a.push_back({{"address", hex_data(account)}, {"storageKeys", hashes(slots)}});
        out["accessList"] = std::move(a);
    }
    if (tx.type >= Transaction::Type::eip1559) {
        out["maxFeePerGas"] = qty(tx.max_gas_price);
        out["maxPriorityFeePerGas"] = qty(tx.max_priority_gas_price);
    }
    if (tx.type == Transaction::Type::blob) {
        out["maxFeePerBlobGas"] = qty(tx.max_blob_gas_price);
        out["blobVersionedHashes"] = hashes(tx.blob_hashes);
    }
    if (tx.type == Transaction::Type::set_code) {
        auto auth = Json::array();
        for (auto &a : tx.authorization_list)
            auth.push_back({{"address", hex_data(a.addr)},
                            {"chainId", qty(a.chain_id)},
                            {"nonce", qty(a.nonce)},
                            {"yParity", qty(a.y_parity)},
                            {"r", qty(a.r)},
                            {"s", qty(a.s)}});
        out["authorizationList"] = std::move(auth);
    }
    return out;
}
namespace {
// Position immediately after a decoded receipt. Offsets refer only to the
// original RLP list. Skipping a prefix also needs its gas and event counts.
struct ReceiptPosition {
    size_t remaining, logs;
    uint64_t gas;
};
void decode_receipts(Json &out, const Block &b, View raw, View senders, std::optional<size_t> selected,
                     const LogFilter *filter, std::vector<ReceiptPosition> *positions = nullptr) {
    auto items = single_list(raw);
    size_t log_index = 0, start = 0;
    uint64_t previous = 0;
    if (positions && selected) {
        start = std::min(*selected, positions->size());
        if (start) {
            auto &pos = (*positions)[start - 1];
            items.remove_prefix(items.size() - pos.remaining);
            log_index = pos.logs;
            previous = pos.gas;
        }
    }
    for (size_t i = start; i < b.txs.size(); ++i) {
        auto next = take(items);
        require(!b.txs[i].empty() &&
                    (next.is_list ? b.txs[i].front() >= 0xc0
                                  : !next.payload.empty() && next.payload.front() == b.txs[i].front()),
                "wrong receipt type");
        auto v = next.is_list ? next.payload : single_list(next.payload.substr(1));
        std::optional<Hash> post_state;
        uint64_t ok = 0, gas;
        BloomFilter bloom;
        View events;
        // EIP-8141 stores the logs only in the individual frames, without a
        // bloom. Retain frame boundaries and use one block-global log index.
        const bool framed = b.txs[i].front() == 6;
        Address payer{};
        Json frames = Json::array();
        bytes joined;
        if (framed) {
            require(rlp::decode_multi(v, gas, payer), "bad frame receipt");
            auto results = sublist(v);
            ok = 1;
            std::vector<Log> all;
            while (!results.empty()) {
                auto r = sublist(results);
                uint64_t status, execution, state;
                require(rlp::decode(r, status) && status <= 2, "bad frame status");
                if (status != 1)
                    ok = 0;
                auto used = sublist(r);
                require(rlp::decode_multi(used, execution, state) && used.empty(), "bad frame gas");
                auto logs = sublist(r);
                require(r.empty(), "bad frame receipt tail");
                joined.append(logs);
                while (!logs.empty()) {
                    auto event = sublist(logs);
                    auto &l = all.emplace_back();
                    require(rlp::decode_multi(event, l.addr, l.topics, l.data) && event.empty(),
                            "bad frame log");
                }
                frames.push_back({{"status", qty(status)},
                                  {"executionGasUsed", qty(execution)},
                                  {"stateGasUsed", qty(state)},
                                  {"gasUsed", qty(execution + state)},
                                  {"end", all.size()}});
            }
            events = joined;
            bloom = compute_bloom_filter(all);
        } else
        {
            if (b.h.rev < Revision::BYZANTIUM)
                require(rlp::decode(v, post_state.emplace()), "bad receipt root");
            else
                require(rlp::decode(v, ok), "bad receipt status");
            require(rlp::decode_multi(v, gas, bloom.bytes), "bad receipt fields");
            events = sublist(v);
        }
        require(gas >= previous, "decreasing cumulative gas");
        require(v.empty(), "bad receipt tail");
        if ((selected && i < *selected) || (filter && !filter->possible(bloom))) {
            // Keep cumulative gas and the block-global log index exact without
            // constructing JSON or recovering senders for skipped receipts.
            while (!events.empty()) {
                sublist(events);
                ++log_index;
            }
            previous = gas;
            if (positions)
                positions->push_back({items.size(), log_index, gas});
            continue;
        }
        Json row = {{"transactionHash", hex_data(transaction_id(b.txs[i]))},
                    {"transactionIndex", qty(i)},
                    {"blockHash", hex_data(b.h.hash)},
                    {"blockNumber", qty(b.h.number)}};
        auto logs = Json::array();
        while (!events.empty()) {
            auto event = sublist(events);
            Address a;
            std::vector<Bytes32> topics;
            bytes data;
            require(rlp::decode_multi(event, a, topics, data) && event.empty(), "bad event");
            auto position = log_index++;
            if (filter && !filter->matches(a, topics))
                continue;
            Json log = row;
            // Older JSON-RPC consumers use the pre-blockTimestamp log schema.
            static const bool legacy_logs = [] {
                auto value = std::getenv("ETHCPP_LEGACY_LOGS");
                return value && std::string_view(value) == "1";
            }();
            if (!legacy_logs)
                log["blockTimestamp"] = qty(uint64_t(b.h.timestamp));
            log.update({{"logIndex", qty(position)},
                        {"address", hex_data(a)},
                        {"topics", hashes(topics)},
                        {"data", hex_data(data)},
                        {"removed", false}});
            if (filter) {
                if (out.size() >= 10000)
                    throw RpcError(-32005, "too many logs");
                out.push_back(std::move(log));
            } else
                logs.push_back(std::move(log));
        }
        if (filter)
            continue;
        if (post_state)
            row["root"] = hex_data(*post_state);
        else
            row["status"] = qty(ok);
        row.update({{"gasUsed", qty(gas - previous)},
                    {"cumulativeGasUsed", qty(gas)},
                    {"logsBloom", hex_data(bloom)},
                    {"contractAddress", nullptr}});
        if (framed) {
            auto tx = frame_json(b.txs[i], &b.h, i);
            size_t begin = 0;
            for (auto &frame : frames) {
                auto end = frame.at("end").get<size_t>();
                frame.erase("end");
                frame["logs"] = Json(logs.begin() + begin, logs.begin() + end);
                begin = end;
            }
            require(frames.size() == tx.at("frames").size(), "wrong frame receipt count");
            row.update({{"from", tx.at("from")},
                        {"to", nullptr},
                        {"type", "0x6"},
                        {"payer", hex_data(payer)},
                        {"frameReceipts", std::move(frames)},
                        {"effectiveGasPrice", tx.at("gasPrice")}});
            auto blobs = tx.at("blobVersionedHashes").size();
            if (blobs) {
                row["blobGasUsed"] = qty(blobs * 131072);
                row["blobGasPrice"] = qty(b.h.blob_base_fee.value());
            }
        } else
        {
            auto tx = stored_transaction(b.txs[i], i, senders, b.h.rev);
            row.update({{"from", hex_data(tx.sender)},
                        {"to", destination(tx)},
                        {"type", qty(unsigned(tx.type))},
                        {"effectiveGasPrice", qty(effective(tx, b.h))}});
            if (!tx.to) {
                auto address = digest(rlp::encode_tuple(tx.sender, tx.nonce));
                row["contractAddress"] = hex_data({address.bytes + 12, 20});
            }
            if (tx.type == Transaction::Type::blob) {
                row["blobGasUsed"] = qty(tx.blob_gas_used());
                row["blobGasPrice"] = qty(b.h.blob_base_fee.value());
            }
        }
        previous = gas;
        row["logs"] = std::move(logs);
        if (selected) {
            if (positions && i == positions->size())
                positions->push_back({items.size(), log_index, gas});
            out = std::move(row);
            return;
        }
        out.push_back(std::move(row));
    }
    require(items.empty() && !selected, "receipt count mismatch");
}
} // namespace
Json receipt_list(const Block &b, View raw, View senders, std::optional<size_t> index) {
    auto out = Json::array();
    decode_receipts(out, b, raw, senders, index, nullptr);
    return out;
}
// Adjacent transaction queries often read the same block. Keep a single
// immutable body with lazy indices. Always resolve canonical ownership in
// the database, even on a hit. A fork can re-include a transaction elsewhere.
struct TransactionWindow {
    Block block;
    std::optional<bytes> senders, receipts;
    std::vector<ReceiptPosition> positions;
    bool fits() const {
        if (block.txs.size() > 4096 || block.h.withdrawals.size() > 16)
            return false;
        size_t bytes_left = 4 * 1024 * 1024;
        for (const auto &tx : block.txs) {
            if (tx.size() > bytes_left)
                return false;
            bytes_left -= tx.size();
        }
        return true;
    }
};
Json Node::transaction(const Hash &id, Lookup kind) {
    std::optional<size_t> index;
    auto owner = db.transaction_block(id, &index);
    if (owner != Hash{}) {
        auto window = transaction_window;
        if (!window || window->block.h.hash != owner) {
            window = std::make_shared<TransactionWindow>();
            window->block = db.block(owner);
            if (window->block.h.hash != owner)
                throw Missing("inconsistent transaction index");
            if (window->fits())
                transaction_window = window;
        }
        const auto &b = window->block;
        auto i = index.value_or(0);
        if (!index) {
            while (i < b.txs.size() && transaction_id(b.txs[i]) != id)
                ++i;
        }
        if (i >= b.txs.size() || (index && transaction_id(b.txs[i]) != id))
            throw Missing("inconsistent transaction index");
        if (kind == Lookup::Raw)
            return hex_data(b.txs[i]);
        if (!window->senders)
            window->senders = db.senders(b);
        if (kind == Lookup::Receipt) {
            if (b.h.number < db.receipt_floor)
                return nullptr;
            if (!window->receipts) {
                auto raw = db.receipts(owner);
                if (window != transaction_window || raw.size() > 4 * 1024 * 1024)
                    return receipt_list(b, raw, *window->senders, i);
                window->receipts = std::move(raw);
            }
            Json row;
            decode_receipts(row, b, *window->receipts, *window->senders, i, nullptr,
                            &window->positions);
            return row;
        }
        return tx_json(b.txs[i], &b.h, i, *window->senders);
    }
    if (kind != Lookup::Receipt)
        for (auto &tx : pool)
            if (tx.id == id)
                return kind == Lookup::Raw ? Json(hex_data(tx.raw)) : tx_json(tx.raw);
    return nullptr;
}
Json Node::sender_transaction(const Address &sender, uint64_t nonce) {
    for (const auto &tx : pool)
        if (tx.sender == sender && tx.nonce == nonce)
            return tx_json(tx.raw);

    // Find the first canonical post-state with a nonce above the requested
    // one. Inspect only that block, including after a fork-choice change.
    auto latest = db.header(db.tag("latest"));
    auto store = db.state();
    auto consumed = [&](const Header &header) {
        auto record = read_account(store, header.state_root, sender);
        return record && record->info.nonce > nonce;
    };
    if (!latest.number || !consumed(latest))
        return nullptr;
    int64_t lo = std::max<int64_t>(1, db.state_floor), hi = latest.number;
    while (lo < hi) {
        auto mid = lo + (hi - lo) / 2;
        if (consumed(db.header(db.canonical(mid))))
            hi = mid;
        else
            lo = mid + 1;
    }
    auto id = db.canonical(lo);
    if (!db.body_available(id))
        throw RpcError(-32000, "historical block unavailable");
    auto block = db.block(id);
    auto senders = db.senders(block);
    for (size_t i = 0; i < block.txs.size(); ++i) {
        if (!senders.empty() && fixed<Address>(View(senders).substr(20 * i, 20)) != sender)
            continue;
        View raw = block.txs[i];
        if (raw.empty())
            throw Missing("empty stored transaction");
        if (raw.front() == 6) {
            auto info = frame_info(raw, &block.h);
            if (info.sender == sender && info.nonce == nonce)
                return frame_json(raw, &block.h, i);
        } else {
            if (senders.empty()) {
                // Old databases lack the sender index. Inspect the nonce
                // before spending a signature recovery on this candidate.
                bool typed = raw.front() < 0x80;
                auto fields = single_list(raw.substr(typed));
                if (typed)
                    take(fields); // chain ID
                uint64_t candidate;
                if (!rlp::decode(fields, candidate))
                    throw Missing("invalid stored nonce");
                if (candidate != nonce)
                    continue;
            }
            auto tx = stored_transaction(raw, i, senders, block.h.rev);
            if (tx.sender == sender && tx.nonce == nonce)
                return transaction_json(raw, tx, &block.h, i);
        }
    }
    if (lo == db.state_floor && lo > 1)
        throw RpcError(-32000, "historical state unavailable");
    // EIP-7702 authorizations can consume a nonce without a matching transaction.
    return nullptr;
}
void validate_log_filter(const Json &criteria) {
    (void)LogFilter(criteria);
}

// One maximum-sized log range per node. Only immutable, hash-checked
// header fields live here. Heights select slots, never the canonical chain.
struct LogWindow {
    static constexpr int64_t capacity = 2048;
    struct Entry {
        int64_t number = -1;
        Hash hash, parent;
        BloomFilter bloom;
    };
    std::array<Entry, capacity> slots{};

    const Entry &read(Database &db, const Hash &hash, int64_t number) {
        auto &entry = slots[uint64_t(number) % capacity];
        if (entry.number != number || entry.hash != hash) {
            const auto header = db.header(hash);
            if (header.number != number)
                throw Missing("inconsistent log range ancestry");
            entry = {number, hash, header.parent_hash, header.bloom};
        }
        return entry;
    }
};

Json Node::logs(const Json &filter) {
    const auto range = log_range(filter);
    Json out = Json::array();
    LogFilter query(filter);
    auto retained = [&](int64_t first) {
        if (first < db.block_floor || first < db.receipt_floor)
            throw RpcError(4444, "Pruned history unavailable");
    };
    auto collect = [&](const Hash &h) {
        decode_receipts(out, db.block(h), db.receipts(h), {}, {}, &query);
    };
    if (!filter.contains("fromBlock") && !filter.contains("toBlock")) {
        const auto hash = range.block ? *range.block : db.tag("latest");
        if (range.block && !db.has(hash))
            throw RpcError(-32001, "Unknown block");
        const auto header = db.header(hash);
        retained(header.number);
        if (query.possible(header.bloom))
            collect(hash);
    } else {
        const auto tip = db.header(db.tag("latest")).number;
        auto height = [&](const char *key, std::optional<int64_t> number) {
            if (number)
                return *number;
            auto it = filter.find(key);
            if (it == filter.end() || *it == "latest")
                return tip;
            const auto hash = resolve_tag(*it);
            require(hash != Hash{}, "unknown log range endpoint");
            return db.header(hash).number;
        };
        const auto from = height("fromBlock", range.first);
        const auto to = height("toBlock", range.last);
        require(from <= to, "invalid block range params");
        require(to <= tip, "block range extends beyond current head block");
        require(to - from < LogWindow::capacity, "invalid log range");
        retained(from);
        auto hash = db.canonical(to);
        if (hash == Hash{})
            throw RpcError(-32602, "block range extends beyond current head block");
        if (from == to) {
            if (query.possible(db.header(hash).bloom))
                collect(hash);
            return out;
        }
        // Walk a single canonical branch from its current end. A reorg
        // changes the expected hash at every replaced height. Decode hits
        // in ascending order to preserve log order and the result limit.
        if (!log_window)
            log_window = std::make_shared<LogWindow>();
        std::vector<Hash> hits;
        for (auto n = to;; --n) {
            const auto &entry = log_window->read(db, hash, n);
            if (query.possible(entry.bloom))
                hits.push_back(hash);
            if (n == from)
                break;
            hash = entry.parent;
        }
        if (hash != db.canonical(from))
            throw Missing("disconnected log range");
        for (auto it = hits.rbegin(); it != hits.rend(); ++it)
            collect(*it);
    }
    return out;
}
} // namespace eth
