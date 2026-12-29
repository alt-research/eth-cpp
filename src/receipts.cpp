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
bool matches(const Json &filter, const Json &log) {
    if (filter.contains("address")) {
        auto &address = filter.at("address");
        auto match = [&](const Json &v) {
            return field<Address>(v) == field<Address>(log.at("address"));
        };
        if (address.is_array() ? !address.empty() && !std::any_of(address.begin(), address.end(), match)
                               : !match(address))
            return false;
    }
    if (filter.contains("topics")) {
        size_t i = 0;
        auto &topics = filter.at("topics");
        require(topics.is_array() && topics.size() <= 4, "bad topics");
        for (auto &topic : topics) {
            if (i >= log.at("topics").size())
                return false;
            auto match = [&](const Json &v) {
                return v.is_null() || field<Hash>(v) == field<Hash>(log.at("topics").at(i));
            };
            if (topic.is_array() ? !topic.empty() && !std::any_of(topic.begin(), topic.end(), match)
                                 : !match(topic))
                return false;
            ++i;
        }
    }
    return true;
}
} // namespace
Json tx_json(View raw, const Header *header, size_t index) {
    auto tx = signed_transaction(raw);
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
Json receipt_list(const Block &b, View raw, bool detailed) {
    auto items = single_list(raw);
    auto out = Json::array();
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
            Json log = row;
            log.update({{"logIndex", qty(log_index++)},
                        {"address", hex_data(a)},
                        {"topics", hashes(topics)},
                        {"data", hex_data(data)},
                        {"removed", false}});
            logs.push_back(std::move(log));
        }
        if (detailed) {
            auto tx = signed_transaction(b.txs[i]);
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
        out.push_back(std::move(row));
    }
    require(items.empty(), "extra receipts");
    return out;
}
Json Node::transaction(const Hash &id, bool receipt) {
    auto owner = db.transaction_block(id);
    if (owner != Hash{}) {
        auto b = db.block(owner);
        for (size_t i = 0; i < b.txs.size(); ++i)
            if (digest(b.txs[i]) == id) {
                if (receipt)
                    return receipt_list(b, db.receipts(owner), true).at(i);
                return tx_json(b.txs[i], &b.h, i);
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
    auto collect = [&](const Hash &h) {
        auto rows = receipt_list(db.block(h), db.receipts(h), false);
        for (auto &r : rows)
            for (auto &log : r.at("logs"))
                if (matches(filter, log)) {
                    if (out.size() >= 10000)
                        throw RpcError(-32005, "too many logs");
                    out.push_back(std::move(log));
                }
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
