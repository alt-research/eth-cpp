#include "node.hpp"
#include "filters.hpp"
#include "frame_price.hpp"
#include "rpc_fields.hpp"
#include <test/state/bloom_filter.hpp>
#include <algorithm>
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
        const auto &items = j.get_ref<const Json::array_t &>();
        if constexpr (std::is_same_v<T, Bytes32>) {
            // A wildcard still requires a topic at this position. Validate
            // every concrete alternative without allocating discarded choices
            // or computing their bloom hashes, even when null comes last.
            if (std::any_of(items.begin(), items.end(), [](const Json &v) { return v.is_null(); })) {
                for (const auto &item : items)
                    if (!item.is_null())
                        (void)rpc_hash(item);
                return;
            }
        }
        for (const auto &item : items)
            add(item);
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
constexpr size_t max_logs = 10'000;
void require_log_history(const Database &db, int64_t height) {
    if (height < db.block_floor || height < db.receipt_floor)
        throw RpcError(4444, "Pruned history unavailable");
}
struct LogFilter {
    Group<Address> addresses;
    std::vector<Group<Bytes32>> topics;
    bool ignore_order;
    bool erigon = false;
    explicit LogFilter(const Json &j, bool unordered = false) : ignore_order(unordered) {
        if (j.contains("address") && !j.at("address").is_null())
            addresses.parse(j.at("address"));
        if (j.contains("topics") && !j.at("topics").is_null()) {
            auto &list = j.at("topics");
            require(list.is_array() && (ignore_order || list.size() <= 4), "bad topics");
            for (auto &item : list) {
                auto &group = topics.emplace_back();
                if (!item.is_null())
                    group.parse(item);
            }
            // Erigon treats all concrete positions as a single OR group
            // in unordered mode. A filter without topics also matches LOG0.
            if (ignore_order && !topics.empty()) {
                auto &all = topics.front().choices;
                for (size_t i = 1; i < topics.size(); ++i)
                    all.insert(all.end(), topics[i].choices.begin(), topics[i].choices.end());
                topics.resize(all.empty() ? 0 : 1);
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
        if (ignore_order && !topics.empty())
            return std::any_of(values.begin(), values.end(),
                               [&](const auto &t) { return topics.front().matches(t); });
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
Json frame_json(View raw, const Header *h, size_t index, bool relaxed = false) {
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
    // A relaxed simulation can run a zero-budget frame at zero base fees.
    // Reconstruct its price in that environment and keep the actual block identity.
    const auto info = frame_info(raw, relaxed && !fee ? nullptr : h);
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
Json tx_json(View raw, const Header *header, size_t index, View senders, bool relaxed_frames) {
    auto rev = header ? header->rev : Revision::PARIS;
    auto result =
        !raw.empty() && raw.front() == 6
            ? frame_json(raw, header, index, relaxed_frames)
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
Json receipt_fields(const Block &block, size_t i) {
    return {{"transactionHash", hex_data(transaction_id(block.txs[i]))},
            {"transactionIndex", qty(i)},
            {"blockHash", hex_data(block.h.hash)},
            {"blockNumber", qty(block.h.number)}};
}
Json event_json(Json row, const Log &event, size_t index, uint64_t timestamp, bool stamp) {
    if (stamp)
        row["blockTimestamp"] = qty(timestamp);
    row.update({{"logIndex", qty(index)},
                {"address", hex_data(event.addr)},
                {"topics", hashes(event.topics)},
                {"data", hex_data(event.data)},
                {"removed", false}});
    return row;
}

// Scan a block forwards for exact global indices. Keep the matching tail
// as decoded events so a small page only pays for the JSON it returns.
struct LogPage {
    size_t log_count = 0;
    bool grouped = false;
    struct Match {
        size_t tx, index;
        Log event;
    };
    std::deque<Match> matches{};

    void add(size_t previous, size_t tx, size_t index, Log &&event) {
        if (grouped) {
            if (matches.size() == max_logs)
                throw RpcError(-32005, "too many logs");
        } else if (log_count && previous + matches.size() == log_count) {
            require(!matches.empty(), "log page already full");
            matches.pop_front();
        } else
            require(previous + matches.size() < max_logs, "too many logs");
        matches.push_back({tx, index, std::move(event)});
    }
    void flush(Json &out, const Block &block) {
        // Descending transactions, original emission order within each
        // transaction. A grouped response uses the transaction's own slot.
        while (!matches.empty()) {
            const auto tx = matches.back().tx;
            const auto row = receipt_fields(block, tx);
            auto &target = grouped ? out[tx] : out;
            auto start = matches.size() - 1;
            while (start && matches[start - 1].tx == tx)
                --start;
            for (auto i = start; i < matches.size(); ++i) {
                auto &m = matches[i];
                target.push_back(event_json(row, m.event, m.index, block.h.timestamp, true));
            }
            matches.resize(start);
        }
    }
};

// Position immediately after a decoded receipt. Offsets refer only to the
// original RLP list. Skipping a prefix also needs its gas and event counts.
struct ReceiptPosition {
    size_t remaining, logs;
    uint64_t gas;
};
void decode_receipts(Json &out, const Block &b, View raw, View senders, std::optional<size_t> selected,
                     const LogFilter *filter, std::vector<ReceiptPosition> *positions = nullptr,
                     LogPage *page = nullptr, bool relaxed_frames = false,
                     const OtterscanPage *ots = nullptr) {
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
        if ((selected && i < *selected) || (filter && !filter->possible(bloom)) ||
            (ots && (i < ots->begin || i >= ots->end))) {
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
        Json row;
        if (!page)
            row = receipt_fields(b, i);
        auto logs = Json::array();
        while (!events.empty()) {
            auto event = sublist(events);
            Log entry;
            require(rlp::decode_multi(event, entry.addr, entry.topics, entry.data) && event.empty(),
                    "bad event");
            auto position = log_index++;
            if (ots)
                continue;
            if (filter && !filter->matches(entry.addr, entry.topics))
                continue;
            if (page) {
                page->add(out.size(), i, position, std::move(entry));
                continue;
            }
            // Older JSON-RPC consumers use the pre-blockTimestamp log schema.
            static const bool legacy_logs = [] {
                auto value = std::getenv("ETHCPP_LEGACY_LOGS");
                return value && std::string_view(value) == "1";
            }();
            const bool erigon = filter && filter->erigon;
            if (filter && out.size() >= max_logs)
                throw RpcError(erigon ? -32602 : -32005, "too many logs");
            (filter ? out : logs)
                .push_back(event_json(row, entry, position, b.h.timestamp, erigon || !legacy_logs));
        }
        if (filter)
            continue;
        if (post_state)
            row["root"] = hex_data(*post_state);
        else
            row["status"] = qty(ok);
        row.update({{"gasUsed", qty(gas - previous)},
                    {"cumulativeGasUsed", qty(gas)},
                    {"contractAddress", nullptr}});
        if (ots)
            row["timestamp"] = b.h.timestamp;
        else
            row["logsBloom"] = hex_data(bloom);
        if (framed) {
            auto tx = frame_json(b.txs[i], &b.h, i, relaxed_frames);
            size_t begin = 0;
            for (auto &frame : frames) {
                auto end = frame.at("end").get<size_t>();
                frame.erase("end");
                if (!ots)
                    frame["logs"] = Json(logs.begin() + begin, logs.begin() + end);
                begin = end;
            }
            require(frames.size() == tx.at("frames").size(), "wrong frame receipt count");
            const auto blobs = tx.at("blobVersionedHashes").size();
            const auto fee = quantity(tx.at("maxFee"));
            const auto price =
                relaxed_frames && !fee
                    ? uint256{}
                    : settled_frame_price(b.h, fee, quantity(tx.at("maxPriorityFeePerGas")), blobs,
                                          gas - previous);
            row.update({{"from", tx.at("from")},
                        {"to", nullptr},
                        {"type", "0x6"},
                        {"payer", hex_data(payer)},
                        {"frameReceipts", std::move(frames)},
                        {"effectiveGasPrice", qty(price)}});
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
        if (!ots)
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
Json receipt_list(const Block &b, View raw, View senders, std::optional<size_t> index,
                  bool relaxed_frames, const OtterscanPage *ots) {
    auto out = Json::array();
    decode_receipts(out, b, raw, senders, index, nullptr, nullptr, nullptr, relaxed_frames, ots);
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
// As in Ethrex's RPC result cache, only retain immutable mined results.
// Re-read the canonical owner and position on every lookup. This also
// covers re-inclusion at another position and pruning under a live server.
struct TransactionReplies {
    struct Entry {
        Hash owner;
        size_t index;
        int64_t number;
        std::string transaction, receipt;
    };
    std::unordered_map<Hash, Entry> rows;
    std::deque<Hash> order;
    // At most 4 MiB of encoded values plus keys and container overhead.
    Entry &insert(const Hash &id, Hash owner, size_t index, int64_t number) {
        auto [it, fresh] = rows.try_emplace(id);
        if (fresh) {
            if (order.size() == 256) {
                rows.erase(order.front());
                order.pop_front();
            }
            order.push_back(id);
        }
        auto &entry = it->second;
        if (fresh || entry.owner != owner || entry.index != index)
            entry = {owner, index, number, {}, {}};
        return entry;
    }
};
Json Node::transaction(const Hash &id, Lookup kind, std::string *encoded) {
    std::optional<size_t> index;
    auto owner = db.transaction_block(id, &index);
    if (owner != Hash{}) {
        if (encoded && kind != Lookup::Raw && transaction_replies) {
            auto it = transaction_replies->rows.find(id);
            if (it != transaction_replies->rows.end()) {
                const auto &entry = it->second;
                const bool receipt = kind == Lookup::Receipt;
                const auto &value = receipt ? entry.receipt : entry.transaction;
                if (!value.empty() && entry.owner == owner && (!index || entry.index == *index) &&
                    (!receipt || entry.number >= db.receipt_floor)) {
                    *encoded = value;
                    return nullptr;
                }
            }
        }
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
        auto output = [&](Json result) -> Json {
            if (!encoded)
                return result;
            *encoded = result.dump();
            if (encoded->size() <= 8192) {
                if (!transaction_replies)
                    transaction_replies = std::make_shared<TransactionReplies>();
                auto &entry = transaction_replies->insert(id, owner, i, b.h.number);
                (kind == Lookup::Receipt ? entry.receipt : entry.transaction) = *encoded;
            }
            return nullptr;
        };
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
            return output(std::move(row));
        }
        return output(tx_json(b.txs[i], &b.h, i, *window->senders));
    }
    if (kind != Lookup::Receipt)
        for (auto &tx : pool)
            if (tx.id == id)
                return kind == Lookup::Raw ? Json(hex_data(tx.raw)) : tx_json(tx.raw);
    return nullptr;
}
Json Node::sender_transaction(const Address &sender, uint64_t nonce, SenderLookup lookup) {
    // Otterscan requests only the canonical hash. A pending replacement
    // must never mask a reorg or count as a mined transaction.
    if (lookup == SenderLookup::Transaction)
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
            if (info.sender == sender && info.nonce == nonce) {
                if (lookup == SenderLookup::MinedHash)
                    return hex_data(info.hash);
                return frame_json(raw, &block.h, i);
            }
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
            if (tx.sender == sender && tx.nonce == nonce) {
                if (lookup == SenderLookup::MinedHash)
                    return hex_data(transaction_id(raw));
                return transaction_json(raw, tx, &block.h, i);
            }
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

    Json ascending(Database &db, Hash hash, int64_t from, int64_t to, const LogFilter &query) {
        // Walk a single canonical branch from its current end. A reorg
        // changes the expected hash at every replaced height. Decode hits
        // in ascending order to preserve log order and the result limit.
        std::vector<Hash> hits;
        for (auto n = to;; --n) {
            const auto &entry = read(db, hash, n);
            if (query.possible(entry.bloom))
                hits.push_back(hash);
            if (n == from)
                break;
            hash = entry.parent;
        }
        if (hash != db.canonical(from))
            throw Missing("disconnected log range");
        Json out = Json::array();
        for (auto it = hits.rbegin(); it != hits.rend(); ++it)
            decode_receipts(out, db.block(*it), db.receipts(*it), {}, {}, &query);
        return out;
    }
};

Json Node::logs(const Json &filter) {
    const auto range = log_range(filter);
    Json out = Json::array();
    LogFilter query(filter);
    auto collect = [&](const Hash &h) {
        decode_receipts(out, db.block(h), db.receipts(h), {}, {}, &query);
    };
    if (!filter.contains("fromBlock") && !filter.contains("toBlock")) {
        const auto hash = range.block ? *range.block : db.tag("latest");
        // EIP-234 identifies the missing log source in error.data.
        if (range.block && !db.has(hash))
            throw RpcError(-32000, "Block not found.", hex_data(hash));
        const auto header = db.header(hash);
        require_log_history(db, header.number);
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
        require_log_history(db, from);
        auto hash = db.canonical(to);
        if (hash == Hash{})
            throw RpcError(-32602, "block range extends beyond current head block");
        if (from == to) {
            if (query.possible(db.header(hash).bloom))
                collect(hash);
            return out;
        }
        if (!log_window)
            log_window = std::make_shared<LogWindow>();
        return log_window->ascending(db, hash, from, to, query);
    }
    return out;
}

Json Node::logs_by_hash(const Hash &hash) {
    if (!db.has(hash))
        return nullptr;
    const auto header = db.header(hash);
    if (db.canonical(header.number) != hash)
        throw RpcError(-32603, "block hash is not currently canonical");
    require_log_history(db, header.number);
    const auto block = db.block(hash);
    if (block.txs.size() > max_logs)
        throw RpcError(-32005, "too many transaction groups");
    // One array per transaction, even when its receipt has no events.
    Json out = Json::array_t(block.txs.size(), Json::array());
    const LogFilter query(Json::object());
    if (query.possible(header.bloom)) {
        LogPage page{.grouped = true};
        decode_receipts(out, block, db.receipts(hash), {}, {}, &query, nullptr, &page);
        page.flush(out, block);
    }
    return out;
}

// erigon_getLogs and erigon_getLatestLogs share range defaults and tag
// semantics. Only the latter takes options and can stop after a partial range.
Json Node::erigon_logs(const Json &filter, const Json *options) {
    auto count = [&](const char *key) -> uint64_t {
        if (!options)
            return 0;
        auto it = options->find(key);
        if (it == options->end())
            return 0;
        require(it->is_number_unsigned(), "expected unsigned count");
        return it->get<uint64_t>();
    };
    const auto log_count = count("logCount");
    auto block_count = count("blockCount");
    if (log_count && block_count)
        throw RpcError(-32000, "logCount and blockCount are mutually exclusive");
    require(log_count <= max_logs && block_count <= LogWindow::capacity, "log page too large");
    const bool limited = log_count || block_count;
    if (options && !limited)
        block_count = 1;
    const bool unordered = options && options->value("ignoreTopicsOrder", false);
    // Erigon resolves an explicit earliest to the retained block
    // boundary. An omitted lower bound continues to mean block zero.
    const auto range = log_range(filter, db.block_floor);
    constexpr size_t max_terms = 1024;
    if (auto it = filter.find("address"); it != filter.end())
        require(it->size() <= max_terms, "too many addresses");
    if (auto it = filter.find("topics"); it != filter.end() && it->is_array()) {
        size_t terms = 0;
        for (const auto &group : *it) {
            terms += std::max<size_t>(1, group.size());
            require(terms <= max_terms, "too many topic alternatives");
        }
    }
    LogFilter query(filter, unordered);
    query.erigon = true;

    int64_t first, last;
    Hash hash;
    if (range.block) {
        hash = *range.block;
        if (!db.has(hash))
            throw RpcError(-32000, "block not found");
        first = last = db.header(hash).number;
        require(options || last <= UINT32_MAX, "end exceeds uint32");
        if (db.canonical(last) != hash)
            throw RpcError(-32000, "block not found");
    } else {
        const auto tip = db.header(db.tag("latest")).number;
        auto height = [&](const char *key, std::optional<int64_t> n, int64_t fallback) {
            if (n)
                return *n;
            auto it = filter.find(key);
            if (it == filter.end())
                return fallback;
            require(*it == "latest", "expected a height, earliest or latest");
            return tip;
        };
        first = height("fromBlock", range.first, 0);
        last = height("toBlock", range.last, tip);
        require(first <= last, "invalid log range");
        // The ascending Erigon API indexes blocks with 32-bit heights.
        require(options || last <= UINT32_MAX, "end exceeds uint32");
        if (last - first >= LogWindow::capacity) {
            require(limited, "log range too large");
            first = last - LogWindow::capacity + 1;
        }
        // Erigon scans the overlap with the current chain, including
        // when an explicit upper bound is in the future.
        if (first > tip)
            return Json::array();
        last = std::min(last, tip);
        hash = db.canonical(last);
        if (hash == Hash{})
            throw RpcError(-32000, "block not found");
    }
    if (!log_window)
        log_window = std::make_shared<LogWindow>();
    if (!options) {
        require_log_history(db, first);
        return log_window->ascending(db, hash, first, last, query);
    }
    Json out = Json::array();
    LogPage page{.log_count = log_count};
    for (auto n = last;; --n) {
        // A complete page can end before the pruned portion of its range.
        require_log_history(db, n);
        const auto &entry = log_window->read(db, hash, n);
        if (query.possible(entry.bloom)) {
            const auto block = db.block(hash);
            decode_receipts(out, block, db.receipts(hash), {}, {}, &query, nullptr, &page);
            if (!page.matches.empty()) {
                page.flush(out, block);
                if (log_count ? out.size() == log_count : --block_count == 0)
                    break;
            }
        }
        if (n == first)
            break;
        hash = entry.parent;
    }
    return out;
}
} // namespace eth
