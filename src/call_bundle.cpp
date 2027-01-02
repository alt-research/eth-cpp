#include "trace.hpp"
#include "interpreter.hpp"
#include <test/state/system_contracts.hpp>
#include <algorithm>
#include <cctype>
#include <charconv>

namespace eth {
namespace {
// Flashbots uses decimal strings for wei and plain integers for gas and height.
uint256 increase(uint256 after, uint256 before) {
    return after > before ? after - before : uint256{};
}

Json state_tag(const Json &value) {
    if (value.is_string()) {
        auto tag = str(value);
        for (auto &c : tag)
            c = char(std::tolower(static_cast<unsigned char>(c)));
        if (tag == "latest" || tag == "earliest" || tag == "safe" || tag == "finalized" ||
            tag == "pending")
            return tag;
    }
    return qty(u64(value));
}

// Ethrex accepts decimal and hexadecimal strings as well as JSON integers.
// The empty string and negative integers mean no replay, unlike index zero.
std::optional<uint64_t> bundle_index(const Json &request) {
    const auto it = request.find("transactionIndex");
    if (it == request.end() || it->is_null())
        return {};
    if (it->is_number_unsigned())
        return it->get<uint64_t>();
    if (it->is_number_integer() && it->get<int64_t>() < 0)
        return {};
    require(it->is_string(), "invalid bundle transactionIndex");
    std::string_view text = str(*it);
    if (text.empty())
        return {};
    const bool hex = text.starts_with("0x") || text.starts_with("0X");
    if (hex)
        text.remove_prefix(2);
    uint64_t index = 0;
    const auto end = text.data() + text.size();
    const auto parsed = std::from_chars(text.data(), end, index, hex ? 16 : 10);
    require(parsed.ec == std::errc{} && parsed.ptr == end, "invalid bundle transactionIndex");
    return index;
}

Json bundle_fields(const Json &request) {
    Json fields = Json::object();
    for (const auto &[key, v] : request.items()) {
        if (key == "txs" || key == "stateBlockNumber" || key == "blockOverrides" ||
            key == "stateOverrides" || key == "revertingTxHashes" || key == "timeout" ||
            key == "transactionIndex")
            continue;
        require(key == "blockNumber" || key == "coinbase" || key == "timestamp" ||
                    key == "gasLimit" || key == "baseFee" || key == "difficulty",
                "unsupported bundle option");
        if (!v.is_null())
            fields[key] = v;
    }
    require(fields.contains("blockNumber") && u64(fields.at("blockNumber")) != 0,
            "bundle missing blockNumber");
    if (request.contains("blockOverrides") && !request.at("blockOverrides").is_null()) {
        const auto &block = request.at("blockOverrides");
        require(block.is_object(), "expected block overrides");
        bool seen_root = false;
        for (const auto &[name, v] : block.items()) {
            if (name == "beaconRoot" || name == "BeaconRoot" ||
                name == "parentBeaconBlockRoot" || name == "ParentBeaconBlockRoot") {
                require(!seen_root, "duplicate bundle beaconRoot");
                seen_root = true;
                if (!v.is_null())
                    fields["beaconRoot"] = v;
                continue;
            }
            if (v.is_null())
                continue;
            auto k = name;
            if (k == "number")
                k = "blockNumber";
            else if (k == "time")
                k = "timestamp";
            else if (k == "baseFeePerGas")
                k = "baseFee";
            else
                require(k == "gasLimit" || k == "coinbase" || k == "difficulty" || k == "prevRandao",
                        "unsupported bundle block override");
            if (fields.contains(k))
                require(k == "coinbase" ? field<Address>(fields.at(k)) == field<Address>(v)
                                        : quantity(fields.at(k)) == quantity(v),
                        "conflicting bundle block fields");
            fields[k] = v;
        }
    }
    return fields;
}
} // namespace

Json Node::call_bundle(const Json &params) {
    require(params.size() == 1 && params.at(0).is_object(), "expected one bundle");
    const auto &request = params.at(0);
    const auto &txs = request.at("txs");
    require(txs.is_array() && !txs.empty(), "bundle missing txs");
    if (txs.size() > 256)
        throw RpcError(-32005, "too many transactions in bundle");
    const auto ms = request.contains("timeout") && !request.at("timeout").is_null()
                        ? std::min<uint64_t>(u64(request.at("timeout")), 10000)
                        : 0;
    const Json options{{"tracer", "callTracer"}, {"tracerConfig", {{"onlyTopCall", true}}},
                       {"timeout", std::to_string(ms ? ms : 5000) + "ms"}};
    TraceBudget timer(options);
    const auto fields = bundle_fields(request);
    const auto index = bundle_index(request);
    const bool override_root = fields.contains("beaconRoot");
    require(!index || !override_root, "beaconRoot cannot be combined with transactionIndex");
    if (request.contains("revertingTxHashes") && !request.at("revertingTxHashes").is_null()) {
        const auto &reverts = request.at("revertingTxHashes");
        require(reverts.is_array(), "expected reverting transaction hashes");
        for (const auto &v : reverts)
            (void)field<Hash>(v);
    }
    auto tag = state_tag(request.at("stateBlockNumber"));
    auto id = resolve_tag(tag == "pending" ? Json("latest") : tag);
    if (!db.has(id))
        throw RpcError(-32001, "unknown bundle state block");
    auto parent = db.header(id);
    require_retained_state(parent);
    auto store = db.state();
    auto history = db.history(parent);
    if (tag == "pending") {
        auto sample = pending_block();
        parent = std::move(sample.block.h);
        store = std::move(sample.store);
        history.hashes.emplace(parent.number, parent.hash);
    }

    Header h;
    h.chain_id = db.chain.id;
    h.parent_hash = parent.hash;
    h.parent_timestamp = parent.timestamp;
    h.parent_beacon_block_root = override_root ? field<Hash>(fields.at("beaconRoot"))
                                                : parent.parent_beacon_block_root;
    const auto number = u64(fields.at("blockNumber"));
    require(number <= INT64_MAX, "bundle block number too large");
    h.number = int64_t(number);
    const auto t = fields.contains("timestamp") ? u64(fields.at("timestamp"))
                                                : uint64_t(parent.timestamp) + 12;
    require(t <= INT64_MAX && (fields.contains("timestamp") || t >= uint64_t(parent.timestamp)),
            "bundle timestamp too large");
    h.timestamp = int64_t(t);
    h.rev = db.chain.revision(t, number);
    const auto rules = db.chain.at(t);
    require(h.rev < Revision::AMSTERDAM && !rules.bogota, "unsupported bundle fork");
    h.coinbase = fields.contains("coinbase") ? field<Address>(fields.at("coinbase")) : parent.coinbase;
    h.prev_randao = fields.contains("prevRandao") ? field<Bytes32>(fields.at("prevRandao"))
                                                  : parent.prev_randao;
    h.difficulty = parent.difficulty;
    if (fields.contains("difficulty")) {
        const auto difficulty = u64(fields.at("difficulty"));
        require(difficulty <= INT64_MAX, "bundle difficulty too large");
        h.difficulty = int64_t(difficulty);
    }
    const auto cap = rpc_gas_budget();
    const auto limit = fields.contains("gasLimit") ? u64(fields.at("gasLimit"))
                                                   : std::min<uint64_t>(parent.gas_limit, cap);
    if (limit > cap)
        throw RpcError(-32000, "bundle exceeds RPC gas cap");
    h.gas_limit = int64_t(limit);
    if (fields.contains("baseFee"))
        h.base_fee = u64(fields.at("baseFee"));
    else if (h.rev >= Revision::LONDON)
        h.base_fee = parent.rev < Revision::LONDON
                         ? 1000000000
                         : calc_base_fee(parent.gas_limit, parent.gas_used, parent.base_fee);
    if (h.rev >= Revision::CANCUN) {
        const auto ex = parent.excess_blob_gas.value_or(0);
        h.excess_blob_gas =
            calc_excess_blob_gas(h.rev, rules.blob, parent.blob_gas_used.value_or(0), ex,
                                 parent.base_fee, compute_blob_gas_price(rules.blob, ex));
        h.blob_base_fee = compute_blob_gas_price(rules.blob, *h.excess_blob_gas);
    }
    // One scratch world for the whole bundle. The signed path validates nonce,
    // sender, fees and balance and applies the state diff even after REVERT.
    World world(store, parent.state_root);
    if (index) {
        // Use the mined child's own header for block-start calls and prefix
        // execution. Only the bundle sees the request's overrides and fees.
        TraceBudget::check();
        const auto child = db.canonical(h.number);
        require(db.body_available(child), "transactionIndex needs a canonical block");
        auto block = db.block(child);
        auto &header = block.h;
        require(header.parent_hash == parent.hash, "transactionIndex needs a child of the state block");
        require(*index <= block.txs.size(), "transactionIndex past end of block");
        const auto replay_rules = db.chain.at(header.timestamp);
        require(header.rev < Revision::AMSTERDAM && !replay_rules.bogota, "unsupported bundle replay fork");
        header.parent_timestamp = parent.timestamp;
        if (header.excess_blob_gas)
            header.blob_base_fee = compute_blob_gas_price(replay_rules.blob, *header.excess_blob_gas);
        if (header.rev < Revision::PARIS)
            header.prev_randao = intx::be::store<Bytes32>(uint256{uint64_t(header.difficulty)});
        replay_prefix(world, header, history, replay_rules.blob, std::span{block.txs}.first(*index));
        TraceBudget::check();
    }
    if (request.contains("stateOverrides") && !request.at("stateOverrides").is_null()) {
        auto items = request.at("stateOverrides");
        normalize_account_overrides(items);
        world.overrides(items);
    }
    if (!index && h.rev >= Revision::CANCUN) {
        // Non-indexed bundles start a new L1 block on the overridden world.
        // EIP-2935 takes the selected state's hash even for a synthetic height.
        // Keep this input separate from BLOCKHASH in the signed transactions.
        TraceBudget::check();
        auto start_history = history;
        start_history.hashes[h.number - 1] = h.parent_hash;
        auto &[vm, context] = interpreter();
        // Crossing Cancun from a pre-Cancun state can leave the synthetic
        // header without a beacon root. Hide only the EIP-4788 entry point
        // for this call, while still running EIP-2935 if Prague is active.
        const CallValidation no_beacon(world, BEACON_ROOTS_ADDRESS);
        const StateView &view = override_root || parent.rev >= Revision::CANCUN
                                    ? static_cast<const StateView &>(world)
                                    : static_cast<const StateView &>(no_beacon);
        world.apply(system_call_block_start(view, h, start_history, h.rev, vm, context));
        start_history.check();
        TraceBudget::check();
    }
    auto balance = [&]() {
        auto value = world.get_account(h.coinbase);
        world.check();
        return value ? value->balance : uint256{};
    };
    const auto initial = balance();
    auto before = initial;
    uint64_t gas = 0, blobs = max_blob_gas_per_block(rules.blob);
    uint256 fees{};
    bytes hashes;
    Json results = Json::array();
    auto remaining = TraceBudget::response_limit();
    for (const auto &item : txs) {
        TraceBudget::check();
        const auto raw = data_of(item);
        require(!raw.empty(), "empty bundle transaction");
        auto tx = signed_transaction(raw, h.rev);
        if (tx.chain_id_protected() && tx.chain_id != h.chain_id)
            throw RpcError(-32000, "invalid chain id");
        if (uint64_t(tx.gas_limit) > limit - gas)
            throw RpcError(-32000, "intrinsic gas too high");
        if (tx.blob_gas_used() > blobs)
            throw RpcError(-32003, "bundle blob gas limit reached");
        blobs -= tx.blob_gas_used();
        auto result = trace_tx(world, h, history, tx, rules.blob, options, true);
        const auto used = u64(result.at("gasUsed"));
        require(used <= limit - gas, "bundle gas overflow");
        gas += used;
        const auto price = std::min(tx.max_priority_gas_price, tx.max_gas_price - h.base_fee);
        const auto payment = price * used;
        fees += std::min(payment, ~fees);
        const auto after = balance();
        const auto change = increase(after, before);
        before = after;
        const auto tx_hash = transaction_id(raw);
        hashes.append(tx_hash.bytes, 32);
        Json row{{"txHash", hex_data(tx_hash)}, {"fromAddress", hex_data(tx.sender)},
                 {"toAddress", tx.to ? Json(hex_data(*tx.to)) : Json(nullptr)},
                 {"gasUsed", used}, {"gasPrice", intx::to_string(price)},
                 {"gasFees", intx::to_string(payment)}, {"coinbaseDiff", intx::to_string(change)},
                 {"ethSentToCoinbase", intx::to_string(increase(change, payment))}};
        if (result.contains("error")) {
            row["error"] = result.at("error");
            row["revert"] = result.value("output", "0x");
        } else
            row["value"] = result.value("output", "0x");
        TraceBudget::charge(remaining, row);
        results.push_back(std::move(row));
    }
    const auto diff = increase(before, initial);
    return TraceBudget::finish({{"bundleHash", hex_data(digest(hashes))},
                                {"bundleGasPrice", intx::to_string(gas ? diff / gas : uint256{})},
                                {"coinbaseDiff", intx::to_string(diff)},
                                {"ethSentToCoinbase", intx::to_string(increase(diff, fees))},
                                {"gasFees", intx::to_string(fees)}, {"results", std::move(results)},
                                {"stateBlockNumber", parent.number}, {"totalGasUsed", gas}});
}
} // namespace eth
