#include "node.hpp"
#include "bogota.hpp"
#include "inclusion.hpp"
#include "filters.hpp"
#include "graphql.hpp"
#include "trace.hpp"
#include <iostream>
#include <iomanip>
#include <sstream>
#include <chrono>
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
bool supplied(const Json &obj, const char *key) {
    auto it = obj.find(key);
    return it != obj.end() && !it->is_null();
}
// While the parent is missing, execution cannot check expectedBlobVersionedHashes.
// Cancun still requires an immediate, ordered comparison against the payload.
void check_sync_blobs(const Block &b) {
    if (!b.expected_blobs)
        return;
    auto &expected = *b.expected_blobs;
    size_t index = 0;
    for (const auto &raw : b.txs) {
        if (raw.front() != 3 && raw.front() != 6)
            continue;
        auto fields = single_list(View{raw}.substr(1));
        // EIP-4844 places versioned hashes after maxFeePerBlobGas. Frame
        // transactions carry them immediately after the fee budget.
        for (unsigned n = raw.front() == 3 ? 10 : 6; n; --n)
            take(fields);
        auto hashes = sublist(fields);
        while (!hashes.empty()) {
            Hash hash;
            require(index < expected.size() && rlp::decode(hashes, hash) && expected[index] == hash,
                    "blob versioned hashes");
            ++index;
        }
    }
    require(index == expected.size(), "blob versioned hashes");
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
Json Database::block_json(const Block &b, size_t encoded_size, bool full) {
    auto j = b.h.json();
    if (historical_archive)
        j["totalDifficulty"] = qty(historical_difficulty(b.h));
    j["uncles"] = Json::array();
    for (const auto &uncle : b.uncles)
        j["uncles"].push_back(hex_data(uncle.hash));
    j["size"] = qty(encoded_size);
    if (full) {
        auto from = senders(b);
        auto rows = Json::array();
        for (size_t i = 0; i < b.txs.size(); ++i)
            rows.push_back(tx_json(b.txs[i], &b.h, i, from));
        j["transactions"] = std::move(rows);
    } else
        j["transactions"] = transactions(b, false);
    if (b.h.rev >= R::SHANGHAI)
        j["withdrawals"] = withdrawals(b.h);
    return j;
}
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
    if (j == "latest")
        return db.tag(str(j));
    if (j == "safe" || j == "finalized") {
        const auto &name = str(j);
        const auto id = db.tag(name);
        // Genesis anchors the internal fork-choice walk even when the
        // consensus client has not supplied either checkpoint yet.
        if (id != Hash{} && db.header(id).number == 0 && db.tag(name + "-genesis") != id)
            return {};
        return id;
    }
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
Json Node::submit(const Json &params, unsigned version, std::string *raw_witness) {
    auto &j = params.at(0);
    if (version < 5 && (supplied(j, "slotNumber") || supplied(j, "blockAccessList")))
        throw RpcError(-32602, "Amsterdam fields require newPayloadV5");
    auto rule = db.chain.at(u64(j.at("timestamp")));
    // Shanghai's V2 methods also carry the V1 structure before activation.
    if (version == 2 && rule.rev < R::SHANGHAI)
        version = 1;
    if (version <= 2 && rule.rev < R::CANCUN) {
        require(params.size() == 1 && !supplied(j, "blobGasUsed") && !supplied(j, "excessBlobGas"),
                "invalid pre-Cancun payload parameters");
        require(version == 1 ? !supplied(j, "withdrawals") : j.at("withdrawals").is_array(),
                "invalid withdrawals for payload version");
    }
    // V3 checks the parameter structure before the fork timestamp. A malformed
    // envelope is a JSON-RPC error even when the block itself is invalid.
    if (version == 3) {
        require(params.size() == 3 && params.at(1).is_array() &&
                    j.at("withdrawals").is_array() && j.at("transactions").is_array(),
                "invalid Cancun payload parameters");
        field<Hash>(params.at(2));
        u64(j.at("blobGasUsed"));
        u64(j.at("excessBlobGas"));
        for (auto &hash : params.at(1))
            field<Hash>(hash);
    }
    if (version != (rule.bogota ? 6u : payload_version(rule.rev)) &&
        !(legacy_engine && rule.bogota && version == 5))
        throw RpcError(-38005, "Unsupported fork");
    std::optional<std::vector<bytes>> listed;
    if (version == 6)
        listed = read_inclusions(params.at(4), legacy_engine);
    if (version >= 4) {
        if (params.size() != (version == 6 ? 5 : 4) || !params.at(3).is_array())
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
        auto error = status("INVALID", nullptr, e.what());
        if (listed)
            error["inclusionListSatisfied"] = nullptr;
        return error;
    }
    auto result = process_payload(b, listed, raw_witness);
    if (listed)
        result["inclusionListSatisfied"] = result.at("status") == "VALID" ? satisfaction(b.h.hash) : Json(nullptr);
    if (result.at("status") == "SYNCING") {
        constexpr size_t cap = 32 * 1024 * 1024;
        auto size = b.encode().size() + (b.expected_blobs ? b.expected_blobs->size() * 32 : 0);
        if (listed)
            for (auto &raw : *listed)
                size += raw.size() + sizeof(bytes);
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
            waiting.push_back({std::move(b), std::move(listed), size});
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
Json Node::process_payload(Block &b, const std::optional<std::vector<bytes>> &listed,
                           std::string *raw_witness) {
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
    const bool known = db.has(b.h.parent_hash);
    auto p = known ? db.header(b.h.parent_hash) : Header{};
    if (!known || p.number < db.state_floor) {
        try {
            check_sync_blobs(b);
        } catch (const Invalid &e) {
            return status("INVALID", nullptr, e.what());
        }
        return status("SYNCING");
    }
    auto history = db.history(p);
    auto store = db.state();
    std::unordered_set<Hash> programs;
    if (raw_witness)
        store.code_reads = &programs;
    const auto start = std::chrono::steady_clock::now();
    Result result;
    try {
        result = execute(store, history, p, b, db.chain, jobs);
    } catch (const Invalid &e) {
        // Versioned hashes come from the consensus layer separately from
        // the block. A later submission with corrected inputs may succeed.
        if (std::string_view(e.what()) == "blob versioned hashes" || db.has(b.h.hash))
            return status("INVALID", nullptr, e.what());
        db.record_bad(b, e.what());
        return reject(p.hash, e.what());
    }
    if (raw_witness)
        *raw_witness = encode_witness(store, history, programs);
    db.save(b, result, store);
    auto elapsed = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
    ++valid_blocks;
    block_seconds += elapsed;
    for (size_t i = 0; i < buckets.size(); ++i)
        bucket_count[i] += elapsed <= buckets[i];
    if (listed) {
        // Separate reads keep inclusion-only accounts out of execution witnesses.
        auto snapshot = db.state();
        bool satisfied = appendable(snapshot, p, b, result, *listed, false).empty();
        if (inclusion_status.size() == 1024)
            inclusion_status.pop_front();
        inclusion_status.emplace_back(b.h.hash, satisfied);
    }
    return status("VALID", hex_data(b.h.hash));
}
void Node::resume_payloads() {
    while (!waiting.empty()) {
        auto it = std::find_if(waiting.begin(), waiting.end(), [&](auto &item) {
            auto &h = item.block.h;
            return (db.has(h.parent_hash) &&
                    (!db.state_floor || db.header(h.parent_hash).number >= db.state_floor)) ||
                   invalid_ancestor(h.parent_hash) || invalid_ancestor(h.hash);
        });
        if (it == waiting.end())
            break;
        process_payload(it->block, it->listed);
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
void Node::select_transactions(const Header &p, Block &b, const Rules &rule, bool preview) {
    size_t available = rule.blob.max;
    size_t bytes_left = 16u << 20;
    auto gas_left = preview ? rpc_gas_budget() : UINT64_MAX;
    const bool check_gas = uint64_t(b.h.gas_limit) > gas_left;
    std::unordered_set<Address> blocked;
    for (auto entry : executable(p)) {
        auto &tx = *entry;
        if (!blocked.empty() && tx.sender && blocked.contains(*tx.sender))
            continue;
        // LEVM consumes a complete candidate. For incremental execution
        // the actual successful transitions determine remaining blob gas.
        // Reserving gas for an ineligible nonce can starve other senders.
        if ((rule.bogota && tx.blobs.size() > available) ||
            (!tx.blobs.empty() && (b.h.rev >= R::OSAKA) != !tx.blobs.front().cells.empty())) {
            if (tx.sender)
                blocked.insert(*tx.sender);
            continue;
        }
        if (preview) {
            require(tx.raw.size() <= bytes_left, "pending block too large");
            bytes_left -= tx.raw.size();
            if (check_gas) {
                uint64_t gas;
                if (tx.raw.front() == 6)
                    gas = frame_info(tx.raw).gas;
                else {
                    auto decoded = decode_transaction(tx.raw);
                    require(decoded && decoded->gas_limit >= 0, "invalid pending transaction");
                    gas = uint64_t(decoded->gas_limit);
                }
                require(gas <= gas_left, "pending block exceeds RPC gas cap");
                gas_left -= gas;
            }
        }
        b.txs.push_back(tx.raw);
        if (rule.bogota)
            available -= tx.blobs.size();
    }
}
namespace {
Result assemble(Store &store, History &history, const Header &p, Block &b, const Chain &chain,
                unsigned jobs, const std::vector<bytes> &listed, bool explicit_list) {
    const auto load = store.load;
    const auto ancestry = history;
    auto &h = b.h;
    auto reset = [&] {
        store = {};
        store.load = load;
        history = ancestry;
    };
    // A pool entry can become invalid between admission and proposal. LEVM
    // validates an entire candidate at once. Bound retries logarithmically
    // and rebuild each smaller candidate from the unmodified parent.
    Result r;
    const auto initial = h;
    for (;;) {
        try {
            r = execute(store, history, p, b, chain, jobs, true);
            break;
        } catch (const Invalid &) {
            if (explicit_list || !chain.at(h.timestamp).bogota || b.txs.empty())
                throw;
            b.txs.resize(b.txs.size() / 2);
            h = initial;
            reset();
        }
    }
    while (!listed.empty()) {
        auto add = appendable(store, p, b, r, listed, true);
        if (add.empty())
            break;
        const auto prefix = b.txs.size();
        for (;;) {
            b.txs.resize(prefix);
            b.txs.insert(b.txs.end(), add.begin(), add.end());
            h = initial;
            reset();
            try {
                r = execute(store, history, p, b, chain, jobs, true);
                if (b.txs.size() <= prefix)
                    throw Invalid("listed transaction could not be appended");
                break;
            } catch (const Invalid &) {
                if (add.size() == 1)
                    throw;
                add.resize(add.size() / 2);
            }
        }
    }
    return r;
}
Json envelope(const Block &b, const Result &r) {
    auto response = payload(b, r);
    // Paris builds can be retrieved using both getPayloadV1 and V2.
    if (b.h.rev < R::SHANGHAI)
        return {{"executionPayload", std::move(response)}, {"blockValue", qty(r.value)}};
    return response;
}
} // namespace
GraphState Node::graph_pending() {
    auto parent = db.header(db.tag("latest"));
    require(parent.rev >= R::PARIS && parent.timestamp >= 0 && parent.timestamp < INT64_MAX,
            "pending state requires a post-Merge parent");
    auto now = std::chrono::duration_cast<std::chrono::seconds>(
                   std::chrono::system_clock::now().time_since_epoch())
                   .count();
    auto timestamp = std::max<int64_t>(now, parent.timestamp + 1);
    auto rule = db.chain.at(timestamp);
    Json attrs{{"timestamp", qty(timestamp)},
               {"prevRandao", hex_data(Hash{})},
               {"suggestedFeeRecipient", hex_data(Address{})},
               {"withdrawals", Json::array()}};
    if (rule.rev >= R::CANCUN)
        attrs["parentBeaconBlockRoot"] = hex_data(Hash{});
    if (rule.rev >= R::AMSTERDAM) {
        require(parent.slot_number != UINT64_MAX, "pending slot overflow");
        attrs["slotNumber"] = qty(parent.slot_number ? *parent.slot_number + 1 : 0);
        attrs["targetGasLimit"] = qty(parent.gas_limit);
    }
    if (rule.bogota)
        attrs["inclusionListTransactions"] = Json::array();
    GraphState state;
    build(parent, attrs, rule.bogota ? 5u : attributes_version(rule.rev), nullptr, {}, false, &state);
    return state;
}
Json Node::build(const Header &p, const Json &a, unsigned version, const Json *transactions,
                 bytes extra, bool commit, GraphState *candidate) {
    Block b;
    auto &h = b.h;
    auto t = u64(a.at("timestamp"));
    if (t <= uint64_t(p.timestamp))
        throw RpcError(-38003, "Invalid timestamp");
    auto rule = db.chain.at(t);
    if (!transactions && version == 2) {
        require(!supplied(a, "parentBeaconBlockRoot"), "unexpected beacon root");
        if (rule.rev < R::SHANGHAI) {
            require(!supplied(a, "withdrawals"), "premature withdrawals");
            version = 1;
        }
    }
    if (!transactions && version == 3) {
        require(a.at("withdrawals").is_array(), "withdrawals array");
        field<Hash>(a.at("parentBeaconBlockRoot"));
    }
    const bool proposal = !transactions && !candidate;
    bytes encoded_inclusions;
    std::vector<bytes> listed;
    if (version == 5)
        listed = read_inclusions(a.at("inclusionListTransactions"), legacy_engine,
                                 proposal ? &encoded_inclusions : nullptr);
    if (version != (rule.bogota ? 5u : attributes_version(rule.rev)) &&
        !((legacy_engine || transactions) && rule.bogota && version == 4))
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
    auto explicit_list = transactions && !transactions->is_null();
    if (explicit_list) {
        require(transactions->is_array(), "expected transaction list");
        for (auto &item : *transactions) {
            auto &raw = b.txs.emplace_back(data_of(item));
            // Reject malformed outer envelopes before processing optional
            // builder attributes. Execution checks the fields and signature.
            try {
                require(!raw.empty(), "empty transaction");
                single_list(View{raw}.substr(raw.front() < 0x80));
            } catch (const Invalid &) {
                throw RpcError(-32602,
                               "Invalid transaction params (missing or incorrect): "
                               "Failed to decode transaction: Invalid RLP in raw transaction hex");
            }
        }
    }
    // The local proposal target only applies before Amsterdam. Thereafter
    // the consensus client's targetGasLimit takes precedence, including zero.
    uint64_t target = transactions ? 0 : builder_gas_limit;
    if (h.rev >= R::AMSTERDAM) {
        h.slot_number = u64(a.at("slotNumber"));
        target = transactions && !a.contains("targetGasLimit")
                     ? uint64_t(db.header(db.canonical(0)).gas_limit)
                     : u64(a.at("targetGasLimit"));
    }
    if (h.rev >= R::AMSTERDAM || target) {
        auto delta = uint64_t(p.gas_limit / 1024) - 1;
        h.gas_limit = std::clamp(std::min<uint64_t>(INT64_MAX, target),
                                 std::max<uint64_t>(5000, uint64_t(p.gas_limit) - delta),
                                 uint64_t(p.gas_limit) + delta);
    }
    Hash key{};
    if (proposal) {
        // Paris payload building, rules 5 and 6. Compare typed inputs before
        // touching history or the pool. Distinct inputs may build the same block.
        bytes fields;
        auto append = [&](const auto &...x) { ((fields += rlp::encode(x)), ...); };
        append(uint64_t(version), p.hash, t, h.prev_randao, h.coinbase);
        if (h.rev >= R::SHANGHAI)
            append(h.withdrawals);
        if (h.rev >= R::CANCUN)
            append(h.parent_beacon_block_root);
        if (h.rev >= R::AMSTERDAM)
            append(*h.slot_number, target);
        fields += encoded_inclusions;
        key = digest(fields);
        for (const auto &item : pending)
            if (item->key == key)
                return item->id;
    }
    auto history = db.history(p);
    auto store = db.state();
    h.extra_data = std::move(extra);
    require(!candidate || (!commit && !transactions), "invalid pending simulation");
    if (!explicit_list)
        select_transactions(p, b, rule, candidate != nullptr);
    const auto initial = h;
    // A GraphQL snapshot gets a single bounded execution, without proposal retries.
    auto r = assemble(store, history, p, b, db.chain, jobs, listed, explicit_list || candidate);
    if (candidate) {
        candidate->header = std::move(h);
        candidate->store = std::move(store);
        return nullptr;
    }
    if (explicit_list && b.txs.size() != transactions->size())
        throw RpcError(-32000, "unapplicable transaction in explicit list");
    if (commit) {
        db.save(b, r, store);
        db.choose(h, db.tag("safe"), db.tag("finalized"));
        pool_remove();
        return hex_data(h.hash);
    }
    auto response = envelope(b, r);
    if (h.rev >= R::CANCUN)
        response["blobsBundle"] = blob_bundle(b);
    if (transactions)
        return h.rev < R::SHANGHAI ? std::move(response.at("executionPayload")) : std::move(response);
    // A new build after eviction must not revive a retired handle.
    std::string id;
    do {
        auto handle = digest(rlp::encode(key) + rlp::encode(++proposal_serial));
        id = hex_data({handle.bytes, 8});
    } while (std::any_of(pending.begin(), pending.end(), [&](const auto &x) { return x->id == id; }));
    pending.push_back(std::make_shared<Proposal>(
        Proposal{key, id, get_version(h.rev), std::move(response), p, initial, std::move(listed),
                 pool_generation, std::chrono::steady_clock::now() + std::chrono::seconds(12)}));
    if (pending.size() > 8)
        pending.pop_front();
    return id;
}
void Node::run_builder(std::mutex &lock, std::stop_token stop) {
    using Clock = std::chrono::steady_clock;
    std::unique_lock guard(lock);
    auto dirty = [&](const auto &item) {
        return item->generation != pool_generation && item->expires > Clock::now();
    };
    while (proposal_ready.wait(guard, stop, [&] {
        return std::any_of(pending.begin(), pending.end(), dirty);
    })) {
        // Coalesce bursts of announcements. A getPayload during this wait
        // returns the last complete proposal and closes its update window.
        proposal_ready.wait_for(guard, stop, std::chrono::milliseconds(50), [] { return false; });
        if (stop.stop_requested())
            return;
        auto next = std::find_if(pending.rbegin(), pending.rend(), dirty);
        if (next == pending.rend())
            continue;
        auto job = *next;
        job->generation = pool_generation;
        try {
            if (db.tag("latest") != job->parent.hash) {
                job->expires = {};
                continue;
            }
            Block b;
            b.h = job->initial;
            const auto chain = db.chain;
            select_transactions(job->parent, b, chain.at(b.h.timestamp));
            auto store = db.state();
            auto history = db.history(job->parent);
            // Execution reads immutable trie nodes and ancestors. Protect the
            // SQLite statements on cache misses, but run the EVM, signature
            // recovery and trie computations outside the RPC lock.
            store.load = [&lock, load = std::move(store.load)](const Hash &id) {
                std::lock_guard read(lock);
                return load(id);
            };
            history.parent_of = [&lock, lookup = std::move(history.parent_of)](const Hash &id, int64_t n) {
                std::lock_guard read(lock);
                return lookup(id, n);
            };
            guard.unlock();
            auto result = assemble(store, history, job->parent, b, chain, jobs, job->listed, false);
            auto response = envelope(b, result);
            guard.lock();
            if (stop.stop_requested() || job->expires <= Clock::now() ||
                job->generation != pool_generation || db.tag("latest") != job->parent.hash)
                continue;
            if (b.h.rev >= R::CANCUN)
                response["blobsBundle"] = blob_bundle(b);
            job->envelope = std::move(response);
        } catch (const std::exception &e) {
            if (!guard.owns_lock())
                guard.lock();
            std::cerr << "proposal refresh: " << e.what() << '\n';
        }
    }
}
Json Node::choose(const Json &params, unsigned version) {
    auto &f = params.at(0);
    const Json empty = nullptr;
    auto &a = params.size() > 1 ? params.at(1) : empty;
    auto head = field<Hash>(f.at("headBlockHash"));
    auto safe = field<Hash>(f.at("safeBlockHash"));
    auto finalized = field<Hash>(f.at("finalizedBlockHash"));
    require(params.size() == 1 || params.size() == 2 ||
                (version >= 4 && params.size() == 3 &&
                 (params.at(2).is_null() || data_of(params.at(2)).size() == 16)),
            "invalid forkchoice parameters");
    Json response = {{"payloadStatus", status("SYNCING")}, {"payloadId", nullptr}};
    if (auto bad = invalid_ancestor(head)) {
        if (sync_target() == head)
            wanted = nullptr;
        response["payloadStatus"] = status("INVALID", hex_data(*bad), "invalid ancestor");
        return response;
    }
    if (refused_choice && refused_choice->head == head && refused_choice->safe == safe &&
        refused_choice->finalized == finalized && refused_choice->previous == db.tag("finalized"))
        throw RpcError(refused_choice->code, refused_choice->code == -38006
                                                 ? "Too deep reorg"
                                                 : "Inconsistent snapshot forkchoice");
    const bool known = db.has(head);
    const auto h = known ? db.header(head) : Header{};
    if (!known || (h.number < db.state_floor && h.number >= db.header(db.tag("finalized")).number &&
                   db.can_replay_snapshot())) {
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
    // A stale FCU on a finalized ancestor must never initiate a build.
    if (h.number < db.header(db.tag("finalized")).number && db.canonical(h.number) == head) {
        response["payloadStatus"] = status("VALID", hex_data(head));
        return response;
    }
    try {
        auto previous = db.tag("latest");
        auto removed = db.choose(h, safe, finalized);
        if (previous != head && previous != h.parent_hash &&
            db.canonical(db.header(previous).number) != previous)
            ++reorgs;
        pool_remove(std::move(removed));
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
    // Shanghai requires at least 32. Allow two such batches in one call,
    // including clients that request an inclusive window with both endpoints.
    constexpr size_t limit = 64;
    auto out = Json::array();
    auto append = [&](const Hash &hash) {
        if (!db.body_available(hash)) {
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
std::string Node::metrics(const std::string &prefix) {
    std::ostringstream out;
    auto type = [&](const char *name, const char *kind) {
        out << "# TYPE " << prefix << name << ' ' << kind << '\n';
    };
    type("build_info", "gauge");
    out << prefix << "build_info{version=\"" ETHCPP_VERSION "\"} 1\n";
    type("head_block", "gauge");
    out << prefix << "head_block " << db.header(db.tag("latest")).number << '\n';
    type("state_floor", "gauge");
    out << prefix << "state_floor " << db.state_floor << '\n';
    type("pruning", "gauge");
    out << prefix << "pruning " << int(pruning) << '\n';
    type("prune_runs_total", "counter");
    out << prefix << "prune_runs_total " << prune_runs << '\n';
    type("prune_failures_total", "counter");
    out << prefix << "prune_failures_total " << prune_failures << '\n';
    type("peers", "gauge");
    out << prefix << "peers " << connected << '\n';
    type("pending_transactions", "gauge");
    out << prefix << "pending_transactions " << pool.size() << '\n';
    type("valid_blocks_total", "counter");
    out << prefix << "valid_blocks_total " << valid_blocks << '\n';
    type("reorgs_total", "counter");
    out << prefix << "reorgs_total " << reorgs << '\n';
    type("block_seconds", "histogram");
    out << std::fixed << std::setprecision(3);
    for (size_t i = 0; i < buckets.size(); ++i)
        out << prefix << "block_seconds_bucket{le=\"" << buckets[i] << "\"} " << bucket_count[i] << '\n';
    out << prefix << "block_seconds_bucket{le=\"+Inf\"} " << valid_blocks << '\n';
    out << prefix << "block_seconds_count " << valid_blocks << '\n';
    out << prefix << "block_seconds_sum " << std::setprecision(9) << block_seconds << '\n';
    return out.str();
}
Json Node::request(const std::string &method, const Json &params) {
    if (polling)
        polling->expire();
    // Testing methods can advance forkchoice. They require an isolated
    // fixture driver or an explicitly enabled testing node.
    if (fixture_mode && (method == "testing_buildBlockV1" || method == "testing_commitBlockV1")) {
        const bool commit = method == "testing_commitBlockV1";
        const size_t i = commit ? 0 : 1;
        require(params.is_array() && params.size() >= i + 1 && params.size() <= i + 3 &&
                    (commit || params.at(0).is_string()) && params.at(i).is_object(),
                "Invalid params");
        auto id = commit ? db.tag("latest") : field<Hash>(params.at(0));
        if (!db.has(id))
            throw RpcError(-32602, "Invalid params: Parent block not found: " + hex_data(id));
        auto &a = params.at(i);
        require(a.contains("timestamp") && u64(a.at("timestamp")) > 0,
                "Invalid params: Missing or invalid timestamp field");
        require(a.contains("prevRandao"), "Invalid params");
        require(a.contains("suggestedFeeRecipient"),
                "Invalid params: Missing suggestedFeeRecipient field");
        auto rev = db.chain.at(u64(a.at("timestamp"))).rev;
        const Json no_list = nullptr;
        const auto &txs = params.size() > i + 1 ? params.at(i + 1) : no_list;
        require(txs.is_null() || txs.is_array(), "Invalid params");
        auto extra =
            params.size() > i + 2 && !params.at(i + 2).is_null() ? data_of(params.at(i + 2)) : bytes{};
        require(extra.size() <= 32, "extraData too long");
        try {
            return build(db.header(id), a, attributes_version(rev), &txs, std::move(extra), commit);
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
        require(params.size() == 1 && params[0].is_array() &&
                    std::all_of(params[0].begin(), params[0].end(),
                                [](const auto &name) { return name.is_string(); }),
                "expected a list of Engine methods");
        auto methods = Json::array();
        for (auto [name, n] :
             std::initializer_list<std::pair<std::string, int>>{{"getClientVersion", 1},
                                                                {"newPayload", 6},
                                                                {"getInclusionList", 1},
                                                                {"forkchoiceUpdated", 5},
                                                                {"getPayload", 6},
                                                                {"newPayloadWithWitness", 6},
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
    if (auto v = version("engine_newPayloadWithWitnessV", '6')) {
        std::string encoded;
        auto result = submit(params, v, &encoded);
        if (result.at("status") == "VALID")
            result["witness"] = std::move(encoded);
        return result;
    }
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
    if (method == "eth_getProof" || method == "eth_getMultiProof")
        return proof(params, method == "eth_getMultiProof");
    if (method == "eth_fillTransaction")
        return fill_transaction(params);
    if (method == "eth_getBlockAccessList" || method == "debug_getRawBlockAccessList")
        return block_access_list(params, method == "debug_getRawBlockAccessList");
    if (method == "debug_getBadBlocks") {
        require(params.empty(), "no parameters expected");
        return db.bad_blocks();
    }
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
    if (method == "engine_getInclusionListV1") {
        require(params.empty(), "unexpected arguments");
        return inclusion_list();
    }
    if (auto v = version("engine_newPayloadV", '6'))
        return submit(params, v);
    if (auto v = version("engine_forkchoiceUpdatedV", '5')) {
        auto response = choose(params, v);
        if (v == 5) {
            auto &s = response.at("payloadStatus");
            s["inclusionListSatisfied"] = s.at("status") == "VALID"
                ? satisfaction(field<Hash>(params.at(0).at("headBlockHash"))) : Json(nullptr);
        }
        return response;
    }
    if (auto v = version("engine_getPayloadV", '6')) {
        require(params.size() == 1 && params[0].is_string() && str(params[0]).size() == 18 &&
                    str(params[0]).starts_with("0x"),
                "expected an 8-byte payload ID");
        const auto id = hex_data(data_of(params[0]));
        for (auto &item : pending)
            if (id == item->id) {
                if (v != item->version && !(v == 2 && item->version == 1))
                    throw RpcError(-38005, "Unsupported fork");
                item->expires = {};
                return v == 1 ? item->envelope.at("executionPayload") : item->envelope;
            }
        throw RpcError(-38001, "Unknown payload");
    }
    if (method == "web3_clientVersion")
        return "eth-c++/" ETHCPP_VERSION;
    if (method == "web3_sha3") {
        require(params.size() == 1 && params[0].is_string() && str(params[0]).starts_with("0x"),
                "expected 0x-prefixed data");
        return hex_data(digest(data_of(params[0])));
    }
    if (method == "eth_accounts" || method == "eth_coinbase") {
        require(params.empty(), "no parameters expected");
        // The authenticated listener handles explicitly configured accounts.
        // Payload attributes supply a separate fee recipient for each build.
        return method == "eth_accounts" ? Json::array() : Json(hex_data(Address{}));
    }
    if (method == "admin_pruneStatus") {
        require(params.empty(), "unexpected arguments");
        return prune_status();
    }
    if (method == "admin_prune") {
        require(params.empty(), "unexpected arguments");
        if (!retain_states)
            return "Disabled";
        if (sync_target() != Hash{})
            throw RpcError(-32000, "cannot prune while syncing");
        if (pruning)
            throw RpcError(-32000, "state pruning in progress");
        return db.prune(retain_states);
    }
    if (method == "eth_capabilities") {
        auto head = db.header(db.tag("latest"));
        Json out = {{"head", {{"hash", hex_data(head.hash)}, {"number", qty(head.number)}}}};
        for (auto key : {"state", "tx", "logs", "receipts", "blocks", "stateproofs"}) {
            auto floor = db.block_floor;
            if (std::string_view(key).starts_with("state"))
                floor = db.state_floor;
            else if (key == std::string_view("receipts") || key == std::string_view("logs"))
                floor = db.receipt_floor;
            out[key] = Json{{"disabled", false}, {"oldestBlock", qty(floor)}};
        }
        return out;
    }
    if (method == "eth_chainId")
        return qty(db.chain.id);
    if (method == "net_peerCount")
        return qty(connected);
    if (method == "net_listening")
        return !enode.empty();
    if (method == "admin_addPeer") {
        require(params.is_array() && params.size() == 1 && params[0].is_string(),
                "expected peer enode");
        return add_peer(str(params[0]));
    }
    if (method == "admin_peers" && !enr.empty())
        return peer_info();
    if (method == "admin_nodeInfo" && !enode.empty()) {
        auto address = enode.substr(enode.find('@') + 1);
        Json info{{"enode", enode},
                  {"id", hex_data(digest(unhex(enode.substr(8, 128)))).substr(2)},
                  {"name", "eth-cpp"}, {"ip", address.substr(0, address.find(':'))},
                  {"listenAddr", address}, {"protocols", {{"eth", {{"network", db.chain.id}}}}}};
        if (!enr.empty())
            info["enr"] = enr;
        return info;
    }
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
    if (method == "debug_getRawTransactions") {
        require(params.size() == 1, "expected one block");
        auto id = resolve_tag(params.at(0));
        return db.body_available(id) ? transactions(db.block(id), true) : Json::array();
    }
    if (method == "eth_getTransactionBySenderAndNonce") {
        require(params.size() == 2, "expected sender and nonce");
        return sender_transaction(field<Address>(params.at(0)), u64(params.at(1)));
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
        if (!db.body_available(id))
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
        if (!db.receipts_available(id))
            return nullptr;
        auto b = db.block(id);
        return receipt_list(b, db.receipts(id), db.senders(b));
    }
    if (method == "eth_getUncleCountByBlockNumber" || method == "eth_getUncleCountByBlockHash" ||
        method == "eth_getUncleByBlockNumberAndIndex" || method == "eth_getUncleByBlockHashAndIndex") {
        const bool count = method.starts_with("eth_getUncleCount");
        const bool by_hash = method.find("Hash") != std::string::npos;
        require(params.size() == (count ? 1 : 2), "expected block and optional uncle index");
        auto index = count ? 0 : u64(params[1]);
        if (!by_hash && params[0] == "pending")
            return nullptr;
        auto id = by_hash ? field<Hash>(params[0]) : resolve_tag(params[0]);
        if (!db.body_available(id))
            return nullptr;
        // Post-Merge blocks commit to an empty list. Avoid loading all
        // transactions for the common case, but support historical ommers.
        if (db.header(id).ommers_hash == EmptyListHash)
            return count ? Json("0x0") : Json(nullptr);
        auto block = db.block(id);
        if (count)
            return qty(block.uncles.size());
        if (index >= block.uncles.size())
            return nullptr;
        Block uncle;
        uncle.h = block.uncles[index];
        auto result = uncle.h.json();
        result["uncles"] = Json::array();
        result["size"] = qty(uncle.encode().size());
        return result;
    }
    if (method == "eth_getLogs")
        return logs(params.at(0));
    if (method == "eth_newFilter" || method == "eth_newBlockFilter" ||
        method == "eth_newPendingTransactionFilter" || method == "eth_getFilterChanges" ||
        method == "eth_getFilterLogs" || method == "eth_uninstallFilter")
        return filter_request(method, params);
    if (method == "eth_sendRawTransaction") {
        require(params.size() == 1, "expected one transaction");
        return hex_data(admit(data_of(params.at(0))));
    }
    if (method == "txpool_status" || method == "txpool_content" || method == "txpool_contentFrom" ||
        method == "txpool_inspect" || method == "txpool_besuStatistics" ||
        method == "txpool_besuTransactions" || method == "eth_pendingTransactions")
        return pool_info(method, params);
    if (method == "eth_getHeaderByHash" || method == "eth_getHeaderByNumber") {
        auto id =
            method == "eth_getHeaderByHash" ? field<Hash>(params.at(0)) : resolve_tag(params.at(0));
        return db.has(id) ? db.header(id).json() : Json(nullptr);
    }
    if (method == "eth_getBlockByNumber" || method == "eth_getBlockByHash" ||
        method == "debug_getRawBlock" || method == "debug_getRawHeader" ||
        method == "debug_getRawReceipts" || method == "debug_executionWitness" ||
        method == "debug_executionWitnessByBlockHash") {
        auto &tag = params.at(0);
        auto id = (method == "eth_getBlockByHash" || method == "debug_executionWitnessByBlockHash" ||
                   (method.starts_with("debug_") && tag.is_string() && str(tag).size() == 66))
                      ? field<Hash>(tag)
                      : resolve_tag(tag);
        if (method != "debug_getRawHeader" ? !db.body_available(id) : !db.has(id))
            return nullptr;
        if (method == "debug_getRawReceipts" && !db.receipts_available(id))
            return nullptr;
        if (method == "debug_executionWitness" || method == "debug_executionWitnessByBlockHash") {
            require(params.size() == 1, "expected one block");
            // Retain the original decoded header format of our hash-only replay extension.
            return witness(id, method.ends_with("ByBlockHash") || !tag.is_string() ||
                                   str(tag).size() != 66);
        }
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
        return db.block_json(b, b.encode().size(), params.at(1).get<bool>());
    }
    if (method == "eth_getStorageValues") {
        require((params.size() == 1 || params.size() == 2) && params[0].is_object() &&
                    params[0].size() <= 1024,
                "expected storage map and optional block");
        auto hash = params.size() == 1 ? db.tag("latest") : resolve_tag(params.at(1));
        if (!db.has(hash))
            throw RpcError(-32001, "Unknown block");
        if (db.state_floor && db.header(hash).number < db.state_floor)
            throw RpcError(-32000, "historical state unavailable");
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
        method == "eth_getTransactionCount" || method == "eth_getAccount" ||
        method == "eth_getAccountInfo") {
        if (method == "eth_getAccount" || method == "eth_getAccountInfo")
            require(params.size() == 2, "expected address and block");
        auto addr = field<Address>(params.at(0));
        size_t n = method == "eth_getStorageAt" ? 2 : 1;
        require(params.size() == n || params.size() == n + 1, "expected optional block");
        bool next_nonce =
            method == "eth_getTransactionCount" && params.size() > n && params.at(n) == "pending";
        auto hash = params.size() == n || next_nonce ? db.tag("latest") : resolve_tag(params.at(n));
        if (!db.has(hash))
            throw RpcError(-32001, "Unknown block");
        auto header = db.header(hash);
        if (header.number < db.state_floor)
            throw RpcError(-32000, "historical state unavailable");
        auto store = db.state();
        auto record = read_account(store, header.state_root, addr);
        if (method == "eth_getAccount") {
            if (!record)
                return nullptr;
            return {{"balance", qty(record->info.balance)},
                    {"nonce", qty(record->info.nonce)},
                    {"codeHash", hex_data(record->info.code_hash)},
                    {"storageRoot", hex_data(record->storage)}};
        }
        auto account = record.value_or(Record{});
        if (method == "eth_getBalance")
            return qty(account.info.balance);
        if (method == "eth_getTransactionCount") {
            auto nonce = account.info.nonce;
            if (next_nonce)
                for (auto tx : executable(header))
                    if (tx->sender == addr)
                        ++nonce;
            return qty(nonce);
        }
        if (method == "eth_getCode" || method == "eth_getAccountInfo") {
            auto code = account.info.code_hash == evmone::state::Account::EMPTY_CODE_HASH
                            ? "0x"
                            : hex_data(store.get(account.info.code_hash));
            if (method == "eth_getCode")
                return code;
            return {{"balance", qty(account.info.balance)},
                    {"nonce", qty(account.info.nonce)},
                    {"code", std::move(code)}};
        }
        auto &key = str(params.at(1));
        require(key.starts_with("0x") && key.size() <= 66, "invalid storage key");
        return hex_data(read_slot(store, account.storage,
                                  intx::be::store<Bytes32>(key == "0x" ? uint256{} : quantity(key))));
    }
    throw RpcError(-32601, "Method not found");
}
} // namespace eth
