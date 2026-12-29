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
    recover_pool();
    std::cerr << "chain " << db.chain.id << " genesis " << hex_data(first.hash) << " head "
              << hex_data(db.tag("latest")) << '\n';
}
Hash Node::resolve_tag(const Json &j) {
    if (j == "latest" || j == "safe" || j == "finalized")
        return db.tag(str(j));
    if (j == "earliest")
        return db.canonical(0);
    if (j.is_object() && j.contains("blockNumber")) {
        require(j.size() == 1, "ambiguous block number");
        auto n = u64(j.at("blockNumber"));
        return n <= INT64_MAX ? db.canonical(n) : Hash{};
    }
    if (j.is_object() && j.contains("blockHash")) {
        auto hash = field<Hash>(j.at("blockHash"));
        if (!db.has(hash))
            return {};
        if (j.value("requireCanonical", false) && db.canonical(db.header(hash).number) != hash)
            throw RpcError(-32000, "noncanonical block");
        return hash;
    }
    require(j.is_string() && str(j).starts_with("0x"), "expected hex block number or hash");
    if (str(j).size() == 66)
        return field<Hash>(j);
    auto n = u64(j);
    return n <= INT64_MAX ? db.canonical(n) : Hash{};
}
Json Node::submit(const Json &params, unsigned version) {
    auto &j = params.at(0);
    if (version < 5 && ((j.contains("slotNumber") && !j.at("slotNumber").is_null()) ||
                        (j.contains("blockAccessList") && !j.at("blockAccessList").is_null())))
        throw RpcError(-32602, "Amsterdam fields require newPayloadV5");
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
    Block b;
    try {
        b = Block::payload(params, db.chain, version);
    } catch (const Invalid &e) {
        // A bad envelope can name an otherwise valid block. Only cache
        // invalidity after the hash and the committed inputs are bound.
        return status("INVALID", nullptr, e.what());
    }
    auto result = process_payload(b);
    if (result.at("status") == "SYNCING") {
        constexpr size_t cap = 32 * 1024 * 1024;
        auto size = b.encode().size() + (b.expected_blobs ? b.expected_blobs->size() * 32 : 0);
        if (size <= cap) {
            for (auto it = waiting.begin(); it != waiting.end(); ++it)
                if (it->block.h.hash == b.h.hash) {
                    waiting_bytes -= it->size;
                    waiting.erase(it);
                    break;
                }
            while (waiting.size() >= 128 || waiting_bytes + size > cap) {
                waiting_bytes -= waiting.front().size;
                waiting.pop_front();
            }
            waiting.push_back({std::move(b), size});
            waiting_bytes += size;
        }
    } else
        resume_payloads();
    return result;
}

std::optional<Hash> Node::invalid_ancestor(const Hash &id) const {
    for (auto &[bad, ancestor] : rejected)
        if (id == bad)
            return ancestor;
    return {};
}
Json Node::process_payload(Block &b) {
    auto reject = [&](const Hash &ancestor, const char *message) {
        if (rejected.size() == 1024)
            rejected.pop_front();
        rejected.emplace_back(b.h.hash, ancestor);
        return status("INVALID", hex_data(ancestor), message);
    };
    if (auto bad = invalid_ancestor(b.h.hash))
        return status("INVALID", hex_data(*bad), "known invalid block");
    if (auto bad = invalid_ancestor(b.h.parent_hash))
        return reject(*bad, "invalid ancestor");
    if (!db.has(b.h.parent_hash))
        return status("SYNCING");
    auto p = db.header(b.h.parent_hash);
    auto history = db.history(p);
    auto store = db.state();
    try {
        auto result = execute(store, history, p, b, db.chain, jobs);
        db.save(b, result, store);
        return status("VALID", hex_data(b.h.hash));
    } catch (const Invalid &e) {
        // Versioned hashes come from the consensus layer separately from
        // the block. A later submission with corrected inputs may succeed.
        if (std::string_view(e.what()) == "blob versioned hashes" || db.has(b.h.hash))
            return status("INVALID", nullptr, e.what());
        return reject(p.hash, e.what());
    }
}
void Node::resume_payloads() {
    while (!waiting.empty()) {
        auto it = std::find_if(waiting.begin(), waiting.end(), [&](auto &item) {
            auto &h = item.block.h;
            return db.has(h.parent_hash) || invalid_ancestor(h.parent_hash) || invalid_ancestor(h.hash);
        });
        if (it == waiting.end())
            break;
        process_payload(it->block);
        waiting_bytes -= it->size;
        waiting.erase(it);
    }
    auto target = sync_target();
    if (target != Hash{} && (db.has(target) || invalid_ancestor(target))) {
        try {
            choose(Json::array({wanted, nullptr}), wanted_version);
        } catch (const RpcError &) {
            // An inconsistent saved FCU cannot change the submitting
            // payload's status. A fresh fork choice will be required.
            wanted = nullptr;
        }
    }
}
Json Node::build(const Header &p, const Json &a, unsigned version, const Json *transactions,
                 bytes extra, bool commit) {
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
    h.extra_data = std::move(extra);
    auto explicit_list = transactions && !transactions->is_null();
    if (explicit_list) {
        require(transactions->is_array(), "expected transaction list");
        for (auto &item : *transactions)
            b.txs.push_back(data_of(item));
    } else {
        size_t available = rule.blob.max;
        for (auto entry : executable(p)) {
            auto &tx = *entry;
            if (tx.blobs.size() > available)
                continue;
            if (!tx.blobs.empty() && (h.rev >= R::OSAKA) != !tx.blobs.front().cells.empty())
                continue;
            b.txs.push_back(tx.raw);
            available -= tx.blobs.size();
        }
    }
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
            if (explicit_list || !rule.bogota || b.txs.empty())
                throw;
            b.txs.resize(b.txs.size() / 2);
            h = initial;
            store = db.state();
            history = db.history(p);
        }
    }
    if (explicit_list && b.txs.size() != transactions->size())
        throw RpcError(-32000, "unapplicable transaction in explicit list");
    if (commit) {
        db.save(b, r, store);
        db.choose(h, db.tag("safe"), db.tag("finalized"));
        pool_remove();
        return hex_data(h.hash);
    }
    const auto id = hex_data({h.hash.bytes, 8});
    auto response = payload(b, r);
    if (h.rev >= R::CANCUN)
        response["blobsBundle"] = blob_bundle(b);
    if (transactions)
        return response;
    pending.emplace_back(id, Json::array({get_version(h.rev), std::move(response)}));
    if (pending.size() > 8)
        pending.pop_front();
    return id;
}
Json Node::choose(const Json &params, unsigned version) {
    auto &f = params.at(0);
    const Json empty = nullptr;
    auto &a = params.size() > 1 ? params.at(1) : empty;
    auto head = field<Hash>(f.at("headBlockHash"));
    require(params.size() == 1 || params.size() == 2 ||
                (version == 4 && params.size() == 3 &&
                 (params.at(2).is_null() || data_of(params.at(2)).size() == 16)),
            "invalid forkchoice parameters");
    Json response = {{"payloadStatus", status("SYNCING")}, {"payloadId", nullptr}};
    if (auto bad = invalid_ancestor(head)) {
        if (sync_target() == head)
            wanted = nullptr;
        response["payloadStatus"] = status("INVALID", hex_data(*bad), "invalid ancestor");
        return response;
    }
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
        pool_remove();
        for (auto &tx : removed) {
            auto id = transaction_id(tx);
            if (db.transaction_block(id) != Hash{})
                continue;
            auto old = std::find_if(recent_blobs.begin(), recent_blobs.end(),
                                    [&](auto &entry) { return entry.id == id; });
            if (old != recent_blobs.end())
                tx = old->wrapper;
            else if (tx.front() == 3)
                continue;
            try {
                admit(std::move(tx));
            } catch (const Invalid &) {
            } catch (const RpcError &) {
            }
        }
    } catch (const Invalid &e) {
        throw RpcError(-38002, e.what());
    }
    response["payloadStatus"] = status("VALID", hex_data(head));
    if (!a.is_null()) {
        try {
            response["payloadId"] = build(h, a, version);
        } catch (const Json::exception &) {
            throw RpcError(-38003, "Invalid payload attributes");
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
    // The testing namespace can advance forkchoice, so expose it only on
    // the isolated in-memory fixture driver. Never on either HTTP listener.
    if (fixture_mode && (method == "testing_buildBlockV1" || method == "testing_commitBlockV1")) {
        const bool commit = method == "testing_commitBlockV1";
        const size_t i = commit ? 0 : 1;
        require(params.is_array() && params.size() == i + 3,
                "expected attributes, transactions and extraData");
        auto id = commit ? db.tag("latest") : field<Hash>(params.at(0));
        if (!db.has(id))
            throw RpcError(-32000, "unknown parent");
        auto &a = params.at(i);
        auto rev = db.chain.at(u64(a.at("timestamp"))).rev;
        auto extra = data_of(params.at(i + 2));
        require(extra.size() <= 32, "extraData too long");
        try {
            return build(db.header(id), a, attributes_version(rev), &params.at(i + 1), std::move(extra),
                         commit);
        } catch (const Invalid &e) {
            throw RpcError(-32000, e.what());
        }
    }
    require(params.is_array(), "params must be an array");
    if (method == "engine_getClientVersionV1") {
        require(params.size() == 1 && params.at(0).is_object(), "expected client identity");
        return Json::array({Json{{"code", "EC"},
                                 {"name", "eth-c++"},
                                 {"version", ETHCPP_VERSION},
                                 {"commit", "0x" ETHCPP_REVISION}}});
    }
    if (method == "engine_exchangeCapabilities") {
        auto methods = Json::array();
        for (auto [name, n] :
             std::initializer_list<std::pair<std::string, int>>{{"getClientVersion", 1},
                                                                {"newPayload", 5},
                                                                {"forkchoiceUpdated", 4},
                                                                {"getPayload", 6},
                                                                {"getPayloadBodiesByHash", 2},
                                                                {"getPayloadBodiesByRange", 2},
                                                                {"getBlobs", 4}})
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
    if (auto v = version("engine_getBlobsV", '4'))
        return fetch_blobs(params, v);
    if (auto v = version("engine_getPayloadBodiesByHashV", '2'))
        return bodies(params, false, v);
    if (auto v = version("engine_getPayloadBodiesByRangeV", '2'))
        return bodies(params, true, v);
    if (method == "eth_config") {
        require(params.empty(), "unexpected arguments");
        return db.configuration();
    }
    if (method == "eth_feeHistory" || method == "eth_baseFee" || method == "eth_blobBaseFee" ||
        method == "eth_gasPrice" || method == "eth_maxPriorityFeePerGas")
        return fees(method, params);
    if (method == "eth_getProof")
        return proof(params);
    if (method == "eth_simulateV1")
        return simulate_blocks(params);
    if (method == "debug_traceCall") {
        require(params.size() >= 1 && params.size() <= 3, "expected call, block and options");
        auto options = params.size() == 3 ? params.at(2) : Json::object();
        return simulate(Json::array({params.at(0), params.size() >= 2 ? params.at(1) : Json("latest")}),
                        false, false, &options);
    }
    if (method == "debug_traceTransaction" || method == "debug_traceBlockByNumber" ||
        method == "debug_traceBlockByHash")
        return trace_past(method, params);
    if (method == "eth_call" || method == "eth_estimateGas" || method == "eth_createAccessList")
        return simulate(params, method == "eth_estimateGas", method == "eth_createAccessList");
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
        return "eth-c++/" ETHCPP_VERSION;
    if (method == "eth_capabilities") {
        auto head = db.header(db.tag("latest"));
        Json out = {{"head", {{"hash", hex_data(head.hash)}, {"number", qty(head.number)}}}};
        for (auto key : {"state", "tx", "logs", "receipts", "blocks", "stateproofs"})
            out[key] = Json{{"disabled", false}, {"oldestBlock", "0x0"}};
        return out;
    }
    if (method == "eth_chainId")
        return qty(db.chain.id);
    if (method == "net_peerCount")
        return qty(connected);
    if (method == "net_listening")
        return !enode.empty();
    if (method == "admin_nodeInfo" && !enode.empty())
        return Json{{"enode", enode},
                    {"id", hex_data(digest(unhex(enode.substr(8, 128)))).substr(2)},
                    {"name", "eth-cpp"},
                    {"ip", "127.0.0.1"},
                    {"listenAddr", enode.substr(enode.find('@') + 1)}};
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
    if (method == "debug_getRawTransaction") {
        require(str(params.at(0)).starts_with("0x"), "invalid hash");
        return transaction(field<Hash>(params.at(0)), Lookup::Raw);
    }
    if (method == "eth_getTransactionReceipt" || method == "eth_getTransactionByHash" ||
        method == "eth_getRawTransactionByHash") {
        require(params.size() == 1, "need a transaction hash");
        auto kind = method == "eth_getTransactionReceipt"     ? Lookup::Receipt
                    : method == "eth_getRawTransactionByHash" ? Lookup::Raw
                                                              : Lookup::Transaction;
        return transaction(field<Hash>(params.at(0)), kind);
    }
    if (method == "eth_getBlockTransactionCountByHash" ||
        method == "eth_getBlockTransactionCountByNumber" ||
        method == "eth_getTransactionByBlockHashAndIndex" ||
        method == "eth_getTransactionByBlockNumberAndIndex" ||
        method == "eth_getRawTransactionByBlockHashAndIndex" ||
        method == "eth_getRawTransactionByBlockNumberAndIndex") {
        bool count = method.starts_with("eth_getBlockTransactionCount");
        require(params.size() == (count ? 1 : 2), "invalid block transaction arguments");
        auto id = method.find("Hash") != std::string::npos ? field<Hash>(params.at(0))
                                                           : resolve_tag(params.at(0));
        auto index = count ? 0 : u64(params.at(1));
        if (!db.has(id))
            return nullptr;
        auto b = db.block(id);
        if (count)
            return qty(b.txs.size());
        if (index >= b.txs.size())
            return nullptr;
        if (method.starts_with("eth_getRaw"))
            return hex_data(b.txs[index]);
        return tx_json(b.txs[index], &b.h, index, db.senders(b));
    }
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
        require(params.size() == 1, "expected one transaction");
        return hex_data(admit(data_of(params.at(0))));
    }
    if (method == "txpool_status" || method == "txpool_content" || method == "txpool_contentFrom" ||
        method == "eth_pendingTransactions")
        return pool_info(method, params);
    if (method == "eth_getHeaderByHash" || method == "eth_getHeaderByNumber") {
        auto id =
            method == "eth_getHeaderByHash" ? field<Hash>(params.at(0)) : resolve_tag(params.at(0));
        return db.has(id) ? db.header(id).json() : Json(nullptr);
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
        if (method == "debug_getRawReceipts") {
            auto raw = db.receipts(id);
            auto rows = single_list(raw);
            Json result = Json::array();
            while (!rows.empty()) {
                auto item = take(rows);
                result.push_back(hex_data(item.is_list ? item.raw : item.payload));
            }
            return result;
        }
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
    if (method == "eth_getStorageValues") {
        require((params.size() == 1 || params.size() == 2) && params[0].is_object() &&
                    params[0].size() <= 1024,
                "expected storage map and optional block");
        auto hash = params.size() == 1 ? db.tag("latest") : resolve_tag(params.at(1));
        if (!db.has(hash))
            throw RpcError(-32001, "Unknown block");
        auto store = db.state();
        auto root = db.header(hash).state_root;
        Json out = Json::object();
        size_t total = 0;
        for (auto &[name, keys] : params[0].items()) {
            auto addr = field<Address>(name);
            total += keys.size();
            require(keys.is_array() && total <= 1024, "invalid slot list");
            auto account = read_account(store, root, addr).value_or(Record{});
            auto &values = out[hex_data(addr)] = Json::array();
            for (auto &key : keys)
                values.push_back(hex_data(read_slot(store, account.storage, field<Hash>(key))));
        }
        require(total, "empty request");
        return out;
    }
    if (method == "eth_getBalance" || method == "eth_getCode" || method == "eth_getStorageAt" ||
        method == "eth_getTransactionCount") {
        auto addr = field<Address>(params.at(0));
        size_t n = method == "eth_getStorageAt" ? 2 : 1;
        require(params.size() == n || params.size() == n + 1, "expected optional block");
        bool next_nonce =
            method == "eth_getTransactionCount" && params.size() > n && params.at(n) == "pending";
        auto hash = params.size() == n || next_nonce ? db.tag("latest") : resolve_tag(params.at(n));
        if (!db.has(hash))
            throw RpcError(-32001, "Unknown block");
        auto store = db.state();
        auto account = read_account(store, db.header(hash).state_root, addr).value_or(Record{});
        if (method == "eth_getBalance")
            return qty(account.info.balance);
        if (method == "eth_getTransactionCount") {
            auto nonce = account.info.nonce;
            if (next_nonce)
                for (auto tx : executable(db.header(hash)))
                    if (tx->sender == addr)
                        ++nonce;
            return qty(nonce);
        }
        if (method == "eth_getCode")
            return account.info.code_hash == evmone::state::Account::EMPTY_CODE_HASH
                       ? "0x"
                       : hex_data(store.get(account.info.code_hash));
        auto &key = str(params.at(1));
        require(key.starts_with("0x") && key.size() <= 66, "invalid storage key");
        return hex_data(read_slot(store, account.storage,
                                  intx::be::store<Bytes32>(key == "0x" ? uint256{} : quantity(key))));
    }
    throw RpcError(-32601, "Method not found");
}
} // namespace eth
