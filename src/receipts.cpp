#include "node.hpp"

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
        auto value = field<T>(j);
        auto hash = digest({value.bytes, sizeof(value.bytes)});
        auto bit = [&](size_t k) { return ((hash.bytes[k] & 7u) << 8) | hash.bytes[k + 1]; };
        choices.push_back({value, {bit(0), bit(2), bit(4)}});
    }
    void parse(const Json &j) {
        if (!j.is_array())
            add(j);
        else
            for (auto &item : j)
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
struct LogFilter {
    Group<Address> addresses;
    std::vector<Group<Bytes32>> topics;
    explicit LogFilter(const Json &j) {
        if (j.contains("address"))
            addresses.parse(j.at("address"));
        if (j.contains("topics")) {
            auto &list = j.at("topics");
            require(list.is_array() && list.size() <= 4, "bad topics");
            for (auto &item : list) {
                auto &group = topics.emplace_back();
                if (item.is_null() ||
                    (item.is_array() && std::find(item.begin(), item.end(), nullptr) != item.end()))
                    continue;
                group.parse(item);
            }
        }
    }
    bool possible(const BloomFilter &bloom) const {
        if (std::all_of(std::begin(bloom.bytes), std::end(bloom.bytes),
                        [](auto byte) { return byte == 0; }))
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
Transaction stored_transaction(View raw, size_t index, View senders) {
    if (senders.empty())
        return signed_transaction(raw);
    auto tx = decode_transaction(raw);
    if (!tx || index >= senders.size() / 20)
        throw Missing("inconsistent stored transaction");
    tx->sender = fixed<Address>(senders.substr(index * 20, 20));
    return std::move(*tx);
}
} // namespace
Json tx_json(View raw, const Header *header, size_t index, View senders) {
    auto tx = stored_transaction(raw, index, senders);
    Json out = {{"hash", hex_data(digest(raw))},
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
void decode_receipts(Json &out, const Block &b, View raw, View senders, std::optional<size_t> selected,
                     const LogFilter *filter) {
    auto items = single_list(raw);
    size_t log_index = 0;
    uint64_t previous = 0;
    for (size_t i = 0; i < b.txs.size(); ++i) {
        auto next = take(items);
        auto v = next.is_list ? next.payload : single_list(next.payload.substr(1));
        uint64_t ok, gas;
        BloomFilter bloom;
        require(rlp::decode_multi(v, ok, gas, bloom.bytes), "bad receipt fields");
        auto events = sublist(v);
        require(v.empty(), "bad receipt tail");
        if ((selected && i < *selected) || (filter && !filter->possible(bloom))) {
            // Keep cumulative gas and the block-global log index exact without
            // constructing JSON or recovering senders for skipped receipts.
            while (!events.empty()) {
                sublist(events);
                ++log_index;
            }
            previous = gas;
            continue;
        }
        Json row = {{"transactionHash", hex_data(digest(b.txs[i]))},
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
        {
            auto tx = stored_transaction(b.txs[i], i, senders);
            row.update({{"from", hex_data(tx.sender)},
                        {"to", destination(tx)},
                        {"status", qty(ok)},
                        {"gasUsed", qty(gas - previous)},
                        {"cumulativeGasUsed", qty(gas)},
                        {"logsBloom", hex_data(bloom)},
                        {"contractAddress", nullptr},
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
Json Node::transaction(const Hash &id, bool receipt) {
    auto owner = db.transaction_block(id);
    if (owner != Hash{}) {
        auto b = db.block(owner);
        for (size_t i = 0; i < b.txs.size(); ++i)
            if (digest(b.txs[i]) == id) {
                if (receipt)
                    return receipt_list(b, db.receipts(owner), db.senders(b), i);
                return tx_json(b.txs[i], &b.h, i, db.senders(b));
            }
        throw Missing("inconsistent transaction index");
    }
    if (!receipt)
        for (auto &raw : pool)
            if (digest(raw) == id)
                return tx_json(raw);
    return nullptr;
}
Json Node::logs(const Json &filter) {
    require(filter.is_object(), "bad filter");
    Json out = Json::array();
    LogFilter query(filter);
    auto collect = [&](const Hash &h) {
        if (!query.possible(db.header(h).bloom))
            return;
        decode_receipts(out, db.block(h), db.receipts(h), {}, {}, &query);
    };
    if (filter.contains("blockHash")) {
        require(!filter.contains("fromBlock") && !filter.contains("toBlock"),
                "incompatible block filters");
        auto hash = field<Hash>(filter.at("blockHash"));
        if (!db.has(hash))
            throw RpcError(-32001, "Unknown block");
        collect(hash);
    } else {
        auto height = [&](const char *k) {
            auto h = resolve_tag(filter.value(k, "latest"));
            if (h == Hash{})
                throw RpcError(-32001, "Unknown block");
            return db.header(h).number;
        };
        auto from = height("fromBlock"), to = height("toBlock");
        require(to >= from && to - from < 2048, "invalid log range");
        for (auto n = from;; ++n) {
            collect(db.canonical(n));
            if (n == to)
                break;
        }
    }
    return out;
}
} // namespace eth
