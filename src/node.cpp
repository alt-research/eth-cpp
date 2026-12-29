#include "node.hpp"
#include "bogota.hpp"
#include <iostream>
#include <unordered_set>
namespace eth {
namespace {
using R = Revision;
Json status(std::string_view name, Json latest = nullptr, Json error = nullptr) {
    return {{"status", name}, {"latestValidHash", latest}, {"validationError", error}};
}
unsigned payload_version(R rev) {
    return rev >= R::AMSTERDAM  ? 5
           : rev >= R::PRAGUE   ? 4
           : rev >= R::CANCUN   ? 3
           : rev >= R::SHANGHAI ? 2
                                : 1;
}
unsigned attributes_version(R rev) {
    return rev >= R::AMSTERDAM ? 4 : rev >= R::CANCUN ? 3 : rev >= R::SHANGHAI ? 2 : 1;
}
unsigned get_version(R rev) {
    return rev >= R::AMSTERDAM ? 6 : rev >= R::OSAKA ? 5 : payload_version(rev);
}
Json transactions(const Block &b, bool raw) {
    auto a = Json::array();
    for (auto &tx : b.txs)
        a.push_back(raw ? hex_data(tx) : hex_data(transaction_id(tx)));
    return a;
}
Json withdrawals(const Header &h) {
    auto a = Json::array();
    for (auto &w : h.withdrawals)
        a.push_back({{"index", qty(w.index)},
                     {"validatorIndex", qty(w.validator_index)},
                     {"address", hex_data(w.recipient)},
                     {"amount", qty(w.amount_in_gwei)}});
    return a;
}
Json payload(const Block &b, const Result &r) {
    const auto &h = b.h;
    Json p = {{"parentHash", hex_data(h.parent_hash)},
              {"feeRecipient", hex_data(h.coinbase)},
              {"stateRoot", hex_data(h.state_root)},
              {"receiptsRoot", hex_data(h.receipt_root)},
              {"logsBloom", hex_data(h.bloom)},
              {"prevRandao", hex_data(h.prev_randao)},
              {"blockNumber", qty(h.number)},
              {"gasLimit", qty(h.gas_limit)},
              {"gasUsed", qty(h.gas_used)},
              {"timestamp", qty(uint64_t(h.timestamp))},
              {"extraData", hex_data(h.extra_data)},
              {"baseFeePerGas", qty(h.base_fee)},
              {"blockHash", hex_data(h.hash)},
              {"transactions", transactions(b, true)}};
    if (h.rev < R::SHANGHAI)
        return p;
    p["withdrawals"] = withdrawals(h);
    if (h.rev >= R::CANCUN) {
        p["blobGasUsed"] = qty(*h.blob_gas_used);
        p["excessBlobGas"] = qty(*h.excess_blob_gas);
    }
    if (h.rev >= R::AMSTERDAM) {
        p["slotNumber"] = qty(*h.slot_number);
        p["blockAccessList"] = hex_data(r.bal);
    }
    Json out = {{"executionPayload", std::move(p)}, {"blockValue", qty(r.value)}};
    if (h.rev >= R::CANCUN) {
        out["blobsBundle"] = {
            {"commitments", Json::array()}, {"proofs", Json::array()}, {"blobs", Json::array()}};
        out["shouldOverrideBuilder"] = false;
    }
    if (h.rev >= R::PRAGUE) {
        auto req = Json::array();
        for (auto &q : r.requests)
            if (!q.data().empty())
                req.push_back(hex_data(q.raw_data));
        out["executionRequests"] = std::move(req);
    }
    return out;
}
} // namespace
Node::Node(const std::string &path, const Json &spec, unsigned workers, bool orbit)
    : db(path), jobs(workers) {
    auto first = db.start(spec, orbit);
    if (orbit)
        require(first.hash == orbit_genesis, "wrong Orbit allocation");
    std::cerr << "chain " << db.chain.id << " genesis " << hex_data(first.hash) << " head "
              << hex_data(db.tag("latest")) << '\n';
}
Hash Node::resolve_tag(const Json &j) {
    if (j == "latest" || j == "safe" || j == "finalized")
        return db.tag(str(j));
    if (j == "earliest")
        return db.canonical(0);
    if (j.is_object() && j.contains("blockHash")) {
        auto hash = field<Hash>(j.at("blockHash"));
        if (!db.has(hash))
            return {};
        if (j.value("requireCanonical", false) && db.canonical(db.header(hash).number) != hash)
            throw RpcError(-32000, "noncanonical block");
        return hash;
    }
    auto n = u64(j);
    return n <= INT64_MAX ? db.canonical(n) : Hash{};
}
Json Node::submit(const Json &params, unsigned version) {
    auto &j = params.at(0);
    auto rev = db.chain.at(u64(j.at("timestamp"))).rev;
    if (version != payload_version(rev))
        throw RpcError(-38005, "Unsupported fork");
    if (version >= 4) {
        if (params.size() != 4 || !params.at(3).is_array())
            throw RpcError(-32602, "Expected execution requests");
        int prev = -1;
        for (auto &req : params.at(3)) {
            auto d = data_of(req);
            if (d.size() < 2 || int(d.front()) <= prev)
                throw RpcError(-32602, "Invalid request sequence");
            prev = d.front();
        }
    }
    Json latest = nullptr;
    try {
        auto b = Block::payload(params, db.chain, version);
        if (!db.has(b.h.parent_hash))
            return status("SYNCING");
        auto p = db.header(b.h.parent_hash);
        auto history = db.history(p);
        auto store = db.state();
        // Validate side inputs even on duplicate submissions (e.g. versioned hashes).
        latest = hex_data(p.hash);
        auto result = execute(store, history, p, b, db.chain, jobs);
        db.save(b, result, store);
        return status("VALID", hex_data(b.h.hash));
    } catch (const Invalid &e) {
        if (std::string_view(e.what()) == "blob versioned hashes")
            latest = nullptr;
        return status("INVALID", latest, e.what());
    }
}
void Node::pool_remove(const Block &b) {
    if (pool.empty())
        return;
    std::unordered_set<Hash> included;
    for (auto &tx : b.txs)
        included.insert(transaction_id(tx));
    std::erase_if(pool, [&](auto &tx) {
        if (!included.contains(transaction_id(tx)))
            return false;
        pool_bytes -= tx.size();
        return true;
    });
}
Json Node::build(const Header &p, const Json &a, unsigned version) {
    Block b;
    auto &h = b.h;
    auto t = u64(a.at("timestamp"));
    if (t <= uint64_t(p.timestamp))
        throw RpcError(-38003, "Invalid timestamp");
    auto rule = db.chain.at(t);
    if (version != attributes_version(rule.rev))
        throw RpcError(-38005, "Unsupported fork");
    h.rev = rule.rev;
    h.timestamp = std::bit_cast<int64_t>(t);
    h.chain_id = db.chain.id;
    require(p.number < INT64_MAX, "height overflow");
    h.parent_hash = p.hash;
    h.number = p.number + 1;
    h.gas_limit = p.gas_limit;
    h.base_fee = calc_base_fee(p.gas_limit, p.gas_used, p.base_fee);
    h.prev_randao = field<Bytes32>(a.at("prevRandao"));
    h.coinbase = field<Address>(a.at("suggestedFeeRecipient"));
    if (h.rev >= R::SHANGHAI) {
        require(a.at("withdrawals").is_array(), "withdrawals array");
        for (auto &w : a.at("withdrawals"))
            h.withdrawals.push_back({u64(w.at("index")), u64(w.at("validatorIndex")),
                                     field<Address>(w.at("address")), u64(w.at("amount"))});
    }
    if (h.rev >= R::CANCUN) {
        h.parent_beacon_block_root = field<Hash>(a.at("parentBeaconBlockRoot"));
        auto ex = p.excess_blob_gas.value_or(0);
        h.excess_blob_gas = calc_excess_blob_gas(h.rev, rule.blob, p.blob_gas_used.value_or(0), ex,
                                                 p.base_fee, compute_blob_gas_price(rule.blob, ex));
    }
    if (h.rev >= R::AMSTERDAM) {
        h.slot_number = u64(a.at("slotNumber"));
        auto target = std::min<uint64_t>(INT64_MAX, u64(a.at("targetGasLimit")));
        auto delta = uint64_t(p.gas_limit / 1024) - 1;
        h.gas_limit = std::clamp(target, std::max<uint64_t>(5000, uint64_t(p.gas_limit) - delta),
                                 uint64_t(p.gas_limit) + delta);
    }
    auto history = db.history(p);
    auto store = db.state();
    b.txs.assign(pool.begin(), pool.end());
    // A pool entry can become invalid between admission and proposal. LEVM
    // validates an entire candidate at once. Bound retries logarithmically
    // and rebuild each smaller candidate from the unmodified parent.
    Result r;
    const auto initial = h;
    for (;;) {
        try {
            r = execute(store, history, p, b, db.chain, jobs, true);
            break;
        } catch (const Invalid &) {
            if (!rule.bogota || b.txs.empty())
                throw;
            b.txs.resize(b.txs.size() / 2);
            h = initial;
            store = db.state();
            history = db.history(p);
        }
    }
    const auto id = hex_data({h.hash.bytes, 8});
    pending.emplace_back(id, Json::array({get_version(h.rev), payload(b, r)}));
    if (pending.size() > 8)
        pending.pop_front();
    return id;
}
Json Node::choose(const Json &params, unsigned version) {
    auto &f = params.at(0);
    auto &a = params.at(1);
    auto head = field<Hash>(f.at("headBlockHash"));
    Json response = {{"payloadStatus", status("SYNCING")}, {"payloadId", nullptr}};
    if (!db.has(head)) {
        require(head != Hash{}, "zero head");
        if (sync_target() != head) {
            sync_start = sync_current = db.header(db.tag("latest")).number;
            sync_height.reset();
        }
        wanted = f;
        wanted_version = version;
        return response;
    }
    wanted = nullptr;
    auto h = db.header(head);
    // A stale FCU on a finalized ancestor must never initiate a build.
    if (h.number < db.header(db.tag("finalized")).number && db.canonical(h.number) == head) {
        response["payloadStatus"] = status("VALID", hex_data(head));
        return response;
    }
    try {
        auto removed =
            db.choose(h, field<Hash>(f.at("safeBlockHash")), field<Hash>(f.at("finalizedBlockHash")));
        for (auto &tx : removed) {
            if (tx.front() == 3 || db.transaction_block(transaction_id(tx)) != Hash{})
                continue;
            try {
                request("eth_sendRawTransaction", Json::array({hex_data(tx)}));
            } catch (const Invalid &) {
            } catch (const RpcError &) {
            }
        }
    } catch (const Invalid &e) {
        throw RpcError(-38002, e.what());
    }
    if (!pool.empty())
        pool_remove(db.block(head));
    response["payloadStatus"] = status("VALID", hex_data(head));
    if (!a.is_null()) {
        try {
            response["payloadId"] = build(h, a, version);
        } catch (const Invalid &e) {
            throw RpcError(-38003, e.what());
        }
    }
    return response;
}
Json Node::bodies(const Json &params, bool range, unsigned version) {
    constexpr size_t limit = 32;
    auto out = Json::array();
    auto append = [&](const Hash &hash) {
        if (!db.has(hash)) {
            out.push_back(nullptr);
            return;
        }
        auto b = db.block(hash);
        Json body = {{"transactions", transactions(b, true)},
                     {"withdrawals", b.h.rev >= R::SHANGHAI ? withdrawals(b.h) : Json(nullptr)}};
        if (version == 2) {
            auto bal = db.access_list(hash);
            body["blockAccessList"] = bal ? Json(hex_data(*bal)) : Json(nullptr);
        }
        out.push_back(std::move(body));
    };
    if (range) {
        require(params.size() == 2, "expected start and count");
        auto start = u64(params.at(0)), count = u64(params.at(1));
        require(start && count, "invalid range");
        if (count > limit)
            throw RpcError(-38004, "Too large request");
        auto tip = uint64_t(db.header(db.tag("latest")).number);
        for (uint64_t i = 0; i < count && start <= tip && i <= tip - start; ++i)
            append(db.canonical(start + i));
    } else {
        require(params.size() == 1 && params.at(0).is_array(), "expected hashes");
        if (params.at(0).size() > limit)
            throw RpcError(-38004, "Too large request");
        for (auto &hash : params.at(0))
            append(field<Hash>(hash));
    }
    return out;
}
Json Node::request(const std::string &method, const Json &params) {
    require(params.is_array(), "params must be an array");
    if (method == "engine_exchangeCapabilities") {
        auto methods = Json::array();
        for (auto [name, n] :
             std::initializer_list<std::pair<std::string, int>>{{"newPayload", 5},
                                                                {"forkchoiceUpdated", 4},
                                                                {"getPayload", 6},
                                                                {"getPayloadBodiesByHash", 2},
                                                                {"getPayloadBodiesByRange", 2}})
            for (int v = 1; v <= n; ++v)
                methods.push_back("engine_" + name + "V" + std::to_string(v));
        return methods;
    }
    auto version = [&](std::string_view prefix, char last) -> unsigned {
        if (method.size() == prefix.size() + 1 && method.starts_with(prefix) && method.back() >= '1' &&
            method.back() <= last)
            return unsigned(method.back() - '0');
        return 0;
    };
    if (auto v = version("engine_getPayloadBodiesByHashV", '2'))
        return bodies(params, false, v);
    if (auto v = version("engine_getPayloadBodiesByRangeV", '2'))
        return bodies(params, true, v);
    if (method == "eth_getProof")
        return proof(params);
    if (method == "eth_call" || method == "eth_estimateGas")
        return simulate(params, method == "eth_estimateGas");
    if (auto v = version("engine_newPayloadV", '5'))
        return submit(params, v);
    if (auto v = version("engine_forkchoiceUpdatedV", '4'))
        return choose(params, v);
    if (auto v = version("engine_getPayloadV", '6')) {
        for (auto &[id, obj] : pending)
            if (params.at(0) == id) {
                if (v != obj.at(0))
                    throw RpcError(-38005, "Unsupported fork");
                return obj.at(1);
            }
        throw RpcError(-38001, "Unknown payload");
    }
    if (method == "web3_clientVersion")
        return "eth-c++/0.1.0";
    if (method == "eth_chainId")
        return qty(db.chain.id);
    if (method == "net_version")
        return std::to_string(db.chain.id);
    if (method == "eth_syncing") {
        if (wanted.is_null())
            return false;
        // FCU supplies only a hash. Until we have the headers there is no
        // trusted target height. Never report a peer's advertised range.
        return Json{{"startingBlock", qty(sync_start)},
                    {"currentBlock", qty(sync_current)},
                    {"highestBlock", sync_height ? Json(qty(*sync_height)) : Json(nullptr)}};
    }
    if (method == "eth_blockNumber")
        return qty(db.header(db.tag("latest")).number);
    if (method == "eth_getTransactionReceipt" || method == "eth_getTransactionByHash")
        return transaction(field<Hash>(params.at(0)), method == "eth_getTransactionReceipt");
    if (method == "eth_getBlockReceipts") {
        auto id = resolve_tag(params.at(0));
        if (!db.has(id))
            return nullptr;
        auto b = db.block(id);
        return receipt_list(b, db.receipts(id), db.senders(b));
    }
    if (method == "eth_getLogs")
        return logs(params.at(0));
    if (method == "eth_sendRawTransaction") {
        auto raw = data_of(params.at(0));
        require(raw.size() <= 131072 && pool_bytes + raw.size() < 7000000 && pool.size() < 4096,
                "pool limit");
        auto head = db.header(db.tag("latest"));
        auto store = db.state();
        World state(store, head.state_root);
        if (head.rev >= R::CANCUN)
            head.blob_base_fee =
                compute_blob_gas_price(db.chain.at(head.timestamp).blob, *head.excess_blob_gas);
#ifdef ETHCPP_BOGOTA
        if (!raw.empty() && raw.front() == 6) {
            auto rules = db.chain.at(head.timestamp);
            require(rules.bogota, "premature frame transaction");
            auto history = db.history(head);
            validate_frame(store, history, head, rules.blob, raw);
        } else
#endif
        {
            auto tx = signed_transaction(raw, head.rev);
            require(tx.type != Transaction::Type::blob, "blob sidecars unavailable");
            require(!tx.chain_id_protected() || tx.chain_id == db.chain.id, "wrong chain id");
            auto check =
                validate_transaction(state, head, tx, head.rev, head.gas_limit, head.gas_limit, 0);
            state.check();
            if (auto err = std::get_if<std::error_code>(&check))
                throw RpcError(-32000, err->message());
        }
        auto hash = hex_data(transaction_id(raw));
        if (std::find(pool.begin(), pool.end(), raw) == pool.end()) {
            pool_bytes += raw.size();
            pool.push_back(std::move(raw));
        }
        return hash;
    }
    if (method == "eth_getBlockByNumber" || method == "eth_getBlockByHash" ||
        method == "debug_getRawBlock" || method == "debug_getRawHeader" ||
        method == "debug_getRawReceipts" || method == "debug_executionWitness") {
        auto &tag = params.at(0);
        auto id = (method == "eth_getBlockByHash" ||
                   (method.starts_with("debug_") && tag.is_string() && str(tag).size() == 66))
                      ? field<Hash>(tag)
                      : resolve_tag(tag);
        if (!db.has(id))
            return nullptr;
        if (method == "debug_executionWitness")
            return witness(id);
        if (method == "debug_getRawHeader")
            return hex_data(db.header(id).encode());
        if (method == "debug_getRawReceipts")
            return hex_data(db.receipts(id));
        auto b = db.block(id);
        if (method == "debug_getRawBlock")
            return hex_data(b.encode());
        auto j = b.h.json();
        j["uncles"] = Json::array();
        j["size"] = qty(b.encode().size());
        if (params.at(1).get<bool>()) {
            auto senders = db.senders(b);
            auto full = Json::array();
            for (size_t i = 0; i < b.txs.size(); ++i)
                full.push_back(tx_json(b.txs[i], &b.h, i, senders));
            j["transactions"] = std::move(full);
        } else
            j["transactions"] = transactions(b, false);
        if (b.h.rev >= R::SHANGHAI)
            j["withdrawals"] = withdrawals(b.h);
        return j;
    }
    if (method == "eth_getBalance" || method == "eth_getCode" || method == "eth_getStorageAt" ||
        method == "eth_getTransactionCount") {
        auto addr = field<Address>(params.at(0));
        auto hash = resolve_tag(params.at(method == "eth_getStorageAt" ? 2 : 1));
        if (!db.has(hash))
            throw RpcError(-32001, "Unknown block");
        auto store = db.state();
        auto account = read_account(store, db.header(hash).state_root, addr).value_or(Record{});
        if (method == "eth_getBalance")
            return qty(account.info.balance);
        if (method == "eth_getTransactionCount")
            return qty(account.info.nonce);
        if (method == "eth_getCode")
            return account.info.code_hash == evmone::state::Account::EMPTY_CODE_HASH
                       ? "0x"
                       : hex_data(store.get(account.info.code_hash));
        return hex_data(
            read_slot(store, account.storage, intx::be::store<Bytes32>(quantity(params.at(1)))));
    }
    throw RpcError(-32601, "Method not found");
}
} // namespace eth
